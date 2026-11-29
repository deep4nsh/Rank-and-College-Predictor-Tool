import os
from pathlib import Path
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from backend.app.api.v1.counsellor import router as counsellor_router
from backend.app.api.v1.ingest import router as ingest_router
from backend.app.api.v1.keys import router as keys_router
from backend.app.api.v1.predictor import router as predictor_router
from backend.app.api.v1.submissions import router as submissions_router
from backend.app.db.models import Base
from backend.app.db.session import engine
from backend.app.core.security_headers import SecurityHeadersMiddleware
from backend.app.core.rate_limit import RateLimitMiddleware

# Initialize Database Schema (clean, no mock student leads auto-seeded)
Base.metadata.create_all(bind=engine)

_ENVIRONMENT = os.getenv("ENVIRONMENT", "development")

# Parse allowed CORS origins from env var (comma-separated); default to same-origin only.
_cors_origins_raw = os.getenv("CORS_ORIGINS", "")
_allow_origins: list[str] = (
    [o.strip() for o in _cors_origins_raw.split(",") if o.strip()]
    if _cors_origins_raw.strip() and _cors_origins_raw.strip() != "*"
    else []
)
_allow_all_origins = _cors_origins_raw.strip() == "*"

app = FastAPI(
    title="Physics Wallah (PW) In-House GATE Rank, College & PSU Predictor",
    description="Deterministic exam-day evaluation, multi-session normalization, and 3-tier COAP/CCMT/PSU decision engine.",
    version="1.0.0",
    # Disable interactive docs in production to avoid leaking schema info
    docs_url=None if _ENVIRONMENT == "production" else "/docs",
    redoc_url=None if _ENVIRONMENT == "production" else "/redoc",
    openapi_url=None if _ENVIRONMENT == "production" else "/openapi.json",
)

# SECURITY: allow_credentials=True + allow_origins=["*"] is rejected by browsers
# and is a security misconfiguration. Use explicit origins instead.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"] if _allow_all_origins else _allow_origins,
    allow_credentials=False,  # Must be False when allow_origins is ["*"]
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Counsellor-Passcode", "X-Counsellor-Token"],
)

# Rate-limiting (must come AFTER CORS so OPTIONS pre-flights are not counted)
app.add_middleware(RateLimitMiddleware)
# Security headers on every response
app.add_middleware(SecurityHeadersMiddleware)


@app.middleware("http")
async def handle_head_requests_middleware(request: Request, call_next):
    """
    Ensures full compatibility with uptime monitors (UptimeRobot, BetterUptime)
    that issue HTTP HEAD requests across any endpoint.
    """
    if request.method == "HEAD":
        request.scope["method"] = "GET"
        response = await call_next(request)
        headers = dict(response.headers)
        headers["content-length"] = "0"
        return Response(content=b"", status_code=response.status_code, headers=headers)
    return await call_next(request)

# Register REST Routers
app.include_router(predictor_router, prefix="/api/v1")
app.include_router(keys_router, prefix="/api/v1")
app.include_router(submissions_router, prefix="/api/v1")
app.include_router(counsellor_router, prefix="/api/v1")
app.include_router(ingest_router, prefix="/api/v1")

# Static Assets and Web Application
STATIC_DIR = Path(__file__).resolve().parent / "static"
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

PORTAL_MODE = os.getenv("PORTAL_MODE", "both").lower().strip()


NO_CACHE_HEADERS = {
    "Cache-Control": "no-cache, no-store, must-revalidate",
    "Pragma": "no-cache",
    "Expires": "0",
}


@app.api_route("/favicon.ico", methods=["GET", "HEAD"], include_in_schema=False)
@app.api_route("/favicon.png", methods=["GET", "HEAD"], include_in_schema=False)
@app.api_route("/favicon.svg", methods=["GET", "HEAD"], include_in_schema=False)
def serve_favicon():
    return Response(content=b"", status_code=204)


@app.api_route("/", methods=["GET", "HEAD"])
def serve_root():
    """
    Dynamically routes root URL '/' based on PORTAL_MODE:
    - 'student': serves Student Exam Portal
    - 'counsellor': serves Counsellor Operations Station
    - 'both': defaults to Student Portal with counsellor reachable at /counsellor
    """
    if PORTAL_MODE == "counsellor":
        return serve_counsellor_portal()
    return serve_student_portal()


@app.api_route("/student", methods=["GET", "HEAD"])
def serve_student_portal():
    """
    Serves the Student Exam Portal: personal info, CBT response form,
    TCS Digialm response parser, scorecards, and admission forecasts.
    """
    if PORTAL_MODE == "counsellor":
        raise HTTPException(
            status_code=404,
            detail="Student portal is not enabled on this service. Please visit the Student Portal URL.",
        )
    student_file = STATIC_DIR / "student.html"
    if student_file.exists():
        return FileResponse(str(student_file), headers=NO_CACHE_HEADERS)
    index_file = STATIC_DIR / "index.html"
    if index_file.exists():
        return FileResponse(str(index_file), headers=NO_CACHE_HEADERS)
    return {
        "status": "healthy",
        "system": "PW GATE Predictor & In-House Ops Engine - Student Portal",
        "version": "1.0.0",
    }


@app.api_route("/counsellor", methods=["GET", "HEAD"])
@app.api_route("/admin", methods=["GET", "HEAD"])
def serve_counsellor_portal():
    """
    Serves the Counsellor Operations & Admissions Portal:
    KPI triage, candidate lead table, laptop contact details card, and key publisher.
    """
    if PORTAL_MODE == "student":
        raise HTTPException(
            status_code=404,
            detail="Counsellor station is not enabled on this service. Please visit the Counsellor Station URL.",
        )
    counsellor_file = STATIC_DIR / "counsellor.html"
    if counsellor_file.exists():
        return FileResponse(str(counsellor_file), headers=NO_CACHE_HEADERS)
    return {
        "status": "healthy",
        "system": "PW GATE Predictor & In-House Ops Engine - Counsellor Portal",
        "version": "1.0.0",
    }


@app.api_route("/health", methods=["GET", "HEAD"])
@app.api_route("/api/health", methods=["GET", "HEAD"])
@app.api_route("/api/v1/health", methods=["GET", "HEAD"])
def health_check():
    return {
        "status": "healthy",
        "system": "PW GATE Predictor & In-House Ops Engine",
        "version": "1.0.0",
    }
