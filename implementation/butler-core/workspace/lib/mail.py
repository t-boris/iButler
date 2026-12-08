"""Butler mail: read every Mail.app account twice a day, pick what matters, offer replies.

Everything here runs on this Mac. Mail.app is the only source (AppleScript);
bodies and the local model's verdicts live in a private SQLite store under
``state/mail``; the digest the owner receives carries sender, subject, date and
a short summary only. Sends go through Mail.app's own ``reply`` and only as a
butler-core operation the owner approved (feature
butler-email-digest-and-approved-replies, DEC-001).

Store (state/mail/mail.sqlite3, 0600):
  readings(id, slot, started, finished, since, total, important, digest)
  messages(key, reading, account, mailbox, mail_id, message_id, sender, subject, received, unread,
           important, needs_reply, category, reason, summary, considered_at, ordinal)
  bodies(key, text, fetched_at)
  replies(key, draft, created_at, operation, sent_at, sent_subject, outgoing_id, content_sha)

A reply the owner edits in Mail.app (feature butler-conversational-display, DEC-041): ``open_reply``
opens the prefilled compose window and records the outgoing message id; ``capture_outgoing`` reads
that very message back (text, recipients, account); the approval is bound to ``content_sha`` of what
was captured, and ``send_outgoing`` sends the message only while it still matches.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import http.client
import json
import os
import re
import sqlite3
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Optional

WORKSPACE = Path.home() / ".openclaw" / "workspace-butler"
STATE_DIR = WORKSPACE / "state" / "mail"
DB_PATH = STATE_DIR / "mail.sqlite3"
OSASCRIPT = "/usr/bin/osascript"
LOCAL_MODEL = os.environ.get("BUTLER_MAIL_MODEL", "qwen3.5:9b")
OLLAMA_HOST, OLLAMA_PORT = "127.0.0.1", 11434
BODY_LIMIT = 3000             # characters of a body the local model sees
BODY_KEEP_DAYS = 30
DEFAULT_LOOKBACK_HOURS = 24
FIELD, RECORD = "\x1f", "\x1e"
ZONE = "America/Chicago"

# Senders that are machinery, not people: never important unless the model finds a direct request.
BULK_SENDER = re.compile(r"no-?reply|do-?not-?reply|newsletter|notifications?@|mailer|digest|marketing|promo|"
                         r"updates?@|info@|news@|hello@|support@|billing@|alerts?@|team@|noreply", re.I)
BULK_SUBJECT = re.compile(r"unsubscribe|newsletter|weekly|digest|% off|sale|webinar|promo", re.I)
URGENT_SUBJECT = re.compile(r"invoice|payment|overdue|deadline|urgent|action required|срочно|оплат|счёт|счет|"
                            r"дедлайн|договор|contract|interview|offer", re.I)


class MailError(RuntimeError):
    pass


class MailAppUnavailable(MailError):
    """Mail.app is not running or did not answer; nothing was read."""


# ----------------------------------------------------------------------------- core proxy (sandboxed workers)

def _direct_only() -> bool:
    """True inside butler-core's MailAdapter subprocesses so proxying never recurses."""
    return os.environ.get("BUTLER_MAIL_DIRECT") == "1"


def _in_sandbox() -> bool:
    """Codex workers run in macOS Seatbelt, which blocks Apple Events XPC and pgrep/sysmond."""
    return not _direct_only() and os.environ.get("CODEX_SANDBOX") == "seatbelt"


def _is_sandbox_apple_events_error(detail: str) -> bool:
    lower = (detail or "").lower()
    if ("com.apple.hiservices-xpcservice" in lower
            or "connection invalid" in lower
            or "connection is invalid" in lower
            or "-609" in lower
            or "-1743" in lower
            or "cannot get process list" in lower
            or "sysmond" in lower):
        return True
    return "-2753" in lower and ("accounts" in lower or "xpc" in lower or "connection" in lower)


def _core_client():
    try:
        from lib import butler_core_client
        return butler_core_client
    except ImportError:
        client_path = WORKSPACE / "lib" / "butler_core_client.py"
        if client_path.is_file():
            import importlib.util
            spec = importlib.util.spec_from_file_location("_butler_core_client", client_path)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return mod
        return None


def _proxy(action: str, *, timeout: int = 300, **params):
    core = _core_client()
    if core is None:
        raise MailAppUnavailable("Apple Events is unavailable in this sandbox and butler_core_client is not installed")
    try:
        response = core.Client().call("mail.query", _socket_timeout=timeout + 30, action=action, **params)
    except (core.CoreUnavailable, OSError) as exc:
        raise MailAppUnavailable(f"Apple Events is blocked by the macOS sandbox and butler-core is unreachable: {exc}") from None
    except core.CoreError as exc:
        if exc.code == "unknown_method":
            raise MailAppUnavailable("butler-core does not support mail.query yet; upgrade/restart butler-core") from None
        raise MailError(f"butler-core mail.query failed: {exc}") from None
    if not isinstance(response, dict):
        raise MailError("butler-core mail.query returned an invalid response")
    if response.get("mail_error") == "unavailable":
        raise MailAppUnavailable(response.get("message") or "Mail.app unavailable")
    if response.get("mail_error"):
        raise MailError(response.get("message") or "mail query failed")
    return response.get("result")


def _run_or_proxy(action: str, direct_fn, *, timeout: int = 300, **params):
    if _in_sandbox():
        return _proxy(action, timeout=timeout, **params)
    try:
        return direct_fn()
    except MailError as exc:
        if not _direct_only() and _is_sandbox_apple_events_error(str(exc)):
            try:
                return _proxy(action, timeout=timeout, **params)
            except MailAppUnavailable as proxy_exc:
                raise MailAppUnavailable(f"{exc} (core proxy: {proxy_exc})") from None
        raise


# ----------------------------------------------------------------------------- AppleScript

def _run_script(script: str, timeout: int = 600) -> str:
    try:
        done = subprocess.run([OSASCRIPT, "-e", script], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise MailAppUnavailable(f"Mail.app did not answer within {timeout}s") from exc
    if done.returncode:
        detail = (done.stderr or done.stdout).strip()[-300:]
        lower = detail.lower()
        if ("not running" in lower or "-600" in lower or _is_sandbox_apple_events_error(detail)):
            raise MailAppUnavailable(detail)
        raise MailError(detail)
    return done.stdout.rstrip("\n")


def _mail_running_direct() -> bool:
    done = subprocess.run(["/usr/bin/pgrep", "-x", "Mail"], capture_output=True, text=True)
    if done.returncode == 0:
        return True
    err = (done.stderr or "").strip()
    if _is_sandbox_apple_events_error(err):
        raise MailAppUnavailable(err[:200] or "pgrep denied by sandbox")
    return False


def mail_running() -> bool:
    if _in_sandbox():
        return bool(_proxy("running", timeout=30)["mail_running"])
    try:
        return _mail_running_direct()
    except MailAppUnavailable:
        if _direct_only():
            raise
        return bool(_proxy("running", timeout=30)["mail_running"])


def _accounts_direct() -> list[dict[str, str]]:
    script = f'''on walkBoxes(boxes, accountName, userName, parentPath)
set output to ""
tell application "Mail"
repeat with mb in boxes
  set parts to parentPath & {{name of mb}}
  set oldDelimiters to AppleScript's text item delimiters
  set AppleScript's text item delimiters to character id 29
  set boxPath to parts as text
  set AppleScript's text item delimiters to oldDelimiters
  set output to output & accountName & (character id 31) & boxPath & (character id 31) & userName & (character id 30)
  set children to mailboxes of mb
  if (count of children) > 0 then set output to output & my walkBoxes(children, accountName, userName, parts)
end repeat
end tell
return output
end walkBoxes
tell application "Mail"
set F to character id 31
set R to character id 30
set out to ""
repeat with acc in accounts
  if enabled of acc then
    set out to out & my walkBoxes(mailboxes of acc, name of acc, user name of acc, {{}})
  end if
end repeat
return out
end tell'''
    out = _run_script(script, timeout=120)
    result = []
    seen = set()
    for record in out.split(RECORD):
        if not record:
            continue
        name, inbox, user = (record.split(FIELD) + ["", "", ""])[:3]
        pair = (name, inbox)
        if pair in seen:
            continue
        seen.add(pair)
        result.append({"name": name, "inbox": inbox, "user": user})
    return result


def accounts() -> list[dict[str, str]]:
    """Every mailbox of enabled accounts, including nested Archive/All Mail."""
    return _run_or_proxy("folders", _accounts_direct, timeout=120)


def _mailbox_ref(account: str, mailbox: str) -> str:
    def quoted(value):
        return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'
    ref = "account " + quoted(account)
    for part in mailbox.split(chr(29)):
        ref = "(first mailbox of " + ref + " whose name is " + quoted(part) + ")"
    return ref


def _list_messages_direct(account: str, mailbox: str, since_ts: float) -> list[dict[str, Any]]:
    age = max(0, int(time.time() - since_ts))
    script = f'''tell application "Mail"
set F to character id 31
set R to character id 30
set cutoff to (current date) - {age}
set mb to {_mailbox_ref(account, mailbox)}
set ids to id of (messages of mb whose date received > cutoff)
set mids to message id of (messages of mb whose date received > cutoff)
set senders to sender of (messages of mb whose date received > cutoff)
set subjects to subject of (messages of mb whose date received > cutoff)
set received to date received of (messages of mb whose date received > cutoff)
set reads to read status of (messages of mb whose date received > cutoff)
set now to current date
set n to count of ids
if (count of mids) < n then set n to count of mids
if (count of senders) < n then set n to count of senders
if (count of subjects) < n then set n to count of subjects
if (count of received) < n then set n to count of received
if (count of reads) < n then set n to count of reads
set out to ""
repeat with i from 1 to n
  set out to out & (item i of ids) & F & (item i of mids) & F & (item i of senders) & F & (item i of subjects) & F & (now - (item i of received)) & F & (item i of reads) & R
end repeat
return out
end tell'''
    out = _run_script(script, timeout=300)
    now = time.time()
    rows = []
    for record in out.split(RECORD):
        if not record:
            continue
        parts = record.split(FIELD)
        if len(parts) < 6:
            continue
        mail_id, message_id, sender, subject, age_text, read = parts[:6]
        try:
            received = now - float(age_text)
        except ValueError:
            received = now
        rows.append({"account": account, "mailbox": mailbox, "mail_id": int(mail_id), "message_id": message_id,
                     "sender": sender, "subject": subject, "received": received, "unread": read.strip() != "true"})
    return rows


def list_messages(account: str, mailbox: str, since_ts: float) -> list[dict[str, Any]]:
    """Messages of one mailbox received after ``since_ts``: metadata only, one batched call."""
    return _run_or_proxy("list_messages", lambda: _list_messages_direct(account, mailbox, since_ts),
                         timeout=300, account=account, mailbox=mailbox, since_ts=float(since_ts))


def _headers_direct(hours: float = 24) -> dict[str, Any]:
    since = time.time() - hours * 3600
    seen, rows, errors = set(), [], []
    folders = accounts()
    for folder in folders:
        try:
            messages = list_messages(folder["name"], folder["inbox"], since)
        except MailAppUnavailable:
            raise
        except MailError as exc:
            errors.append({"account": folder["name"], "mailbox": folder["inbox"], "error": str(exc)})
            continue
        for message in messages:
            key = message_key(folder["name"], message["message_id"], message["mail_id"])
            if key not in seen:
                seen.add(key)
                rows.append({k: message[k] for k in ("account", "mailbox", "mail_id", "message_id",
                                                     "sender", "subject", "received", "unread")})
    return {"hours": hours, "accounts": sorted({f["name"] for f in folders}), "folders": len(folders),
            "messages": sorted(rows, key=lambda r: -r["received"]), "errors": errors}


def headers(hours: float = 24) -> dict[str, Any]:
    """Read-only fallback: every folder of enabled accounts, metadata only, no classification or seen marks."""
    return _run_or_proxy("headers", lambda: _headers_direct(hours), timeout=600, hours=float(hours))


def _walk_unread_counts_direct() -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    script = '''on walkUnread(boxes, accountName, parentPath)
set output to ""
set F to character id 31
set R to character id 30
tell application "Mail"
repeat with mb in boxes
  set parts to parentPath & {name of mb}
  set oldDelimiters to AppleScript's text item delimiters
  set AppleScript's text item delimiters to character id 29
  set boxPath to parts as text
  set AppleScript's text item delimiters to oldDelimiters
  try
    set uc to unread count of mb
    set output to output & accountName & F & boxPath & F & (uc as text) & F & "" & R
  on error errMsg
    set output to output & accountName & F & boxPath & F & "-1" & F & errMsg & R
  end try
  set children to mailboxes of mb
  if (count of children) > 0 then set output to output & my walkUnread(children, accountName, parts)
end repeat
end tell
return output
end walkUnread
tell application "Mail"
set out to ""
repeat with acc in accounts
  if enabled of acc then
    set out to out & my walkUnread(mailboxes of acc, name of acc, {})
  end if
end repeat
return out
end tell'''
    out = _run_script(script, timeout=180)
    folders, errors, seen = [], [], set()
    for record in out.split(RECORD):
        if not record:
            continue
        account_name, box_path, count_text, err_msg = (record.split(FIELD) + ["", "", "0", ""])[:4]
        pair = (account_name, box_path)
        if pair in seen:
            continue
        seen.add(pair)
        if err_msg:
            errors.append({"account": account_name, "mailbox": box_path, "error": err_msg})
            folders.append({"account": account_name, "mailbox": box_path, "unread": None})
            continue
        try:
            uc = max(0, int(count_text.strip()))
        except ValueError:
            uc = 0
        folders.append({"account": account_name, "mailbox": box_path, "unread": uc})
    return folders, errors


def _list_unread_in_mailbox_direct(account: str, mailbox: str) -> list[dict[str, Any]]:
    script = f'''tell application "Mail"
set F to character id 31
set R to character id 30
set mb to {_mailbox_ref(account, mailbox)}
if (unread count of mb) is 0 then return ""
set ids to id of (messages of mb whose read status is false)
set n to count of ids
if n is 0 then return ""
set mids to message id of (messages of mb whose read status is false)
set senders to sender of (messages of mb whose read status is false)
set subjects to subject of (messages of mb whose read status is false)
set received to date received of (messages of mb whose read status is false)
if (count of mids) < n then set n to count of mids
if (count of senders) < n then set n to count of senders
if (count of subjects) < n then set n to count of subjects
if (count of received) < n then set n to count of received
set now to current date
set out to ""
repeat with i from 1 to n
  set out to out & (item i of ids) & F & (item i of mids) & F & (item i of senders) & F & (item i of subjects) & F & (now - (item i of received)) & R
end repeat
return out
end tell'''
    out = _run_script(script, timeout=300)
    now = time.time()
    rows = []
    for record in out.split(RECORD):
        if not record:
            continue
        parts = record.split(FIELD)
        if len(parts) < 5:
            continue
        mail_id, message_id, sender, subject, age_text = parts[:5]
        try:
            received = now - float(age_text)
        except ValueError:
            received = now
        rows.append({"account": account, "mailbox": mailbox, "mail_id": int(mail_id), "message_id": message_id,
                     "sender": sender, "subject": subject, "received": received, "unread": True})
    return rows


def _list_unread_direct(account: Optional[str] = None, mailbox: Optional[str] = None,
                        summary_only: bool = False) -> dict[str, Any]:
    if mailbox and not account:
        raise ValueError("mailbox requires account")
    all_folders, errors = _walk_unread_counts_direct()
    target = [f for f in all_folders
              if (account is None or f["account"] == account)
              and (mailbox is None or f["mailbox"] == mailbox)]
    target_errors = [e for e in errors
                     if (account is None or e["account"] == account)
                     and (mailbox is None or e["mailbox"] == mailbox)]
    with_unread = [f for f in target if (f["unread"] or 0) > 0]
    accounts_checked = sorted({f["account"] for f in target})
    result: dict[str, Any] = {
        "accounts_checked": accounts_checked,
        "folders_checked": len(target),
        "unread_entries": sum(f["unread"] for f in with_unread),
        "folders_with_unread": with_unread,
        "errors": target_errors,
    }
    if summary_only:
        return result
    messages, seen = [], set()
    for folder in with_unread:
        try:
            rows = _list_unread_in_mailbox_direct(folder["account"], folder["mailbox"])
        except MailAppUnavailable:
            raise
        except MailError as exc:
            target_errors.append({"account": folder["account"], "mailbox": folder["mailbox"], "error": str(exc)})
            continue
        for row in rows:
            key = message_key(row["account"], row["message_id"], row["mail_id"])
            if key not in seen:
                seen.add(key)
                messages.append(row)
    messages.sort(key=lambda r: -r["received"])
    result["unique_unread"] = len(messages)
    result["messages"] = messages
    return result


def list_unread(account: Optional[str] = None, mailbox: Optional[str] = None,
                summary_only: bool = False) -> dict[str, Any]:
    """Metadata-only unread snapshot across all enabled accounts/folders (never reads bodies)."""
    if mailbox and not account:
        raise ValueError("mailbox requires account")
    return _run_or_proxy("unread", lambda: _list_unread_direct(account, mailbox, summary_only),
                         timeout=300, account=account, mailbox=mailbox, summary_only=bool(summary_only))


def _mark_mailbox_read_direct(account: str, mailbox: str,
                              mail_ids: Optional[list[int]] = None) -> dict[str, int]:
    if mail_ids is not None:
        id_list = ", ".join(str(int(mid)) for mid in mail_ids)
        script = f'''tell application "Mail"
set F to character id 31
set mb to {_mailbox_ref(account, mailbox)}
set beforeCount to unread count of mb
set changedCount to 0
set alreadyCount to 0
set missingCount to 0
repeat with targetId in {{{id_list}}}
  try
    set m to first message of mb whose id is (contents of targetId)
    if read status of m then
      set alreadyCount to alreadyCount + 1
    else
      set read status of m to true
      if read status of m then set changedCount to changedCount + 1
    end if
  on error
    set missingCount to missingCount + 1
  end try
end repeat
set afterCount to unread count of mb
return (beforeCount as text) & F & (changedCount as text) & F & (alreadyCount as text) & F & (missingCount as text) & F & (afterCount as text)
end tell'''
        out = _run_script(script, timeout=300)
        parts = [int(x.strip()) for x in out.split(FIELD)[:5]]
        return {"unread_before": parts[0], "marked_read": parts[1], "already_read": parts[2],
                "missing": parts[3], "remaining_unread": parts[4]}
    script = f'''tell application "Mail"
set F to character id 31
set mb to {_mailbox_ref(account, mailbox)}
set beforeCount to unread count of mb
if beforeCount > 0 then
  try
    set read status of (messages of mb whose read status is false) to true
  on error
    set ms to (messages of mb whose read status is false)
    repeat with m in ms
      set read status of m to true
    end repeat
  end try
end if
set afterCount to unread count of mb
return (beforeCount as text) & F & (afterCount as text)
end tell'''
    out = _run_script(script, timeout=300)
    before_count, after_count = [int(x.strip()) for x in out.split(FIELD)[:2]]
    return {"unread_before": before_count, "marked_read": max(0, before_count - after_count),
            "remaining_unread": after_count}


def _mark_read_direct(*, all_accounts: bool = False, account: Optional[str] = None,
                      mailbox: Optional[str] = None, mail_ids: Optional[list[int]] = None) -> dict[str, Any]:
    if mailbox and not account:
        raise ValueError("mailbox requires account")
    if mail_ids is not None:
        if not mail_ids or any(isinstance(i, bool) or not isinstance(i, int) for i in mail_ids):
            raise ValueError("mail_ids must be a non-empty list of integers")
        if not account or not mailbox:
            raise ValueError("mail_ids requires both account and mailbox")
        one = _mark_mailbox_read_direct(account, mailbox, mail_ids=mail_ids)
        return {
            "accounts_checked": [account],
            "folders_checked": 1,
            "unread_before": one["unread_before"],
            "marked_read": one["marked_read"],
            "already_read": one["already_read"],
            "missing": one["missing"],
            "remaining_unread": one["remaining_unread"],
            "errors": [],
            "per_folder": [{"account": account, "mailbox": mailbox, **one}],
        }
    if not all_accounts and not account:
        raise ValueError("mark_read requires all_accounts=True or account")
    before_folders, before_errors = _walk_unread_counts_direct()
    target = [f for f in before_folders
              if (account is None or f["account"] == account)
              and (mailbox is None or f["mailbox"] == mailbox)]
    errors = [e for e in before_errors
              if (account is None or e["account"] == account)
              and (mailbox is None or e["mailbox"] == mailbox)]
    if account and not target:
        raise MailError(f"no enabled account/mailbox matched account={account!r} mailbox={mailbox!r}")
    unread_before_total = sum(f["unread"] for f in target if f["unread"] is not None)
    per_folder_changes: dict[tuple[str, str], dict[str, Any]] = {}
    for folder in target:
        if not folder["unread"]:
            continue
        try:
            changed = _mark_mailbox_read_direct(folder["account"], folder["mailbox"])
            per_folder_changes[(folder["account"], folder["mailbox"])] = changed
        except MailAppUnavailable:
            raise
        except MailError as exc:
            errors.append({"account": folder["account"], "mailbox": folder["mailbox"], "error": str(exc)})
    after_folders, after_errors = _walk_unread_counts_direct()
    after_map = {(f["account"], f["mailbox"]): f["unread"] for f in after_folders}
    for err in after_errors:
        if (account is None or err["account"] == account) and (mailbox is None or err["mailbox"] == mailbox):
            errors.append({"phase": "verify", **err})
    per_folder = []
    remaining_total = 0
    for folder in target:
        key = (folder["account"], folder["mailbox"])
        before_n = folder["unread"] or 0
        after_n = after_map.get(key)
        if after_n is not None:
            remaining_total += after_n
        if before_n > 0 or (after_n or 0) > 0:
            step = per_folder_changes.get(key) or {}
            per_folder.append({
                "account": folder["account"],
                "mailbox": folder["mailbox"],
                "unread_before": before_n,
                "marked_in_step": step.get("marked_read", 0),
                "remaining_unread": after_n,
            })
    return {
        "accounts_checked": sorted({f["account"] for f in target}),
        "folders_checked": len(target),
        "unread_before": unread_before_total,
        "marked_read": max(0, unread_before_total - remaining_total),
        "remaining_unread": remaining_total,
        "errors": errors,
        "per_folder": per_folder,
    }


def mark_read(*, all_accounts: bool = False, account: Optional[str] = None,
              mailbox: Optional[str] = None, mail_ids: Optional[list[int]] = None) -> dict[str, Any]:
    """Reversible read-status update only (never deletes, moves, or sends)."""
    if mailbox and not account:
        raise ValueError("mailbox requires account")
    if mail_ids is not None and (not account or not mailbox):
        raise ValueError("mail_ids requires both account and mailbox")
    if not all_accounts and not account:
        raise ValueError("mark_read requires all_accounts=True or account")
    return _run_or_proxy(
        "mark_read",
        lambda: _mark_read_direct(all_accounts=all_accounts, account=account, mailbox=mailbox, mail_ids=mail_ids),
        timeout=600, all_accounts=bool(all_accounts), account=account, mailbox=mailbox, mail_ids=mail_ids,
    )


def _read_body_direct(account: str, mailbox: str, mail_id: int) -> str:
    script = f'''tell application "Mail"
set mb to {_mailbox_ref(account, mailbox)}
set m to first message of mb whose id is {int(mail_id)}
return content of m
end tell'''
    return _run_script(script, timeout=120)


def read_body(account: str, mailbox: str, mail_id: int) -> str:
    return _run_or_proxy("read_body", lambda: _read_body_direct(account, mailbox, mail_id),
                         timeout=120, account=account, mailbox=mailbox, mail_id=int(mail_id))


def send_reply(account: str, mailbox: str, mail_id: int, text: str) -> dict[str, Any]:
    """Reply through Mail.app from the receiving account; returns the outgoing subject."""
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    script = f'''tell application "Mail"
set mb to {_mailbox_ref(account, mailbox)}
set m to first message of mb whose id is {int(mail_id)}
set r to reply m with opening window false
set content of r to "{escaped}"
set s to subject of r
send r
return s
end tell'''
    subject = _run_script(script, timeout=180)
    return {"subject": subject, "sent_at": time.time()}


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def _open_reply_direct(account: str, mailbox: str, mail_id: int, text: str) -> dict[str, Any]:
    script = f'''tell application "Mail"
set mb to {_mailbox_ref(account, mailbox)}
set m to first message of mb whose id is {int(mail_id)}
set r to reply m with opening window true
set content of r to "{_escape(text)}"
activate
return (id of r) as string
end tell'''
    out = _run_script(script, timeout=120)
    try:
        return {"outgoing_id": int(out.strip())}
    except ValueError as exc:
        raise MailError(f"Mail.app returned no outgoing id: {out[-80:]!r}") from exc


def open_reply(account: str, mailbox: str, mail_id: int, text: str) -> dict[str, Any]:
    """Open a prefilled reply in Mail.app for the owner to edit; nothing is sent. Returns the outgoing message id."""
    return _run_or_proxy("open_reply", lambda: _open_reply_direct(account, mailbox, mail_id, text),
                         timeout=120, account=account, mailbox=mailbox, mail_id=int(mail_id), text=text)


def _capture_outgoing_direct(outgoing_id: int) -> dict[str, Any]:
    script = f'''tell application "Mail"
set F to character id 31
set R to character id 30
set r to first outgoing message whose id is {int(outgoing_id)}
set tos to ""
repeat with t in to recipients of r
  set tos to tos & (address of t) & R
end repeat
set ccs to ""
repeat with t in cc recipients of r
  set ccs to ccs & (address of t) & R
end repeat
return (subject of r) & F & (sender of r) & F & tos & F & ccs & F & (content of r)
end tell'''
    out = _run_script(script, timeout=120)
    parts = out.split(FIELD)
    if len(parts) < 5:
        raise MailError("the draft is no longer open in Mail.app")
    subject, sender, tos, ccs, content = parts[0], parts[1], parts[2], parts[3], FIELD.join(parts[4:])
    return {"outgoing_id": int(outgoing_id), "subject": subject, "sender": sender,
            "to": [a for a in tos.split(RECORD) if a], "cc": [a for a in ccs.split(RECORD) if a], "content": content}


def capture_outgoing(outgoing_id: int) -> dict[str, Any]:
    """The open compose window as it stands now: subject, text, recipients and sending account (for review)."""
    return _run_or_proxy("capture_outgoing", lambda: _capture_outgoing_direct(outgoing_id),
                         timeout=120, outgoing_id=int(outgoing_id))


def content_sha(captured: dict[str, Any]) -> str:
    """What the approval binds to: the text, the recipients and the sending account, nothing less."""
    material = "\x1f".join([captured.get("content", ""), ",".join(captured.get("to", [])), ",".join(captured.get("cc", [])),
                            captured.get("sender", "")])
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def send_outgoing(outgoing_id: int, expected_sha: str, *, capture=None) -> dict[str, Any]:
    """Send the open draft only if it still matches the approved content; otherwise refuse, nothing sent."""
    captured = (capture or capture_outgoing)(outgoing_id)
    if content_sha(captured) != expected_sha:
        raise MailError("draft changed since approval; nothing sent — review and approve again")
    script = f'''tell application "Mail"
set r to first outgoing message whose id is {int(outgoing_id)}
set s to subject of r
send r
return s
end tell'''
    subject = _run_script(script, timeout=180)
    return {"subject": subject, "sent_at": time.time()}


def _find_sent_direct(account: str, subject: str, since_ts: float) -> Optional[dict[str, Any]]:
    age = max(0, int(time.time() - since_ts) + 300)
    safe = subject.replace("\\", "\\\\").replace('"', '\\"')
    script = f'''tell application "Mail"
set F to character id 31
set cutoff to (current date) - {age}
set acc to account "{_escape(account)}"
set out to ""
repeat with mb in mailboxes of acc
  set nm to name of mb
  if nm is "Sent Messages" or nm is "Sent Items" or nm is "Sent" or nm is "[Gmail]/Sent Mail" then
    set ms to (messages of mb whose subject is "{safe}" and date sent > cutoff)
    if (count of ms) > 0 then set out to (message id of item 1 of ms) & F & nm
  end if
end repeat
return out
end tell'''
    out = _run_script(script, timeout=180)
    if not out:
        return None
    message_id, mailbox = (out.split(FIELD) + [""])[:2]
    return {"message_id": message_id, "mailbox": mailbox}


def find_sent(account: str, subject: str, since_ts: float) -> Optional[dict[str, Any]]:
    """The Sent mailbox of the account holds the proof that a reply went out."""
    return _run_or_proxy("find_sent", lambda: _find_sent_direct(account, subject, since_ts),
                         timeout=180, account=account, subject=subject, since_ts=float(since_ts))


# ----------------------------------------------------------------------------- store

def connect(*, readonly: bool = False) -> sqlite3.Connection:
    if readonly and DB_PATH.is_file():
        db = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=30)
        db.row_factory = sqlite3.Row
        return db
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(DB_PATH, timeout=30)
    if (DB_PATH.stat().st_mode & 0o777) != 0o600:
        os.chmod(DB_PATH, 0o600)
    db.row_factory = sqlite3.Row
    db.executescript("""
    CREATE TABLE IF NOT EXISTS readings(id TEXT PRIMARY KEY, slot TEXT, started REAL, finished REAL, since REAL,
      total INTEGER, important INTEGER, digest TEXT);
    CREATE TABLE IF NOT EXISTS messages(key TEXT PRIMARY KEY, reading TEXT, account TEXT, mailbox TEXT, mail_id INTEGER,
      message_id TEXT, sender TEXT, subject TEXT, received REAL, unread INTEGER, important INTEGER, needs_reply INTEGER,
      category TEXT, reason TEXT, summary TEXT, considered_at REAL, ordinal INTEGER);
    CREATE INDEX IF NOT EXISTS messages_reading ON messages(reading);
    CREATE TABLE IF NOT EXISTS bodies(key TEXT PRIMARY KEY, text TEXT, fetched_at REAL);
    CREATE TABLE IF NOT EXISTS replies(key TEXT PRIMARY KEY, draft TEXT, created_at REAL, operation TEXT, sent_at REAL,
      sent_subject TEXT);
    """)
    columns = {row["name"] for row in db.execute("PRAGMA table_info(replies)")}
    for name in ("outgoing_id", "content_sha"):
        if name not in columns:
            db.execute(f"ALTER TABLE replies ADD COLUMN {name} TEXT")
    return db


def message_key(account: str, message_id: str, mail_id: int) -> str:
    base = message_id or f"mail-{mail_id}"
    return f"{account}:{base}"


# ----------------------------------------------------------------------------- classification

SCHEMA = {"type": "object", "required": ["important", "needs_reply", "category", "reason", "summary"],
          "properties": {"important": {"type": "boolean"}, "needs_reply": {"type": "boolean"},
                         "category": {"type": "string", "enum": ["personal", "work", "money", "admin", "bulk", "other"]},
                         "reason": {"type": "string"}, "summary": {"type": "string"}}}

PROMPT = """Ты помощник Бориса. Оцени письмо и ответь JSON по схеме.
Важное письмо: адресовано лично Борису и требует его внимания — вопрос или просьба к нему, встреча, срок,
деньги/счёт/договор, ответ на его письмо, сообщение от знакомого человека. Не важное: рассылки, уведомления сервисов,
реклама, автоматические письма, новости.
needs_reply = true только если от Бориса ждут ответа.
summary — одно-два предложения по-русски, без цитирования приватных данных (номера, пароли, суммы с точностью не нужны).
reason — коротко, почему так решено.

Аккаунт: {account}
От: {sender}
Тема: {subject}
Получено: {received}

Текст письма (обрезан):
{body}
"""


def _rules(message: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Obvious cases decided without the model; None means ask the model."""
    sender, subject = message.get("sender", ""), message.get("subject", "")
    if BULK_SENDER.search(sender) and not URGENT_SUBJECT.search(subject):
        return {"important": False, "needs_reply": False, "category": "bulk", "reason": "automatic sender", "summary": ""}
    if BULK_SUBJECT.search(subject) and not URGENT_SUBJECT.search(subject):
        return {"important": False, "needs_reply": False, "category": "bulk", "reason": "bulk subject", "summary": ""}
    return None


def local_model(prompt: str, *, model: str = LOCAL_MODEL, timeout: int = 120) -> dict[str, Any]:
    body = json.dumps({"model": model, "prompt": prompt, "stream": False, "think": False, "format": SCHEMA,
                       "keep_alive": "10m", "options": {"temperature": 0, "num_ctx": 8192}}).encode()
    conn = http.client.HTTPConnection(OLLAMA_HOST, OLLAMA_PORT, timeout=timeout)
    try:
        conn.request("POST", "/api/generate", body, {"Content-Type": "application/json"})
        response = conn.getresponse()
        payload = json.loads(response.read().decode("utf-8", "replace"))
    except (OSError, ValueError) as exc:
        raise MailError(f"local model unavailable: {type(exc).__name__}") from exc
    finally:
        conn.close()
    if response.status != 200:
        raise MailError(f"local model answered {response.status}")
    try:
        verdict = json.loads(payload.get("response", ""))
    except ValueError as exc:
        raise MailError("local model gave no JSON") from exc
    return {"important": bool(verdict.get("important")), "needs_reply": bool(verdict.get("needs_reply")),
            "category": str(verdict.get("category") or "other")[:20], "reason": str(verdict.get("reason") or "")[:200],
            "summary": str(verdict.get("summary") or "")[:400]}


def classify(message: dict[str, Any], body: str, *, model=local_model) -> dict[str, Any]:
    ruled = _rules(message)
    if ruled is not None:
        return ruled
    received = dt.datetime.fromtimestamp(message["received"]).strftime("%Y-%m-%d %H:%M")
    prompt = PROMPT.format(account=message["account"], sender=message["sender"], subject=message["subject"],
                           received=received, body=body[:BODY_LIMIT])
    try:
        return model(prompt)
    except MailError as exc:
        # Without the model, an unclassified personal-looking message is shown rather than lost.
        return {"important": not BULK_SENDER.search(message["sender"]), "needs_reply": False, "category": "other",
                "reason": f"model unavailable ({exc})", "summary": ""}


# ----------------------------------------------------------------------------- readings

def _zone():
    from zoneinfo import ZoneInfo
    return ZoneInfo(ZONE)


def compose_digest(slot: str, rows: list[dict[str, Any]], total: int, stale_hours: Optional[float]) -> str:
    label = {"morning": "утро", "evening": "вечер"}.get(slot, slot)
    important = [r for r in rows if r["important"]]
    lines = [f"📬 Почта · {label}: писем {total}, важных {len(important)}"]
    if stale_hours is not None and stale_hours > 24:
        lines.append(f"⚠️ Mail.app не получал почту уже {int(stale_hours)} ч — проверь, что он онлайн и залогинен.")
    for row in rows:
        when = dt.datetime.fromtimestamp(row["received"], _zone()).strftime("%d.%m %H:%M")
        account = row["account"].split("@")[-1] if "@" in row["account"] else row["account"]
        head = f"{row['ordinal']}. {row['sender']} — {row['subject']} ({when}, {account})"
        lines.append(head)
        if row.get("summary"):
            lines.append(f"   {row['summary']}")
        if row.get("needs_reply"):
            lines.append("   ↩ ждут ответа — скажи «ответь на письмо " + str(row["ordinal"]) + "», и я подготовлю черновик")
    if not rows:
        lines.append("Новых писем нет.")
    return "\n".join(lines)


def scan(*, slot: str = "manual", since_ts: Optional[float] = None, lookback_hours: float = DEFAULT_LOOKBACK_HOURS,
         model=local_model, reader=read_body, lister=list_messages, account_source=accounts) -> dict[str, Any]:
    """One reading: list new inbox messages of every account, classify, store, compose the digest.

    Messages already considered by an earlier reading are skipped, so a message
    is reported at most once; a message is considered only after its verdict
    is stored, so a crash mid-reading loses nothing."""
    if (_in_sandbox() and model is local_model and reader is read_body
            and lister is list_messages and account_source is accounts):
        return _proxy("scan", timeout=900, slot=slot, since_ts=since_ts, lookback_hours=lookback_hours)
    if not mail_running():
        raise MailAppUnavailable("Mail.app is not running")
    db = connect()
    started = time.time()
    last = db.execute("SELECT MAX(finished) FROM readings").fetchone()[0]
    since = since_ts if since_ts is not None else (last if last else started - lookback_hours * 3600)
    since = max(since, started - 14 * 86400)
    reading_id = f"rd-{dt.datetime.fromtimestamp(started, _zone()).strftime('%Y%m%dT%H%M')}-{uuid.uuid4().hex[:4]}"
    db.execute("INSERT INTO readings(id, slot, started, since) VALUES(?,?,?,?)", (reading_id, slot, started, since))
    db.commit()
    rows: list[dict[str, Any]] = []
    newest = 0.0
    total = 0
    seen = set()
    for account in account_source():
        for message in lister(account["name"], account["inbox"], since):
            message = {**message, "account": account["name"], "mailbox": account["inbox"]}
            newest = max(newest, message["received"])
            key = message_key(account["name"], message["message_id"], message["mail_id"])
            if key in seen:
                continue
            seen.add(key)
            total += 1
            if db.execute("SELECT 1 FROM messages WHERE key=?", (key,)).fetchone():
                continue
            body = None
            if _rules(message) is None:
                try:
                    body = reader(account["name"], account["inbox"], message["mail_id"])
                except MailError as exc:
                    body = f"(body unavailable: {exc})"
            verdict = classify(message, body or "", model=model)
            rows.append({**message, **verdict, "key": key, "body": body})
    rows.sort(key=lambda r: (not r["important"], -r["received"]))
    for ordinal, row in enumerate(rows, start=1):
        row["ordinal"] = ordinal
    now = time.time()
    with db:
        for row in rows:
            db.execute("INSERT OR REPLACE INTO messages VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (row["key"], reading_id, row["account"], row["mailbox"], row["mail_id"], row["message_id"],
                        row["sender"], row["subject"], row["received"], int(row["unread"]), int(row["important"]),
                        int(row["needs_reply"]), row["category"], row["reason"], row["summary"], now, row.get("ordinal")))
        for row in rows:
            if row["important"]:
                # Kept locally for a later reply draft; never part of the digest.
                text = row["body"]
                if text is None:
                    try:
                        text = reader(row["account"], row["mailbox"], row["mail_id"])
                    except MailError:
                        text = ""
                db.execute("INSERT OR REPLACE INTO bodies VALUES(?,?,?)", (row["key"], text, now))
        db.execute("DELETE FROM bodies WHERE fetched_at < ?", (now - BODY_KEEP_DAYS * 86400,))
        latest = db.execute("SELECT MAX(received) FROM messages").fetchone()[0] or 0.0
        freshest = max(latest, newest)
        stale_hours = (now - freshest) / 3600 if freshest else None
        important_rows = [r for r in rows if r["important"]]
        digest = compose_digest(slot, rows, total, stale_hours) if (rows or (stale_hours or 0) > 24) else ""
        db.execute("UPDATE readings SET finished=?, total=?, important=?, digest=? WHERE id=?",
                   (now, total, len(important_rows), digest, reading_id))
    return {"reading": reading_id, "slot": slot, "since": since, "total": total, "new": len(rows),
            "important": len(important_rows), "needs_reply": sum(1 for r in important_rows if r["needs_reply"]),
            "digest": digest, "stale_hours": None if stale_hours is None else round(stale_hours, 1),
            "offers": [{"ordinal": r["ordinal"], "key": r["key"]} for r in important_rows if r["needs_reply"]]}


# ----------------------------------------------------------------------------- replies

def resolve(selector: str) -> dict[str, Any]:
    """A message by ordinal of the latest reading (\"3\"), by key, or by a unique subject fragment."""
    db = connect()
    if selector.isdigit():
        reading = db.execute("SELECT id FROM readings WHERE finished IS NOT NULL ORDER BY finished DESC LIMIT 1").fetchone()
        if reading is None:
            raise MailError("no reading yet")
        row = db.execute("SELECT * FROM messages WHERE reading=? AND ordinal=?", (reading["id"], int(selector))).fetchone()
    else:
        row = db.execute("SELECT * FROM messages WHERE key=?", (selector,)).fetchone()
        if row is None:
            found = db.execute("SELECT * FROM messages WHERE subject LIKE ? ORDER BY received DESC LIMIT 2",
                               (f"%{selector}%",)).fetchall()
            if len(found) > 1:
                raise MailError("ambiguous: several messages match; use the number from the digest")
            row = found[0] if found else None
    if row is None:
        raise MailError(f"no message matches {selector!r}")
    return dict(row)


DRAFT_PROMPT = """Ты пишешь ответ на письмо от имени Бориса. Коротко, вежливо, по делу, на языке письма.
Не выдумывай факты; если нужны данные, которых нет, оставь место в квадратных скобках.
{instructions}

От: {sender}
Тема: {subject}
Письмо:
{body}

Ответ (только текст письма, без темы и подписи «Boris» — её добавит Mail):"""


def draft(selector: str, instructions: str = "", *, model=None) -> dict[str, Any]:
    """A reply draft from the local model; stored so the owner can edit it before approval."""
    row = resolve(selector)
    db = connect()
    body_row = db.execute("SELECT text FROM bodies WHERE key=?", (row["key"],)).fetchone()
    body = body_row["text"] if body_row else read_body(row["account"], row["mailbox"], row["mail_id"])
    prompt = DRAFT_PROMPT.format(instructions=("Пожелания Бориса: " + instructions) if instructions else "",
                                 sender=row["sender"], subject=row["subject"], body=body[:BODY_LIMIT])
    text = (model or _draft_model)(prompt)
    with db:
        db.execute("INSERT OR REPLACE INTO replies(key, draft, created_at) VALUES(?,?,?)", (row["key"], text, time.time()))
    return {"key": row["key"], "account": row["account"], "sender": row["sender"], "subject": row["subject"], "draft": text}


def _draft_model(prompt: str) -> str:
    body = json.dumps({"model": LOCAL_MODEL, "prompt": prompt, "stream": False, "think": False, "keep_alive": "10m",
                       "options": {"temperature": 0.3, "num_ctx": 8192}}).encode()
    conn = http.client.HTTPConnection(OLLAMA_HOST, OLLAMA_PORT, timeout=180)
    try:
        conn.request("POST", "/api/generate", body, {"Content-Type": "application/json"})
        response = conn.getresponse()
        payload = json.loads(response.read().decode("utf-8", "replace"))
    except (OSError, ValueError) as exc:
        raise MailError(f"local model unavailable: {type(exc).__name__}") from exc
    finally:
        conn.close()
    if response.status != 200:
        raise MailError(f"local model answered {response.status}")
    return str(payload.get("response", "")).strip()


def card(selector: str) -> dict[str, Any]:
    """What the Butler display shows for a message: header, local summary, body and the stored draft (all local)."""
    row = resolve(selector)
    db = connect()
    body_row = db.execute("SELECT text FROM bodies WHERE key=?", (row["key"],)).fetchone()
    body = body_row["text"] if body_row else read_body(row["account"], row["mailbox"], row["mail_id"])
    reply = db.execute("SELECT draft, sent_at FROM replies WHERE key=?", (row["key"],)).fetchone()
    received = dt.datetime.fromtimestamp(row["received"], _zone()) if row["received"] else None
    return {"key": row["key"], "account": row["account"], "sender": row["sender"], "subject": row["subject"],
            "date": received.strftime("%d.%m.%Y %H:%M") if received else "", "summary": row["summary"] or "",
            "body": body, "draft": (reply["draft"] if reply and not reply["sent_at"] else "") or "",
            "sent_at": reply["sent_at"] if reply else None}


def open_in_mail(selector: str, text: Optional[str] = None, *, opener=None) -> dict[str, Any]:
    """Open the reply in Mail.app with the given or stored draft; records the outgoing id; sends nothing."""
    row = resolve(selector)
    db = connect()
    reply = db.execute("SELECT draft, sent_at FROM replies WHERE key=?", (row["key"],)).fetchone()
    if reply and reply["sent_at"]:
        raise MailError("a reply to this message was already sent")
    draft_text = text if text is not None else ((reply["draft"] if reply else "") or "")
    result = (opener or open_reply)(row["account"], row["mailbox"], row["mail_id"], draft_text)
    with db:
        db.execute("INSERT OR REPLACE INTO replies(key, draft, created_at, operation, outgoing_id) VALUES(?,?,?,NULL,?)",
                   (row["key"], draft_text, time.time(), str(result["outgoing_id"])))
    return {"key": row["key"], "account": row["account"], "outgoing_id": result["outgoing_id"], "opened": True}


def captured_for_review(selector: str, *, capture=None) -> dict[str, Any]:
    """The draft as it stands in Mail.app, with the hash the approval binds to (REQ-009 review of final content)."""
    row = resolve(selector)
    db = connect()
    reply = db.execute("SELECT outgoing_id FROM replies WHERE key=?", (row["key"],)).fetchone()
    if not reply or not reply["outgoing_id"]:
        raise MailError("no reply is open in Mail.app for this message; open it first")
    captured = (capture or capture_outgoing)(int(reply["outgoing_id"]))
    captured["sha"] = content_sha(captured)
    captured["key"], captured["account"] = row["key"], row["account"]
    return captured


def send(selector: str, text: str, operation: str, *, sender=send_reply, outgoing_id=None, sha=None,
         outgoing_sender=send_outgoing) -> dict[str, Any]:
    """The approved send, run by butler-core only (``--core-operation``); records the outgoing subject.

    With ``outgoing_id`` and ``sha`` the message edited in Mail.app is sent as it was approved (DEC-041);
    without them a fresh reply with ``text`` is sent as before."""
    row = resolve(selector)
    db = connect()
    existing = db.execute("SELECT sent_at, sent_subject FROM replies WHERE key=?", (row["key"],)).fetchone()
    if existing and existing["sent_at"]:
        return {"key": row["key"], "subject": existing["sent_subject"], "sent_at": existing["sent_at"], "already": True}
    with db:
        db.execute("INSERT OR REPLACE INTO replies(key, draft, created_at, operation, outgoing_id, content_sha) VALUES(?,?,?,?,?,?)",
                   (row["key"], text, time.time(), operation, str(outgoing_id) if outgoing_id else None, sha))
    if outgoing_id:
        result = outgoing_sender(int(outgoing_id), str(sha))
    else:
        result = sender(row["account"], row["mailbox"], row["mail_id"], text)
    with db:
        db.execute("UPDATE replies SET sent_at=?, sent_subject=? WHERE key=?", (result["sent_at"], result["subject"], row["key"]))
    return {"key": row["key"], "account": row["account"], "subject": result["subject"], "sent_at": result["sent_at"]}


def sent_evidence(selector: str, since_ts: float, *, finder=find_sent) -> Optional[dict[str, Any]]:
    row = resolve(selector)
    subject = row["subject"] if row["subject"].lower().startswith("re:") else "Re: " + row["subject"]
    return finder(row["account"], subject, since_ts)


def _status_direct() -> dict[str, Any]:
    db = connect(readonly=True)
    reading = db.execute("SELECT * FROM readings WHERE finished IS NOT NULL ORDER BY finished DESC LIMIT 1").fetchone()
    latest = db.execute("SELECT MAX(received) FROM messages").fetchone()[0]
    return {"mail_running": mail_running(), "last_reading": dict(reading) if reading else None,
            "newest_message_age_h": None if not latest else round((time.time() - latest) / 3600, 1),
            "messages_considered": db.execute("SELECT COUNT(*) FROM messages").fetchone()[0]}


def status() -> dict[str, Any]:
    return _run_or_proxy("status", _status_direct, timeout=30)
