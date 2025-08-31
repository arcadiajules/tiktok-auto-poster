"""TikTok Worker — daemon thread that processes the posting queue.

Multi-account aware: one worker thread per account, each polling its own queue file.
Supports both fashion (slideshow) and niche (text overlay + audio) video types.
"""

import json
import os
import random
import threading
import time
from datetime import datetime
from pathlib import Path

import tiktok_api
import media
import content

DATA_DIR = Path(__file__).parent / "data"
LOG_PATH = DATA_DIR / "logs.txt"

MAX_ATTEMPTS = int(os.getenv("TIKTOK_MAX_ATTEMPTS", "3"))
POLL_SECONDS = int(os.getenv("TIKTOK_POLL_SECONDS", "2"))
MIN_SECONDS_BETWEEN_POSTS = int(os.getenv("TIKTOK_MIN_SECONDS_BETWEEN_POSTS", "600"))  # 10 min default
DAILY_POST_LIMIT = int(os.getenv("TIKTOK_DAILY_POST_LIMIT", "15"))

_WORKER_THREADS: dict[str, threading.Thread] = {}


def _ts() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(msg: str) -> None:
    line = f"[{_ts()}] {msg}"
    try:
        print(line)
    except UnicodeEncodeError:
        print(line.encode("ascii", "replace").decode("ascii"))
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def _load_json(path: Path, default):
    try:
        if not path.exists():
            return default
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log(f"[WORKER ERROR] failed reading {path}: {e}")
        return default


def _save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    tmp.replace(path)


def _normalize_queue_store(raw) -> dict:
    if isinstance(raw, dict):
        q = raw.get("queue", [])
        return {"queue": q if isinstance(q, list) else []}
    if isinstance(raw, list):
        return {"queue": raw}
    return {"queue": []}


# ── Account-aware path helpers ──────────────────────────────────────────────

ACCOUNTS_FILE = DATA_DIR / "accounts.json"


def _load_accounts() -> dict:
    if not ACCOUNTS_FILE.exists():
        return {"accounts": {}, "default_account": "arcadia"}
    try:
        return json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"accounts": {}, "default_account": "arcadia"}


def _get_account_config(account_id: str) -> dict:
    accounts = _load_accounts()
    accts = accounts.get("accounts", {})
    if account_id not in accts:
        # Fallback for legacy single-account mode
        return {
            "queue_file": "queue.json",
            "post_history_file": "post_history.json",
            "worker_state_file": "worker_state.json",
            "auth_file": "auth.json",
            "niche": "fashion",
        }
    return accts[account_id]


def _queue_path(account_id: str) -> Path:
    config = _get_account_config(account_id)
    return DATA_DIR / config["queue_file"]


def _history_path(account_id: str) -> Path:
    config = _get_account_config(account_id)
    return DATA_DIR / config["post_history_file"]


def _worker_state_path(account_id: str) -> Path:
    config = _get_account_config(account_id)
    return DATA_DIR / config["worker_state_file"]


def _auth_file(account_id: str) -> str:
    config = _get_account_config(account_id)
    return config["auth_file"]


# ── Queue I/O ───────────────────────────────────────────────────────────────

def _read_queue_store(account_id: str) -> dict:
    raw = _load_json(_queue_path(account_id), {"queue": []})
    return _normalize_queue_store(raw)


def _write_queue_store(store: dict, account_id: str) -> None:
    store = _normalize_queue_store(store)
    _save_json(_queue_path(account_id), store)


def _update_job_in_queue(queue: list[dict], job: dict) -> None:
    job_id = (job or {}).get("id")
    if not job_id:
        return
    for i, j in enumerate(queue):
        if isinstance(j, dict) and j.get("id") == job_id:
            queue[i] = job
            return


# ── Worker State ────────────────────────────────────────────────────────────

def _default_worker_state() -> dict:
    return {
        "last_post_ts": 0,
        "started_at": 0,
        "heartbeat": 0,
        "jobs_processed": 0,
        "jobs_failed": 0,
        "jobs_dropped": 0,
        "posts_today": 0,
        "today_date": "",
        "last_error": "",
        "last_error_ts": 0,
    }


def _load_worker_state(account_id: str) -> dict:
    s = _load_json(_worker_state_path(account_id), _default_worker_state())
    if not isinstance(s, dict):
        return _default_worker_state()
    for k, v in _default_worker_state().items():
        if k not in s:
            s[k] = v
    today = datetime.now().strftime("%Y-%m-%d")
    if s.get("today_date") != today:
        s["posts_today"] = 0
        s["today_date"] = today
    return s


def _save_worker_state(state: dict, account_id: str) -> None:
    if not isinstance(state, dict):
        state = _default_worker_state()
    for k, v in _default_worker_state().items():
        if k not in state:
            state[k] = v
    _save_json(_worker_state_path(account_id), state)


# ── Job Processing ──────────────────────────────────────────────────────────

def _job_is_ready(job: dict, now_ts: int) -> bool:
    nb = job.get("not_before")
    if nb is None:
        return True
    try:
        return int(nb) <= int(now_ts)
    except Exception:
        return True


def _claim_next_job(queue: list[dict]) -> tuple:
    now_ts = int(time.time())
    for i, job in enumerate(queue):
        if not isinstance(job, dict):
            continue
        status = job.get("status", "queued")
        if status in ("posted", "dropped"):
            continue
        if not _job_is_ready(job, now_ts):
            continue
        job["status"] = "processing"
        job["updated_at"] = now_ts
        return i, job
    return None, None


def _enforce_global_cooldown(state: dict) -> None:
    cd = int(MIN_SECONDS_BETWEEN_POSTS)
    if cd <= 0:
        return
    last_ts = int((state or {}).get("last_post_ts") or 0)
    now = int(time.time())
    wait = (last_ts + cd) - now
    if wait > 0:
        log(f"[WORKER] Cooldown active: sleeping {wait}s before next post")
        time.sleep(wait)


def _record_post(job: dict, post_id: str, account_id: str) -> None:
    """Write to post history (gold ledger)."""
    payload = (job or {}).get("payload") or {}
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (json.JSONDecodeError, TypeError):
            payload = {}
    rec = {
        "posted_at": int(time.time()),
        "job_id": (job or {}).get("id"),
        "tiktok_post_id": str(post_id),
        "title": payload.get("title"),
        "caption": payload.get("caption"),
        "link": payload.get("link") or payload.get("url"),
        "image_urls": payload.get("image_urls", []),
        "post_format": payload.get("post_format", "carousel"),
        "publish_id": payload.get("_publish_id", ""),
        "account_id": account_id,
        "job_type": payload.get("job_type", "fashion"),
        "niche": payload.get("niche", ""),
        "prompt_id": payload.get("prompt_id", ""),
    }

    store = _load_json(_history_path(account_id), {"posts": []})
    if not isinstance(store, dict):
        store = {"posts": []}
    posts = store.get("posts", [])
    if not isinstance(posts, list):
        posts = []
    posts.append(rec)

    MAX_POSTS = int(os.getenv("POST_HISTORY_MAX", "5000"))
    if len(posts) > MAX_POSTS:
        posts = posts[-MAX_POSTS:]

    store["posts"] = posts
    _save_json(_history_path(account_id), store)


def _process_niche_job(job: dict, account_id: str) -> str:
    """Process a niche video job (nostalgia/horror): bg image + text overlay + audio."""
    payload = job.get("payload") or {}
    overlay_text = payload.get("overlay_text", "")
    niche = payload.get("niche", "")
    bg_url = payload.get("background_url", "")
    bg_local = payload.get("background_local", "")
    audio_path = payload.get("audio_path", "")

    if not overlay_text:
        raise ValueError("No overlay_text in niche job payload")

    # Get valid token
    client_key = os.getenv("TIKTOK_CLIENT_KEY", "")
    client_secret = os.getenv("TIKTOK_CLIENT_SECRET", "")
    auth_file = _auth_file(account_id)
    access_token = tiktok_api.get_valid_token(client_key, client_secret, auth_file)

    # Check daily limit
    can_post, remaining = tiktok_api.can_post_today(_history_path(account_id))
    if not can_post:
        raise ValueError(f"Daily post limit reached ({DAILY_POST_LIMIT}/day).")

    caption = payload.get("caption", overlay_text)

    # Resolve background image
    bg_path = None
    try:
        if bg_url:
            bg_path = media.download_background_image(bg_url, niche)
        elif bg_local:
            bg_path = media.download_background_image(bg_local, niche)
    except Exception as e:
        log(f"[WORKER] Background download failed: {e}, using fallback")

    # Fallback: pick random local background or create solid black
    if not bg_path:
        import glob as _glob
        bg_dir = DATA_DIR / "niche_backgrounds" / niche
        local_bgs = _glob.glob(str(bg_dir / "*.jpg")) + _glob.glob(str(bg_dir / "*.png"))
        if local_bgs:
            chosen = random.choice(local_bgs)
            bg_path = media.download_background_image(Path(chosen).name, niche)
        else:
            # Create a solid dark background
            from PIL import Image as PILImage
            import io
            import tempfile
            canvas = PILImage.new("RGB", (1080, 1920), (15, 15, 15))
            buf = io.BytesIO()
            canvas.save(buf, format="JPEG", quality=90)
            fd, bg_path = tempfile.mkstemp(suffix=".jpg", prefix="niche_solid_", dir=str(DATA_DIR / "temp"))
            with os.fdopen(fd, "wb") as f:
                f.write(buf.getvalue())

    # Resolve audio
    if not audio_path or not os.path.exists(audio_path):
        audio_path = media.get_random_sound(niche)

    # Create niche video
    log(f"[WORKER] Creating niche video for '{account_id}': {overlay_text[:50]}...")
    video_path = None
    try:
        video_path = media.create_niche_video(
            background_path=bg_path,
            overlay_text=overlay_text,
            audio_path=audio_path,
            duration=15.0,
        )

        result = tiktok_api.create_video_post(
            access_token=access_token,
            video_path=video_path,
            caption=caption,
            privacy_level=payload.get("privacy_level", "PUBLIC_TO_EVERYONE"),
            disable_comment=payload.get("disable_comment", False),
            disable_duet=payload.get("disable_duet", False),
            disable_stitch=payload.get("disable_stitch", False),
        )
    finally:
        if bg_path:
            media.cleanup_temp_files([bg_path])
        if video_path:
            media.cleanup_temp_files([video_path])

    publish_id = result.get("publish_id", "unknown")

    # Poll for publish completion
    try:
        status = tiktok_api.wait_for_publish(access_token, publish_id, max_wait=90)
        post_ids = status.get("publicaly_available_post_id", [])
        post_id = post_ids[0] if post_ids else publish_id
    except (TimeoutError, ValueError) as e:
        log(f"[WORKER] Publish polling issue: {e} (publish_id={publish_id})")
        post_id = publish_id

    payload["_publish_id"] = publish_id
    return str(post_id)


def _process_fashion_job(job: dict, account_id: str) -> str:
    """Process a fashion/product TikTok posting job (slideshow). Returns post/publish ID."""
    payload = job.get("payload") or {}
    image_urls = payload.get("image_urls", [])
    caption = payload.get("caption", "")
    post_format = payload.get("post_format", "carousel")
    link = payload.get("link", "")

    if not image_urls:
        raise ValueError("No image URLs in job payload")

    # Get valid token
    client_key = os.getenv("TIKTOK_CLIENT_KEY", "")
    client_secret = os.getenv("TIKTOK_CLIENT_SECRET", "")
    auth_file = _auth_file(account_id)
    access_token = tiktok_api.get_valid_token(client_key, client_secret, auth_file)

    # Check daily limit
    can_post, remaining = tiktok_api.can_post_today(_history_path(account_id))
    if not can_post:
        raise ValueError(f"Daily post limit reached ({DAILY_POST_LIMIT}/day).")

    # If caption includes a link, append it
    if link and link not in caption:
        caption = f"{caption}\n\nShop: {link}"

    # Create slideshow video from product images and publish directly
    log(f"[WORKER] Creating slideshow video from {len(image_urls)} images (format={post_format})...")
    image_paths = media.prepare_images_for_post(image_urls, max_images=10)
    video_path = None
    try:
        video_path = media.create_slideshow_video(image_paths)
        result = tiktok_api.create_video_post(
            access_token=access_token,
            video_path=video_path,
            caption=caption,
            privacy_level=payload.get("privacy_level", "PUBLIC_TO_EVERYONE"),
            disable_comment=payload.get("disable_comment", False),
            disable_duet=payload.get("disable_duet", False),
            disable_stitch=payload.get("disable_stitch", False),
        )
    finally:
        media.cleanup_temp_files(image_paths)
        if video_path:
            media.cleanup_temp_files([video_path])

    publish_id = result.get("publish_id", "unknown")

    # Poll for publish completion
    try:
        status = tiktok_api.wait_for_publish(access_token, publish_id, max_wait=90)
        post_ids = status.get("publicaly_available_post_id", [])
        post_id = post_ids[0] if post_ids else publish_id
    except (TimeoutError, ValueError) as e:
        log(f"[WORKER] Publish polling issue: {e} (publish_id={publish_id})")
        post_id = publish_id

    payload["_publish_id"] = publish_id
    return str(post_id)


def _process_tiktok_job(job: dict, state: dict, account_id: str) -> str:
    """Route to correct job processor based on job_type."""
    payload = job.get("payload") or {}
    # Guard against payload stored as a JSON string instead of dict
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
            job["payload"] = payload
        except (json.JSONDecodeError, TypeError):
            raise ValueError(f"Job payload is a string and not valid JSON: {payload[:100]}")
    if not isinstance(payload, dict):
        raise ValueError(f"Job payload is not a dict: {type(payload)}")
    job_type = payload.get("job_type", "fashion")

    if job_type == "niche":
        return _process_niche_job(job, account_id)
    else:
        return _process_fashion_job(job, account_id)


# ── Main Worker Loop ────────────────────────────────────────────────────────

def worker_loop(account_id: str) -> None:
    try:
        _worker_loop_inner(account_id)
    except Exception as e:
        import traceback
        log(f"[TIKTOK WORKER:{account_id}] FATAL: {e}")
        traceback.print_exc()


def _worker_loop_inner(account_id: str) -> None:
    log(f"[TIKTOK WORKER:{account_id}] Started")

    state = _load_worker_state(account_id)
    state["started_at"] = int(time.time())
    state["heartbeat"] = int(time.time())
    _save_worker_state(state, account_id)

    _heartbeat_counter = 0

    while True:
        job = None
        _heartbeat_counter += 1
        if _heartbeat_counter >= 15:
            _heartbeat_counter = 0
            try:
                state["heartbeat"] = int(time.time())
                _save_worker_state(state, account_id)
            except Exception:
                pass

        try:
            store = _read_queue_store(account_id)
            queue = store.get("queue", [])

            idx, job = _claim_next_job(queue)
            if job is None:
                time.sleep(POLL_SECONDS)
                continue

            job_id = job.get("id")
            attempts = int(job.get("attempts", 0)) + 1
            job["attempts"] = attempts

            log(f"[TIKTOK WORKER:{account_id}] Processing job {job_id} attempt={attempts}")

            # Persist claim
            _update_job_in_queue(queue, job)
            store["queue"] = queue
            _write_queue_store(store, account_id)

            # Global cooldown
            _enforce_global_cooldown(state)

            # Process the job
            post_id = _process_tiktok_job(job, state, account_id)

            job["status"] = "posted"
            job["result"] = {"tiktok_post_id": post_id}
            job["updated_at"] = int(time.time())
            log(f"[TIKTOK WORKER:{account_id}] Posted job {job_id} post_id={post_id}")

            # Record to history
            try:
                _record_post(job, post_id, account_id)
            except Exception as e:
                log(f"[TIKTOK WORKER:{account_id} WARN] failed writing post history: {e}")

            # Update state
            state["last_post_ts"] = int(time.time())
            state["heartbeat"] = int(time.time())
            state["jobs_processed"] = int(state.get("jobs_processed", 0)) + 1
            state["posts_today"] = int(state.get("posts_today", 0)) + 1
            try:
                _save_worker_state(state, account_id)
            except Exception:
                pass

            # Persist final state
            store = _read_queue_store(account_id)
            queue = store.get("queue", [])
            _update_job_in_queue(queue, job)
            store["queue"] = queue
            _write_queue_store(store, account_id)

        except Exception as e:
            try:
                store = _read_queue_store(account_id)
                queue = store.get("queue", [])

                job_id = None
                if isinstance(job, dict):
                    job_id = job.get("id")

                if job_id:
                    for j in queue:
                        if not isinstance(j, dict):
                            continue
                        if j.get("id") == job_id:
                            attempts = int(j.get("attempts", 0))
                            now_ts = int(time.time())
                            backoff = min(60 * max(attempts, 1), 15 * 60) + random.randint(0, 30)
                            j["not_before"] = now_ts + backoff

                            if attempts >= MAX_ATTEMPTS:
                                j["status"] = "dropped"
                                j["error"] = str(e)
                                state["jobs_dropped"] = int(state.get("jobs_dropped", 0)) + 1
                                log(f"[TIKTOK WORKER:{account_id}] Job {job_id} dropped after {attempts} attempts. Error: {e}")
                            else:
                                j["status"] = "queued"
                                j["error"] = str(e)
                                state["jobs_failed"] = int(state.get("jobs_failed", 0)) + 1
                                log(f"[TIKTOK WORKER:{account_id} ERROR] {e} (retry in ~{backoff}s)")

                            state["last_error"] = str(e)[:500]
                            state["last_error_ts"] = int(time.time())
                            state["heartbeat"] = int(time.time())
                            try:
                                _save_worker_state(state, account_id)
                            except Exception:
                                pass

                            j["updated_at"] = now_ts
                            break

                    store["queue"] = queue
                    _write_queue_store(store, account_id)
                else:
                    log(f"[TIKTOK WORKER:{account_id} ERROR] {e}")
            except Exception as e2:
                log(f"[TIKTOK WORKER:{account_id} ERROR] exception in error handler: {e2} (original: {e})")

            time.sleep(POLL_SECONDS)


def start_worker(account_id: str = "arcadia") -> None:
    """Start the worker daemon thread for a specific account (idempotent)."""
    global _WORKER_THREADS
    existing = _WORKER_THREADS.get(account_id)
    if existing and existing.is_alive():
        return
    t = threading.Thread(
        target=worker_loop,
        args=(account_id,),
        daemon=True,
        name=f"tiktok-worker-{account_id}",
    )
    _WORKER_THREADS[account_id] = t
    t.start()
