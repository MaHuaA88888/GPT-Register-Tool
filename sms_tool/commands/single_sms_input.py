"""Parse the manual account/password/TOTP input without exposing it in errors."""

from __future__ import annotations

import base64
import binascii
import json
import queue
import re
import sys
import threading
import uuid
from pathlib import Path


def request_single_sms_email_otp(emit_request, *, timeout=300) -> str:
    """Ask the desktop for one code; stdin is private and never copied to logs."""
    request_id = uuid.uuid4().hex
    if not emit_request(request_id, timeout):
        raise RuntimeError("manual_email_otp_input_unavailable")
    reply = queue.Queue(maxsize=1)

    def read_reply():
        try:
            reply.put(sys.stdin.readline(4097))
        except (OSError, ValueError):
            reply.put("")

    # Windows cannot select() a redirected stdin pipe. The command terminates
    # on timeout, so this daemon cannot consume input for a subsequent attempt.
    threading.Thread(target=read_reply, daemon=True).start()
    try:
        line = reply.get(timeout=timeout)
    except queue.Empty:
        raise RuntimeError("manual_email_otp_timeout") from None
    if not line:
        raise RuntimeError("manual_email_otp_cancelled")
    try:
        payload = json.loads(line) if len(line) <= 4096 else None
    except (ValueError, TypeError):
        payload = None
    if not isinstance(payload, dict) or payload.get("request_id") != request_id:
        raise RuntimeError("manual_email_otp_invalid_response")
    status = payload.get("status")
    if status in {"cancelled", "timeout"}:
        raise RuntimeError("manual_email_otp_" + status)
    code = str(payload.get("code") or "").strip()
    if status != "submitted" or not re.fullmatch(r"[0-9]{6}", code):
        raise RuntimeError("manual_email_otp_invalid_response")
    return code


def load_single_sms_input(path: str) -> dict[str, str]:
    try:
        with Path(path).open(encoding="utf-8-sig") as stream:
            value = stream.read(16385)
    except UnicodeError:
        raise ValueError("单次接码输入文件必须使用 UTF-8 编码。") from None
    if len(value) > 16384:
        raise ValueError("单次接码输入过长。")
    return parse_single_sms_input(value)


def parse_single_sms_input(value: str) -> dict[str, str]:
    line = str(value or "").strip().lstrip("\ufeff")
    if not line or any(char in line for char in "\r\n\x00"):
        raise ValueError("请只输入一行：账号---密码----2FA密钥。")
    account_password, separator, secret = line.rpartition("----")
    parts = re.split(r"-{3,4}", account_password, maxsplit=1)
    if not separator or len(parts) != 2:
        raise ValueError("格式应为：账号---密码----2FA密钥。")
    email, password = parts[0].strip().lower(), parts[1]
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise ValueError("账号必须是有效的邮箱地址。")
    if not password.strip():
        raise ValueError("账号密码不能为空。")
    secret = re.sub(r"\s+", "", secret).upper().rstrip("=")
    try:
        decoded = base64.b32decode(secret + "=" * (-len(secret) % 8))
    except (binascii.Error, ValueError):
        decoded = b""
    if len(decoded) < 10:
        raise ValueError("2FA 需填写验证器的 Base32 密钥，不能填写六位动态验证码或网页链接。")
    return {"email": email, "password": password, "totp_secret": secret}
