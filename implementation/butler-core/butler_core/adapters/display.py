"""Butler display socket adapter over the ambient Unix socket (REQ-003, I-7).

Speaks the newline-delimited JSON protocol of ``butler-ambient``'s
``ambient.sock`` (matching ``backburner._present``/``_show``): sends
``{"command": "display", "args": payload}\n`` and reads a single JSON reply
line (up to 1 MB). When ``replaces`` refers to a card the display no longer
holds (``replaces: no such card``), retries once without ``replaces`` so a
fresh card is shown.

Display unavailability or refusal is returned as a structured dict and never
raises, so callers (such as weekly report delivery) cannot be blocked from
completing other channels like Telegram.
"""
from __future__ import annotations

import json
import socket
from pathlib import Path
from typing import Any

DEFAULT_DISPLAY_SOCKET = Path.home() / ".local/share/butler-ambient/ambient.sock"
DEFAULT_TIMEOUT = 30.0
MAX_REPLY_BYTES = 1_000_000
_NO_SUCH_CARD = "replaces: no such card"


class DisplayError(OSError):
    """Optional error type for callers that choose to raise on display failures."""


class DisplayClient:
    """Thin client for presenting cards on the Butler display via ``ambient.sock``."""

    def __init__(self, socket_path: str | Path | None = None, timeout: float = DEFAULT_TIMEOUT):
        self.socket_path = Path(socket_path) if socket_path is not None else DEFAULT_DISPLAY_SOCKET
        self.timeout = float(timeout)

    def _send(self, payload: dict[str, Any]) -> dict[str, Any]:
        wire = json.dumps({"command": "display", "args": payload}, ensure_ascii=False).encode("utf-8") + b"\n"
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(self.timeout)
                client.connect(str(self.socket_path))
                client.sendall(wire)
                with client.makefile("rb") as stream:
                    raw = stream.readline(MAX_REPLY_BYTES)
                if not raw:
                    return {"shown": False, "id": None, "replaced": False, "error": "empty reply"}
                reply = json.loads(raw.decode("utf-8", errors="replace"))
        except (OSError, ValueError) as error:
            return {
                "shown": False,
                "id": None,
                "replaced": False,
                "error": f"{type(error).__name__}: {error}"[:200],
            }

        if not isinstance(reply, dict):
            return {"shown": False, "id": None, "replaced": False, "error": "unreadable reply"}
        if "error" in reply and reply["error"] is not None:
            return {
                "shown": False,
                "id": None,
                "replaced": False,
                "error": f"error: {reply['error']}"[:200],
            }
        result = reply.get("result")
        if isinstance(result, dict) and result.get("shown") and isinstance(result.get("id"), str):
            return {
                "shown": True,
                "id": result["id"],
                "replaced": bool(payload.get("replaces")),
                "error": None,
            }
        refused = result.get("refused") if isinstance(result, dict) else result
        return {
            "shown": False,
            "id": None,
            "replaced": False,
            "error": f"refused: {refused}"[:200],
        }

    def present(self, card: dict[str, Any], *, replaces: str | None = None) -> dict[str, Any]:
        """Present ``card`` on the Butler display, retrying once without ``replaces`` if the prior card vanished."""
        base_card = {k: v for k, v in card.items() if k != "replaces"}
        target_replaces = replaces if replaces is not None else card.get("replaces")
        payload = {**base_card, "replaces": target_replaces} if target_replaces else dict(base_card)
        response = self._send(payload)
        if (
            not response["shown"]
            and target_replaces
            and response.get("error")
            and _NO_SUCH_CARD in response["error"]
        ):
            response = self._send(base_card)
            response["replaced"] = False
        return response

    def __call__(self, card: dict[str, Any], *, replaces: str | None = None) -> dict[str, Any]:
        return self.present(card, replaces=replaces)


def present_card(
    card: dict[str, Any],
    *,
    replaces: str | None = None,
    socket_path: str | Path | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Convenience callable for presenting a single card via ``DisplayClient``."""
    return DisplayClient(socket_path=socket_path, timeout=timeout).present(card, replaces=replaces)
