import json

import pytest

from sms_tool.kernel import paths

from sms_tool.accounts.account_lifecycle import AccountDeleteRequest, AccountLifecycle


@pytest.fixture(autouse=True)
def isolated_delete_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "PROJECT_ROOT", tmp_path)
    monkeypatch.setenv(paths.CONFIG_DIR_ENV, str(tmp_path / "config"))


def test_account_lifecycle_deletes_row_and_archives_session(tmp_path):
    database = tmp_path / "accounts.sqlite3"
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    # Real session files are named `session_{email with '+' stripped}_{ts}.json`.
    session = sessions / "session_delete@example.com_1786415260.json"
    session.write_text(json.dumps({"email": "delete@example.com"}), encoding="utf-8")
    config = {
        "chatgpt": {},
        "storage": {"sqlite_path": str(database)},
        "output": {"directory": str(sessions)},
        "protocol_payments": {"matrix": {"cells": []}},
    }
    from sms_tool import storage

    storage.upsert_account({"email": "delete@example.com", "access_token": "at"}, runtime_config=config)
    result = AccountLifecycle(config).delete(AccountDeleteRequest("delete@example.com"))
    assert result.removed_database_rows == 1
    assert not session.exists()
    assert len(result.archived_sessions) == 1


def test_account_lifecycle_removes_all_supported_mailbox_line_shapes(tmp_path):
    pool = tmp_path / "mailboxes.txt"
    pool.write_text(
        "delete@example.com----password----refresh\n"
        "delete@example.com---token\n"
        "delete@example.com|provider|secret\n"
        "keep@example.com----password\n",
        encoding="utf-8",
    )
    config = {
        "chatgpt": {},
        "email_registration": {"pool_files": [str(pool)]},
        "storage": {"sqlite_path": str(tmp_path / "accounts.sqlite3")},
        "output": {"directory": str(tmp_path / "sessions")},
        "protocol_payments": {"matrix": {"cells": []}},
    }
    result = AccountLifecycle(config).delete(AccountDeleteRequest("delete@example.com"))
    assert result.removed_mailbox_lines == 3
    assert pool.read_text(encoding="utf-8") == "keep@example.com----password\n"


def test_account_lifecycle_delete_many_preserves_order_and_shared_mailbox_file(tmp_path):
    pool = tmp_path / "mailboxes.txt"
    pool.write_text(
        "first@example.com----password\nsecond@example.com----password\nkeep@example.com----password\n",
        encoding="utf-8",
    )
    config = {
        "chatgpt": {},
        "email_registration": {"pool_files": [str(pool)]},
        "storage": {"sqlite_path": str(tmp_path / "accounts.sqlite3")},
        "output": {"directory": str(tmp_path / "sessions")},
        "protocol_payments": {"matrix": {"cells": []}},
    }

    results = AccountLifecycle(config).delete_many(
        [AccountDeleteRequest("first@example.com"), AccountDeleteRequest("second@example.com")],
        workers=2,
    )

    assert [result.email for result in results if not isinstance(result, Exception)] == [
        "first@example.com",
        "second@example.com",
    ]
    assert pool.read_text(encoding="utf-8") == "keep@example.com----password\n"


def test_account_lifecycle_fuzzy_deletes_at_plus_alias(tmp_path):
    """The WPF shell normalizes ``@+`` to ``+@`` (lossy), so the backend
    must handle the case where the DB stores the original ``@+`` form but
    the delete request carries the normalized ``+@`` form."""
    pool = tmp_path / "mailboxes.txt"
    database = tmp_path / "accounts.sqlite3"
    # The mailbox file stores the ORIGINAL "@+" form.
    pool.write_text(
        "sampleaccount66@+oai01hotmail.com----password\nkeep@example.com----password\n",
        encoding="utf-8",
    )
    config = {
        "chatgpt": {},
        "email_registration": {"pool_files": [str(pool)]},
        "storage": {"sqlite_path": str(database)},
        "output": {"directory": str(tmp_path / "sessions")},
        "protocol_payments": {"matrix": {"cells": []}},
    }
    from sms_tool import storage

    # Database also stores the ORIGINAL "@+" form.
    storage.upsert_account(
        {"email": "sampleaccount66@+oai01hotmail.com", "access_token": "at"},
        runtime_config=config,
    )
    # But the delete request carries the NORMALIZED "+@" form (what WPF sends).
    result = AccountLifecycle(config).delete(
        AccountDeleteRequest("sampleaccount66+oai01@hotmail.com"),
    )
    assert result.removed_database_rows == 1
    assert result.removed_mailbox_lines == 1
    assert pool.read_text(encoding="utf-8") == "keep@example.com----password\n"


def test_account_lifecycle_fuzzy_match_does_not_over_delete(tmp_path):
    """Ensure the fuzzy match doesn't accidentally delete an unrelated account
    that merely shares a local-part prefix."""
    database = tmp_path / "accounts.sqlite3"
    config = {
        "chatgpt": {},
        "storage": {"sqlite_path": str(database)},
        "output": {"directory": str(tmp_path / "sessions")},
        "protocol_payments": {"matrix": {"cells": []}},
    }
    from sms_tool import storage

    storage.upsert_account(
        {"email": "sampleaccount66@+oai01hotmail.com", "access_token": "at"},
        runtime_config=config,
    )
    storage.upsert_account(
        {"email": "sampleaccount66other@gmail.com", "access_token": "at2"},
        runtime_config=config,
    )
    # Delete using the normalized form — should only match the first account.
    result = AccountLifecycle(config).delete(
        AccountDeleteRequest("sampleaccount66+oai01@hotmail.com"),
    )
    assert result.removed_database_rows == 1
    # The unrelated account must survive.
    import sqlite3

    with sqlite3.connect(database) as conn:
        rows = conn.execute("SELECT email FROM accounts").fetchall()
    assert any("sampleaccount66other@gmail.com" in r[0] for r in rows)


def test_account_lifecycle_session_archive_does_not_parse_every_session(tmp_path):
    """Deleting one account must archive only its sessions, not parse all of
    them. This guards the prefix-glob fix: before it, every delete opened all
    ~797 session files just to find the matching few."""

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    # 200 unrelated session files, none for the target email.
    for i in range(200):
        (sessions / f"session_unrelated_{i}@example.org_17860000{i:03d}.json").write_text(
            json.dumps({"email": f"unrelated_{i}@example.org"}), encoding="utf-8"
        )
    # The one matching file, using the real `email with '+' stripped` scheme.
    match = sessions / "session_targettag@example.com_1786415260.json"
    match.write_text(json.dumps({"email": "target+tag@example.com"}), encoding="utf-8")

    config = {
        "chatgpt": {},
        "storage": {"sqlite_path": str(tmp_path / "accounts.sqlite3")},
        "output": {"directory": str(sessions)},
        "protocol_payments": {"matrix": {"cells": []}},
    }
    result = AccountLifecycle(config).delete(AccountDeleteRequest("target+tag@example.com"))
    assert result.archived_sessions == (str(sessions / "_deleted" / match.name),)
    # Unrelated files are untouched.
    assert len(list(sessions.glob("session_unrelated_*.json"))) == 200


def test_delete_clears_every_pool_shown_by_desktop_and_survives_refresh(tmp_path):
    from sms_tool.desktop.read import read_mailbox_pool

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    files = [config_dir / "mailbox_tokens.txt", config_dir / "hotmail.txt", tmp_path / "old_chatai_import.txt"]
    for pool in files:
        pool.write_text(
            "sample-delete@icloud.com----https://mail.example.test/api/v1/otp?token=synthetic\n"
            "sample-keep@icloud.com----https://mail.example.test/api/v1/otp?token=keep\n",
            encoding="utf-8",
        )
    cfg = {"chatgpt": {}, "storage": {"sqlite_path": str(tmp_path / "accounts.sqlite3")}}
    visible = read_mailbox_pool(cfg, root_dir=tmp_path, extra_files=tuple(map(str, files)))
    assert sum(len(f["lines"]) for f in visible["files"]) == 6

    result = AccountLifecycle(cfg).delete(AccountDeleteRequest("sample-delete@icloud.com"))

    assert result.removed_mailbox_lines == 3
    fresh = read_mailbox_pool(cfg, root_dir=tmp_path, extra_files=tuple(map(str, files)))
    assert {line["email"] for f in fresh["files"] for line in f["lines"]} == {"sample-keep@icloud.com"}


@pytest.mark.parametrize("scheme", ["smailr", "remail", "cfworker", "gmail"])
def test_delete_removes_provider_uri_without_touching_other_addresses(tmp_path, scheme):
    pool = tmp_path / "config" / "mailbox_tokens.txt"
    pool.parent.mkdir()
    doomed = f"{scheme}://user.name@example.test---synthetic-credential\n"
    kept = f"{scheme}://username@example.test---keep\n# user.name@example.test\n"
    pool.write_text(doomed + kept, encoding="utf-8")
    cfg = {"chatgpt": {}, "storage": {"sqlite_path": str(tmp_path / "accounts.sqlite3")}}
    result = AccountLifecycle(cfg).delete(AccountDeleteRequest("user.name@example.test"))
    assert result.removed_mailbox_lines == 1
    assert pool.read_text(encoding="utf-8") == kept


def test_plain_similar_addresses_and_comment_are_preserved(tmp_path):
    pool = tmp_path / "pool.txt"
    kept = "username@example.test---keep\nuser-name@example.test---keep\n# user.name@example.test\n"
    pool.write_text("user.name@example.test---delete\n" + kept, encoding="utf-8")
    cfg = {"chatgpt": {}, "storage": {"sqlite_path": str(tmp_path / "accounts.sqlite3")}}
    result = AccountLifecycle(cfg).delete(AccountDeleteRequest("user.name@example.test", mailbox_files=(str(pool),)))
    assert result.removed_mailbox_lines == 1
    assert pool.read_text(encoding="utf-8") == kept


def test_explicit_pool_augments_default_pool(tmp_path):
    default = tmp_path / "config" / "mailbox_tokens.txt"
    default.parent.mkdir()
    custom = tmp_path / "outside-pool.txt"
    for path in (default, custom):
        path.write_text("delete@example.test---secret\n", encoding="utf-8")
    cfg = {"chatgpt": {}, "storage": {"sqlite_path": str(tmp_path / "accounts.sqlite3")}}
    result = AccountLifecycle(cfg).delete(AccountDeleteRequest("delete@example.test", mailbox_files=(str(custom),)))
    assert result.removed_mailbox_lines == 2
    assert default.read_text() == custom.read_text() == ""


def test_default_session_directory_and_indexed_custom_name_are_archived(tmp_path):
    from sms_tool import storage

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    cfg = {"chatgpt": {}, "storage": {"sqlite_path": str(tmp_path / "accounts.sqlite3")}}
    names = ["session_delete@example.test_123.json", "custom-name.json"]
    for name in names:
        (sessions / name).write_text(json.dumps({"email": "delete@example.test"}), encoding="utf-8")
    storage.upsert_account({"email": "delete@example.test"}, json_path=str(sessions / names[1]), runtime_config=cfg)
    result = AccountLifecycle(cfg).delete(AccountDeleteRequest("delete@example.test"))
    assert result.removed_database_rows == 1
    assert len(result.archived_sessions) == 2
    assert all((sessions / "_deleted" / name).is_file() for name in names)
    assert not list(sessions.glob("*.json"))


def test_session_archive_failure_is_reported_and_database_row_retained(tmp_path, monkeypatch):
    from sms_tool import storage
    from pathlib import Path

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    session = sessions / "session_delete@example.test_123.json"
    session.write_text(json.dumps({"email": "delete@example.test"}), encoding="utf-8")
    cfg = {
        "chatgpt": {},
        "storage": {"sqlite_path": str(tmp_path / "accounts.sqlite3")},
        "output": {"directory": str(sessions)},
    }
    storage.upsert_account({"email": "delete@example.test"}, json_path=str(session), runtime_config=cfg)
    original = Path.replace

    def deny_archive(path, target):
        if path == session:
            raise PermissionError("simulated locked session")
        return original(path, target)

    monkeypatch.setattr(Path, "replace", deny_archive)
    with pytest.raises(PermissionError):
        AccountLifecycle(cfg).delete(AccountDeleteRequest("delete@example.test"))
    assert storage.get_account_record("delete@example.test", runtime_config=cfg)
    assert session.is_file()


def test_atomic_pool_failure_keeps_original_data_and_cleans_staging_file(tmp_path, monkeypatch):
    from sms_tool.accounts import account_lifecycle

    pool = tmp_path / "pool.txt"
    original = b"\xef\xbb\xbfdelete@example.test---secret\r\nkeep@example.test---keep\r\n"
    pool.write_bytes(original)
    cfg = {"chatgpt": {}, "storage": {"sqlite_path": str(tmp_path / "accounts.sqlite3")}}

    def locked(*args):
        raise PermissionError("simulated pool lock")

    monkeypatch.setattr(account_lifecycle.os, "replace", locked)
    with pytest.raises(PermissionError):
        AccountLifecycle(cfg).delete(AccountDeleteRequest("delete@example.test", mailbox_files=(str(pool),)))
    assert pool.read_bytes() == original
    assert list(tmp_path.glob("*.tmp")) == []


def test_pool_deletion_preserves_bom_line_endings_and_unrelated_credentials(tmp_path):
    pool = tmp_path / "pool.txt"
    kept = b"keep@example.test---keep\r\n# comment\r\n"
    pool.write_bytes(b"\xef\xbb\xbfdelete@example.test---secret\r\n" + kept)
    cfg = {"chatgpt": {}, "storage": {"sqlite_path": str(tmp_path / "accounts.sqlite3")}}
    AccountLifecycle(cfg).delete(AccountDeleteRequest("delete@example.test", mailbox_files=(str(pool),)))
    assert pool.read_bytes() == b"\xef\xbb\xbf" + kept


def test_archive_does_not_overwrite_an_earlier_archived_session(tmp_path):
    sessions = tmp_path / "sessions"
    archive = sessions / "_deleted"
    archive.mkdir(parents=True)
    name = "session_delete@example.test_123.json"
    (archive / name).write_text("earlier archive", encoding="utf-8")
    (sessions / name).write_text(json.dumps({"email": "delete@example.test"}), encoding="utf-8")
    cfg = {"chatgpt": {}, "storage": {"sqlite_path": str(tmp_path / "accounts.sqlite3")}}
    result = AccountLifecycle(cfg).delete(AccountDeleteRequest("delete@example.test"))
    assert len(result.archived_sessions) == 1
    assert result.archived_sessions[0] != str(archive / name)
    assert (archive / name).read_text() == "earlier archive"
