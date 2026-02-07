"""
Middleware utilities for request hardening (rate limiting, etc.).

The rate limiter uses Django's cache backend to keep a lightweight
token bucket per client IP and request bucket. Defaults are configured
via settings and are deliberately conservative to reduce DDoS impact
without adding extra dependencies.
"""

import time
from typing import Iterable, Tuple

from django.conf import settings
from django.core.cache import cache
from django.http import JsonResponse
from django.utils.deprecation import MiddlewareMixin


def _client_ip(request) -> str:
    """Best-effort client IP extraction with X-Forwarded-For support."""
    forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded_for:
        # Grab the left-most entry
        return forwarded_for.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "") or ""


def _path_matches(path: str, prefixes: Iterable[str]) -> bool:
    return any(path.startswith(prefix) for prefix in prefixes)


class RateLimitMiddleware(MiddlewareMixin):
    """
    Simple IP-based rate limiting to blunt brute force / DDoS attempts.

    Configuration (in settings.py):
      RATE_LIMIT_REQUESTS: int, default requests per window
      RATE_LIMIT_WINDOW: seconds for default window
      RATE_LIMIT_WRITE_REQUESTS / RATE_LIMIT_WRITE_WINDOW: overrides for mutating verbs
      RATE_LIMIT_UPLOAD_REQUESTS / RATE_LIMIT_UPLOAD_WINDOW: overrides for upload endpoints
      RATE_LIMIT_WHITELIST: list of IPs to skip
      RATE_LIMIT_SKIP_PATHS: list of path prefixes to skip (static/health/etc.)
    """

    def __init__(self, get_response=None):
        super().__init__(get_response)
        self.default_limit = getattr(settings, "RATE_LIMIT_REQUESTS", 120)
        self.default_window = getattr(settings, "RATE_LIMIT_WINDOW", 60)
        self.write_limit = getattr(settings, "RATE_LIMIT_WRITE_REQUESTS", max(20, self.default_limit // 2))
        self.write_window = getattr(settings, "RATE_LIMIT_WRITE_WINDOW", self.default_window)
        self.upload_limit = getattr(settings, "RATE_LIMIT_UPLOAD_REQUESTS", 20)
        self.upload_window = getattr(settings, "RATE_LIMIT_UPLOAD_WINDOW", 60)
        self.whitelist = set(getattr(settings, "RATE_LIMIT_WHITELIST", []))
        static_prefix = getattr(settings, "STATIC_URL", "/static/") or "/static/"
        media_prefix = getattr(settings, "MEDIA_URL", "/media/") or "/media/"
        defaults = [
            static_prefix,
            media_prefix,
            "/health",
            "/status",
            "/ping",
            "/robots.txt",
            "/favicon.ico",
            "/.well-known/security.txt",
        ]
        extra_paths = list(getattr(settings, "RATE_LIMIT_SKIP_PATHS", []))
        all_paths = defaults + extra_paths
        self.skip_paths = tuple({p.rstrip("/") if p != "/" else p for p in all_paths})

    def _limits_for_request(self, request) -> Tuple[int, int]:
        path = request.path or ""
        method = request.method.upper()

        # Treat upload endpoints and API upload as the heaviest operations
        upload_prefixes = getattr(settings, "RATE_LIMIT_UPLOAD_PATHS", ("/upload/", "/api/upload/"))
        if _path_matches(path, upload_prefixes):
            return self.upload_limit, self.upload_window

        if method in {"POST", "PUT", "PATCH", "DELETE"}:
            return self.write_limit, self.write_window

        return self.default_limit, self.default_window

    def process_request(self, request):
        # Skip in DEBUG to avoid interrupting local development loops
        if settings.DEBUG:
            return None

        path = request.path or ""
        if _path_matches(path, self.skip_paths):
            return None

        client_ip = _client_ip(request)
        if not client_ip or client_ip in self.whitelist:
            return None

        limit, window = self._limits_for_request(request)
        bucket = int(time.time() // window)
        cache_key = f"rl:{client_ip}:{bucket}:{request.method}"

        current = cache.get(cache_key, 0) + 1
        cache.set(cache_key, current, timeout=window)

        if current > limit:
            retry_after = window - (int(time.time()) % window)
            return JsonResponse(
                {
                    "detail": "Rate limit exceeded. Please slow down.",
                    "retry_after_seconds": retry_after,
                },
                status=429,
                headers={"Retry-After": str(retry_after)},
            )

        return None
