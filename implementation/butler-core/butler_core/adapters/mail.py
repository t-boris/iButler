"""Mail readings and approved replies through the workspace's ``butler-mail`` (feature butler-email-digest-and-approved-replies).

The CLI talks to Mail.app and the local model; the core decides when a reading
runs, records it, delivers the digest, holds the owner's approval for a reply
and reconciles a send whose outcome was lost from the Sent mailbox. Bodies
stay in the workspace's private store; the operation result carries the digest
text (sender, subject, date, summary) and counts.
"""
from __future__ import annotations

import json
import math
import os
import subprocess
import time
from pathlib import Path

from .base import DONE, NOT_DONE, UNKNOWN, Adapter, Ambiguous, NotDispatched, Rejected

SCAN_TIMEOUT = 900
REPLY_TIMEOUT = 240
LOOKUP_TIMEOUT = 240
QUERY_TIMEOUTS = {
    "running": 30,
    "status": 30,
    "folders": 120,
    "headers": 600,
    "list_messages": 300,
    "unread": 300,
    "mark_read": 600,
    "scan": SCAN_TIMEOUT,
    "read_body": 120,
    "open_reply": 120,
    "capture_outgoing": 120,
    "find_sent": 180,
}
SENT_GRACE = 600               # a sent message may take a moment to land in the Sent mailbox
EXIT_MAIL_APP = 6


class MailAdapter(Adapter):
    name = "mail"
    tracked = False

    def __init__(self, workspace, path_env, extra_env=None, run=subprocess.run, clock=time.time):
        self.workspace = Path(workspace)
        self.cli = self.workspace / "bin/butler-mail"
        self.path_env, self.extra_env = path_env, dict(extra_env or {})
        self.run, self.clock = run, clock

    def environment(self):
        return {"HOME": str(Path.home()), "USER": os.environ.get("USER", ""), "LANG": os.environ.get("LANG", "en_US.UTF-8"),
                "TMPDIR": os.environ.get("TMPDIR", "/tmp"), **self.extra_env, "PATH": self.path_env,
                "PYTHONPATH": str(self.workspace), "BUTLER_MAIL_DIRECT": "1"}

    def _cli(self, arguments, timeout, stdin_text=None):
        kwargs = {"capture_output": True, "text": True, "timeout": timeout,
                  "env": self.environment(), "cwd": str(self.workspace)}
        if stdin_text is not None:
            kwargs["input"] = stdin_text
        try:
            return self.run([str(self.cli), *arguments], **kwargs)
        except FileNotFoundError:
            raise NotDispatched("butler-mail is not installed") from None
        except subprocess.TimeoutExpired:
            raise Ambiguous(f"butler-mail gave no answer within {timeout}s") from None

    @staticmethod
    def _payload(result):
        try:
            return json.loads(result.stdout)
        except (TypeError, ValueError):
            return None

    # -- execute ------------------------------------------------------------------------

    def execute(self, operation, cancel):
        kind, params = operation["kind"], operation["params"]
        if kind == "mail.scan":
            return self._scan(params)
        if kind == "mail.reply":
            return self._reply(operation, params)
        raise Rejected(f"unknown mail operation {kind}")

    def _scan(self, params):
        arguments = ["scan", "--json", "--slot", str(params.get("slot") or "manual")]
        if params.get("since_ts"):
            arguments += ["--since-ts", str(float(params["since_ts"]))]
        if params.get("lookback_hours"):
            arguments += ["--hours", str(float(params["lookback_hours"]))]
        result = self._cli(arguments, SCAN_TIMEOUT)
        if result.returncode == EXIT_MAIL_APP:
            # Nothing was read; the next scheduled reading covers the gap (REQ-001, REQ-005).
            raise Rejected("Mail.app unavailable: " + (result.stderr or "").strip().splitlines()[-1:][0][:160] if result.stderr else "Mail.app unavailable")
        if result.returncode:
            tail = (result.stderr or result.stdout or "").strip().splitlines()[-1:] or [""]
            raise Rejected(f"butler-mail exit {result.returncode}: {tail[0][:160]}")
        payload = self._payload(result)
        if not isinstance(payload, dict) or not payload.get("reading"):
            raise Ambiguous("butler-mail answered without a reading record")
        keep = {k: payload.get(k) for k in ("reading", "slot", "total", "new", "important", "needs_reply", "stale_hours",
                                            "digest", "offers")}
        return {"receipt": f"mail:reading:{payload['reading']}", "result": keep}

    def _reply(self, operation, params):
        if not params.get("key") or not str(params.get("text") or "").strip():
            raise Rejected("a reply needs the message key and a text")
        arguments = ["reply", str(params["key"]), "--text", str(params["text"]), "--core-operation", operation["id"]]
        if params.get("outgoing_id") and params.get("sha"):
            # A draft edited in Mail.app: send that message, and only while it matches the approved hash (DEC-041).
            arguments += ["--outgoing", str(int(params["outgoing_id"])), "--sha", str(params["sha"])]
        result = self._cli(arguments, REPLY_TIMEOUT)
        if result.returncode == EXIT_MAIL_APP:
            raise NotDispatched("Mail.app unavailable; nothing was sent")
        if result.returncode:
            tail = (result.stderr or result.stdout or "").strip().splitlines()[-1:] or [""]
            if "no message matches" in tail[0] or "ambiguous" in tail[0] or "draft changed since approval" in tail[0]:
                raise Rejected(tail[0][:160])
            raise Ambiguous(f"butler-mail exit {result.returncode}: {tail[0][:160]}")
        payload = self._payload(result)
        if not isinstance(payload, dict) or not payload.get("sent_at"):
            raise Ambiguous("butler-mail answered without a send record")
        return {"receipt": f"mail:sent:{params['key']}",
                "result": {"subject": payload.get("subject"), "sent_at": payload.get("sent_at"), "account": payload.get("account")}}

    # -- reconcile ----------------------------------------------------------------------

    def reconcile(self, operation):
        kind, params = operation["kind"], operation["params"]
        if kind == "mail.scan":
            return UNKNOWN, {"reason": "a reading is repeated by the next schedule, never reconciled"}
        try:
            result = self._cli(["find-sent", str(params["key"]), "--json"], LOOKUP_TIMEOUT)
        except (NotDispatched, Ambiguous) as error:
            return UNKNOWN, {"reason": f"Sent mailbox lookup unavailable: {error.detail}"}
        if result.returncode:
            return UNKNOWN, {"reason": "Sent mailbox lookup failed"}
        payload = self._payload(result) or {}
        if payload.get("sent_at") or payload.get("found"):
            return DONE, {"receipt": f"mail:sent:{params['key']}", "result": {"evidence": payload.get("found") or "store"}}
        if payload.get("started_at") is None:
            return NOT_DONE, {}                       # the send never began
        if (payload.get("age") or 0) < SENT_GRACE:
            return UNKNOWN, {"reason": "send started recently; the Sent mailbox may lag"}
        return NOT_DONE, {}

    # -- query (typed Mail.app proxy for sandboxed local workers) ------------------------

    @staticmethod
    def _require_str(params, key):
        value = params.get(key)
        if not isinstance(value, str) or not value:
            raise ValueError(f"{key} must be a non-empty string")
        return value

    @staticmethod
    def _optional_str(params, key):
        value = params.get(key)
        if value is None:
            return None
        if not isinstance(value, str) or not value:
            raise ValueError(f"{key} must be a non-empty string")
        return value

    @staticmethod
    def _require_int(params, key):
        value = params.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{key} must be an integer")
        return value

    @staticmethod
    def _optional_float(params, key):
        value = params.get(key)
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            raise ValueError(f"{key} must be a finite number")
        return float(value)

    def query(self, params):
        """Run one typed, allowlisted butler-mail command inside the unsandboxed core daemon."""
        if not isinstance(params, dict):
            raise ValueError("params must be an object")
        action = str(params.get("action") or "")
        if action not in QUERY_TIMEOUTS:
            raise ValueError(f"unknown mail query action: {action!r}")
        stdin_text = None
        expect = dict
        if action == "running":
            arguments = ["running", "--json"]
        elif action == "status":
            arguments = ["status"]
        elif action == "folders":
            arguments = ["folders"]
            expect = list
        elif action == "headers":
            hours = self._optional_float(params, "hours")
            hours = 24.0 if hours is None else hours
            if not (0 < hours <= 24 * 365):
                raise ValueError("hours must be between 0 and 8760")
            arguments = ["headers", "--hours", str(hours)]
        elif action == "list_messages":
            account = self._require_str(params, "account")
            mailbox = self._require_str(params, "mailbox")
            since_ts = self._optional_float(params, "since_ts")
            since_ts = 0.0 if since_ts is None else since_ts
            arguments = ["list-messages", f"--account={account}", f"--mailbox={mailbox}",
                         f"--since-ts={since_ts}", "--json"]
            expect = list
        elif action == "unread":
            account = self._optional_str(params, "account")
            mailbox = self._optional_str(params, "mailbox")
            if mailbox and not account:
                raise ValueError("mailbox requires account")
            arguments = ["unread", "--json"]
            if account:
                arguments.append(f"--account={account}")
            if mailbox:
                arguments.append(f"--mailbox={mailbox}")
            if params.get("summary_only"):
                arguments.append("--summary")
        elif action == "mark_read":
            all_accounts = bool(params.get("all_accounts"))
            account = self._optional_str(params, "account")
            mailbox = self._optional_str(params, "mailbox")
            mail_ids = params.get("mail_ids")
            if mailbox and not account:
                raise ValueError("mailbox requires account")
            if mail_ids is not None:
                if not isinstance(mail_ids, list) or not mail_ids or any(isinstance(i, bool) or not isinstance(i, int) for i in mail_ids):
                    raise ValueError("mail_ids must be a non-empty list of integers")
                if not account or not mailbox:
                    raise ValueError("mail_ids requires both account and mailbox")
            if not all_accounts and not account:
                raise ValueError("mark_read requires all_accounts=True or account")
            arguments = ["mark-read", "--spec-stdin", "--json"]
            stdin_text = json.dumps({"all_accounts": all_accounts, "account": account,
                                     "mailbox": mailbox, "mail_ids": mail_ids}, ensure_ascii=False)
        elif action == "scan":
            slot = str(params.get("slot") or "manual")
            if slot not in ("morning", "evening", "manual"):
                raise ValueError(f"invalid slot: {slot!r}")
            since_ts = self._optional_float(params, "since_ts")
            lookback_hours = self._optional_float(params, "lookback_hours")
            if lookback_hours is not None and not (0 < lookback_hours <= 24 * 365):
                raise ValueError("lookback_hours must be between 0 and 8760")
            arguments = ["scan", "--json", "--slot", slot]
            if since_ts is not None:
                arguments += ["--since-ts", str(since_ts)]
            if lookback_hours is not None:
                arguments += ["--hours", str(lookback_hours)]
        elif action == "read_body":
            account = self._require_str(params, "account")
            mailbox = self._require_str(params, "mailbox")
            mail_id = self._require_int(params, "mail_id")
            arguments = ["read-body", f"--account={account}", f"--mailbox={mailbox}", f"--id={mail_id}", "--json"]
        elif action == "open_reply":
            account = self._require_str(params, "account")
            mailbox = self._require_str(params, "mailbox")
            mail_id = self._require_int(params, "mail_id")
            text = params.get("text")
            if not isinstance(text, str):
                raise ValueError("text must be a string")
            arguments = ["open-reply-raw", "--spec-stdin", "--json"]
            stdin_text = json.dumps({"account": account, "mailbox": mailbox, "mail_id": mail_id, "text": text},
                                    ensure_ascii=False)
        elif action == "capture_outgoing":
            outgoing_id = self._require_int(params, "outgoing_id")
            arguments = ["capture-outgoing", f"--id={outgoing_id}", "--json"]
        elif action == "find_sent":
            account = self._require_str(params, "account")
            subject = params.get("subject")
            if not isinstance(subject, str):
                raise ValueError("subject must be a string")
            since_ts = self._optional_float(params, "since_ts")
            if since_ts is None:
                raise ValueError("since_ts is required")
            arguments = ["find-sent-raw", "--spec-stdin", "--json"]
            stdin_text = json.dumps({"account": account, "subject": subject, "since_ts": since_ts}, ensure_ascii=False)
        else:
            raise ValueError(f"unknown mail query action: {action!r}")

        result = self._cli(arguments, QUERY_TIMEOUTS[action], stdin_text=stdin_text)
        if result.returncode == EXIT_MAIL_APP:
            tail = (result.stderr or "").strip().splitlines()[-1:] or ["Mail.app unavailable"]
            raise NotDispatched(tail[0][:240])
        if result.returncode:
            tail = (result.stderr or result.stdout or "").strip().splitlines()[-1:] or [f"butler-mail exit {result.returncode}"]
            raise Rejected(tail[0][:240])
        payload = self._payload(result)
        if not isinstance(payload, expect):
            raise Ambiguous(f"butler-mail {action} answered without valid JSON")
        if action == "read_body":
            if not isinstance(payload.get("body"), str):
                raise Ambiguous("butler-mail read_body answered without body text")
            return payload["body"]
        if action == "find_sent":
            if "found" not in payload:
                raise Ambiguous("butler-mail find_sent answered without found field")
            return payload["found"]
        return payload
