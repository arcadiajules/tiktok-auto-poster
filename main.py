"""TikTok Automation Dashboard — FastAPI app.

Multi-account support: 3 TikTok accounts (arcadia/nostalgia/horror),
each with independent auth, queues, workers, and auto-workers.
Can run independently or mounted on arcadia at /tiktok.
"""

import os
import sys
import json
import time
import uuid
import secrets
import threading
import urllib.parse
from pathlib import Path

import requests as http_requests
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

# ── Paths ────────────────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"

DATA_DIR.mkdir(parents=True, exist_ok=True)
TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
STATIC_DIR.mkdir(parents=True, exist_ok=True)

# Add arcadia_web to sys.path so we can import amazon.py, generic_scraper.py
_ARCADIA_CODE = os.path.normpath(os.path.join(BASE_DIR, "..", "..", "arcadia_web", "arcadia_web"))
if _ARCADIA_CODE not in sys.path:
    sys.path.insert(0, _ARCADIA_CODE)

# ── Config ───────────────────────────────────────────────────────────────────
BASE_PATH = os.getenv("TIKTOK_BASE_PATH", "")  # e.g. "/tiktok" when mounted

TIKTOK_CLIENT_KEY = os.getenv("TIKTOK_CLIENT_KEY", "")
TIKTOK_CLIENT_SECRET = os.getenv("TIKTOK_CLIENT_SECRET", "")
TIKTOK_REDIRECT_URI = os.getenv("TIKTOK_REDIRECT_URI", "https://arcadiatrends.online/tiktok/callback")
SESSION_SECRET = os.getenv("TIKTOK_SESSION_SECRET", "tiktok-dev-session-secret-change-me")

DAILY_POST_LIMIT = int(os.getenv("TIKTOK_DAILY_POST_LIMIT", "15"))

# TikTok API endpoints
TIKTOK_AUTH_BASE = "https://www.tiktok.com/v2/auth/authorize/"
TIKTOK_API_BASE = "https://open.tiktokapis.com"

# ── App Init ─────────────────────────────────────────────────────────────────
app = FastAPI(title="Arcadia Trends")
app.add_middleware(SessionMiddleware, secret_key=SESSION_SECRET, max_age=30 * 86400)

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.globals["B"] = BASE_PATH

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="tiktok_static")


# ── Multi-Account System ────────────────────────────────────────────────────

ACCOUNTS_FILE = DATA_DIR / "accounts.json"


def _load_accounts() -> dict:
    """Load account registry from accounts.json."""
    if not ACCOUNTS_FILE.exists():
        return {"accounts": {}, "default_account": "arcadia"}
    try:
        return json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"accounts": {}, "default_account": "arcadia"}


def _get_account_config(account_id: str) -> dict:
    """Get config for a specific account."""
    accounts = _load_accounts()
    accts = accounts.get("accounts", {})
    if account_id not in accts:
        raise ValueError(f"Unknown account: {account_id}")
    return accts[account_id]


def _get_all_account_ids() -> list[str]:
    """Get all account IDs."""
    return list(_load_accounts().get("accounts", {}).keys())


def _get_default_account() -> str:
    return _load_accounts().get("default_account", "arcadia")


# ── Per-Account In-Memory Auth States ───────────────────────────────────────

AUTH_STATES: dict[str, dict] = {}


def _default_auth_state() -> dict:
    return {
        "access_token": "",
        "refresh_token": "",
        "open_id": "",
        "authenticated": False,
        "token_obtained_at": 0,
        "expires_in": 86400,
        "username": "",
    }


def _init_auth_states():
    """Initialize auth states for all accounts from disk."""
    for acct_id in _get_all_account_ids():
        AUTH_STATES[acct_id] = _default_auth_state()
        try:
            config = _get_account_config(acct_id)
            auth_file = DATA_DIR / config["auth_file"]
            if auth_file.exists():
                saved = json.loads(auth_file.read_text(encoding="utf-8"))
                if saved.get("access_token"):
                    state = AUTH_STATES[acct_id]
                    state["access_token"] = saved["access_token"]
                    state["refresh_token"] = saved.get("refresh_token", "")
                    state["open_id"] = saved.get("open_id", "")
                    state["token_obtained_at"] = saved.get("token_obtained_at", 0)
                    state["expires_in"] = saved.get("expires_in", 86400)
                    state["authenticated"] = True
                    print(f"[TIKTOK] Loaded token for account '{acct_id}' from {auth_file}")

                    # Check expiry
                    age = time.time() - state["token_obtained_at"]
                    if age > state["expires_in"]:
                        print(f"[TIKTOK] Token expired for '{acct_id}' ({age:.0f}s old)")
                        if saved.get("refresh_token"):
                            print(f"[TIKTOK] Will auto-refresh '{acct_id}' on first request")
                        else:
                            state["authenticated"] = False
                            print(f"[TIKTOK] No refresh token for '{acct_id}' — must re-auth")
        except Exception as e:
            print(f"[TIKTOK] Failed to load auth for '{acct_id}': {e}")


def _migrate_legacy_auth():
    """Migrate legacy auth.json/queue.json to arcadia account files on first run."""
    legacy_auth = DATA_DIR / "auth.json"
    new_auth = DATA_DIR / "auth_arcadia.json"
    if legacy_auth.exists() and not new_auth.exists():
        import shutil
        shutil.copy2(str(legacy_auth), str(new_auth))
        print(f"[TIKTOK] Migrated auth.json -> auth_arcadia.json")

    legacy_queue = DATA_DIR / "queue.json"
    new_queue = DATA_DIR / "queue_arcadia.json"
    if legacy_queue.exists() and not new_queue.exists():
        import shutil
        shutil.copy2(str(legacy_queue), str(new_queue))
        print(f"[TIKTOK] Migrated queue.json -> queue_arcadia.json")

    legacy_history = DATA_DIR / "post_history.json"
    new_history = DATA_DIR / "post_history_arcadia.json"
    if legacy_history.exists() and not new_history.exists():
        import shutil
        shutil.copy2(str(legacy_history), str(new_history))
        print(f"[TIKTOK] Migrated post_history.json -> post_history_arcadia.json")

    legacy_state = DATA_DIR / "worker_state.json"
    new_state = DATA_DIR / "worker_state_arcadia.json"
    if legacy_state.exists() and not new_state.exists():
        import shutil
        shutil.copy2(str(legacy_state), str(new_state))
        print(f"[TIKTOK] Migrated worker_state.json -> worker_state_arcadia.json")


# Run migration and init on import
_migrate_legacy_auth()
_init_auth_states()


def _save_auth(account_id: str):
    """Persist AUTH_STATES[account_id] to disk."""
    state = AUTH_STATES.get(account_id, {})
    config = _get_account_config(account_id)
    auth_file = DATA_DIR / config["auth_file"]
    save_data = {
        "access_token": state.get("access_token", ""),
        "refresh_token": state.get("refresh_token", ""),
        "open_id": state.get("open_id", ""),
        "token_obtained_at": state.get("token_obtained_at", 0),
        "expires_in": state.get("expires_in", 86400),
    }
    auth_file.write_text(json.dumps(save_data, indent=2), encoding="utf-8")


def _get_valid_token(account_id: str) -> str:
    """Get a valid access token for an account, auto-refreshing if needed."""
    state = AUTH_STATES.get(account_id, {})
    token = state.get("access_token", "")
    if not token:
        return ""

    age = time.time() - state.get("token_obtained_at", 0)
    if age > state.get("expires_in", 86400) - 300:
        refresh = state.get("refresh_token", "")
        if refresh:
            try:
                _refresh_token(account_id)
                return AUTH_STATES[account_id]["access_token"]
            except Exception as e:
                print(f"[TIKTOK] Token refresh failed for '{account_id}': {e}")
                return ""
        return ""

    return token


def _refresh_token(account_id: str):
    """Refresh the TikTok access token for an account."""
    state = AUTH_STATES[account_id]
    resp = http_requests.post(
        f"{TIKTOK_API_BASE}/v2/oauth/token/",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data={
            "client_key": TIKTOK_CLIENT_KEY,
            "client_secret": TIKTOK_CLIENT_SECRET,
            "grant_type": "refresh_token",
            "refresh_token": state["refresh_token"],
        },
        timeout=30,
    )
    payload = resp.json()

    if "access_token" not in payload:
        raise ValueError(f"Refresh failed for '{account_id}': {payload}")

    state["access_token"] = payload["access_token"]
    state["refresh_token"] = payload.get("refresh_token", state["refresh_token"])
    state["token_obtained_at"] = int(time.time())
    state["expires_in"] = payload.get("expires_in", 86400)
    state["open_id"] = payload.get("open_id", state["open_id"])
    state["authenticated"] = True
    _save_auth(account_id)
    print(f"[TIKTOK] Token refreshed for '{account_id}'")


# ── Queue helpers (account-aware) ───────────────────────────────────────────

def _queue_file(account_id: str) -> Path:
    config = _get_account_config(account_id)
    return DATA_DIR / config["queue_file"]


def _history_file(account_id: str) -> Path:
    config = _get_account_config(account_id)
    return DATA_DIR / config["post_history_file"]


def _worker_state_file(account_id: str) -> Path:
    config = _get_account_config(account_id)
    return DATA_DIR / config["worker_state_file"]


def _read_queue(account_id: str) -> list[dict]:
    qf = _queue_file(account_id)
    if not qf.exists():
        return []
    try:
        raw = json.loads(qf.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return raw.get("queue", [])
        if isinstance(raw, list):
            return raw
    except Exception:
        pass
    return []


def _write_queue(queue: list[dict], account_id: str):
    qf = _queue_file(account_id)
    qf.write_text(
        json.dumps({"queue": queue}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


def _read_post_history(account_id: str) -> list[dict]:
    hf = _history_file(account_id)
    if not hf.exists():
        return []
    try:
        raw = json.loads(hf.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return raw.get("posts", [])
    except Exception:
        pass
    return []


# ── Worker startup (one per account) ────────────────────────────────────────
_TIKTOK_CODE_DIR = str(BASE_DIR)
if _TIKTOK_CODE_DIR not in sys.path:
    sys.path.insert(0, _TIKTOK_CODE_DIR)

# Use importlib to explicitly load tiktok's worker module from the correct path
import importlib.util as _ilu2
_wmod = None
try:
    _wspec = _ilu2.spec_from_file_location("tiktok_worker", str(BASE_DIR / "worker.py"))
    _wmod = _ilu2.module_from_spec(_wspec)
    _wspec.loader.exec_module(_wmod)
except Exception as e:
    print(f"[TIKTOK] Worker module failed to load: {e}")
    import traceback
    traceback.print_exc()

# Start one worker per account
if _wmod:
    for _acct_id in _get_all_account_ids():
        try:
            _wmod.start_worker(account_id=_acct_id)
            print(f"[TIKTOK] Worker daemon started for account: {_acct_id}")
        except Exception as e:
            print(f"[TIKTOK] Worker failed to start for '{_acct_id}': {e}")
            import traceback
            traceback.print_exc()


# ── Routes: Landing & Dashboard ──────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def landing(request: Request):
    return templates.TemplateResponse("landing.html", {"request": request})


@app.get("/terms", response_class=HTMLResponse)
async def terms(request: Request):
    return templates.TemplateResponse("terms.html", {"request": request})


@app.get("/privacy", response_class=HTMLResponse)
async def privacy(request: Request):
    return templates.TemplateResponse("privacy.html", {"request": request})


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request):
    account_id = request.query_params.get("account", _get_default_account())
    if account_id not in AUTH_STATES:
        account_id = _get_default_account()

    state = AUTH_STATES.get(account_id, _default_auth_state())
    token = _get_valid_token(account_id)
    is_valid = bool(token)

    token_age = time.time() - state.get("token_obtained_at", 0)
    expires_in = state.get("expires_in", 86400)
    token_remaining = max(0, expires_in - token_age)
    hours_remaining = token_remaining / 3600

    queue = _read_queue(account_id)
    queued = sum(1 for j in queue if j.get("status") == "queued")
    processing = sum(1 for j in queue if j.get("status") == "processing")
    posted = sum(1 for j in queue if j.get("status") == "posted")
    failed = sum(1 for j in queue if j.get("status") in ("dropped",))

    history = _read_post_history(account_id)
    today_start = int(time.time()) - (int(time.time()) % 86400)
    posts_today = sum(1 for p in history if p.get("posted_at", 0) >= today_start)

    config = _get_account_config(account_id)

    return templates.TemplateResponse("dashboard.html", {
        "request": request,
        "authenticated": state.get("authenticated", False) and is_valid,
        "has_client_key": bool(TIKTOK_CLIENT_KEY),
        "username": state.get("username", ""),
        "open_id": state.get("open_id", ""),
        "token_hours_remaining": f"{hours_remaining:.1f}",
        "queued": queued,
        "processing": processing,
        "posted": posted,
        "failed": failed,
        "posts_today": posts_today,
        "daily_limit": DAILY_POST_LIMIT,
        "current_account": account_id,
        "account_niche": config.get("niche", "fashion"),
    })


# ── Routes: OAuth (account-aware) ──────────────────────────────────────────

@app.get("/login")
async def login(request: Request):
    if not TIKTOK_CLIENT_KEY:
        return JSONResponse({"error": "TIKTOK_CLIENT_KEY not set"}, status_code=400)

    account_id = request.query_params.get("account", _get_default_account())
    if account_id not in _get_all_account_ids():
        account_id = _get_default_account()

    state = secrets.token_urlsafe(16)
    request.session["oauth_state"] = state
    request.session["oauth_account"] = account_id

    params = {
        "client_key": TIKTOK_CLIENT_KEY,
        "response_type": "code",
        "scope": "user.info.basic,video.publish,video.upload",
        "redirect_uri": TIKTOK_REDIRECT_URI,
        "state": state,
    }
    url = TIKTOK_AUTH_BASE + "?" + urllib.parse.urlencode(params)
    return RedirectResponse(url, status_code=302)


@app.get("/callback")
async def oauth_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    if error:
        return JSONResponse({"error": f"OAuth error: {error}"}, status_code=400)
    if not code:
        return JSONResponse({"error": "Missing authorization code"}, status_code=400)

    account_id = request.session.get("oauth_account", _get_default_account())
    if account_id not in AUTH_STATES:
        account_id = _get_default_account()

    # Exchange code for tokens
    try:
        resp = http_requests.post(
            f"{TIKTOK_API_BASE}/v2/oauth/token/",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data={
                "client_key": TIKTOK_CLIENT_KEY,
                "client_secret": TIKTOK_CLIENT_SECRET,
                "code": code,
                "grant_type": "authorization_code",
                "redirect_uri": TIKTOK_REDIRECT_URI,
            },
            timeout=30,
        )
        payload = resp.json()
    except Exception as e:
        return JSONResponse({"error": f"Token exchange failed: {e}"}, status_code=500)

    access_token = payload.get("access_token")
    if not access_token:
        return JSONResponse(
            {"error": "Token exchange failed", "details": payload},
            status_code=400,
        )

    auth_state = AUTH_STATES[account_id]
    auth_state["access_token"] = access_token
    auth_state["refresh_token"] = payload.get("refresh_token", "")
    auth_state["open_id"] = payload.get("open_id", "")
    auth_state["expires_in"] = payload.get("expires_in", 86400)
    auth_state["token_obtained_at"] = int(time.time())
    auth_state["authenticated"] = True

    # Try to get username
    try:
        user_resp = http_requests.get(
            f"{TIKTOK_API_BASE}/v2/user/info/",
            headers={"Authorization": f"Bearer {access_token}"},
            params={"fields": "display_name,avatar_url"},
            timeout=10,
        )
        user_data = user_resp.json()
        if user_data.get("data", {}).get("user"):
            auth_state["username"] = user_data["data"]["user"].get("display_name", "")
    except Exception:
        pass

    _save_auth(account_id)
    redirect = f"{BASE_PATH}/dashboard?account={account_id}" if BASE_PATH else f"/dashboard?account={account_id}"
    print(f"[TIKTOK] OAuth complete for '{account_id}'. Token saved. Redirecting to {redirect}")
    return RedirectResponse(redirect, status_code=302)


# ── API: Auth Status ─────────────────────────────────────────────────────────

@app.get("/api/auth-status")
async def api_auth_status(account: str = ""):
    account_id = account or _get_default_account()
    if account_id not in AUTH_STATES:
        account_id = _get_default_account()

    state = AUTH_STATES.get(account_id, _default_auth_state())
    token = _get_valid_token(account_id)
    token_age = time.time() - state.get("token_obtained_at", 0)
    expires_in = state.get("expires_in", 86400)
    remaining = max(0, expires_in - token_age)

    return {
        "authenticated": state.get("authenticated", False) and bool(token),
        "username": state.get("username", ""),
        "open_id": state.get("open_id", ""),
        "token_hours_remaining": f"{remaining / 3600:.1f}",
        "has_refresh_token": bool(state.get("refresh_token")),
        "account": account_id,
    }


@app.post("/api/refresh-token")
async def api_refresh_token(request: Request):
    body = await request.json()
    account_id = body.get("account", _get_default_account())
    try:
        _refresh_token(account_id)
        return {"success": True, "message": f"Token refreshed for {account_id}"}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=400)


# ── API: Accounts ────────────────────────────────────────────────────────────

@app.get("/api/accounts")
async def api_accounts():
    """Return all accounts with auth status."""
    accounts_data = _load_accounts()
    result = {}
    for acct_id, config in accounts_data.get("accounts", {}).items():
        state = AUTH_STATES.get(acct_id, _default_auth_state())
        token = _get_valid_token(acct_id)
        result[acct_id] = {
            "display_name": config.get("display_name", acct_id),
            "niche": config.get("niche", "fashion"),
            "authenticated": state.get("authenticated", False) and bool(token),
            "username": state.get("username", ""),
            "spacing_minutes": config.get("spacing_minutes", 90),
        }
    return {
        "accounts": result,
        "default_account": accounts_data.get("default_account", "arcadia"),
    }


@app.post("/api/accounts/add")
async def api_add_account(request: Request):
    """Add a new account to accounts.json."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON"}, status_code=400)

    account_id = (body.get("account_id") or "").strip().lower()
    display_name = (body.get("display_name") or "").strip()
    niche = (body.get("niche") or "fashion").strip().lower()
    tiktok_username = (body.get("tiktok_username") or "").strip()

    if not account_id:
        return JSONResponse({"error": "account_id is required"}, status_code=400)
    if not account_id.isalnum():
        return JSONResponse({"error": "account_id must be alphanumeric (letters and numbers only)"}, status_code=400)
    if not display_name:
        return JSONResponse({"error": "display_name is required"}, status_code=400)
    if niche not in ("fashion", "horror", "nostalgia", "niche"):
        return JSONResponse({"error": "niche must be fashion, horror, nostalgia, or niche"}, status_code=400)

    accounts_data = _load_accounts()
    if account_id in accounts_data.get("accounts", {}):
        return JSONResponse({"error": f"Account '{account_id}' already exists"}, status_code=409)

    # Build account config with dedicated files
    new_config = {
        "display_name": display_name,
        "niche": niche,
        "auth_file": f"auth_{account_id}.json",
        "queue_file": f"queue_{account_id}.json",
        "post_history_file": f"post_history_{account_id}.json",
        "worker_state_file": f"worker_state_{account_id}.json",
        "spacing_minutes": 90 if niche == "fashion" else 60,
    }
    if tiktok_username:
        new_config["tiktok_username"] = tiktok_username

    # Write to accounts.json
    if "accounts" not in accounts_data:
        accounts_data["accounts"] = {}
    accounts_data["accounts"][account_id] = new_config
    ACCOUNTS_FILE.write_text(json.dumps(accounts_data, indent=2), encoding="utf-8")

    # Initialize in-memory auth state
    AUTH_STATES[account_id] = _default_auth_state()

    return {"ok": True, "account_id": account_id, "config": new_config}


# ── API: Preview & Ingest ────────────────────────────────────────────────────

@app.get("/api/preview-link")
async def preview_link(url: str = ""):
    """Preview product data from a URL before posting."""
    if not url:
        return JSONResponse({"error": "URL is required"}, status_code=400)

    try:
        from generic_scraper import detect_platform, scrape_product_page
        from amazon import (
            ingest_amazon_link, clean_title, extract_product_attributes,
            _extract_image_gallery, _fetch_html, _extract_asin, _normalize_amazon_image_url,
        )
    except ImportError as e:
        return JSONResponse({"error": f"Missing dependency: {e}"}, status_code=500)

    platform = detect_platform(url)
    result = {"url": url, "platform": platform}

    try:
        if platform == "amazon":
            data = ingest_amazon_link(url)
            result["title"] = clean_title(data.get("title", ""))
            result["image_url"] = data.get("image_url", "")
            result["asin"] = data.get("asin", "")
            result["link"] = data.get("affiliate_link", url)
            attrs = extract_product_attributes(data.get("title", ""))
            result["product_type"] = attrs.get("type", "")
            result["style"] = attrs.get("style", "")
            result["occasion"] = attrs.get("occasion", "")

            gallery = []
            try:
                asin = data.get("asin", "")
                if asin:
                    dp_url = f"https://www.amazon.com/dp/{asin}"
                    html = _fetch_html(dp_url)
                    gallery = _extract_image_gallery(html or "")
                    gallery = [_normalize_amazon_image_url(u) for u in gallery if u]
            except Exception:
                pass
            if not gallery:
                gallery = [data.get("image_url", "")]
            result["gallery_images"] = gallery
        else:
            data = scrape_product_page(url)
            result["title"] = data.get("title", "")
            result["image_url"] = data.get("image_url", "")
            result["link"] = url
            result["gallery_images"] = [data.get("image_url", "")]
            result["product_type"] = ""

        from content import build_caption
        result["caption_preview"] = build_caption(
            title=result.get("title", ""),
            product_type=result.get("product_type", ""),
            style=result.get("style", ""),
            occasion=result.get("occasion", ""),
        )

    except Exception as e:
        result["error"] = str(e)

    return result


def _ingest_single_url(
    url: str,
    account_id: str = "",
    post_format: str = "carousel",
    custom_caption: str = "",
    category_hint: str = "",
    auto_worker: bool = False,
    not_before: int | None = None,
    privacy_level: str = "SELF_ONLY",
    disable_comment: bool = True,
    disable_duet: bool = True,
    disable_stitch: bool = True,
) -> dict:
    """Ingest a single product URL into an account's TikTok queue."""
    if not account_id:
        account_id = _get_default_account()

    try:
        from generic_scraper import detect_platform, scrape_product_page
        from amazon import (
            ingest_amazon_link, clean_title, extract_product_attributes,
            _extract_image_gallery, _fetch_html, _normalize_amazon_image_url,
        )
    except ImportError as e:
        return {"ok": False, "error": f"Missing dependency: {e}"}

    platform = detect_platform(url)

    # Dedup check
    queue = _read_queue(account_id)
    history = _read_post_history(account_id)
    for j in queue:
        if j.get("status") in ("queued", "processing"):
            p = j.get("payload", {})
            if p.get("source_url") == url:
                return {"ok": False, "error": "Already in queue", "deduped": True}
    for p in history[-100:]:
        src = p.get("link", "") or p.get("source_url", "")
        if src == url:
            return {"ok": False, "error": "Already posted recently", "deduped": True}

    try:
        if platform == "amazon":
            data = ingest_amazon_link(url)
            title = clean_title(data.get("title", ""))
            image_url = data.get("image_url", "")
            link = data.get("affiliate_link", url)
            attrs = extract_product_attributes(data.get("title", ""))
            asin = data.get("asin", "")

            if asin:
                for j in queue:
                    if j.get("status") in ("queued", "processing"):
                        if j.get("payload", {}).get("asin") == asin:
                            return {"ok": False, "error": "ASIN already in queue", "deduped": True}

            gallery = []
            try:
                if asin:
                    dp_url = f"https://www.amazon.com/dp/{asin}"
                    html = _fetch_html(dp_url)
                    gallery = _extract_image_gallery(html or "")
                    gallery = [_normalize_amazon_image_url(u) for u in gallery if u]
            except Exception:
                pass
            if not gallery:
                gallery = [image_url] if image_url else []
        else:
            data = scrape_product_page(url)
            title = data.get("title", "")
            image_url = data.get("image_url", "")
            link = url
            gallery = [image_url] if image_url else []
            attrs = {}
            asin = ""

        if not gallery or not any(gallery):
            return {"ok": False, "error": "No images found for this URL"}

        if custom_caption:
            caption = custom_caption
        else:
            from content import caption_for_amazon, build_caption
            if platform == "amazon":
                caption = caption_for_amazon(data.get("title", ""), attrs)
            else:
                caption = build_caption(title=title)

    except Exception as e:
        return {"ok": False, "error": f"Failed to process URL: {e}"}

    if post_format == "carousel" and len(gallery) < 2:
        if len(gallery) == 1:
            post_format = "single"

    product_type = category_hint or attrs.get("type", "") if platform == "amazon" else ""

    job = {
        "id": str(uuid.uuid4()),
        "type": "tiktok_post",
        "status": "queued",
        "attempts": 0,
        "payload": {
            "title": title,
            "caption": caption,
            "link": link,
            "image_urls": gallery,
            "post_format": post_format,
            "source_url": url,
            "platform": platform,
            "asin": asin,
            "product_type": product_type,
            "auto_worker": auto_worker,
            "account_id": account_id,
            "job_type": "fashion",
            "privacy_level": privacy_level,
            "disable_comment": disable_comment,
            "disable_duet": disable_duet,
            "disable_stitch": disable_stitch,
        },
        "created_at": int(time.time()),
        "updated_at": int(time.time()),
        "error": "",
        "result": {},
    }

    if not_before is not None:
        job["not_before"] = not_before

    queue = _read_queue(account_id)
    queue.append(job)
    _write_queue(queue, account_id)

    print(f"[TIKTOK] Queued job {job['id']} account={account_id} format={post_format} images={len(gallery)} title={title[:50]}")

    return {
        "ok": True,
        "job_id": job["id"],
        "post_format": post_format,
        "image_count": len(gallery),
        "caption_preview": caption[:200],
        "title": title,
        "image_url": gallery[0] if gallery else "",
        "product_type": product_type,
    }


@app.post("/api/create-niche-post")
async def create_niche_post(request: Request):
    """Create a niche-style video post (text overlay + background + audio) and queue it."""
    body = await request.json()
    overlay_text = body.get("overlay_text", "").strip()
    caption = body.get("caption", "").strip()
    background = body.get("background", "random")
    sound = body.get("sound", "random")
    account_id = body.get("account", _get_default_account())
    privacy_level = body.get("privacy_level", "SELF_ONLY")
    disable_comment = body.get("disable_comment", True)
    disable_duet = body.get("disable_duet", True)
    disable_stitch = body.get("disable_stitch", True)

    if not overlay_text:
        return JSONResponse({"error": "Overlay text is required"}, status_code=400)
    if not caption:
        return JSONResponse({"error": "Caption is required"}, status_code=400)

    token = _get_valid_token(account_id)
    if not token:
        return JSONResponse({"error": "Not authenticated with TikTok"}, status_code=401)

    # Resolve background/sound — "random" means let the worker pick
    bg_local = "" if background == "random" else background
    audio_path = ""
    if sound != "random":
        import media as _media
        sound_full = str(Path(_media.SOUNDS_DIR) / "horror" / sound)
        if Path(sound_full).exists():
            audio_path = sound_full

    job = {
        "id": str(uuid.uuid4()),
        "type": "tiktok_post",
        "status": "queued",
        "attempts": 0,
        "payload": {
            "title": overlay_text[:80],
            "caption": caption,
            "overlay_text": overlay_text,
            "niche": "horror",
            "background_local": bg_local,
            "audio_path": audio_path,
            "post_format": "video",
            "job_type": "niche",
            "account_id": account_id,
            "auto_worker": False,
            "privacy_level": privacy_level,
            "disable_comment": disable_comment,
            "disable_duet": disable_duet,
            "disable_stitch": disable_stitch,
        },
        "created_at": int(time.time()),
        "updated_at": int(time.time()),
        "error": "",
        "result": {},
    }

    queue = _read_queue(account_id)
    queue.append(job)
    _write_queue(queue, account_id)

    print(f"[TIKTOK] Queued niche post {job['id']} account={account_id} text={overlay_text[:50]}")

    return {"ok": True, "job_id": job["id"]}


@app.post("/api/ingest-link")
async def ingest_link(request: Request):
    """Submit a URL for TikTok posting."""
    body = await request.json()
    url = body.get("url", "").strip()
    post_format = body.get("post_format", "carousel")
    custom_caption = body.get("caption", "")
    account_id = body.get("account", _get_default_account())
    privacy_level = body.get("privacy_level", "SELF_ONLY")
    disable_comment = body.get("disable_comment", True)
    disable_duet = body.get("disable_duet", True)
    disable_stitch = body.get("disable_stitch", True)

    if not url:
        return JSONResponse({"error": "URL is required"}, status_code=400)

    token = _get_valid_token(account_id)
    if not token:
        return JSONResponse({"error": "Not authenticated with TikTok"}, status_code=401)

    result = _ingest_single_url(
        url, account_id=account_id, post_format=post_format, custom_caption=custom_caption,
        privacy_level=privacy_level, disable_comment=disable_comment,
        disable_duet=disable_duet, disable_stitch=disable_stitch,
    )

    if not result.get("ok"):
        return JSONResponse({"error": result.get("error", "Ingest failed")}, status_code=400)

    return {
        "ok": True,
        "job_id": result["job_id"],
        "post_format": result["post_format"],
        "image_count": result["image_count"],
        "caption_preview": result["caption_preview"],
    }


# ── API: Worker Stats & History (account-aware) ─────────────────────────────

@app.get("/api/worker-stats")
async def worker_stats(account: str = ""):
    account_id = account or _get_default_account()
    if account_id not in _get_all_account_ids():
        account_id = _get_default_account()

    queue = _read_queue(account_id)
    queued = sum(1 for j in queue if j.get("status") == "queued")
    processing = sum(1 for j in queue if j.get("status") == "processing")
    posted = sum(1 for j in queue if j.get("status") == "posted")
    dropped = sum(1 for j in queue if j.get("status") == "dropped")

    state_file = _worker_state_file(account_id)
    state = {}
    if state_file.exists():
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
        except Exception:
            pass

    heartbeat = state.get("heartbeat", 0)
    alive = (time.time() - heartbeat) < 60 if heartbeat else False

    history = _read_post_history(account_id)
    today_start = int(time.time()) - (int(time.time()) % 86400)
    posts_today = sum(1 for p in history if p.get("posted_at", 0) >= today_start)

    return {
        "queue": {"queued": queued, "processing": processing, "posted": posted, "dropped": dropped},
        "worker": {
            "alive": alive,
            "heartbeat": heartbeat,
            "jobs_processed": state.get("jobs_processed", 0),
            "jobs_failed": state.get("jobs_failed", 0),
            "jobs_dropped": state.get("jobs_dropped", 0),
            "last_error": state.get("last_error", ""),
            "last_error_ts": state.get("last_error_ts", 0),
        },
        "daily": {
            "posts_today": posts_today,
            "daily_limit": DAILY_POST_LIMIT,
            "remaining": max(0, DAILY_POST_LIMIT - posts_today),
        },
        "account": account_id,
    }


@app.get("/api/recent-posts")
async def recent_posts(limit: int = 10, account: str = ""):
    account_id = account or _get_default_account()
    history = _read_post_history(account_id)
    recent = sorted(history, key=lambda p: p.get("posted_at", 0), reverse=True)[:limit]
    return {"posts": recent, "account": account_id}


# ── API: Queue Management (account-aware) ───────────────────────────────────

@app.get("/api/queue")
async def get_queue(account: str = ""):
    account_id = account or _get_default_account()
    queue = _read_queue(account_id)
    return {"jobs": queue[-50:], "account": account_id}


@app.delete("/api/queue/{job_id}")
async def cancel_job(job_id: str, account: str = ""):
    account_id = account or _get_default_account()
    queue = _read_queue(account_id)
    for job in queue:
        if job.get("id") == job_id and job.get("status") in ("queued",):
            job["status"] = "dropped"
            job["error"] = "Cancelled by user"
            job["updated_at"] = int(time.time())
            _write_queue(queue, account_id)
            return {"ok": True, "message": f"Job {job_id} cancelled"}
    return JSONResponse({"error": "Job not found or not cancellable"}, status_code=404)


# ── Auto-Worker: Per-Account State + Daemon ─────────────────────────────────

# Import discovery from arcadia_web (already on sys.path)
try:
    from discovery import discover_products, CATEGORY_SEARCHES
except ImportError:
    def discover_products(**kwargs):
        return {}
    CATEGORY_SEARCHES = {}
    print("[TIKTOK] WARNING: discovery.py not found — fashion auto-worker disabled")

AUTO_WORKER_STATES: dict[str, dict] = {}

for _acct_id in _get_all_account_ids():
    _config = _get_account_config(_acct_id)
    AUTO_WORKER_STATES[_acct_id] = {
        "running": False,
        "thread": None,
        "spacing_minutes": _config.get("spacing_minutes", 90),
        "categories": list(CATEGORY_SEARCHES.keys()) if CATEGORY_SEARCHES else [],
        "target_queued": 3,
        "last_discovery_ts": 0,
        "started_at": None,
        "total_discovered": 0,
        "total_queued": 0,
        "total_failed": 0,
        "discovery_log": [],
    }


def _auto_state_file(account_id: str) -> Path:
    return DATA_DIR / f"auto_worker_state_{account_id}.json"


def _load_auto_worker_state(account_id: str):
    """Load persistent auto-worker state from disk."""
    path = _auto_state_file(account_id)
    if not path.exists():
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return
        state = AUTO_WORKER_STATES.get(account_id, {})
        for key in ("spacing_minutes", "categories", "target_queued",
                    "last_discovery_ts", "total_discovered", "total_queued",
                    "total_failed", "discovery_log"):
            if key in data:
                state[key] = data[key]
    except Exception as e:
        print(f"[TIKTOK] Failed to load auto-worker state for '{account_id}': {e}")


def _save_auto_worker_state(account_id: str):
    """Save persistent auto-worker state to disk."""
    state = AUTO_WORKER_STATES.get(account_id, {})
    save_data = {k: v for k, v in state.items() if k != "thread"}
    _auto_state_file(account_id).write_text(
        json.dumps(save_data, indent=2, ensure_ascii=False), encoding="utf-8"
    )


def _add_auto_log(account_id: str, msg: str):
    """Add a timestamped entry to the discovery log (keep last 50)."""
    state = AUTO_WORKER_STATES.get(account_id, {})
    log = state.get("discovery_log", [])
    log.append({"ts": int(time.time()), "msg": msg})
    if len(log) > 50:
        log = log[-50:]
    state["discovery_log"] = log


def _count_auto_worker_queued(account_id: str) -> int:
    """Count how many auto-worker jobs are currently queued/processing."""
    queue = _read_queue(account_id)
    return sum(
        1 for j in queue
        if j.get("status") in ("queued", "processing")
        and j.get("payload", {}).get("auto_worker") is True
    )


def _get_auto_worker_jobs(account_id: str) -> list[dict]:
    """Get auto-worker queued jobs sorted by not_before."""
    queue = _read_queue(account_id)
    aw_jobs = [
        j for j in queue
        if j.get("status") in ("queued", "processing")
        and j.get("payload", {}).get("auto_worker") is True
    ]
    aw_jobs.sort(key=lambda j: j.get("not_before", j.get("created_at", 0)))
    return aw_jobs


def _ingest_niche_content(account_id: str, niche: str, not_before: int | None = None) -> dict:
    """Create a niche (nostalgia/horror) job: pick prompt, build caption, queue."""
    from content import pick_niche_prompt, build_niche_caption, get_used_prompt_ids
    from media import get_random_sound

    history = _read_post_history(account_id)
    used_ids = get_used_prompt_ids(niche, history)

    prompt = pick_niche_prompt(niche, used_ids=used_ids)
    caption = build_niche_caption(niche, prompt)
    audio_path = get_random_sound(niche)

    # Resolve background
    bg_url = prompt.get("background_url", "")
    bg_local = prompt.get("background_local", "")

    job = {
        "id": str(uuid.uuid4()),
        "type": "tiktok_post",
        "status": "queued",
        "attempts": 0,
        "payload": {
            "title": prompt["text"][:60],
            "caption": caption,
            "link": "",
            "image_urls": [],
            "post_format": "video",
            "source_url": "",
            "platform": "niche",
            "asin": "",
            "product_type": niche,
            "auto_worker": True,
            "account_id": account_id,
            "job_type": "niche",
            "niche": niche,
            "prompt_id": prompt["id"],
            "overlay_text": prompt["text"],
            "background_url": bg_url,
            "background_local": bg_local,
            "audio_path": audio_path or "",
        },
        "created_at": int(time.time()),
        "updated_at": int(time.time()),
        "error": "",
        "result": {},
    }

    if not_before is not None:
        job["not_before"] = not_before

    queue = _read_queue(account_id)
    queue.append(job)
    _write_queue(queue, account_id)

    print(f"[TIKTOK] Queued niche job {job['id']} account={account_id} niche={niche} prompt={prompt['id']}")

    return {
        "ok": True,
        "job_id": job["id"],
        "prompt_id": prompt["id"],
        "overlay_text": prompt["text"],
        "caption_preview": caption[:200],
    }


def _auto_worker_loop(account_id: str):
    """Main loop for the per-account auto-worker daemon thread."""
    config = _get_account_config(account_id)
    niche = config.get("niche", "fashion")
    aw_state = AUTO_WORKER_STATES[account_id]

    print(f"[TIKTOK AUTO-WORKER] Thread started for '{account_id}' (niche={niche})")
    _add_auto_log(account_id, f"Auto-worker started (niche={niche})")

    while aw_state["running"]:
        auth = AUTH_STATES.get(account_id, {})
        if not auth.get("authenticated"):
            print(f"[TIKTOK AUTO-WORKER] '{account_id}' not authenticated, waiting...")
            _add_auto_log(account_id, "Waiting: not authenticated")
            time.sleep(60)
            continue

        target = aw_state.get("target_queued", 3)
        current = _count_auto_worker_queued(account_id)

        if current >= target:
            time.sleep(15)
            continue

        slots_to_fill = target - current
        spacing = max(60, aw_state.get("spacing_minutes", 90))

        print(f"[TIKTOK AUTO-WORKER] '{account_id}': {current}/{target} slots filled, filling {slots_to_fill}...")
        _add_auto_log(account_id, f"Filling {slots_to_fill} slot(s)")

        # Calculate not_before for new jobs
        existing_jobs = _get_auto_worker_jobs(account_id)
        if existing_jobs:
            latest_nb = max(
                j.get("not_before", j.get("created_at", 0))
                for j in existing_jobs
            )
            next_not_before = max(int(time.time()), latest_nb) + (spacing * 60)
        else:
            next_not_before = int(time.time())

        if niche == "fashion":
            # Fashion: discover products from Amazon
            categories = aw_state.get("categories") or list(CATEGORY_SEARCHES.keys())
            try:
                discovered = discover_products(categories=categories, per_category=2)
            except Exception as e:
                print(f"[TIKTOK AUTO-WORKER] Discovery failed for '{account_id}': {e}")
                _add_auto_log(account_id, f"Discovery failed: {e}")
                time.sleep(60)
                continue

            all_urls = []
            for cat, urls in discovered.items():
                for u in urls:
                    all_urls.append((cat, u))

            import random
            random.shuffle(all_urls)

            total_disc = len(all_urls)
            aw_state["total_discovered"] += total_disc
            aw_state["last_discovery_ts"] = int(time.time())

            if not all_urls:
                _add_auto_log(account_id, "No products discovered this round")
                _save_auto_worker_state(account_id)
                time.sleep(120)
                continue

            filled = 0
            for cat, product_url in all_urls:
                if filled >= slots_to_fill or not aw_state["running"]:
                    break
                nb = next_not_before + (filled * spacing * 60) if filled > 0 else next_not_before
                result = _ingest_single_url(
                    product_url,
                    account_id=account_id,
                    post_format="video",
                    category_hint=cat,
                    auto_worker=True,
                    not_before=nb,
                )
                if result.get("ok"):
                    filled += 1
                    aw_state["total_queued"] += 1
                    title_short = (result.get("title", "") or product_url)[:50]
                    _add_auto_log(account_id, f"Queued: {title_short} ({cat})")
                else:
                    if result.get("deduped"):
                        _add_auto_log(account_id, f"Skipped (dedup): {product_url[:50]}")
                    else:
                        aw_state["total_failed"] += 1
                        _add_auto_log(account_id, f"Failed: {result.get('error', '?')[:60]}")

            _add_auto_log(account_id, f"Round complete: filled {filled}/{slots_to_fill} from {total_disc} discovered")

        else:
            # Niche: nostalgia or horror — pick prompts
            filled = 0
            for i in range(slots_to_fill):
                if not aw_state["running"]:
                    break
                nb = next_not_before + (filled * spacing * 60) if filled > 0 else next_not_before
                try:
                    result = _ingest_niche_content(account_id, niche, not_before=nb)
                    if result.get("ok"):
                        filled += 1
                        aw_state["total_queued"] += 1
                        _add_auto_log(account_id, f"Queued: {result.get('overlay_text', '')[:50]}")
                except Exception as e:
                    aw_state["total_failed"] += 1
                    _add_auto_log(account_id, f"Failed: {str(e)[:60]}")

            _add_auto_log(account_id, f"Round complete: filled {filled}/{slots_to_fill} niche slots")

        _save_auto_worker_state(account_id)
        time.sleep(15)

    aw_state["running"] = False
    aw_state["started_at"] = None
    _add_auto_log(account_id, "Auto-worker stopped")
    _save_auto_worker_state(account_id)
    print(f"[TIKTOK AUTO-WORKER] Thread stopped for '{account_id}'")


# Load saved auto-worker state for all accounts
for _acct_id in _get_all_account_ids():
    _load_auto_worker_state(_acct_id)


# ── Auto-Worker API Endpoints (account-aware) ──────────────────────────────

@app.post("/api/auto-worker/start")
async def auto_worker_start(request: Request):
    """Start the auto-worker daemon for a specific account."""
    body = await request.json()
    account_id = body.get("account", _get_default_account())

    if account_id not in AUTO_WORKER_STATES:
        return JSONResponse({"error": f"Unknown account: {account_id}"}, status_code=400)

    token = _get_valid_token(account_id)
    if not token:
        return JSONResponse({"error": f"Not authenticated for account '{account_id}'"}, status_code=401)

    aw_state = AUTO_WORKER_STATES[account_id]
    if aw_state["running"]:
        return JSONResponse({"ok": False, "error": "Auto-worker is already running."}, status_code=409)

    config = _get_account_config(account_id)
    niche = config.get("niche", "fashion")

    spacing = max(60, int(body.get("spacing_minutes", config.get("spacing_minutes", 90))))

    if niche == "fashion":
        cats = body.get("categories") or list(CATEGORY_SEARCHES.keys())
        cats = [c for c in cats if c in CATEGORY_SEARCHES]
        if not cats:
            return JSONResponse({"error": "No valid categories selected."}, status_code=400)
        aw_state["categories"] = cats

    aw_state["running"] = True
    aw_state["spacing_minutes"] = spacing
    aw_state["started_at"] = int(time.time())
    _save_auto_worker_state(account_id)

    t = threading.Thread(
        target=_auto_worker_loop,
        args=(account_id,),
        daemon=True,
        name=f"tiktok-auto-worker-{account_id}",
    )
    aw_state["thread"] = t
    t.start()

    print(f"[TIKTOK] Auto-worker started for '{account_id}': {spacing}min spacing, niche={niche}")

    return {
        "ok": True,
        "message": f"Auto-worker started for {account_id}",
        "spacing_minutes": spacing,
        "account": account_id,
        "niche": niche,
    }


@app.post("/api/auto-worker/stop")
async def auto_worker_stop(request: Request):
    """Stop the auto-worker daemon for a specific account."""
    body = await request.json()
    account_id = body.get("account", _get_default_account())

    if account_id not in AUTO_WORKER_STATES:
        return JSONResponse({"error": f"Unknown account: {account_id}"}, status_code=400)

    aw_state = AUTO_WORKER_STATES[account_id]
    if not aw_state["running"]:
        return {"ok": True, "message": "Auto-worker was not running."}

    aw_state["running"] = False
    print(f"[TIKTOK] Auto-worker stop requested for '{account_id}'.")
    _save_auto_worker_state(account_id)

    return {"ok": True, "message": f"Auto-worker stopping for {account_id}..."}


@app.get("/api/auto-worker/status")
async def auto_worker_status(account: str = ""):
    """Return auto-worker state for a specific account."""
    account_id = account or _get_default_account()
    if account_id not in AUTO_WORKER_STATES:
        account_id = _get_default_account()

    aw_state = AUTO_WORKER_STATES[account_id]
    config = _get_account_config(account_id)
    niche = config.get("niche", "fashion")
    now = int(time.time())
    running = aw_state.get("running", False)

    started_at = aw_state.get("started_at")
    uptime = ""
    if started_at and running:
        secs = now - int(started_at)
        hours = secs // 3600
        mins = (secs % 3600) // 60
        uptime = f"{hours}h {mins}m" if hours > 0 else f"{mins}m"

    aw_jobs = _get_auto_worker_jobs(account_id)
    queued_cards = []
    next_post_ts = None

    for j in aw_jobs[:3]:
        payload = j.get("payload", {})
        nb = j.get("not_before", j.get("created_at", 0))
        if next_post_ts is None or nb < next_post_ts:
            next_post_ts = nb

        card = {
            "job_id": j.get("id", ""),
            "title": payload.get("title", "Unknown"),
            "image_url": (payload.get("image_urls") or [""])[0],
            "caption_preview": (payload.get("caption", ""))[:150],
            "product_type": payload.get("product_type", ""),
            "category": payload.get("product_type", ""),
            "not_before": nb,
            "seconds_until": max(0, nb - now),
            "status": j.get("status", "queued"),
            "job_type": payload.get("job_type", "fashion"),
            "overlay_text": payload.get("overlay_text", ""),
            "niche": payload.get("niche", ""),
        }
        queued_cards.append(card)

    return {
        "running": running,
        "uptime": uptime,
        "spacing_minutes": aw_state.get("spacing_minutes", 90),
        "categories": aw_state.get("categories", []),
        "queued_count": len(aw_jobs),
        "target": aw_state.get("target_queued", 3),
        "queued_cards": queued_cards,
        "next_post_ts": next_post_ts,
        "seconds_until_next": max(0, (next_post_ts or now) - now),
        "stats": {
            "total_discovered": aw_state.get("total_discovered", 0),
            "total_queued": aw_state.get("total_queued", 0),
            "total_failed": aw_state.get("total_failed", 0),
        },
        "discovery_log": list(reversed(aw_state.get("discovery_log", []))),
        "account": account_id,
        "niche": niche,
    }
