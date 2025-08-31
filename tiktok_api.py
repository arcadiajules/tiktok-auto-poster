"""TikTok Content Posting API client.

Handles OAuth token management, photo/carousel/video posting via
the TikTok Content Posting API (v2).

Supports multi-account: all auth functions accept an optional auth_file
parameter to target a specific account's token file.
"""

import os
import io
import json
import time
import requests
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
AUTH_FILE = DATA_DIR / "auth.json"  # Legacy default

TIKTOK_API = "https://open.tiktokapis.com"
TIKTOK_AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
TIKTOK_TOKEN_URL = f"{TIKTOK_API}/v2/oauth/token/"

# Content Posting endpoints
CREATOR_INFO_URL = f"{TIKTOK_API}/v2/post/publish/creator_info/query/"
CONTENT_INIT_URL = f"{TIKTOK_API}/v2/post/publish/content/init/"          # Photos
VIDEO_DIRECT_INIT_URL = f"{TIKTOK_API}/v2/post/publish/video/init/"       # Video direct post
INBOX_VIDEO_INIT_URL = f"{TIKTOK_API}/v2/post/publish/inbox/video/init/"  # Video inbox
PUBLISH_STATUS_URL = f"{TIKTOK_API}/v2/post/publish/status/fetch/"

# Daily post limit
DAILY_POST_LIMIT = int(os.getenv("TIKTOK_DAILY_POST_LIMIT", "15"))


def _resolve_auth_file(auth_file: Path | str | None = None) -> Path:
    """Resolve auth file path. Defaults to legacy AUTH_FILE."""
    if auth_file is None:
        return AUTH_FILE
    if isinstance(auth_file, str):
        p = Path(auth_file)
        if not p.is_absolute():
            return DATA_DIR / auth_file
        return p
    return auth_file


# ── Token Management ────────────────────────────────────────────────────────

def load_auth(auth_file: Path | str | None = None) -> dict:
    """Load auth data from disk."""
    path = _resolve_auth_file(auth_file)
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def save_auth(data: dict, auth_file: Path | str | None = None):
    """Save auth data to disk (merges with existing)."""
    path = _resolve_auth_file(auth_file)
    existing = load_auth(path)
    existing.update(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(existing, indent=2), encoding="utf-8")


def exchange_code(code: str, client_key: str, client_secret: str, redirect_uri: str,
                  auth_file: Path | str | None = None) -> dict:
    """Exchange OAuth authorization code for access + refresh tokens."""
    resp = requests.post(
        TIKTOK_TOKEN_URL,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data={
            "client_key": client_key,
            "client_secret": client_secret,
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        },
        timeout=30,
    )
    payload = resp.json()

    if "access_token" not in payload:
        raise ValueError(f"Token exchange failed: {payload}")

    token_data = {
        "access_token": payload["access_token"],
        "refresh_token": payload.get("refresh_token", ""),
        "expires_in": payload.get("expires_in", 86400),
        "refresh_expires_in": payload.get("refresh_expires_in", 31536000),
        "token_obtained_at": int(time.time()),
        "open_id": payload.get("open_id", ""),
        "scope": payload.get("scope", ""),
    }
    save_auth(token_data, auth_file)
    return token_data


def refresh_access_token(client_key: str, client_secret: str,
                         auth_file: Path | str | None = None) -> dict:
    """Refresh the access token using the refresh token."""
    auth = load_auth(auth_file)
    refresh_token = auth.get("refresh_token", "")
    if not refresh_token:
        raise ValueError("No refresh token available")

    resp = requests.post(
        TIKTOK_TOKEN_URL,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data={
            "client_key": client_key,
            "client_secret": client_secret,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        },
        timeout=30,
    )
    payload = resp.json()

    if "access_token" not in payload:
        raise ValueError(f"Token refresh failed: {payload}")

    token_data = {
        "access_token": payload["access_token"],
        "refresh_token": payload.get("refresh_token", refresh_token),
        "expires_in": payload.get("expires_in", 86400),
        "refresh_expires_in": payload.get("refresh_expires_in", 31536000),
        "token_obtained_at": int(time.time()),
        "open_id": payload.get("open_id", auth.get("open_id", "")),
        "scope": payload.get("scope", auth.get("scope", "")),
    }
    save_auth(token_data, auth_file)
    print(f"[TIKTOK] Access token refreshed successfully (file={auth_file})")
    return token_data


def get_valid_token(client_key: str, client_secret: str,
                    auth_file: Path | str | None = None) -> str:
    """Get a valid access token, refreshing if needed."""
    auth = load_auth(auth_file)
    access_token = auth.get("access_token", "")
    if not access_token:
        raise ValueError("No access token — user must authenticate via /login")

    # Check if token is expired or about to expire (within 5 minutes)
    obtained_at = auth.get("token_obtained_at", 0)
    expires_in = auth.get("expires_in", 86400)
    if time.time() > obtained_at + expires_in - 300:
        print("[TIKTOK] Token expired or expiring soon, refreshing...")
        token_data = refresh_access_token(client_key, client_secret, auth_file)
        return token_data["access_token"]

    return access_token


def validate_token(access_token: str) -> tuple[bool, str]:
    """Validate the current access token by querying creator info."""
    if not access_token:
        return False, "No token"
    try:
        resp = requests.post(
            CREATOR_INFO_URL,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
            json={},
            timeout=15,
        )
        data = resp.json()
        if resp.status_code == 200 and data.get("data"):
            creator = data["data"]
            username = creator.get("creator_nickname", "unknown")
            return True, f"Connected — {username}"
        error_msg = data.get("error", {}).get("message", "Unknown error")
        return False, f"Invalid: {error_msg}"
    except Exception as e:
        return False, f"Validation error: {e}"


# ── Creator Info ─────────────────────────────────────────────────────────────

def query_creator_info(access_token: str) -> dict:
    """Query creator info to check posting eligibility and limits."""
    resp = requests.post(
        CREATOR_INFO_URL,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
        json={},
        timeout=15,
    )
    data = resp.json()
    if resp.status_code != 200:
        raise ValueError(f"Creator info query failed: {data}")
    return data.get("data", {})


# ── Photo Post (Single & Carousel) ──────────────────────────────────────────

def create_photo_post(
    *,
    access_token: str,
    image_urls: list[str],
    caption: str = "",
    privacy_level: str = "PUBLIC_TO_EVERYONE",
    disable_comment: bool = False,
    disable_duet: bool = False,
    disable_stitch: bool = False,
) -> dict:
    """Create a photo post (single or carousel) using PULL_FROM_URL.

    TikTok's photo API only supports PULL_FROM_URL — TikTok fetches the
    images directly from publicly-accessible URLs.

    Args:
        access_token: Valid TikTok access token
        image_urls: List of publicly-accessible image URLs (1 for single, 2+ for carousel, max 35)
        caption: Post caption with hashtags
        privacy_level: PUBLIC_TO_EVERYONE, MUTUAL_FOLLOW_FRIENDS, SELF_ONLY

    Returns:
        dict with publish_id and status
    """
    photo_count = len(image_urls)
    if photo_count == 0:
        raise ValueError("At least one image URL is required")
    if photo_count > 35:
        raise ValueError("Maximum 35 photos per carousel")

    init_body = {
        "post_info": {
            "title": caption[:90],
            "description": caption,
        },
        "source_info": {
            "source": "PULL_FROM_URL",
            "photo_cover_index": 0,
            "photo_images": image_urls,
        },
        "post_mode": "MEDIA_UPLOAD",
        "media_type": "PHOTO",
    }

    print(f"[TIKTOK] Photo init: {photo_count} images, caption={caption[:60]}...")

    resp = requests.post(
        CONTENT_INIT_URL,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
        json=init_body,
        timeout=30,
    )

    init_data = resp.json()
    if resp.status_code != 200 or init_data.get("error", {}).get("code") != "ok":
        error = init_data.get("error", {})
        raise ValueError(
            f"Photo publish init failed: {error.get('message', 'Unknown')} "
            f"(code: {error.get('code', '?')}, logid: {error.get('log_id', '?')})"
        )

    publish_id = init_data["data"]["publish_id"]
    print(f"[TIKTOK] Photo post initiated, publish_id={publish_id}")

    return {
        "publish_id": publish_id,
        "photo_count": photo_count,
        "status": "processing",
    }


# ── Video Post ───────────────────────────────────────────────────────────────

def create_video_post(
    *,
    access_token: str,
    video_path: str,
    caption: str = "",
    privacy_level: str = "PUBLIC_TO_EVERYONE",
    disable_comment: bool = False,
    disable_duet: bool = False,
    disable_stitch: bool = False,
) -> dict:
    """Upload and directly publish a video to the creator's TikTok profile.

    Uses /v2/post/publish/video/init/ with video.publish scope.

    Args:
        access_token: Valid TikTok access token
        video_path: Path to the video file
        caption: Post caption/description
        privacy_level: PUBLIC_TO_EVERYONE, MUTUAL_FOLLOW_FRIENDS, SELF_ONLY

    Returns:
        dict with publish_id and status
    """
    video_size = os.path.getsize(video_path)
    if video_size < 1024:
        raise ValueError(f"Video file too small ({video_size} bytes) — likely corrupt")

    # For small files: chunk_size = video_size. For large files: cap at 64MB.
    chunk_size = min(video_size, 64 * 1024 * 1024)

    init_body = {
        "post_info": {
            "title": caption[:2200],
            "privacy_level": privacy_level,
            "disable_duet": disable_duet,
            "disable_comment": disable_comment,
            "disable_stitch": disable_stitch,
            "video_cover_timestamp_ms": 1000,
        },
        "source_info": {
            "source": "FILE_UPLOAD",
            "video_size": video_size,
            "chunk_size": chunk_size,
            "total_chunk_count": max(1, -(-video_size // chunk_size)),
        },
    }

    print(f"[TIKTOK] Video direct post init: size={video_size}, chunk_size={chunk_size}")

    resp = requests.post(
        VIDEO_DIRECT_INIT_URL,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
        },
        json=init_body,
        timeout=30,
    )

    init_data = resp.json()
    if resp.status_code != 200 or init_data.get("error", {}).get("code") != "ok":
        error = init_data.get("error", {})
        raise ValueError(
            f"Video direct post init failed: {error.get('message', 'Unknown')} "
            f"(code: {error.get('code', '?')}, logid: {error.get('log_id', '?')})"
        )

    publish_id = init_data["data"]["publish_id"]
    upload_url = init_data["data"]["upload_url"]

    print(f"[TIKTOK] Video inbox init ok, publish_id={publish_id}, uploading...")

    # Chunked upload
    with open(video_path, "rb") as f:
        offset = 0
        chunk_index = 0
        while offset < video_size:
            chunk = f.read(chunk_size)
            end = offset + len(chunk) - 1

            put_resp = requests.put(
                upload_url,
                headers={
                    "Content-Type": "video/mp4",
                    "Content-Range": f"bytes {offset}-{end}/{video_size}",
                    "Content-Length": str(len(chunk)),
                },
                data=chunk,
                timeout=120,
            )

            if put_resp.status_code not in (200, 201, 206):
                raise ValueError(
                    f"Video chunk {chunk_index} upload failed: "
                    f"HTTP {put_resp.status_code} — {put_resp.text[:200]}"
                )

            offset += len(chunk)
            chunk_index += 1
            print(f"[TIKTOK] Uploaded video chunk {chunk_index} ({end+1}/{video_size} bytes)")

    return {
        "publish_id": publish_id,
        "video_size": video_size,
        "status": "publishing",
    }


# ── Publish Status Polling ───────────────────────────────────────────────────

def check_publish_status(access_token: str, publish_id: str) -> dict:
    """Check the status of a publish request."""
    resp = requests.post(
        PUBLISH_STATUS_URL,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
        json={"publish_id": publish_id},
        timeout=15,
    )
    data = resp.json()
    if resp.status_code != 200:
        raise ValueError(f"Status check failed: {data}")
    result = data.get("data", {})
    # Handle case where data is a string or unexpected type
    if isinstance(result, str):
        return {"status": result}
    if not isinstance(result, dict):
        return {"status": "UNKNOWN"}
    return result


def wait_for_publish(
    access_token: str,
    publish_id: str,
    max_wait: int = 120,
    poll_interval: int = 5,
) -> dict:
    """Poll until the post is published or fails."""
    start = time.time()
    while time.time() - start < max_wait:
        status = check_publish_status(access_token, publish_id)
        state = status.get("status", "UNKNOWN")

        if state in ("PUBLISH_COMPLETE", "SEND_TO_USER_INBOX"):
            print(f"[TIKTOK] Post complete! Status: {state}, ID: {status.get('publicaly_available_post_id', ['unknown'])}")
            return status
        elif state in ("FAILED", "PUBLISH_FAILED"):
            fail_reason = status.get("fail_reason", "Unknown")
            raise ValueError(f"Publish failed: {fail_reason}")

        print(f"[TIKTOK] Publish status: {state}, waiting...")
        time.sleep(poll_interval)

    raise TimeoutError(f"Publish did not complete within {max_wait}s (last status: {status})")


# ── Daily Post Counter ───────────────────────────────────────────────────────

def get_daily_post_count(history_file: Path | str | None = None) -> int:
    """Get number of posts made today."""
    if history_file is None:
        history_file = DATA_DIR / "post_history.json"
    elif isinstance(history_file, str):
        history_file = DATA_DIR / history_file if not Path(history_file).is_absolute() else Path(history_file)

    if not Path(history_file).exists():
        return 0

    try:
        raw = json.loads(Path(history_file).read_text(encoding="utf-8"))
    except Exception:
        return 0

    # Handle both {"posts": [...]} and bare [...] formats
    if isinstance(raw, dict):
        history = raw.get("posts", [])
    elif isinstance(raw, list):
        history = raw
    else:
        return 0

    today_start = int(time.time()) - (int(time.time()) % 86400)
    return sum(
        1 for entry in history
        if isinstance(entry, dict) and entry.get("posted_at", 0) >= today_start
    )


def can_post_today(history_file: Path | str | None = None) -> tuple[bool, int]:
    """Check if we're under the daily post limit. Returns (can_post, remaining)."""
    count = get_daily_post_count(history_file)
    remaining = max(0, DAILY_POST_LIMIT - count)
    return remaining > 0, remaining
