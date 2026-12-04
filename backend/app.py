"""
CapTax AI — Backend API

FastAPI backend for customer accounts, broker statement import,
FIFO capital-gains matching, DTAA relief, and tax disclosure generation.
"""

import asyncio
import io
import json
import logging
import os
import re
import shutil
import smtplib
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

import bcrypt
import pandas as pd
from fastapi import Cookie, Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from itsdangerous import BadSignature, SignatureExpired, TimestampSigner
from pydantic import BaseModel, Field

try:  # Supports both `uvicorn app:app` and `uvicorn backend.app:app`.
    from . import db, storage
    from .document_ai import gemini_ready, parse_statement_with_gemini
    from .ingest import (
        REQUIRED_UPLOAD_FIELDS,
        UNIFIED_COLUMNS,
        auto_detect_mapping,
        inspect_uploaded_frame,
        normalize_all,
        normalize_uploaded_frame,
    )
except ImportError:
    import db
    import storage
    from document_ai import gemini_ready, parse_statement_with_gemini
    from ingest import (
        REQUIRED_UPLOAD_FIELDS,
        UNIFIED_COLUMNS,
        auto_detect_mapping,
        inspect_uploaded_frame,
        normalize_all,
        normalize_uploaded_frame,
    )

try:
    import pdfplumber
except ImportError:
    pdfplumber = None

try:
    import pytesseract
    from PIL import Image
except ImportError:
    pytesseract = None
    Image = None

# Setup structured logger
logger = logging.getLogger("captax.backend")
if not logger.handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(logging.Formatter("[%(asctime)s] [%(levelname)s] [%(name)s] %(message)s"))
    logger.addHandler(_handler)
logger.setLevel(logging.INFO)

# ---------------------------------------------------------------------------
# Paths with dynamic fallback
# ---------------------------------------------------------------------------
BACKEND_DIR = Path(__file__).resolve().parent
PROJECT_DIR = BACKEND_DIR.parent
# Check if in unified monorepo OR separate branch sibling directories
if (PROJECT_DIR / "aiml").exists():
    AIML_DIR = PROJECT_DIR / "aiml"
elif (PROJECT_DIR.parent / "AIML" / "aiml").exists():
    AIML_DIR = PROJECT_DIR.parent / "AIML" / "aiml"
else:
    AIML_DIR = PROJECT_DIR / "aiml"

_env_data_dir = os.environ.get("CAPTAX_DATA_DIR", "").strip()
SAMPLE_DATA_DIR = BACKEND_DIR / "data"
DATA_DIR = Path(_env_data_dir).expanduser().resolve() if _env_data_dir else SAMPLE_DATA_DIR
DATA_DIR.mkdir(parents=True, exist_ok=True)
IMPORT_DIR = DATA_DIR / "import_batches"

if (PROJECT_DIR / "frontend").exists():
    FRONTEND_DIR = PROJECT_DIR / "frontend"
elif (PROJECT_DIR.parent / "Frontend_UI" / "frontend").exists():
    FRONTEND_DIR = PROJECT_DIR.parent / "Frontend_UI" / "frontend"
else:
    FRONTEND_DIR = PROJECT_DIR / "frontend"

# ---------------------------------------------------------------------------
# Database & Auth Configuration
# ---------------------------------------------------------------------------
IS_PRODUCTION = (
    os.environ.get("ENV", "").strip().lower() == "production"
    or bool(os.environ.get("RENDER", "").strip())
)

_DEV_DEFAULT_SECRET = "captax-dev-secret-change-me-in-prod"
SESSION_SECRET = os.environ.get("SESSION_SECRET", "").strip() or _DEV_DEFAULT_SECRET
if IS_PRODUCTION and (SESSION_SECRET == _DEV_DEFAULT_SECRET or len(SESSION_SECRET) < 32):
    raise RuntimeError(
        "SESSION_SECRET must be set to a strong random secret (>= 32 characters) in production."
    )

db.init_db()
try:
    storage.ensure_private_bucket()
except Exception as _exc:
    logger.warning(f"Supabase Storage bucket check deferred: {_exc}")

SESSION_MAX_AGE = 8 * 3600   # 8 hours in seconds
COOKIE_NAME = "captax_session"
OAUTH_STATE_COOKIE = "captax_oauth_state"

signer = TimestampSigner(SESSION_SECRET)

# Optional Google OAuth 2.0 / OIDC configuration
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()
GOOGLE_REDIRECT_URI = os.environ.get("GOOGLE_REDIRECT_URI", "").strip()

# Optional SMTP configuration for password recovery & email re-verification
SMTP_HOST = os.environ.get("SMTP_HOST", "").strip()
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587") or "587")
SMTP_USER = os.environ.get("SMTP_USER", "").strip()
SMTP_PASS = os.environ.get("SMTP_PASS", "").strip()
SMTP_FROM = os.environ.get("SMTP_FROM", "").strip() or SMTP_USER

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _google_enabled() -> bool:
    return bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)


def _smtp_configured() -> bool:
    return bool(SMTP_HOST and SMTP_FROM)


def _send_email(to_addr: str, subject: str, body_text: str) -> bool:
    """Send transactional email if SMTP is configured; returns True on success."""
    if not _smtp_configured():
        return False
    msg = EmailMessage()
    msg["From"] = SMTP_FROM
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg.set_content(body_text)
    try:
        ctx = ssl.create_default_context()
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=10) as server:
            server.starttls(context=ctx)
            if SMTP_USER and SMTP_PASS:
                server.login(SMTP_USER, SMTP_PASS)
            server.send_message(msg)
        return True
    except Exception as exc:
        logger.warning(f"Failed to send email to {to_addr}: {exc}")
        return False


def _public_user(user: dict) -> dict:
    """Return safe, customer-facing profile dictionary (never exposes password_hash)."""
    return {
        "id": user["id"],
        "email": user["email"],
        "full_name": user.get("full_name") or "",
        "phone": user.get("phone") or "",
        "city": user.get("city") or "",
        "state": user.get("state") or "",
        "country": user.get("country") or "India",
        "tax_residency": user.get("tax_residency") or "Resident (India)",
        "preferred_fy": user.get("preferred_fy") or "ALL",
        "preferred_currency": user.get("preferred_currency") or "INR",
        "theme": user.get("theme") or "system",
        "email_verified": bool(user.get("email_verified")),
        "pending_email": user.get("pending_email") or "",
        "has_password": bool(user.get("password_hash")),
        "google_linked": bool(user.get("google_sub")),
        "dataset_mode": user.get("dataset_mode") or "empty",
        "active_batch_id": user.get("active_batch_id") or "",
        "created_at": user.get("created_at") or "",
    }


def _user_root(user_id: str) -> Path:
    if not re.fullmatch(r"usr_[a-f0-9]+", user_id or ""):
        raise HTTPException(status_code=401, detail="Invalid session")
    return DATA_DIR / "users" / user_id


def _user_data_dir(user_id: str) -> Path:
    d = _user_root(user_id) / "data"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _user_import_dir(user_id: str) -> Path:
    d = _user_root(user_id) / "imports"
    d.mkdir(parents=True, exist_ok=True)
    return d

# ---------------------------------------------------------------------------
# Rate limiting (in-memory, per-ID)
# ---------------------------------------------------------------------------
RATE_LIMIT_MAX   = 5     # failed attempts before lockout
RATE_LIMIT_WINDOW = 60   # lockout duration in seconds

_login_attempts: dict[str, dict] = {}   # {user_id: {count, first_fail_ts, locked_until}}


def _check_rate_limit(user_id: str) -> None:
    """Raise 429 if the user_id is locked out."""
    entry = _login_attempts.get(user_id)
    if entry and entry.get("locked_until", 0) > time.time():
        remaining = int(entry["locked_until"] - time.time())
        raise HTTPException(
            status_code=429,
            detail=f"Too many failed attempts. Try again in {remaining} seconds.",
            headers={"Retry-After": str(remaining)},
        )


def _record_failure(user_id: str) -> None:
    """Increment failure counter; lock if threshold reached."""
    now = time.time()
    entry = _login_attempts.setdefault(user_id, {"count": 0, "first_fail_ts": now})
    entry["count"] += 1
    if entry["count"] >= RATE_LIMIT_MAX:
        entry["locked_until"] = now + RATE_LIMIT_WINDOW
        _login_attempts[user_id] = entry


def _clear_attempts(user_id: str) -> None:
    _login_attempts.pop(user_id, None)


# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------
def _sign_session(user_id: str) -> str:
    return signer.sign(user_id).decode()


def _unsign_session(token: str) -> str | None:
    """Return user_id if valid, None otherwise."""
    try:
        user_id = signer.unsign(token, max_age=SESSION_MAX_AGE).decode()
        return user_id
    except (SignatureExpired, BadSignature, Exception):
        return None


def require_auth(captax_session: str | None = Cookie(default=None)) -> str:
    """FastAPI dependency: validates session cookie and user record, returns user_id."""
    if not captax_session:
        raise HTTPException(status_code=401, detail="Not authenticated")
    user_id = _unsign_session(captax_session)
    if not user_id or not db.get_user_by_id(user_id):
        raise HTTPException(status_code=401, detail="Session expired or invalid")
    return user_id


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------
import inspect as _inspect

_app_kwargs: dict = {"title": "CapTax AI API", "version": "0.2.0"}
if "telemetry" in _inspect.signature(FastAPI.__init__).parameters:
    _app_kwargs["telemetry"] = {"logs": False}

app = FastAPI(**_app_kwargs)

# CORS — allow frontend origins with credentials
_ALLOWED_ORIGINS = [
    "http://localhost:8001",
    "http://127.0.0.1:8001",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
]
if os.environ.get("RENDER_EXTERNAL_URL", "").strip():
    _ALLOWED_ORIGINS.append(os.environ["RENDER_EXTERNAL_URL"].strip().rstrip("/"))

app.add_middleware(
    CORSMiddleware,
    allow_origins=_ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------------------------------------------------------------
# Static file serving — landing, login, dashboard, 404
# ---------------------------------------------------------------------------
if FRONTEND_DIR.exists():
    from fastapi.staticfiles import StaticFiles

    # Explicit HTML routes
    @app.get("/")
    def get_landing():
        landing = FRONTEND_DIR / "landing.html"
        if landing.exists():
            return FileResponse(landing)
        return FileResponse(FRONTEND_DIR / "index.html")

    @app.get("/login")
    def get_login():
        login_file = FRONTEND_DIR / "login.html"
        if login_file.exists():
            return FileResponse(login_file)
        return FileResponse(FRONTEND_DIR / "index.html")

    @app.get("/app")
    @app.get("/app/{full_path:path}")
    def get_app(full_path: str = ""):
        return FileResponse(FRONTEND_DIR / "index.html")

    # Legacy /dashboard route still works
    @app.get("/dashboard")
    @app.get("/dashboard/{full_path:path}")
    def get_dashboard(full_path: str = ""):
        return FileResponse(FRONTEND_DIR / "index.html")

    # Direct static mounts for relative and absolute paths
    if (FRONTEND_DIR / "styles").exists():
        app.mount("/styles", StaticFiles(directory=str(FRONTEND_DIR / "styles")), name="styles")
    if (FRONTEND_DIR / "js").exists():
        app.mount("/js", StaticFiles(directory=str(FRONTEND_DIR / "js")), name="js")
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="frontend_static")

    @app.exception_handler(404)
    async def custom_404_handler(request: Request, exc: HTTPException):
        accept = request.headers.get("accept", "")
        if "text/html" in accept and (FRONTEND_DIR / "404.html").exists():
            return FileResponse(FRONTEND_DIR / "404.html", status_code=404)
        return JSONResponse(status_code=404, content={"detail": exc.detail or "Not Found"})

# ---------------------------------------------------------------------------
# Health & Status endpoints
# ---------------------------------------------------------------------------
@app.get("/api/health")
def health_check():
    """Service health and readiness probe."""
    return {
        "status": "healthy",
        "app": "CapTax AI API",
        "version": "0.2.0",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "environment": "production" if os.environ.get("ENV") == "production" else "development",
    }


# ---------------------------------------------------------------------------
# Auth & Account Models + Helpers
# ---------------------------------------------------------------------------
class SignupRequest(BaseModel):
    full_name: str = ""
    email: str
    password: str


class LoginRequest(BaseModel):
    email: str | None = None
    id: str | None = None
    password: str


class ForgotPasswordRequest(BaseModel):
    email: str


class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str


class ProfileUpdateRequest(BaseModel):
    full_name: str | None = None
    email: str | None = None
    phone: str | None = None
    city: str | None = None
    state: str | None = None
    country: str | None = None
    tax_residency: str | None = None
    preferred_fy: str | None = None
    preferred_currency: str | None = None
    theme: str | None = None


class ChangePasswordRequest(BaseModel):
    current_password: str = ""
    new_password: str


class DeleteAccountRequest(BaseModel):
    confirm: str
    password: str = ""


def _set_session_cookie(resp: JSONResponse | RedirectResponse, user_id: str) -> None:
    token = _sign_session(user_id)
    resp.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=IS_PRODUCTION,
        path="/",
    )


def _validate_password_strength(password: str) -> None:
    if len(password or "") < 8:
        raise HTTPException(status_code=422, detail="Password must be at least 8 characters long.")


@app.get("/auth/providers")
def auth_providers():
    """Report which authentication providers and email services are configured."""
    return {
        "google_enabled": _google_enabled(),
        "email_delivery_configured": _smtp_configured(),
    }


@app.post("/auth/signup", status_code=201)
def auth_signup(body: SignupRequest):
    email_addr = (body.email or "").strip().lower()
    if not EMAIL_RE.match(email_addr):
        raise HTTPException(status_code=422, detail="Please enter a valid email address.")
    _validate_password_strength(body.password)

    if db.get_user_by_email(email_addr):
        raise HTTPException(status_code=409, detail="An account with this email already exists. Please sign in.")

    pw_hash = bcrypt.hashpw(body.password.encode(), bcrypt.gensalt()).decode()
    user = db.create_user(
        email=email_addr,
        password_hash=pw_hash,
        full_name=(body.full_name or "").strip(),
        email_verified=not _smtp_configured(),
    )
    _user_data_dir(user["id"])
    _user_import_dir(user["id"])

    resp = JSONResponse({"authenticated": True, "id": user["id"], "user": _public_user(user)}, status_code=201)
    _set_session_cookie(resp, user["id"])
    return resp


@app.post("/auth/login")
def auth_login(body: LoginRequest):
    identifier = (body.email or body.id or "").strip().lower()
    if not identifier:
        raise HTTPException(status_code=422, detail="Email and password are required.")
    _check_rate_limit(identifier)

    user = db.get_user_by_email(identifier)
    pw_ok = False
    if user and user.get("password_hash"):
        try:
            pw_ok = bcrypt.checkpw(body.password.encode(), user["password_hash"].encode())
        except Exception:
            pw_ok = False

    if not (user and pw_ok):
        _record_failure(identifier)
        raise HTTPException(status_code=401, detail="Invalid email or password.")

    _clear_attempts(identifier)
    resp = JSONResponse({"authenticated": True, "id": user["id"], "user": _public_user(user)})
    _set_session_cookie(resp, user["id"])
    return resp


@app.post("/auth/logout")
def auth_logout():
    resp = JSONResponse({"authenticated": False})
    resp.delete_cookie(key=COOKIE_NAME, path="/")
    return resp


@app.get("/auth/me")
def auth_me(user_id: str = Depends(require_auth)):
    user = db.get_user_by_id(user_id)
    if not user:
        raise HTTPException(status_code=401, detail="Session expired or invalid")
    return {"authenticated": True, "id": user_id, "user": _public_user(user)}


@app.get("/auth/rate-limit-status/{identifier}")
def auth_rate_limit_status(identifier: str):
    """Returns lockout status for a given email (used by login UI for countdown)."""
    entry = _login_attempts.get(identifier.strip().lower())
    if entry and entry.get("locked_until", 0) > time.time():
        remaining = int(entry["locked_until"] - time.time())
        return {"locked": True, "remaining_seconds": remaining}
    return {"locked": False, "remaining_seconds": 0}


@app.post("/auth/forgot-password")
def auth_forgot_password(body: ForgotPasswordRequest, request: Request):
    email_addr = (body.email or "").strip().lower()
    if not EMAIL_RE.match(email_addr):
        raise HTTPException(status_code=422, detail="Please enter a valid email address.")

    if not _smtp_configured():
        return {
            "ok": False,
            "email_delivery_configured": False,
            "message": "Email recovery is not configured on this server. Set SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASS, and SMTP_FROM to enable password reset emails.",
        }

    user = db.get_user_by_email(email_addr)
    if user:
        token = db.create_auth_token(user["id"], "password_reset", ttl_minutes=30)
        base = str(request.base_url).rstrip("/")
        reset_link = f"{base}/login?reset_token={urllib.parse.quote(token)}"
        _send_email(
            email_addr,
            "CapTax AI — Reset your password",
            f"Hello {user.get('full_name') or 'there'},\n\n"
            f"Use the link below within 30 minutes to reset your CapTax AI password:\n{reset_link}\n\n"
            "If you did not request this, you can safely ignore this email.",
        )
    return {
        "ok": True,
        "email_delivery_configured": True,
        "message": "If an account exists for that email, a password reset link has been sent.",
    }


@app.post("/auth/reset-password")
def auth_reset_password(body: ResetPasswordRequest):
    _validate_password_strength(body.new_password)
    row = db.consume_auth_token(body.token.strip(), "password_reset")
    if not row:
        raise HTTPException(status_code=400, detail="This reset link is invalid or has expired.")
    pw_hash = bcrypt.hashpw(body.new_password.encode(), bcrypt.gensalt()).decode()
    db.update_user_fields(row["user_id"], password_hash=pw_hash)
    return {"ok": True, "message": "Your password has been updated. You can now sign in."}


def _google_redirect_uri(request: Request) -> str:
    if GOOGLE_REDIRECT_URI:
        return GOOGLE_REDIRECT_URI
    return str(request.base_url).rstrip("/") + "/auth/google/callback"


@app.get("/auth/google/start")
def auth_google_start(request: Request):
    if not _google_enabled():
        raise HTTPException(
            status_code=503,
            detail="Google sign-in is not configured on this server. Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET.",
        )
    state = uuid.uuid4().hex
    params = urllib.parse.urlencode({
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": _google_redirect_uri(request),
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "prompt": "select_account",
    })
    resp = RedirectResponse(f"https://accounts.google.com/o/oauth2/v2/auth?{params}", status_code=302)
    resp.set_cookie(
        key=OAUTH_STATE_COOKIE,
        value=signer.sign(state).decode(),
        max_age=600,
        httponly=True,
        samesite="lax",
        secure=IS_PRODUCTION,
        path="/",
    )
    return resp


@app.get("/auth/google/callback")
def auth_google_callback(
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    captax_oauth_state: str | None = Cookie(default=None),
):
    if error:
        return RedirectResponse(f"/login?oauth_error={urllib.parse.quote(error)}", status_code=302)
    if not _google_enabled():
        return RedirectResponse("/login?oauth_error=google_not_configured", status_code=302)
    if not code or not state or not captax_oauth_state:
        return RedirectResponse("/login?oauth_error=invalid_state", status_code=302)
    try:
        expected_state = signer.unsign(captax_oauth_state, max_age=600).decode()
    except Exception:
        expected_state = None
    if expected_state != state:
        return RedirectResponse("/login?oauth_error=state_mismatch", status_code=302)

    token_data = urllib.parse.urlencode({
        "code": code,
        "client_id": GOOGLE_CLIENT_ID,
        "client_secret": GOOGLE_CLIENT_SECRET,
        "redirect_uri": _google_redirect_uri(request),
        "grant_type": "authorization_code",
    }).encode()
    try:
        req = urllib.request.Request(
            "https://oauth2.googleapis.com/token",
            data=token_data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            token_resp = json.loads(r.read().decode())
        access_token = token_resp.get("access_token")
        if not access_token:
            return RedirectResponse("/login?oauth_error=token_exchange_failed", status_code=302)

        info_req = urllib.request.Request(
            "https://openidconnect.googleapis.com/v1/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        with urllib.request.urlopen(info_req, timeout=10) as r:
            info = json.loads(r.read().decode())
    except Exception as exc:
        logger.warning(f"Google OAuth exchange failed: {exc}")
        return RedirectResponse("/login?oauth_error=google_exchange_failed", status_code=302)

    sub = info.get("sub")
    email_addr = (info.get("email") or "").strip().lower()
    if not sub or not email_addr or not info.get("email_verified", False):
        return RedirectResponse("/login?oauth_error=unverified_google_email", status_code=302)

    user = db.get_user_by_google_sub(sub)
    if not user:
        user = db.get_user_by_email(email_addr)
        if user:
            user = db.update_user_fields(user["id"], google_sub=sub, email_verified=1)
        else:
            user = db.create_user(
                email=email_addr,
                google_sub=sub,
                full_name=info.get("name") or "",
                email_verified=True,
            )
            _user_data_dir(user["id"])
            _user_import_dir(user["id"])

    resp = RedirectResponse("/app", status_code=302)
    resp.delete_cookie(OAUTH_STATE_COOKIE, path="/")
    _set_session_cookie(resp, user["id"])
    return resp


# ---------------------------------------------------------------------------
# Customer Profile, Preferences & Account Endpoints
# ---------------------------------------------------------------------------
@app.get("/api/profile")
def get_profile(user_id: str = Depends(require_auth)):
    user = db.get_user_by_id(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Account not found")
    return {
        "profile": _public_user(user),
        "email_delivery_configured": _smtp_configured(),
    }


@app.put("/api/profile")
def update_profile(body: ProfileUpdateRequest, request: Request, user_id: str = Depends(require_auth)):
    user = db.get_user_by_id(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Account not found")

    updates: dict = {}
    if body.full_name is not None:
        name = body.full_name.strip()
        if len(name) > 120:
            raise HTTPException(status_code=422, detail="Full name is too long (max 120 characters).")
        updates["full_name"] = name
    if body.phone is not None:
        phone = body.phone.strip()
        if phone and not re.fullmatch(r"[+\d\s().-]{6,24}", phone):
            raise HTTPException(status_code=422, detail="Please enter a valid phone number.")
        updates["phone"] = phone
    if body.city is not None:
        updates["city"] = body.city.strip()[:80]
    if body.state is not None:
        updates["state"] = body.state.strip()[:80]
    if body.country is not None:
        updates["country"] = body.country.strip()[:80] or "India"
    if body.tax_residency is not None:
        updates["tax_residency"] = body.tax_residency.strip()[:80] or "Resident (India)"
    if body.preferred_fy is not None:
        updates["preferred_fy"] = body.preferred_fy.strip()[:20] or "ALL"
    if body.preferred_currency is not None:
        curr = body.preferred_currency.strip().upper()
        if curr not in {"INR", "USD"}:
            raise HTTPException(status_code=422, detail="Preferred currency must be INR or USD.")
        updates["preferred_currency"] = curr
    if body.theme is not None:
        th = body.theme.strip().lower()
        if th not in {"light", "dark", "system"}:
            raise HTTPException(status_code=422, detail="Theme must be light, dark, or system.")
        updates["theme"] = th

    email_verification_sent = False
    if body.email is not None:
        new_email = body.email.strip().lower()
        if not EMAIL_RE.match(new_email):
            raise HTTPException(status_code=422, detail="Please enter a valid email address.")
        if new_email != user["email"]:
            existing = db.get_user_by_email(new_email)
            if existing and existing["id"] != user_id:
                raise HTTPException(status_code=409, detail="That email address is already in use.")
            if _smtp_configured():
                token = db.create_auth_token(user_id, "email_change", payload=new_email, ttl_minutes=60)
                base = str(request.base_url).rstrip("/")
                verify_link = f"{base}/api/profile/verify-email?token={urllib.parse.quote(token)}"
                _send_email(
                    new_email,
                    "CapTax AI — Confirm your new email address",
                    f"Click the link below within 60 minutes to confirm {new_email} on your CapTax AI account:\n{verify_link}",
                )
                updates["pending_email"] = new_email
                email_verification_sent = True
            else:
                updates["email"] = new_email
                updates["pending_email"] = ""

    updated = db.update_user_fields(user_id, **updates)
    return {
        "profile": _public_user(updated),
        "email_verification_sent": email_verification_sent,
        "message": (
            "Profile saved. Please check your new email to verify the address change."
            if email_verification_sent
            else "Profile and preferences saved."
        ),
    }


@app.get("/api/profile/verify-email")
def verify_email_change(token: str = Query(...)):
    row = db.consume_auth_token(token.strip(), "email_change")
    if not row or not row.get("payload"):
        return RedirectResponse("/app?email_verify=invalid", status_code=302)
    new_email = row["payload"].strip().lower()
    existing = db.get_user_by_email(new_email)
    if existing and existing["id"] != row["user_id"]:
        return RedirectResponse("/app?email_verify=conflict", status_code=302)
    db.update_user_fields(row["user_id"], email=new_email, pending_email="", email_verified=1)
    return RedirectResponse("/app?email_verify=verified", status_code=302)


@app.post("/api/profile/change-password")
def change_password(body: ChangePasswordRequest, user_id: str = Depends(require_auth)):
    user = db.get_user_by_id(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Account not found")
    _validate_password_strength(body.new_password)
    if user.get("password_hash"):
        if not body.current_password or not bcrypt.checkpw(body.current_password.encode(), user["password_hash"].encode()):
            raise HTTPException(status_code=401, detail="Current password is incorrect.")
    new_hash = bcrypt.hashpw(body.new_password.encode(), bcrypt.gensalt()).decode()
    db.update_user_fields(user_id, password_hash=new_hash)
    return {"ok": True, "message": "Password updated successfully."}


@app.get("/api/account/export")
def export_my_data(user_id: str = Depends(require_auth)):
    user = db.get_user_by_id(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Account not found")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("profile.json", json.dumps(_public_user(user), indent=2))
        zf.writestr("import_history.json", json.dumps(db.list_user_batches(user_id), indent=2))
        zf.writestr("calculation_runs.json", json.dumps(db.list_user_runs(user_id, limit=100), indent=2))
        trades = db.get_user_trades(user_id)
        if trades:
            zf.writestr("data/normalized_trades.csv", pd.DataFrame(trades).to_csv(index=False))
        for rep in db.list_user_reports(user_id):
            key = rep["report_key"]
            if key == "disclosure_summary" and rep.get("content_text"):
                zf.writestr("data/disclosure_summary.txt", rep["content_text"])
            else:
                try:
                    recs = json.loads(rep.get("content_json") or "[]")
                except json.JSONDecodeError:
                    recs = []
                if recs:
                    zf.writestr(f"data/{key}.csv", pd.DataFrame(recs).to_csv(index=False))
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="CapTaxAI_My_Data.zip"'},
    )


def _delete_user_storage_objects(user_id: str) -> None:
    keys: list[str] = []
    for b in db.list_user_batches(user_id):
        meta = b.get("metadata") or {}
        for f in meta.get("files", []):
            if f.get("storage_key"):
                keys.append(f["storage_key"])
    if keys:
        storage.delete_objects(keys)


@app.delete("/api/data")
def clear_my_data(user_id: str = Depends(require_auth)):
    """Delete all saved imports, trades, and tax summaries for the authenticated user."""
    _delete_user_storage_objects(user_id)
    root = _user_root(user_id)
    if root.exists():
        shutil.rmtree(root, ignore_errors=True)
    db.delete_user_data(user_id)
    db.update_user_fields(user_id, dataset_mode="empty", active_batch_id=None)
    return {"status": "cleared", "active_dataset": "empty", "message": "All your saved statements and tax reports have been deleted."}


@app.delete("/api/account")
def delete_my_account(body: DeleteAccountRequest, user_id: str = Depends(require_auth)):
    user = db.get_user_by_id(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Account not found")
    if (body.confirm or "").strip().upper() != "DELETE":
        raise HTTPException(status_code=422, detail='Type "DELETE" to confirm account deletion.')
    if user.get("password_hash"):
        if not body.password or not bcrypt.checkpw(body.password.encode(), user["password_hash"].encode()):
            raise HTTPException(status_code=401, detail="Password is incorrect.")
    _delete_user_storage_objects(user_id)
    root = _user_root(user_id)
    if root.exists():
        shutil.rmtree(root, ignore_errors=True)
    db.delete_user(user_id)
    resp = JSONResponse({"deleted": True, "message": "Your account and all saved data have been permanently deleted."})
    resp.delete_cookie(key=COOKIE_NAME, path="/")
    return resp


# ---------------------------------------------------------------------------
# Tax Calculation Engine (per-user isolated execution)
# ---------------------------------------------------------------------------
CALCULATION_STAGES = [
    BACKEND_DIR / "corporate_actions_adjuster.py",
    BACKEND_DIR / "fifo_matcher.py",
    AIML_DIR    / "tax_classifier.py",
    AIML_DIR    / "dtaa_relief.py",
    AIML_DIR    / "disclosure_generator.py",
]


def _run_script(script_path: Path, data_dir: Path | None = None) -> None:
    if not script_path.exists():
        logger.error(f"Calculation module not found: {script_path}")
        raise HTTPException(status_code=500, detail="Tax calculation service is unavailable.")

    env = os.environ.copy()
    if data_dir is not None:
        env["CAPTAX_DATA_DIR"] = str(data_dir)

    result = subprocess.run(
        [sys.executable, str(script_path)],
        cwd=script_path.parent,
        env=env,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        incident_id = uuid.uuid4().hex[:8]
        logger.error(
            f"[Incident {incident_id}] Calculation stage '{script_path.name}' failed:\n"
            f"STDOUT: {result.stdout}\n"
            f"STDERR: {result.stderr}"
        )
        raise HTTPException(
            status_code=500,
            detail=f"Unable to complete tax calculations right now (Ref: {incident_id}).",
        )


def _run_user_calculations(
    user_id: str,
    batch_id: str | None = None,
    dataset_mode: str = "imported",
    extra_csvs: dict[str, Path] | None = None,
) -> str:
    trades = db.get_user_trades(user_id)
    if not trades:
        raise HTTPException(status_code=400, detail="Import a broker statement or load sample data first.")

    with tempfile.TemporaryDirectory(prefix="captax_calc_") as tmp:
        tmp_dir = Path(tmp)
        pd.DataFrame(trades).to_csv(tmp_dir / "normalized_trades.csv", index=False)

        for ref_key in ("corporate_actions", "foreign_dividends", "interactive_brokers_trades"):
            if extra_csvs and ref_key in extra_csvs and extra_csvs[ref_key].exists():
                shutil.copy2(extra_csvs[ref_key], tmp_dir / f"{ref_key}.csv")
                recs = pd.read_csv(extra_csvs[ref_key]).fillna("").to_dict(orient="records")
                db.save_user_report(user_id, ref_key, records=recs)
            else:
                saved = db.get_user_report_records(user_id, ref_key)
                if saved:
                    pd.DataFrame(saved).to_csv(tmp_dir / f"{ref_key}.csv", index=False)

        for script_path in CALCULATION_STAGES:
            _run_script(script_path, data_dir=tmp_dir)

        for rep_key in ("adjusted_trades", "realized_gains", "classified_gains", "tax_summary", "dtaa_relief"):
            p = tmp_dir / f"{rep_key}.csv"
            if p.exists():
                recs = pd.read_csv(p).fillna("").to_dict(orient="records")
                db.save_user_report(user_id, rep_key, records=recs)

        disc_path = tmp_dir / "disclosure_summary.txt"
        if disc_path.exists():
            db.save_user_report(user_id, "disclosure_summary", text=disc_path.read_text(encoding="utf-8"))

    return db.record_calculation_run(
        user_id=user_id,
        batch_id=batch_id,
        dataset_mode=dataset_mode,
        status="completed",
    )


def _read_csv_as_records(filename: str, user_id: str):
    key = Path(filename).stem
    if key == "normalized_trades":
        return db.get_user_trades(user_id)
    return db.get_user_report_records(user_id, key)


# ---------------------------------------------------------------------------
# Batch imports
# ---------------------------------------------------------------------------
IMPORT_FIELDS = [
    "symbol", "company_name", "isin", "trade_date", "transaction_type", "side",
    "quantity", "price", "price_currency", "currency", "fx_rate_to_inr", "charges",
    "exchange", "source_ref",
]
IMPORT_BROKERS = ["Zerodha", "Groww", "ICICI Direct", "Interactive Brokers", "Other"]
MAX_IMPORT_FILE_BYTES = 20 * 1024 * 1024


class ImportMapping(BaseModel):
    broker: str = "Other"
    columns: dict[str, str] = Field(default_factory=dict)
    excluded_rows: list[int] = Field(default_factory=list)


def _batch_dir(user_id: str, batch_id: str) -> Path:
    # UUID validation prevents path traversal even if an ID is manually supplied.
    try:
        canonical = str(uuid.UUID(batch_id))
    except ValueError:
        raise HTTPException(status_code=404, detail="Import batch not found")
    return _user_import_dir(user_id) / canonical


def _load_batch(user_id: str, batch_id: str) -> tuple[Path, dict]:
    try:
        canonical = str(uuid.UUID(batch_id))
    except ValueError:
        raise HTTPException(status_code=404, detail="Import batch not found")

    batch = db.get_import_batch_for_user(canonical, user_id)
    if batch is None:
        # Legacy local-file fallback if DB metadata wasn't populated
        directory = _batch_dir(user_id, canonical)
        metadata_path = directory / "batch.json"
        if not metadata_path.is_file():
            raise HTTPException(status_code=404, detail="Import batch not found")
        batch = json.loads(metadata_path.read_text())
        if batch.get("user_id") and batch.get("user_id") != user_id:
            raise HTTPException(status_code=404, detail="Import batch not found")
        return directory, batch
    return _batch_dir(user_id, canonical), batch


def _save_batch(directory: Path, batch: dict) -> None:
    user_id = batch.get("user_id")
    if user_id:
        db.upsert_import_batch(
            batch_id=batch["id"],
            user_id=user_id,
            status=batch.get("status", "created"),
            row_count=sum(int(f.get("row_count", 0) or 0) for f in batch.get("files", [])),
            file_names=[f.get("filename", "") for f in batch.get("files", [])],
            metadata=batch,
            created_at=batch.get("created_at"),
            confirmed_at=batch.get("confirmed_at"),
        )
    if not storage.supabase_storage_configured():
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "batch.json").write_text(json.dumps(batch, indent=2))


def _parse_ocr_text_to_frame(text: str) -> pd.DataFrame:
    """Convert raw OCR text lines into a structured DataFrame."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        raise ValueError("No readable text detected in file")

    parsed_rows = []
    delimiter = None
    for line in lines:
        if "," in line:
            delimiter = ","
            break
        elif "\t" in line:
            delimiter = "\t"
            break
        elif "|" in line:
            delimiter = "|"
            break

    for line in lines:
        if delimiter:
            parts = [p.strip() for p in line.split(delimiter) if p.strip()]
        else:
            parts = re.split(r'\s{2,}|\t', line)
            if len(parts) <= 1:
                parts = line.split()
        if len(parts) >= 3:
            parsed_rows.append(parts)

    if not parsed_rows:
        raise ValueError("Could not detect tabular rows in OCR / text output")

    header_candidate = parsed_rows[0]
    has_letters = any(re.search(r'[A-Za-z]', c) for c in header_candidate)
    if has_letters and len(parsed_rows) > 1:
        headers = [f"Col_{i}_{c}" if not c.isalnum() else c for i, c in enumerate(header_candidate)]
        clean_headers = []
        for i, h in enumerate(headers):
            h_clean = str(h).strip() or f"Column_{i+1}"
            if h_clean in clean_headers:
                h_clean = f"{h_clean}_{i+1}"
            clean_headers.append(h_clean)
        data_rows = parsed_rows[1:]
    else:
        clean_headers = [f"Column_{i+1}" for i in range(max(len(r) for r in parsed_rows))]
        data_rows = parsed_rows

    num_cols = len(clean_headers)
    padded = []
    for r in data_rows:
        if len(r) < num_cols:
            padded.append(r + [""] * (num_cols - len(r)))
        else:
            padded.append(r[:num_cols])

    df = pd.DataFrame(padded, columns=clean_headers)
    return df


def _parse_pdf_to_frame(file_path: Path) -> pd.DataFrame:
    if not pdfplumber:
        raise ValueError("PDF extraction requires pdfplumber library")

    all_rows = []
    header = None
    with pdfplumber.open(file_path) as pdf:
        for page in pdf.pages:
            tables = page.extract_tables()
            for table in tables:
                for row in table:
                    clean_row = [str(cell or "").strip().replace("\n", " ") for cell in row]
                    if not any(clean_row):
                        continue
                    if header is None:
                        header = clean_row
                    else:
                        all_rows.append(clean_row)

    if header and all_rows:
        max_cols = max(len(header), max(len(r) for r in all_rows))
        clean_headers = []
        for i in range(max_cols):
            h = header[i] if i < len(header) and header[i] else f"Column_{i+1}"
            if h in clean_headers:
                h = f"{h}_{i+1}"
            clean_headers.append(h)
        padded = []
        for r in all_rows:
            if len(r) < max_cols:
                padded.append(r + [""] * (max_cols - len(r)))
            else:
                padded.append(r[:max_cols])
        return pd.DataFrame(padded, columns=clean_headers)

    # Fallback to text extraction if no structured table lines
    text_content = []
    with pdfplumber.open(file_path) as pdf:
        for page in pdf.pages:
            t = page.extract_text()
            if t:
                text_content.append(t)
    combined_text = "\n".join(text_content)
    if combined_text.strip():
        return _parse_ocr_text_to_frame(combined_text)

    raise ValueError("No table or text could be extracted from PDF statement")


def _read_import_frame(file_path: Path, sheet: str | None = None, use_gemini_ai: bool = False) -> tuple[pd.DataFrame, str, list[str]]:
    suffix = file_path.suffix.lower()

    # AI is opt-in per upload and only used for image/PDF statements. The local
    # parsers remain the default path for CSV, Excel and text exports.
    if use_gemini_ai and suffix in (".png", ".jpg", ".jpeg", ".webp", ".pdf"):
        df = parse_statement_with_gemini(file_path)
        df.columns = [str(c).strip() for c in df.columns]
        return df.dropna(how="all").reset_index(drop=True), "", []

    if suffix == ".csv":
        for enc in ["utf-8", "latin1", "cp1252"]:
            try:
                df = pd.read_csv(file_path, encoding=enc)
                df.columns = [str(c).strip() for c in df.columns]
                return df.dropna(how="all").reset_index(drop=True), "", []
            except Exception:
                continue
        df = pd.read_csv(file_path, sep=None, engine="python")
        df.columns = [str(c).strip() for c in df.columns]
        return df.dropna(how="all").reset_index(drop=True), "", []

    elif suffix in (".xlsx", ".xlsm"):
        workbook = pd.ExcelFile(file_path, engine="openpyxl")
        sheets = workbook.sheet_names
        if not sheets:
            raise ValueError("Workbook has no worksheets")
        selected = sheet if sheet in sheets else sheets[0]
        df = pd.read_excel(file_path, sheet_name=selected, engine="openpyxl")
        df.columns = [str(c).strip() for c in df.columns]
        return df.dropna(how="all").reset_index(drop=True), selected, sheets

    elif suffix == ".xls":
        workbook = pd.ExcelFile(file_path, engine="xlrd")
        sheets = workbook.sheet_names
        if not sheets:
            raise ValueError("Workbook has no worksheets")
        selected = sheet if sheet in sheets else sheets[0]
        df = pd.read_excel(file_path, sheet_name=selected, engine="xlrd")
        df.columns = [str(c).strip() for c in df.columns]
        return df.dropna(how="all").reset_index(drop=True), selected, sheets

    elif suffix == ".txt":
        try:
            df = pd.read_csv(file_path, sep=None, engine="python", encoding="utf-8")
        except Exception:
            text = file_path.read_text(encoding="utf-8", errors="ignore")
            df = _parse_ocr_text_to_frame(text)
        df.columns = [str(c).strip() for c in df.columns]
        return df.dropna(how="all").reset_index(drop=True), "", []

    elif suffix == ".pdf":
        df = _parse_pdf_to_frame(file_path)
        df.columns = [str(c).strip() for c in df.columns]
        return df.dropna(how="all").reset_index(drop=True), "", []

    elif suffix in (".png", ".jpg", ".jpeg", ".webp"):
        if not pytesseract or not Image:
            raise ValueError("Image OCR requires Pillow and pytesseract")
        img = Image.open(file_path)
        text = pytesseract.image_to_string(img)
        df = _parse_ocr_text_to_frame(text)
        df.columns = [str(c).strip() for c in df.columns]
        return df.dropna(how="all").reset_index(drop=True), "", []

    else:
        raise ValueError(f"Unsupported file format '{suffix}'")


@app.get("/api/import/capabilities")
def import_capabilities(user_id: str = Depends(require_auth)):
    tess_path = shutil.which("tesseract")
    ocr_ready = (pytesseract is not None and Image is not None and tess_path is not None)
    ocr_reason = None if ocr_ready else ("Tesseract binary not found on PATH" if not tess_path else "pytesseract/Pillow not installed")

    return {
        "supported_formats": [
            {"ext": ".csv", "name": "CSV Spreadsheet", "status": "available", "description": "Comma, tab, semicolon or pipe-delimited"},
            {"ext": ".xlsx", "name": "Excel Workbook", "status": "available", "description": "Modern Excel files (.xlsx)"},
            {"ext": ".xls", "name": "Excel 97-2003", "status": "available", "description": "Legacy Excel files (.xls)"},
            {"ext": ".pdf", "name": "PDF Statements", "status": "available", "description": "Table and text extraction from digital statements"},
            {"ext": ".txt", "name": "Text Statement", "status": "available", "description": "Delimited or fixed-width exports"},
            {"ext": ".png", "name": "PNG Image", "status": "available" if ocr_ready else "unavailable", "reason": ocr_reason, "description": "Photos & screenshots via OCR"},
            {"ext": ".jpg", "name": "JPG/JPEG Image", "status": "available" if ocr_ready else "unavailable", "reason": ocr_reason, "description": "Mobile camera capture & photos"},
            {"ext": ".jpeg", "name": "JPEG Image", "status": "available" if ocr_ready else "unavailable", "reason": ocr_reason, "description": "Mobile camera capture & photos"},
            {"ext": ".webp", "name": "WebP Image", "status": "available" if ocr_ready else "unavailable", "reason": ocr_reason, "description": "Modern image format"},
        ],
        "file_types": [".csv", ".xlsx", ".xls", ".pdf", ".txt", ".png", ".jpg", ".jpeg", ".webp"],
        "max_file_bytes": MAX_IMPORT_FILE_BYTES,
        "max_file_size_mb": 20,
        "brokers": IMPORT_BROKERS,
        "fields": IMPORT_FIELDS,
        "required_fields": REQUIRED_UPLOAD_FIELDS,
        "sample_data_available": True,
        "ocr_available": ocr_ready,
        "ocr_binary_path": tess_path,
        "camera_capture_supported": True,
    }


@app.get("/api/import/status")
def import_status(user_id: str = Depends(require_auth)):
    user = db.get_user_by_id(user_id) or {}
    batches = db.list_user_batches(user_id)
    active_batch = next((b for b in batches if b.get("status") == "confirmed"), None)
    runs = db.list_user_runs(user_id, limit=5)
    mode = user.get("dataset_mode") or ("imported" if active_batch else "empty")
    return {
        "active_dataset": mode,
        "active_batch": active_batch,
        "import_history": batches,
        "recent_calculations": runs,
        "sample_data_available": True,
    }


@app.post("/api/import/load-sample")
@app.post("/api/import/reset-sample")
def load_sample_data_for_user(user_id: str = Depends(require_auth)):
    """Loads isolated sample portfolio data into the authenticated user's workspace."""
    for b in db.list_user_batches(user_id):
        if b.get("status") == "confirmed":
            db.upsert_import_batch(
                batch_id=b["batch_id"],
                user_id=user_id,
                status="archived",
                row_count=b.get("row_count", 0),
                file_names=b.get("file_names", []),
                created_at=b.get("created_at"),
                confirmed_at=b.get("confirmed_at"),
            )

    normalized = normalize_all()
    records = normalized.fillna("").to_dict(orient="records")
    db.replace_user_trades(user_id, None, records)
    extra = {
        key: SAMPLE_DATA_DIR / f"{key}.csv"
        for key in ("corporate_actions", "foreign_dividends", "interactive_brokers_trades")
        if (SAMPLE_DATA_DIR / f"{key}.csv").exists()
    }
    run_id = _run_user_calculations(user_id, batch_id=None, dataset_mode="sample", extra_csvs=extra)
    db.update_user_fields(user_id, dataset_mode="sample", active_batch_id=None)
    return {
        "status": "loaded",
        "active_dataset": "sample",
        "run_id": run_id,
        "message": "Sample portfolio loaded and tax summary prepared in your workspace.",
    }


@app.post("/api/import/batches", status_code=201)
def create_import_batch(user_id: str = Depends(require_auth)):
    batch_id = str(uuid.uuid4())
    directory = _batch_dir(user_id, batch_id)
    now = datetime.utcnow().isoformat() + "Z"
    batch = {
        "id": batch_id,
        "user_id": user_id,
        "status": "created",
        "created_at": now,
        "files": [],
    }
    _save_batch(directory, batch)
    return batch


@app.get("/api/import/batches/{batch_id}")
def get_import_batch(batch_id: str, user_id: str = Depends(require_auth)):
    directory, batch = _load_batch(user_id, batch_id)
    return batch


async def _extract_uploaded_file(request: Request) -> tuple[str, bytes]:
    """Extract uploaded file from multipart/form-data or binary body without third-party dependencies."""
    content_type = request.headers.get("content-type", "")
    body = await request.body()
    if not body:
        raise HTTPException(status_code=400, detail="Empty upload body received")

    if "multipart/form-data" in content_type:
        header_bytes = f"Content-Type: {content_type}\r\n\r\n".encode("latin1", errors="replace")
        msg = email.message_from_bytes(header_bytes + body, policy=policy.default)
        for part in msg.iter_parts():
            fn = part.get_filename()
            payload = part.get_payload(decode=True)
            if fn and payload is not None:
                return fn, payload
            cd = part.get("Content-Disposition", "")
            if 'name="file"' in cd or 'filename=' in cd:
                match = re.search(r'filename="?([^";\r\n]+)"?', cd)
                filename = match.group(1) if match else "statement.csv"
                if payload is not None:
                    return filename, payload
        raise HTTPException(status_code=400, detail="No statement file found in multipart upload")
    else:
        filename = (
            request.headers.get("x-filename")
            or request.query_params.get("filename")
            or "statement.csv"
        )
        return filename, body


@app.post("/api/import/batches/{batch_id}/files", status_code=201)
async def upload_import_file(
    batch_id: str,
    request: Request,
    user_id: str = Depends(require_auth),
):
    directory, batch = _load_batch(user_id, batch_id)
    raw_filename, content = await _extract_uploaded_file(request)
    filename = Path(raw_filename).name
    suffix = Path(filename).suffix.lower()
    allowed_suffixes = {".csv", ".xlsx", ".xls", ".pdf", ".txt", ".png", ".jpg", ".jpeg", ".webp"}
    if suffix not in allowed_suffixes:
        raise HTTPException(
            status_code=415,
            detail=f"Format '{suffix}' not supported. Allowed formats: {', '.join(sorted(allowed_suffixes))}",
        )
    if len(content) > MAX_IMPORT_FILE_BYTES:
        raise HTTPException(status_code=413, detail="File exceeds the 20 MB limit")
    use_gemini_ai = request.headers.get("x-ai-document-assistance", "").strip().lower() == "true"
    if use_gemini_ai and not gemini_ready():
        raise HTTPException(status_code=503, detail="Gemini document assistance is not configured. Add GEMINI_API_KEY to the server environment and restart the app.")
    if use_gemini_ai and suffix not in {".pdf", ".png", ".jpg", ".jpeg", ".webp"}:
        raise HTTPException(status_code=415, detail="Gemini document assistance is available for PDF and photo files only")
    file_id = str(uuid.uuid4())
    stored_name = file_id + suffix
    storage_key = ""

    with tempfile.TemporaryDirectory(prefix="captax_up_") as tmp:
        tmp_target = Path(tmp) / stored_name
        tmp_target.write_bytes(content)
        try:
            frame, sheet, sheets = _read_import_frame(tmp_target, use_gemini_ai=use_gemini_ai)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Could not read statement: {exc}")

        if frame.empty:
            raise HTTPException(status_code=400, detail="Statement contains no data rows")

        if storage.supabase_storage_configured():
            storage_key = storage.object_key_for_file(user_id, batch_id, stored_name)
            ctype = request.headers.get("content-type", "").split(";")[0].strip() or "application/octet-stream"
            if "multipart/form-data" in ctype:
                ctype = "application/octet-stream"
            storage.upload_bytes(storage_key, content, content_type=ctype)
        else:
            directory.mkdir(parents=True, exist_ok=True)
            (directory / stored_name).write_bytes(content)

    columns = [str(c) for c in frame.columns]
    auto_broker, auto_map = auto_detect_mapping(columns)

    descriptor = {
        "id": file_id,
        "filename": filename,
        "stored_name": stored_name,
        "storage_key": storage_key,
        "row_count": len(frame),
        "columns": columns,
        "sheet": sheet,
        "sheets": sheets,
        "broker": auto_broker,
        "mapping": auto_map,
        "excluded_rows": [],
        "status": "mapped" if all(f in auto_map for f in REQUIRED_UPLOAD_FIELDS) else "uploaded",
        "ai_assisted": use_gemini_ai,
    }
    batch["files"].append(descriptor)
    batch["status"] = "uploading"
    _save_batch(directory, batch)
    return descriptor


def _materialize_batch_file(directory: Path, item: dict, tmp_dir: Path) -> Path:
    """Download statement from private Supabase Storage to tmp_dir, or read local dev file."""
    storage_key = item.get("storage_key")
    if storage_key and storage.supabase_storage_configured():
        raw_bytes = storage.download_bytes(storage_key)
        dest = tmp_dir / item["stored_name"]
        dest.write_bytes(raw_bytes)
        return dest
    local_path = directory / item["stored_name"]
    if not local_path.exists():
        raise FileNotFoundError("Uploaded statement file is no longer available.")
    return local_path


def _get_batch_file(batch: dict, file_id: str) -> dict:
    match = next((item for item in batch["files"] if item["id"] == file_id), None)
    if not match:
        raise HTTPException(status_code=404, detail="File not found in this batch")
    return match


@app.get("/api/import/batches/{batch_id}/files/{file_id}/preview")
def preview_import_file(batch_id: str, file_id: str, sheet: str | None = None, user_id: str = Depends(require_auth)):
    directory, batch = _load_batch(user_id, batch_id)
    item = _get_batch_file(batch, file_id)
    selected_sheet = sheet or item.get("sheet")
    if sheet and sheet not in item.get("sheets", []):
        raise HTTPException(status_code=422, detail="Requested worksheet is not present in this file")
    with tempfile.TemporaryDirectory(prefix="captax_prev_") as tmp:
        file_path = _materialize_batch_file(directory, item, Path(tmp))
        frame, selected_sheet, sheets = _read_import_frame(file_path, selected_sheet)
    item["sheet"] = selected_sheet
    item["columns"] = [str(c) for c in frame.columns]
    item["row_count"] = len(frame)
    _save_batch(directory, batch)
    return {
        "file_id": file_id,
        "filename": item["filename"],
        "sheet": selected_sheet,
        "sheets": item.get("sheets", []),
        "columns": item["columns"],
        "row_count": len(frame),
        "broker": item.get("broker", "Other"),
        "mapping": item.get("mapping", {}),
        "excluded_rows": item.get("excluded_rows", []),
        "rows": frame.head(20).fillna("").to_dict(orient="records"),
    }


@app.put("/api/import/batches/{batch_id}/files/{file_id}/mapping")
def map_import_file(batch_id: str, file_id: str, body: ImportMapping, user_id: str = Depends(require_auth)):
    directory, batch = _load_batch(user_id, batch_id)
    item = _get_batch_file(batch, file_id)
    bad_fields = set(body.columns) - set(IMPORT_FIELDS)
    if bad_fields:
        raise HTTPException(status_code=422, detail=f"Unknown target fields: {', '.join(sorted(bad_fields))}")
    bad_columns = set(body.columns.values()) - set(item["columns"])
    if bad_columns:
        raise HTTPException(status_code=422, detail=f"Unknown source columns: {', '.join(sorted(bad_columns))}")

    # Normalize aliases: side -> transaction_type, currency -> price_currency
    field_aliases = {"side": "transaction_type", "currency": "price_currency"}
    canonical_mapping = {}
    for k, v in body.columns.items():
        canonical_k = field_aliases.get(k, k)
        canonical_mapping[canonical_k] = v

    item["broker"] = body.broker if body.broker in IMPORT_BROKERS else "Other"
    item["mapping"] = canonical_mapping
    item["excluded_rows"] = [int(r) for r in body.excluded_rows]
    item["status"] = "mapped"
    batch["status"] = "mapping"
    _save_batch(directory, batch)
    return {
        "file_id": file_id,
        "broker": item["broker"],
        "mapping": item["mapping"],
        "excluded_rows": item["excluded_rows"],
        "status": item["status"],
    }


def _validate_batch_frames(directory: Path, batch: dict) -> tuple[list[pd.DataFrame], list[dict], list[dict]]:
    frames = []
    errors = []
    reports = []
    with tempfile.TemporaryDirectory(prefix="captax_val_") as tmp:
        tmp_dir = Path(tmp)
        for item in batch["files"]:
            try:
                file_path = _materialize_batch_file(directory, item, tmp_dir)
                raw, sheet, _ = _read_import_frame(file_path, item.get("sheet"))
                inspection = inspect_uploaded_frame(
                    raw,
                    item.get("mapping", {}),
                    broker=item.get("broker", "Other"),
                    excluded_rows=item.get("excluded_rows", []),
                )
                inspection["file_id"] = item["id"]
                inspection["filename"] = item["filename"]
                reports.append(inspection)

                if not inspection["valid"]:
                    item["status"] = "invalid"
                    errors.append({
                        "file_id": item["id"],
                        "filename": item["filename"],
                        "error": f"{len(inspection['errors'])} validation errors found in statement rows",
                        "details": inspection["errors"][:10],
                    })
                else:
                    normalized = normalize_uploaded_frame(
                        raw,
                        item.get("mapping", {}),
                        broker=item.get("broker", "Other"),
                        source_file_id=item["id"],
                        import_batch_id=batch["id"],
                        source_sheet=sheet,
                        excluded_rows=item.get("excluded_rows", []),
                    )
                    frames.append(normalized)
                    item["status"] = "valid"
            except Exception as exc:
                item["status"] = "invalid"
                errors.append({"file_id": item["id"], "filename": item["filename"], "error": str(exc), "details": []})
    return frames, errors, reports


@app.post("/api/import/batches/{batch_id}/validate")
def validate_import_batch(batch_id: str, user_id: str = Depends(require_auth)):
    directory, batch = _load_batch(user_id, batch_id)
    if not batch["files"]:
        raise HTTPException(status_code=400, detail="Upload at least one file first")
    frames, errors, reports = _validate_batch_frames(directory, batch)
    batch["status"] = "validated" if not errors else "invalid"
    _save_batch(directory, batch)
    total_valid_rows = sum(len(f) for f in frames)
    return {
        "batch_id": batch_id,
        "valid": not errors,
        "row_count": total_valid_rows,
        "files": batch["files"],
        "reports": reports,
        "errors": errors,
    }


@app.post("/api/import/batches/{batch_id}/confirm")
async def confirm_import_batch(batch_id: str, user_id: str = Depends(require_auth)):
    directory, batch = _load_batch(user_id, batch_id)
    frames, errors, _ = _validate_batch_frames(directory, batch)
    if errors or not frames:
        _save_batch(directory, batch)
        raise HTTPException(status_code=422, detail={"message": "Import validation failed", "errors": errors})
    imported = pd.concat(frames, ignore_index=True)
    imported = imported.sort_values(["symbol", "trade_date"]).reset_index(drop=True)
    db.replace_user_trades(user_id, batch_id, imported.fillna("").to_dict(orient="records"))
    confirmed_at = datetime.utcnow().isoformat() + "Z"
    batch["status"] = "confirmed"
    batch["confirmed_at"] = confirmed_at
    _save_batch(directory, batch)
    db.update_user_fields(user_id, dataset_mode="imported", active_batch_id=batch_id)
    run_id = await asyncio.to_thread(_run_user_calculations, user_id, batch_id, "imported")
    return {
        "batch_id": batch_id,
        "run_id": run_id,
        "status": "confirmed",
        "row_count": len(imported),
        "message": "Your statements have been imported and your tax summary is ready.",
    }


@app.post("/api/tax/calculate")
@app.post("/pipeline/run")
async def calculate_user_taxes(user_id: str = Depends(require_auth)):
    """Recomputes capital gains, DTAA relief, and tax summaries for the authenticated customer."""
    user = db.get_user_by_id(user_id) or {}
    dataset_mode = user.get("dataset_mode") or "imported"
    batch_id = user.get("active_batch_id")
    run_id = await asyncio.to_thread(_run_user_calculations, user_id, batch_id, dataset_mode)
    return {
        "status": "completed",
        "run_id": run_id,
        "message": "Your tax summary and portfolio calculations are up to date.",
    }


# ---------------------------------------------------------------------------
# Data endpoints — all protected & scoped to authenticated user
# ---------------------------------------------------------------------------
@app.get("/data/trades")
def get_trades(user_id: str = Depends(require_auth)):
    return _read_csv_as_records("normalized_trades.csv", user_id)


@app.get("/data/realized-gains")
def get_realized_gains(user_id: str = Depends(require_auth)):
    return _read_csv_as_records("realized_gains.csv", user_id)


@app.get("/data/tax-summary")
def get_tax_summary(user_id: str = Depends(require_auth)):
    return _read_csv_as_records("tax_summary.csv", user_id)


@app.get("/data/dtaa-relief")
def get_dtaa_relief(user_id: str = Depends(require_auth)):
    dtaa_recs = db.get_user_report_records(user_id, "dtaa_relief")
    if not dtaa_recs:
        return []
    df = pd.DataFrame(dtaa_recs)
    div_recs = db.get_user_report_records(user_id, "foreign_dividends")
    if div_recs:
        div_df = pd.DataFrame(div_recs)
        cols_to_use = [
            c for c in [
                "TDS Certificate Ref", "Payment Date",
                "Gross Dividend (USD)", "Withholding Tax (USD)",
                "Net Dividend (USD)", "USD-INR Rate",
            ] if c in div_df.columns
        ]
        if "TDS Certificate Ref" in cols_to_use:
            df = pd.merge(df, div_df[cols_to_use], on="TDS Certificate Ref", how="left")
    return df.fillna("").to_dict(orient="records")


@app.get("/data/disclosure-summary")
def get_disclosure_summary(user_id: str = Depends(require_auth)):
    return {"report": db.get_user_report_text(user_id, "disclosure_summary")}


@app.get("/data/brokers")
def get_brokers(user_id: str = Depends(require_auth)):
    trades = db.get_user_trades(user_id)
    if not trades:
        return []
    df = pd.DataFrame(trades)
    brokers_meta = []
    default_brokers = {
        "Zerodha":            {"country": "India",       "currency": "INR", "type": "Discount Broker",         "icon": "kite"},
        "Groww":              {"country": "India",       "currency": "INR", "type": "Direct MF & Stock",        "icon": "groww"},
        "ICICI Direct":       {"country": "India",       "currency": "INR", "type": "Full-Service Banking",     "icon": "icici"},
        "Interactive Brokers":{"country": "USA / Global","currency": "USD", "type": "Foreign Equity & Options", "icon": "ibkr"},
    }
    grouped = df.groupby("broker")
    for broker_name, meta in default_brokers.items():
        if broker_name in grouped.groups:
            b_df = grouped.get_group(broker_name)
            brokers_meta.append({
                "broker":          broker_name,
                "status":          "Connected",
                "country":         meta["country"],
                "currency":        meta["currency"],
                "type":            meta["type"],
                "icon":            meta["icon"],
                "trades_count":    int(len(b_df)),
                "symbols_count":   int(b_df["symbol"].nunique()),
                "last_trade_date": str(b_df["trade_date"].max()) if "trade_date" in b_df.columns else "N/A",
                "total_volume_inr": float(b_df["gross_amount_inr"].sum()) if "gross_amount_inr" in b_df.columns else 0.0,
            })
        else:
            brokers_meta.append({
                "broker":          broker_name,
                "status":          "Configured",
                "country":         meta["country"],
                "currency":        meta["currency"],
                "type":            meta["type"],
                "icon":            meta["icon"],
                "trades_count":    0,
                "symbols_count":   0,
                "last_trade_date": "N/A",
                "total_volume_inr": 0.0,
            })
    return brokers_meta


@app.get("/data/holdings")
def get_holdings(user_id: str = Depends(require_auth)):
    return _get_holdings_raw(user_id)


@app.get("/data/portfolio")
def get_portfolio(user_id: str = Depends(require_auth)):
    tax_recs = db.get_user_report_records(user_id, "tax_summary")
    dtaa_recs = db.get_user_report_records(user_id, "dtaa_relief")

    total_tax_inr = total_ltcg_tax_inr = total_stcg_tax_inr = 0.0
    total_ltcg_gain_inr = total_stcg_gain_inr = 0.0
    fys = []

    if tax_recs:
        tdf = pd.DataFrame(tax_recs)
        total_tax_inr       = float(pd.to_numeric(tdf["total_tax_inr"], errors="coerce").fillna(0).sum())
        total_ltcg_tax_inr  = float(pd.to_numeric(tdf["ltcg_tax_inr"], errors="coerce").fillna(0).sum())
        total_stcg_tax_inr  = float(pd.to_numeric(tdf["stcg_tax_inr"], errors="coerce").fillna(0).sum())
        total_ltcg_gain_inr = float(pd.to_numeric(tdf["ltcg_gain_inr"], errors="coerce").fillna(0).sum())
        total_stcg_gain_inr = float(pd.to_numeric(tdf["stcg_gain_inr"], errors="coerce").fillna(0).sum())
        fys = tdf["financial_year"].tolist()

    total_dtaa_relief_inr = total_dtaa_net_tax_inr = total_gross_dividend_inr = 0.0
    if dtaa_recs:
        ddf = pd.DataFrame(dtaa_recs)
        total_dtaa_relief_inr    = float(pd.to_numeric(ddf["dtaa_relief_inr"], errors="coerce").fillna(0).sum())
        total_dtaa_net_tax_inr   = float(pd.to_numeric(ddf["net_indian_tax_payable_inr"], errors="coerce").fillna(0).sum())
        total_gross_dividend_inr = float(pd.to_numeric(ddf["gross_dividend_inr"], errors="coerce").fillna(0).sum())

    holdings = _get_holdings_raw(user_id)
    total_invested_inr = sum(h["invested_amount_inr"] for h in holdings)

    total_tax_payable = round(total_tax_inr + total_dtaa_net_tax_inr, 2)
    net_total_gains   = total_ltcg_gain_inr + total_stcg_gain_inr + total_gross_dividend_inr
    effective_tax_rate = round((total_tax_payable / net_total_gains) * 100, 2) if net_total_gains > 0 else 0.0

    usd_inr_rate = 83.50
    div_recs = db.get_user_report_records(user_id, "foreign_dividends")
    if div_recs:
        div_df = pd.DataFrame(div_recs)
        if "USD-INR Rate" in div_df.columns and not div_df["USD-INR Rate"].dropna().empty:
            usd_inr_rate = float(pd.to_numeric(div_df["USD-INR Rate"], errors="coerce").dropna().iloc[-1])

    return {
        "total_tax_payable_all_fys_inr": total_tax_payable,
        "total_capital_gains_tax_inr":   round(total_tax_inr, 2),
        "total_ltcg_tax_inr":            round(total_ltcg_tax_inr, 2),
        "total_stcg_tax_inr":            round(total_stcg_tax_inr, 2),
        "total_ltcg_gain_inr":           round(total_ltcg_gain_inr, 2),
        "total_stcg_gain_inr":           round(total_stcg_gain_inr, 2),
        "total_dtaa_relief_inr":         round(total_dtaa_relief_inr, 2),
        "total_dtaa_net_tax_inr":        round(total_dtaa_net_tax_inr, 2),
        "total_gross_dividend_inr":      round(total_gross_dividend_inr, 2),
        "total_invested_inr":            round(total_invested_inr, 2),
        "effective_tax_rate_pct":        effective_tax_rate,
        "usd_inr_rate":                  round(usd_inr_rate, 2),
        "financial_years":               fys,
        "holdings_count":                len(holdings),
    }


def _get_holdings_raw(user_id: str):
    """Internal holdings fetch scoped to authenticated user."""
    recs = db.get_user_report_records(user_id, "adjusted_trades")
    if not recs:
        recs = db.get_user_trades(user_id)
    if not recs:
        return []
    df = pd.DataFrame(recs)
    df["quantity"] = pd.to_numeric(df["quantity"], errors="coerce").fillna(0)
    if "price_inr" in df.columns:
        df["price_inr"] = pd.to_numeric(df["price_inr"], errors="coerce").fillna(0)
    df["signed_qty"] = df["quantity"] * df["transaction_type"].map({"BUY": 1, "SELL": -1})
    holdings = []
    for (broker, symbol), g in df.groupby(["broker", "symbol"]):
        net_qty = g["signed_qty"].sum()
        if net_qty > 0.0001:
            buys = g[g["transaction_type"] == "BUY"]
            total_buy_cost = (buys["quantity"] * buys["price_inr"]).sum() if "price_inr" in buys.columns else 0.0
            total_buy_qty  = buys["quantity"].sum()
            avg_price_inr  = total_buy_cost / total_buy_qty if total_buy_qty > 0 else 0.0
            invested_inr   = float(net_qty * avg_price_inr)
            company_name   = (
                g["company_name"].dropna().iloc[0]
                if "company_name" in g.columns and not g["company_name"].dropna().empty
                else symbol
            )
            holdings.append({
                "broker": broker, "symbol": symbol, "company_name": company_name,
                "quantity": float(net_qty), "avg_price_inr": round(float(avg_price_inr), 2),
                "invested_amount_inr": round(invested_inr, 2),
                "currency": g["price_currency"].iloc[0] if "price_currency" in g.columns else "INR",
                "last_trade_date": str(g["trade_date"].max()),
            })
    return sorted(holdings, key=lambda x: x["invested_amount_inr"], reverse=True)


@app.get("/data/recent-transactions")
def get_recent_transactions(user_id: str = Depends(require_auth)):
    txs = []

    dtaa_recs = db.get_user_report_records(user_id, "dtaa_relief")
    div_recs  = db.get_user_report_records(user_id, "foreign_dividends")
    if dtaa_recs and div_recs:
        dtaa_df = pd.DataFrame(dtaa_recs)
        div_df  = pd.DataFrame(div_recs)
        merged  = pd.merge(dtaa_df, div_df, on="TDS Certificate Ref", how="left")
        for idx, row in merged.iterrows():
            date_raw = str(row.get("Payment Date", ""))
            try:
                date_std = pd.to_datetime(date_raw).strftime("%Y-%m-%d")
            except Exception:
                date_std = date_raw or "2024-01-01"
            sec    = str(row.get("Security_x", row.get("Security", "")))
            ticker = sec.split(" - ")[0] if " - " in sec else sec[:5]
            name   = sec.split(" - ")[1] if " - " in sec else sec
            gross_inr        = float(row.get("gross_dividend_inr") or 0.0)
            tax_withheld_inr = float(row.get("foreign_tax_withheld_inr") or 0.0)
            gross_usd        = float(row.get("Gross Dividend (USD)") or 0.0) if "Gross Dividend (USD)" in row else 0.0
            txs.append({
                "id": f"div-{row.get('TDS Certificate Ref', idx)}",
                "date": date_std, "ticker": ticker, "name": name,
                "broker": "Interactive Brokers", "type": "DIVIDEND",
                "category": "Foreign Dividend",
                "gross_amount_inr": round(gross_inr, 2),
                "gross_amount_usd": round(gross_usd, 2),
                "is_positive": True,
                "display_amount": f"+ ₹{gross_inr:,.2f}",
                "subline": f"US Withheld -₹{tax_withheld_inr:,.2f} • 25% DTAA",
            })

    gains_recs = db.get_user_report_records(user_id, "realized_gains")
    if gains_recs:
        gdf = pd.DataFrame(gains_recs)
        for idx, row in gdf.iterrows():
            raw_gain = row.get("realized_gain_inr")
            if raw_gain == "" or raw_gain is None or pd.isna(raw_gain):
                continue
            date_raw = str(row.get("sell_date", ""))
            try:
                date_std = pd.to_datetime(date_raw).strftime("%Y-%m-%d")
            except Exception:
                date_std = date_raw
            ticker   = str(row.get("symbol", ""))
            broker   = str(row.get("broker", "Broker"))
            gain_inr = float(raw_gain)
            sale_inr = float(row.get("sale_value_inr") or 0.0)
            days     = float(row.get("holding_period_days") or 0)
            term     = "LTCG" if days > 365 else "STCG"
            is_pos   = gain_inr >= 0
            txs.append({
                "id": f"trade-{ticker}-{date_std}-{idx}",
                "date": date_std, "ticker": ticker,
                "name": f"{ticker} ({term})", "broker": broker,
                "type": "SELL_GAIN" if is_pos else "SELL_LOSS",
                "category": f"Equity Sale ({term})",
                "gross_amount_inr": round(abs(gain_inr), 2),
                "gross_amount_usd": round(abs(gain_inr) / 83.5, 2),
                "is_positive": is_pos,
                "display_amount": f"{'+ ' if is_pos else '- '}₹{abs(gain_inr):,.2f}",
                "subline": f"Sale ₹{sale_inr:,.2f} • {int(days)}d holding",
            })

    return sorted(txs, key=lambda x: x["date"], reverse=True)


@app.on_event("startup")
def _seed_optional_demo_account() -> None:
    """Optionally create/populate a demo account from DEMO_ADMIN_EMAIL & DEMO_ADMIN_PASSWORD."""
    demo_email = os.environ.get("DEMO_ADMIN_EMAIL", "").strip().lower()
    demo_pwd = os.environ.get("DEMO_ADMIN_PASSWORD", "")
    if not demo_email or not demo_pwd or not EMAIL_RE.match(demo_email) or len(demo_pwd) < 8:
        return
    try:
        user = db.get_user_by_email(demo_email)
        if not user:
            pw_hash = bcrypt.hashpw(demo_pwd.encode(), bcrypt.gensalt()).decode()
            user = db.create_user(
                email=demo_email,
                password_hash=pw_hash,
                full_name="Demo Portfolio",
                email_verified=True,
            )
            logger.info("Initialized configured demo account.")
        if (user.get("dataset_mode") or "empty") == "empty":
            load_sample_data_for_user(user["id"])
            logger.info("Populated sample portfolio for configured demo account.")
    except Exception as exc:
        logger.warning(f"Optional demo account setup skipped: {exc}")
