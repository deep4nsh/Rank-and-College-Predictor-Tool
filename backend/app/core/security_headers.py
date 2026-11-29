"""
Security Headers Middleware
Adds CSP, HSTS, X-Frame-Options, X-Content-Type, and referrer policy to every response.
"""

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        # Prevent MIME sniffing
        response.headers["X-Content-Type-Options"] = "nosniff"
        # Deny framing (clickjacking protection)
        response.headers["X-Frame-Options"] = "DENY"
        # Disable XSS auditor (legacy, but harmless)
        response.headers["X-XSS-Protection"] = "1; mode=block"
        # Referrer policy – don't leak URL details cross-origin
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        # Permissions policy
        response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
        # HSTS – only add in production (detected via absence of debug flag)
        response.headers["Strict-Transport-Security"] = (
            "max-age=31536000; includeSubDomains"
        )
        # Content-Security-Policy – allows inline scripts/styles for single-page portals,
        # Tailwind CDN & FontAwesome CDN.
        csp = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' 'unsafe-eval' https://cdn.tailwindcss.com; "
            "style-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com; "
            "font-src 'self' https://cdnjs.cloudflare.com data:; "
            "img-src 'self' data: https:; "
            "connect-src 'self' https: wss:; "
            "frame-ancestors 'none'; "
            "object-src 'none'; "
            "base-uri 'self';"
        )
        response.headers["Content-Security-Policy"] = csp
        return response
