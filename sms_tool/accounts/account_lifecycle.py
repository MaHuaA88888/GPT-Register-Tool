"""Typed account lifecycle operations shared by CLI and desktop adapters."""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from glob import escape
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock
from typing import Any, Mapping, Iterable

from ..config import ConfigInput, resolve_runtime_config
from ..storage import database_path
from ..kernel.native_loader import load_native_module
from ..kernel.paths import mailbox_pool_files, output_dir, project_path

_NATIVE_ACCOUNT_LIFECYCLE = load_native_module(
    "sms-accounts-rs", "sms_accounts_rs.account_lifecycle", "RUST_ANYTHING_UNIT_ACCOUNT_LIFECYCLE"
)
_NATIVE_EMAIL_CORE = getattr(_NATIVE_ACCOUNT_LIFECYCLE, "_email_core", None)


@dataclass(frozen=True)
class AccountDeleteRequest:
    email: str
    mailbox_files: tuple[str, ...] = ()
    include_session: bool = True


@dataclass(frozen=True)
class AccountDeleteResult:
    email: str
    removed_mailbox_lines: int
    removed_database_rows: int
    archived_sessions: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "email": self.email,
            "removed_mailbox_lines": self.removed_mailbox_lines,
            "removed_database_rows": self.removed_database_rows,
            "archived_sessions": list(self.archived_sessions),
        }


class AccountLifecycle:
    def __init__(self, runtime_config: ConfigInput = None) -> None:
        self.config = resolve_runtime_config(runtime_config)
        self._database_lock = Lock()
        self._mailbox_locks: dict[str, Lock] = {}
        self._mailbox_locks_lock = Lock()

    def delete_many(
        self,
        requests: Iterable[AccountDeleteRequest],
        *,
        workers: int = 4,
    ) -> list[AccountDeleteResult | Exception]:
        unique: dict[str, AccountDeleteRequest] = {}
        for request in requests:
            email = str(request.email or "").strip()
            if email:
                unique.setdefault(email.casefold(), request)
        if not unique:
            return []
        ordered = list(unique.values())
        results: list[AccountDeleteResult | Exception | None] = [None] * len(ordered)
        with ThreadPoolExecutor(max_workers=max(1, min(int(workers), len(ordered)))) as executor:
            pending = {executor.submit(self.delete, request): index for index, request in enumerate(ordered)}
            for future in as_completed(pending):
                index = pending[future]
                try:
                    results[index] = future.result()
                except Exception as exc:
                    results[index] = exc
        return [result for result in results if result is not None]

    def delete(self, request: AccountDeleteRequest) -> AccountDeleteResult:
        email = str(request.email or "").strip()
        if not email:
            raise ValueError("email is required")
        db = database_path(self.config)
        if not db.exists():
            removed_lines, archived = self._delete_files(request, email, [])
            return AccountDeleteResult(email, removed_lines, 0, archived)

        import sqlite3

        with self._database_lock, closing(sqlite3.connect(db)) as conn:
            with conn:
                rows = self._matching_database_rows(conn, email)
                # Keep the index (and its session-file pointer) until file cleanup
                # succeeds. A locked file must be reported, not silently orphaned.
                removed_lines, archived = self._delete_files(request, email, rows)
                conn.executemany("DELETE FROM accounts WHERE rowid=?", [(row[0],) for row in rows])
        return AccountDeleteResult(email, removed_lines, len(rows), archived)

    @staticmethod
    def _matching_database_rows(conn, email):
        rows = conn.execute(
            "SELECT rowid, email, json_path FROM accounts WHERE lower(email)=lower(?)", (email,)
        ).fetchall()
        if not rows:
            pattern = _email_fuzzy_pattern(email)
            if pattern:
                candidates = conn.execute(
                    "SELECT rowid, email, json_path FROM accounts WHERE lower(email) LIKE ? ESCAPE '\\'",
                    (pattern,),
                ).fetchall()
                rows = [row for row in candidates if _fuzzy_match(row[1], email)]
        return rows

    def _delete_files(self, request, email, rows):
        archived = self._archive_sessions(email, rows) if request.include_session else ()
        removed_lines = 0
        mailbox_files = dict.fromkeys((*request.mailbox_files, *self._configured_mailbox_files()))
        for raw_path in mailbox_files:
            path = Path(raw_path)
            with self._mailbox_lock(path):
                if not path.is_file():
                    continue
                data = path.read_bytes()
                lines = data.decode("utf-8-sig").splitlines(keepends=True)
                kept = [line for line in lines if not self._mailbox_line_matches(line, email)]
                if len(kept) != len(lines):
                    updated = "".join(kept).encode("utf-8")
                    if data.startswith(b"\xef\xbb\xbf"):
                        updated = b"\xef\xbb\xbf" + updated
                    self._replace_pool_file(path, updated)
                    removed_lines += len(lines) - len(kept)
        return removed_lines, tuple(archived)

    @staticmethod
    def _replace_pool_file(path, data):
        # Publish a complete pool in one replace; readers never see a truncated
        # file. Per-file locks in delete_many prevent lost concurrent deletions.
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=path.parent, prefix=path.name + ".", suffix=".tmp", delete=False
            ) as handle:
                temporary = Path(handle.name)
                handle.write(data)
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _archive_sessions(self, email, rows):
        sessions = output_dir(self.config.data)
        candidates = {project_path(row[2]) for row in rows if str(row[2] or "").strip()}
        # Use the indexed path for custom filenames and the default naming
        # prefix for historical snapshots. Do not parse every unrelated session.
        for address in {email, *(str(row[1]) for row in rows)}:
            prefix = "session_" + escape(address.replace("+", "").lower())
            candidates.update(sessions.glob(f"{prefix}_*.json"))
        archived = []
        for path in sorted(candidates):
            if not path.is_file():
                continue
            value = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(value, Mapping) or not _fuzzy_match(str(value.get("email") or ""), email):
                continue
            archive = path.parent / "_deleted"
            archive.mkdir(parents=True, exist_ok=True)
            target = archive / path.name
            if target.exists():
                target = archive / f"{path.stem}_{uuid.uuid4().hex}{path.suffix}"
            path.replace(target)
            archived.append(str(target))
        return tuple(archived)

    def _mailbox_lock(self, path: Path) -> Lock:
        key = str(path.resolve()).casefold()
        with self._mailbox_locks_lock:
            return self._mailbox_locks.setdefault(key, Lock())

    def _configured_mailbox_files(self) -> tuple[str, ...]:
        return tuple(str(path) for path in mailbox_pool_files(self.config.data, ()))

    @staticmethod
    def _mailbox_line_matches(line: str, email: str) -> bool:
        normalized = line.strip().lstrip("\ufeff")
        if not normalized or normalized.startswith("#"):
            return False
        first = normalized.split("----", 1)[0].split("---", 1)[0].split("|", 1)[0].strip()
        if "://" in first:
            scheme, address = first.split("://", 1)
            if scheme.lower() not in {"cfworker", "smailr", "remail", "gmail"}:
                return False
            first = address
        return _fuzzy_match(first, email)


def _email_core(email: str) -> str:
    """Extract the alphanumeric core (lowercased) by removing separators.

    ``sampleaccount66@+oai01hotmail.com`` and
    ``sampleaccount66+oai01@hotmail.com`` both yield
    ``sampleaccount66oai01hotmailcom``.
    """
    if _NATIVE_EMAIL_CORE is not None and isinstance(email, str):
        return _NATIVE_EMAIL_CORE(email)
    return "".join(ch for ch in email.lower() if ch.isalnum())


def _fuzzy_match(stored: str, target: str) -> bool:
    """Exact addresses, with a narrow exception for the legacy @+ encoding."""
    stored, target = stored.strip().casefold(), target.strip().casefold()
    return stored == target or (("@+" in stored or "@+" in target) and _email_core(stored) == _email_core(target))


def _email_fuzzy_pattern(email: str) -> str:
    """Build a SQLite LIKE pattern that matches an email ignoring the
    positions of ``@`` and ``+`` separators.

    The WPF shell's ``MailboxPoolFileStore.NormalizeEmailKey`` rewrites
    ``user@+tag@hotmail.com`` to ``user+tag@hotmail.com``, but this is lossy:
    ``oai01hotmail.com`` is split into ``oai01`` + ``hotmail.com`` and
    reassembled with a ``.`` that wasn't in the original.  A simple reverse
    cannot recover the original, so we fall back to matching the alphanumeric
    characters of the local part with ``%`` wildcards between them.
    """
    local = email.split("@", 1)[0].lower()
    if not local:
        return ""
    # Extract the core local part (before any + or @)
    core = local.split("+", 1)[0]
    if not core:
        return ""
    # Build a LIKE pattern: core% — this matches any email whose local part
    # starts with the same alphanumeric core, regardless of separator placement.
    # Escape LIKE special characters in the core.
    escaped = core.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped + "%"
