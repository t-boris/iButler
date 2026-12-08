"""YouTube upload for Butler news/research videos.

Deliberately dependency-free (plain ``requests``): OAuth 2.0 device flow for a
"TVs and Limited Input devices" client, refresh-token persistence under
``~/.openclaw/credentials/youtube/``, and a resumable upload to the
``videos.insert`` endpoint.

Policy: an upload NEVER happens without an explicit Boris approval reference
(``--approve-upload``), mirroring the Telegram ``publish`` gate. A durable
receipt at ``<run>/publish/youtube.json`` makes uploads idempotent.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

import requests

from lib import news_video
from lib.news_video import RenderError, ValidationError, _atomic_write_json, _now_iso

CREDENTIALS_DIR = Path(
    os.environ.get("BUTLER_YOUTUBE_CREDENTIALS", "~/.openclaw/credentials/youtube")
).expanduser()
CLIENT_SECRET_PATH = CREDENTIALS_DIR / "client_secret.json"
TOKEN_PATH = CREDENTIALS_DIR / "token.json"


def _destination_path(profile: str = "default") -> Path:
    """Which channel this profile is allowed to publish to.

    Boris 2026-08-02: three weeks of daily news landed on his personal channel
    because the consent screen had picked it and nothing ever checked. The
    allowlist lives next to the token, so each credentials dir / profile
    carries its own expected channel.
    """
    if not re.fullmatch(r"[a-z0-9-]{1,32}", profile):
        raise ValidationError(f"invalid channel profile: {profile!r}")
    name = "destination.json" if profile == "default" else f"destination-{profile}.json"
    return CREDENTIALS_DIR / name


def configure_destination(channel_id: str, *, profile: str = "default") -> dict[str, Any]:
    channel = str(channel_id or "").strip()
    if not channel.startswith("UC") or not (10 <= len(channel) <= 128) or not channel.replace("-", "").replace("_", "").isalnum():
        raise ValidationError("YouTube channel ID must start with UC and contain only URL-safe ID characters")
    path = _destination_path(profile)
    _atomic_write_json(
        path,
        {
            "schema_version": "butler.youtube-destination/v1",
            "profile": profile,
            "channel_id": channel,
            "configured_at": _now_iso(),
        },
    )
    return {"status": "configured", "profile": profile, "channel_id": channel, "destination_file": str(path)}


def expected_channel(profile: str = "default") -> str | None:
    path = _destination_path(profile)
    if not path.is_file():
        return None
    try:
        configured = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValidationError(f"invalid YouTube destination file: {path}") from exc
    if configured.get("schema_version") != "butler.youtube-destination/v1":
        raise ValidationError(f"unsupported YouTube destination file: {path}")
    return str(configured.get("channel_id", "")).strip() or None


def assert_destination(profile: str = "default") -> dict[str, Any] | None:
    """Refuse to upload when the token points at a different channel."""
    expected = expected_channel(profile)
    if not expected:
        return None
    info = channel_info(profile)
    if info["channel_id"] != expected:
        raise ValidationError(
            f"refusing upload: profile {profile!r} is authorized for channel "
            f"{info['channel_id']} ({info['title']}), but its allowlist expects {expected}. "
            f"Re-run `butler-youtube auth --profile {profile}` and pick the right channel."
        )
    return info


def _token_path(profile: str = "default") -> Path:
    """Per-channel token: the same OAuth client may be authorized for several
    brand channels on Boris's Google account; each gets its own token file."""
    if not re.fullmatch(r"[a-z0-9-]{1,32}", profile):
        raise ValidationError(f"invalid channel profile: {profile!r}")
    return TOKEN_PATH if profile == "default" else CREDENTIALS_DIR / f"token-{profile}.json"

SCOPES = (
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
)
DEVICE_CODE_URL = "https://oauth2.googleapis.com/device/code"
TOKEN_URL = "https://oauth2.googleapis.com/token"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"
CHANNELS_URL = "https://www.googleapis.com/youtube/v3/channels"
PLAYLIST_ITEMS_URL = "https://www.googleapis.com/youtube/v3/playlistItems"

# News & Politics; harmless default for daily digests and research explainers.
DEFAULT_CATEGORY_ID = "25"
MAX_TITLE_CHARS = 100
MAX_DESCRIPTION_CHARS = 4800  # hard API limit is 5000; keep headroom


class YouTubeError(news_video.NewsVideoError):
    pass


class AuthRequired(YouTubeError):
    pass


# --------------------------------------------------------------------------- auth

def _load_client_secret() -> dict[str, str]:
    if not CLIENT_SECRET_PATH.is_file():
        raise AuthRequired(
            f"missing {CLIENT_SECRET_PATH}; run `butler-youtube setup` for instructions"
        )
    raw = json.loads(CLIENT_SECRET_PATH.read_text(encoding="utf-8"))
    for key in ("installed", "web"):
        if isinstance(raw.get(key), dict):
            raw = raw[key]
            break
    client_id = raw.get("client_id")
    client_secret = raw.get("client_secret")
    if not client_id or not client_secret:
        raise ValidationError(f"{CLIENT_SECRET_PATH} lacks client_id/client_secret")
    return {"client_id": client_id, "client_secret": client_secret}


def _save_token(payload: dict[str, Any], previous_refresh: str | None = None, *, profile: str = "default") -> dict[str, Any]:
    expiry = dt.datetime.now(dt.timezone.utc) + dt.timedelta(
        seconds=int(payload.get("expires_in", 3600)) - 60
    )
    token = {
        "access_token": payload["access_token"],
        "refresh_token": payload.get("refresh_token") or previous_refresh,
        "expiry": expiry.isoformat(),
        "scope": payload.get("scope", " ".join(SCOPES)),
        "saved_at": _now_iso(),
    }
    if not token["refresh_token"]:
        raise YouTubeError("token response contained no refresh_token")
    CREDENTIALS_DIR.mkdir(parents=True, exist_ok=True)
    path = _token_path(profile)
    _atomic_write_json(path, token)
    path.chmod(0o600)
    return token


def device_auth(interval_notice=print, *, profile: str = "default") -> dict[str, Any]:
    """Interactive one-time authorization; prints a URL + code for Boris."""
    client = _load_client_secret()
    resp = requests.post(
        DEVICE_CODE_URL,
        data={"client_id": client["client_id"], "scope": " ".join(SCOPES)},
        timeout=30,
    )
    if resp.status_code != 200:
        raise YouTubeError(
            f"device_code request failed ({resp.status_code}): {resp.text.strip()[:300]} — "
            "the OAuth client must be of type 'TVs and Limited Input devices'"
        )
    device = resp.json()
    interval_notice(
        f"\nОткрой на любом устройстве:  {device.get('verification_url') or device.get('verification_uri')}\n"
        f"Введи код:                   {device['user_code']}\n\n"
        f"Жду подтверждения (до {device.get('expires_in', 1800) // 60} минут)…"
    )
    sys.stdout.flush()
    interval = int(device.get("interval", 5))
    deadline = time.monotonic() + int(device.get("expires_in", 1800))
    while time.monotonic() < deadline:
        time.sleep(interval)
        poll = requests.post(
            TOKEN_URL,
            data={
                "client_id": client["client_id"],
                "client_secret": client["client_secret"],
                "device_code": device["device_code"],
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            },
            timeout=30,
        )
        body = poll.json()
        if poll.status_code == 200:
            return _save_token(body, profile=profile)
        error = body.get("error", "")
        if error == "authorization_pending":
            continue
        if error == "slow_down":
            interval += 2
            continue
        raise YouTubeError(f"authorization failed: {error or poll.text.strip()[:200]}")
    raise YouTubeError("authorization timed out; run `butler-youtube auth` again")


def _access_token(profile: str = "default") -> str:
    path = _token_path(profile)
    if not path.is_file():
        raise AuthRequired(f"missing {path}; run `butler-youtube auth --profile {profile}` once")
    token = json.loads(path.read_text(encoding="utf-8"))
    expiry = dt.datetime.fromisoformat(token["expiry"])
    if expiry > dt.datetime.now(dt.timezone.utc):
        return token["access_token"]
    client = _load_client_secret()
    resp = requests.post(
        TOKEN_URL,
        data={
            "client_id": client["client_id"],
            "client_secret": client["client_secret"],
            "refresh_token": token["refresh_token"],
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    if resp.status_code != 200:
        raise AuthRequired(
            f"token refresh failed ({resp.status_code}): {resp.text.strip()[:200]}; "
            f"re-run `butler-youtube auth --profile {profile}`"
        )
    return _save_token(resp.json(), previous_refresh=token["refresh_token"], profile=profile)["access_token"]


def channel_info(profile: str = "default") -> dict[str, Any]:
    resp = requests.get(
        CHANNELS_URL,
        params={"part": "snippet", "mine": "true"},
        headers={"Authorization": f"Bearer {_access_token(profile)}"},
        timeout=30,
    )
    if resp.status_code != 200:
        raise YouTubeError(f"channels.list failed ({resp.status_code}): {resp.text.strip()[:300]}")
    items = resp.json().get("items") or []
    if not items:
        raise YouTubeError("no channel on this Google account; create one on youtube.com first")
    snippet = items[0]["snippet"]
    return {"channel_id": items[0]["id"], "title": snippet.get("title", "")}


# ------------------------------------------------------------------------- upload

def _sanitize(text: str, limit: int) -> str:
    cleaned = text.replace("<", "(").replace(">", ")").strip()
    return cleaned[:limit].strip()


def upload_video(
    video_path: Path,
    *,
    title: str,
    description: str,
    tags: list[str] | None = None,
    privacy: str = "public",
    category_id: str = DEFAULT_CATEGORY_ID,
    profile: str = "default",
) -> dict[str, Any]:
    """Resumable videos.insert; returns the API video resource."""
    if privacy not in ("public", "unlisted", "private"):
        raise ValidationError(f"invalid privacy: {privacy}")
    size = video_path.stat().st_size
    metadata = {
        "snippet": {
            "title": _sanitize(title, MAX_TITLE_CHARS),
            "description": _sanitize(description, MAX_DESCRIPTION_CHARS),
            "tags": (tags or [])[:30],
            "categoryId": category_id,
        },
        "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False},
    }
    init = requests.post(
        UPLOAD_URL,
        params={"uploadType": "resumable", "part": "snippet,status"},
        headers={
            "Authorization": f"Bearer {_access_token(profile)}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Length": str(size),
            "X-Upload-Content-Type": "video/mp4",
        },
        data=json.dumps(metadata, ensure_ascii=False).encode("utf-8"),
        timeout=60,
    )
    if init.status_code != 200:
        raise YouTubeError(
            f"upload session init failed ({init.status_code}): {init.text.strip()[:400]}"
        )
    session_url = init.headers.get("Location")
    if not session_url:
        raise YouTubeError("upload session init returned no Location header")
    with video_path.open("rb") as handle:
        put = requests.put(
            session_url,
            data=handle,
            headers={"Content-Length": str(size), "Content-Type": "video/mp4"},
            timeout=1800,
        )
    if put.status_code not in (200, 201):
        raise YouTubeError(f"upload failed ({put.status_code}): {put.text.strip()[:400]}")
    return put.json()


def _run_description(run_dir: Path, episode: dict[str, Any]) -> str:
    parts = [episode.get("subtitle", "").strip()]
    credits = run_dir / "credits.md"
    if credits.is_file():
        body = credits.read_text(encoding="utf-8")
        # markdown links -> "text: url" so sources survive YouTube's plain text
        body = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"\1: \2", body)
        body = re.sub(r"^#+\s*", "", body, flags=re.MULTILINE)
        body = re.sub(r"^>\s?", "", body, flags=re.MULTILINE)
        parts.append(body.strip())
    return "\n\n".join(p for p in parts if p)


def publish_run_to_youtube(
    run_dir: str | Path,
    *,
    approval: str | None,
    privacy: str = "public",
    title: str | None = None,
    description: str | None = None,
    dry_run: bool = False,
    profile: str = "default",
) -> dict[str, Any]:
    """Upload a completed run's MP4 to Boris's channel, idempotently.

    Same artifact validation as the Telegram ``publish_run`` gate: only runs
    under the canonical runs root, checksums must match ``run.json``.
    """
    resolved = Path(run_dir).expanduser().resolve()
    runs_root = news_video.RUNS_ROOT.expanduser().resolve()
    try:
        resolved.relative_to(runs_root)
    except ValueError as exc:
        raise ValidationError(f"upload run must be inside {runs_root}: {resolved}") from exc

    success = resolved / "SUCCESS"
    run_json = resolved / "run.json"
    episode_json = resolved / "episode.json"
    video = resolved / "render" / "episode.mp4"
    for required in (success, run_json, episode_json, video):
        if not required.is_file():
            raise RenderError(f"completed upload artifact is missing: {required}")
        if required.is_symlink():
            raise ValidationError(f"upload artifacts must not be symbolic links: {required}")

    episode, _ = news_video.load_episode(episode_json)
    # Completed runs may contain copied/rendered media assets while episode.json
    # still points at the draft's source b-roll. For upload, validate the
    # episode structure and source refs, then trust the rendered MP4 checksum
    # below as the artifact gate.
    news_video.validate_episode(episode, strict=True)
    render_meta = json.loads(run_json.read_text(encoding="utf-8"))
    if episode.get("profile") in ("daily", "butler-daily", "bamberg-daily"):
        if any("caption-only" in str(w).lower() or "tts failed" in str(w).lower() for w in render_meta.get("warnings", [])):
            raise RenderError("daily news has failed narration; refusing YouTube upload")
        news_video._require_audible_audio(video)
    if render_meta.get("episode_id") != episode.get("episode_id"):
        raise ValidationError("run.json episode_id does not match episode.json")
    actual_sha = hashlib.sha256(video.read_bytes()).hexdigest()
    if render_meta.get("sha256") != actual_sha:
        raise ValidationError("rendered video checksum does not match run.json")

    receipt_path = resolved / "publish" / "youtube.json"
    if receipt_path.is_file():
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        if receipt.get("status") == "published":
            return receipt
    receipt = {
        "schema_version": "butler.news-video-youtube/v1",
        "status": "pending",
        "episode_id": episode["episode_id"],
        "channel": "youtube",
        "profile": profile,
        "privacy": privacy,
        "video_sha256": actual_sha,
    }

    final_title = title or episode.get("title") or episode["episode_id"]
    final_description = description or _run_description(resolved, episode)
    if dry_run:
        return {
            **receipt,
            "status": "dry-run",
            "title": _sanitize(final_title, MAX_TITLE_CHARS),
            "description_preview": _sanitize(final_description, 500),
            "video": str(video),
            "size_bytes": video.stat().st_size,
        }

    assert_destination(profile)
    if not approval:
        raise ValidationError(
            "YouTube upload requires an explicit Boris approval reference "
            "(--approve-upload); videos are uploaded only after his confirmation"
        )
    receipt["approval"] = approval
    # The pending receipt says when the upload began and under which title, so a
    # watcher (butler-core) can find the video in the channel if this process dies.
    receipt["started_at_ts"] = time.time()
    receipt["title"] = _sanitize(final_title, MAX_TITLE_CHARS)
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(receipt_path, receipt)

    ep_profile = episode.get("profile", "daily")
    brand_tag = (
        "Bamberg News"
        if (
            ep_profile == "bamberg-daily"
            or profile == "bamberg"
            or "workspace-bamberg-news" in str(CREDENTIALS_DIR)
            or str(episode.get("persona", "")).strip() == "bamberg-news"
        )
        else "AI Butler"
    )
    resource = upload_video(
        video,
        title=final_title,
        description=final_description,
        tags=[brand_tag, "news", ep_profile],
        privacy=privacy,
        profile=profile,
    )
    receipt.update(
        {
            "status": "published",
            "video_id": resource["id"],
            "url": f"https://youtu.be/{resource['id']}",
            "uploaded_at": _now_iso(),
            "api_privacy_status": resource.get("status", {}).get("privacyStatus"),
        }
    )
    _atomic_write_json(receipt_path, receipt)
    return receipt


def upload_arbitrary_file(
    path: str | Path,
    *,
    title: str,
    approval: str | None,
    description: str = "",
    privacy: str = "public",
    dry_run: bool = False,
    profile: str = "default",
) -> dict[str, Any]:
    """Upload any local MP4 (outside the runs tree) with a sidecar receipt."""
    video = Path(path).expanduser().resolve()
    if not video.is_file():
        raise RenderError(f"video file not found: {video}")
    if video.suffix.lower() not in (".mp4", ".mov", ".m4v"):
        raise ValidationError(f"unsupported container: {video.suffix}")
    receipt_path = video.with_suffix(video.suffix + ".youtube.json")
    if receipt_path.is_file():
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        if receipt.get("status") == "published":
            return receipt
    if dry_run:
        return {
            "status": "dry-run",
            "title": _sanitize(title, MAX_TITLE_CHARS),
            "video": str(video),
            "size_bytes": video.stat().st_size,
            "privacy": privacy,
        }
    assert_destination(profile)
    if not approval:
        raise ValidationError(
            "YouTube upload requires an explicit Boris approval reference (--approve-upload)"
        )
    _atomic_write_json(receipt_path, {"schema_version": "butler.youtube-file/v1", "status": "pending",
                                      "started_at_ts": time.time(), "title": _sanitize(title, MAX_TITLE_CHARS),
                                      "approval": approval, "privacy": privacy, "source": str(video)})
    resource = upload_video(video, title=title, description=description, privacy=privacy, profile=profile)
    receipt = {
        "schema_version": "butler.youtube-file/v1",
        "status": "published",
        "video_id": resource["id"],
        "url": f"https://youtu.be/{resource['id']}",
        "uploaded_at": _now_iso(),
        "approval": approval,
        "privacy": privacy,
        "source": str(video),
    }
    _atomic_write_json(receipt_path, receipt)
    return receipt


# ------------------------------------------------------------------- channel lookup

def find_upload(title: str, *, since_ts: float = 0.0, profile: str = "default") -> dict[str, Any] | None:
    """The most recent upload of this channel with exactly this title, published at or after ``since_ts``.

    Used to settle an upload whose outcome was lost (the process died after the
    bytes were sent): the channel's own uploads list is the evidence, so the
    video is never uploaded twice."""
    token = _access_token(profile)
    resp = requests.get(
        CHANNELS_URL,
        params={"part": "contentDetails", "mine": "true"},
        headers={"Authorization": f"Bearer {token}"},
        timeout=30,
    )
    if resp.status_code != 200:
        raise YouTubeError(f"channels.list failed ({resp.status_code}): {resp.text.strip()[:300]}")
    items = resp.json().get("items") or []
    if not items:
        raise YouTubeError("no channel on this Google account")
    uploads = items[0].get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads")
    if not uploads:
        raise YouTubeError("the channel has no uploads playlist")
    resp = requests.get(
        PLAYLIST_ITEMS_URL,
        params={"part": "snippet,contentDetails", "playlistId": uploads, "maxResults": 50},
        headers={"Authorization": f"Bearer {token}"},
        timeout=30,
    )
    if resp.status_code != 200:
        raise YouTubeError(f"playlistItems.list failed ({resp.status_code}): {resp.text.strip()[:300]}")
    wanted = _sanitize(title, MAX_TITLE_CHARS)
    floor = dt.datetime.fromtimestamp(max(0.0, since_ts - 300), dt.timezone.utc)
    for item in resp.json().get("items") or []:
        snippet = item.get("snippet", {})
        published = snippet.get("publishedAt")
        try:
            published_at = dt.datetime.fromisoformat(str(published).replace("Z", "+00:00"))
        except ValueError:
            continue
        if snippet.get("title") == wanted and published_at >= floor:
            video_id = item.get("contentDetails", {}).get("videoId") or snippet.get("resourceId", {}).get("videoId")
            if video_id:
                return {"video_id": video_id, "url": f"https://youtu.be/{video_id}", "published_at": published}
    return None


def record_found_upload(receipt_path: str | Path, found: dict[str, Any]) -> dict[str, Any]:
    """Finish a pending receipt from channel evidence; a published receipt is left as it is."""
    path = Path(receipt_path)
    receipt = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    if receipt.get("status") == "published":
        return receipt
    receipt.update({"status": "published", "video_id": found["video_id"], "url": found["url"],
                    "uploaded_at": found.get("published_at") or _now_iso(), "settled_by": "channel-listing"})
    _atomic_write_json(path, receipt)
    return receipt
