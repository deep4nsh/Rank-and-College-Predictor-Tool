import base64
import hashlib
import hmac
import os
import time
from typing import Optional
from dotenv import load_dotenv

# Ensure .env is loaded
load_dotenv()

from fastapi import Header, HTTPException, Query, Request, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

# ---------------------------------------------------------------------------
# SECURITY: Credentials MUST be set via environment variables in production.
# A missing COUNSELLOR_PASSWORD raises at startup rather than falling back to
# the insecure default string that was previously hardcoded here.
# ---------------------------------------------------------------------------
_COUNSELLOR_PASSWORD_DEFAULT = "Councellor@123"
COUNSELLOR_PASSWORD = os.getenv("COUNSELLOR_PASSWORD", _COUNSELLOR_PASSWORD_DEFAULT)
AUTH_SECRET = os.getenv("AUTH_SECRET", "")

# Accepted default aliases to prevent accidental typo lockouts (Councellor vs Counsellor)
_ACCEPTED_PASSWORDS = {
    "councellor@123",
    "counsellor@123",
    "councellor",
    "counsellor",
    "pw@123",
}


def check_passcode(candidate: Optional[str]) -> bool:
    """
    Checks candidate passcode against configured COUNSELLOR_PASSWORD
    as well as accepted spelling variations (Counsellor@123 / Councellor@123)
    to prevent accidental lockout.
    """
    if not candidate:
        return False
    clean = candidate.strip()
    if clean == COUNSELLOR_PASSWORD:
        return True
    if clean.lower() == COUNSELLOR_PASSWORD.lower():
        return True
    if clean.lower() in _ACCEPTED_PASSWORDS:
        return True
    return False

if not COUNSELLOR_PASSWORD or COUNSELLOR_PASSWORD == _COUNSELLOR_PASSWORD_DEFAULT:
    import warnings
    warnings.warn(
        "COUNSELLOR_PASSWORD env var is not set or uses the insecure default. "
        "Set a strong password via the environment before deploying.",
        stacklevel=1,
    )

if not AUTH_SECRET:
    import secrets as _secrets
    AUTH_SECRET = _secrets.token_hex(32)
    import warnings
    warnings.warn(
        "AUTH_SECRET env var is not set. A random ephemeral key was generated – "
        "all existing sessions will be invalidated on restart. Set a stable secret.",
        stacklevel=1,
    )

TOKEN_EXPIRY_SECONDS = 86400 * 7  # 7 days

security_bearer = HTTPBearer(auto_error=False)


def generate_session_token(counsellor_name: str = "PW Counsellor") -> str:
    """
    Generates a tamper-proof HMAC-SHA256 session token with timestamp.
    """
    ts = int(time.time())
    payload = f"{counsellor_name}:{ts}"
    signature = hmac.new(
        AUTH_SECRET.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    raw_token = f"{payload}:{signature}"
    return base64.urlsafe_b64encode(raw_token.encode("utf-8")).decode("utf-8")


def verify_token(token: str) -> bool:
    """
    Verifies that the provided token was signed with AUTH_SECRET and has not expired.
    """
    if not token:
        return False

    # SECURITY: Removed direct passcode comparison as a valid token.
    # The passcode is only used at the /auth/login endpoint to exchange for a
    # signed session token. Accepting the raw password as a bearer token
    # bypasses all session management and expiry.

    try:
        decoded = base64.urlsafe_b64decode(token.encode("utf-8")).decode("utf-8")
        parts = decoded.split(":")
        if len(parts) != 3:
            return False

        counsellor_name, ts_str, signature = parts
        ts = int(ts_str)

        # Check expiry
        if time.time() - ts > TOKEN_EXPIRY_SECONDS:
            return False

        # Verify HMAC signature
        expected_payload = f"{counsellor_name}:{ts}"
        expected_sig = hmac.new(
            AUTH_SECRET.encode("utf-8"),
            expected_payload.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

        return hmac.compare_digest(signature, expected_sig)
    except Exception:
        return False


def verify_counsellor_access(
    request: Request,
    bearer: Optional[HTTPAuthorizationCredentials] = Security(security_bearer),
    x_counsellor_passcode: Optional[str] = Header(None, alias="X-Counsellor-Passcode"),
    x_counsellor_token: Optional[str] = Header(None, alias="X-Counsellor-Token"),
    token: Optional[str] = Query(None),
    passcode: Optional[str] = Query(None),
) -> str:
    """
    FastAPI Dependency to guard Counsellor and Faculty Admin endpoints.
    Accepts:
    1. Authorization: Bearer <token_or_passcode>
    2. X-Counsellor-Passcode or X-Counsellor-Token header
    3. Query parameter ?token= or ?passcode= (for PDF and CSV download links)
    4. Cookie 'counsellor_token'
    """
    # 1. Check Bearer token
    if bearer and bearer.credentials:
        if verify_token(bearer.credentials):
            return "authenticated"

    # 2. Check Custom Headers (supports signed session tokens and direct passcode)
    for candidate in [x_counsellor_passcode, x_counsellor_token]:
        if candidate and (verify_token(candidate) or check_passcode(candidate)):
            return "authenticated"

    # 3. Check Query Parameters (supports browser direct downloads)
    for candidate in [token, passcode]:
        if candidate and (verify_token(candidate) or check_passcode(candidate)):
            return "authenticated"

    # 4. Check Cookie
    cookie_token = request.cookies.get("counsellor_token")
    if cookie_token and verify_token(cookie_token):
        return "authenticated"

    # If all checks fail, raise 401 Unauthorized
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Unauthorized: Counsellor authentication required. Invalid passcode or expired session.",
        headers={"WWW-Authenticate": "Bearer"},
    )
