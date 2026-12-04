"""
Middleware for multi-profile support.

Extracts profile ID from request headers and sets the profile context.
Validates PIN for protected profiles.
"""
from core.logging import get_logger
import hashlib
import time
import traceback
from functools import lru_cache

import bcrypt
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response, JSONResponse

from core.profile_context import profile_context
from database_registry import get_database_registry
from config import get_settings

log = get_logger(__name__)

# Cache for PIN verification results: (profile_id, pin_hash, pin_sha256) -> True
# We hash the PIN with SHA256 as the cache key (fast) to avoid storing plaintext PINs
# The actual bcrypt verification only happens on cache miss
_pin_verification_cache: dict[tuple[str, str, str], bool] = {}
# Last successful PIN check per profile: (pin_hash, monotonic time). A PIN
# profile counts as unlocked on the server only while this is within its idle
# timeout, so background work stops once the client locks or goes quiet.
_pin_last_verified: dict[str, tuple[str, float]] = {}


# Routes that don't require a profile (profile-agnostic endpoints)
# Note: These are checked with startswith(), except for exact matches like "/"
PROFILE_EXEMPT_EXACT = [
    "/",               # Root health check (exact match)
]
PROFILE_EXEMPT_PREFIXES = [
    "/api/mobile-ui/",  # UI package loads before selecting a profile
    "/api/profiles",   # Profile listing and management
    "/api/admin",      # Admin operations
    "/api/auth",       # Authentication (before profile selected)
    "/health",         # Health checks
    "/api/db/",        # db_guid routes handle their own profile resolution
    "/docs",           # API documentation
    "/openapi.json",   # OpenAPI schema
    "/api/telemetry",  # Telemetry events (global, profile-agnostic)
    "/api/feature-flags",  # Feature flag bag (global)
    "/api/compliance", # Compliance region (global, pre-onboarding)
    "/api/provider-manage/",  # Proxy to a tool provider's management UI (providers are global)
    "/api/headless",  # Server lifecycle is independent of selected profile
    "/api/multi-device",  # Device identity/serving is above profiles (device > profile)
]

# Routes that don't require PIN verification (even if profile has PIN)
PIN_EXEMPT_PATHS = [
    "/api/profiles",   # Profile listing (includes has_pin flag)
]


def verify_pin(profile_id: str, pin: str, pin_hash: str) -> bool:
    """Verify a PIN against its bcrypt hash, with caching.

    Bcrypt is intentionally slow (~100ms), so we cache successful verifications.
    The cache key includes the pin_hash so it auto-invalidates when PIN changes.
    """
    # Create a fast hash of the PIN for cache lookup (don't store plaintext)
    pin_sha256 = hashlib.sha256(pin.encode('utf-8')).hexdigest()
    cache_key = (profile_id, pin_hash, pin_sha256)

    # Check cache first
    if cache_key in _pin_verification_cache:
        _pin_last_verified[profile_id] = (pin_hash, time.monotonic())
        return True  # We only cache successful verifications

    # Cache miss - do the slow bcrypt check
    try:
        if bcrypt.checkpw(pin.encode('utf-8'), pin_hash.encode('utf-8')):
            _pin_verification_cache[cache_key] = True
            _pin_last_verified[profile_id] = (pin_hash, time.monotonic())
            return True
        return False
    except Exception:
        return False


def has_verified_pin(profile_id: str, pin_hash: str, idle_timeout_minutes: int) -> bool:
    """True while the profile is unlocked: its current PIN was accepted within the idle timeout."""
    last = _pin_last_verified.get(profile_id)
    if not last or last[0] != pin_hash:
        return False
    return time.monotonic() - last[1] < max(1, idle_timeout_minutes) * 60


def clear_pin_cache(profile_id: str = None):
    """Clear the PIN verification cache.

    Call this when a profile's PIN is changed or removed.
    If profile_id is None, clears the entire cache.
    """
    global _pin_verification_cache
    if profile_id is None:
        _pin_verification_cache = {}
        _pin_last_verified.clear()
    else:
        _pin_last_verified.pop(profile_id, None)
        _pin_verification_cache = {
            k: v for k, v in _pin_verification_cache.items()
            if k[0] != profile_id
        }


def request_pin(request: Request) -> str | None:
    """The PIN a request offers: header, or query param for <img>/<video> URLs."""
    return request.headers.get("X-Profile-PIN") or request.query_params.get("pin")


def pin_denial(profile_id: str, pin: str | None) -> dict | None:
    """None when ``pin`` opens ``profile_id`` (or it has no PIN), else the 403 body."""
    profile_config = get_settings().get_profile(profile_id)
    if not profile_config or not profile_config.pin_hash:
        return None
    if not pin:
        return {"detail": "PIN required", "requires_pin": True, "profile_id": profile_id}
    if not verify_pin(profile_id, pin, profile_config.pin_hash):
        return {"detail": "Invalid PIN", "requires_pin": True, "profile_id": profile_id}
    return None


def require_profile_pin(request: Request, profile_id: str) -> None:
    """Route guard for a request about ``profile_id``, which may not be the
    caller's profile: its PIN comes in X-Target-Profile-PIN, or as usual."""
    from fastapi import HTTPException

    pin = request.headers.get("X-Target-Profile-PIN") or request_pin(request)
    denial = pin_denial(profile_id, pin)
    if denial is not None:
        raise HTTPException(status_code=403, detail=denial)


def _db_guid_pin(path: str) -> tuple[str | None, str | None]:
    """(db_guid, path-carried PIN) for an /api/db/{guid}/... URL.

    Package covers load their own files by relative URL, which drops the
    query string, so their URL carries the PIN in the path instead:
    /api/db/{guid}/pin/{hex PIN}/media/... (hex keeps any PIN one segment).
    """
    parts = path.split("/")
    if len(parts) < 4 or not parts[3]:
        return None, None
    pin = None
    if len(parts) > 5 and parts[4] == "pin":
        try:
            pin = bytes.fromhex(parts[5]).decode("utf-8")
        except ValueError:
            pin = None
    return parts[3], pin


class ProfileMiddleware(BaseHTTPMiddleware):
    """
    Middleware that extracts profile ID from request and sets context.

    The profile ID is read from the X-Profile-ID header or query param.
    Non-exempt routes return 400 if profile is missing or invalid.
    PIN-protected profiles require valid X-Profile-PIN header.
    """

    @staticmethod
    def _resolve_fallback_profile_id(registry) -> str | None:
        """Resolve a safe fallback profile ID for exempt routes."""
        profiles = registry.list_profiles()
        if profiles:
            return profiles[0]["id"]

        settings = get_settings()
        if settings.profiles:
            return settings.profiles[0].id

        return None

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if path.startswith('/mcp/') or path.startswith('/agent-mcp/'):
            # The MCP ASGI gateway authenticates and binds its own immutable
            # profile. Do not inject the REST fallback profile or PIN semantics.
            return await call_next(request)

        # Check if this route is exempt from profile requirements
        is_exempt = (
            path in PROFILE_EXEMPT_EXACT or
            any(path.startswith(prefix) for prefix in PROFILE_EXEMPT_PREFIXES)
        )

        # Check if this route is exempt from PIN requirements
        is_pin_exempt = any(path.startswith(exempt) for exempt in PIN_EXEMPT_PATHS)

        # Get profile from header first, then query param (for img src URLs)
        profile_id = request.headers.get("X-Profile-ID")
        if not profile_id:
            profile_id = request.query_params.get("profile")

        registry = get_database_registry()
        no_store = False
        profile_open = False
        validated_profile_id: str | None = None

        # For non-exempt routes, validate profile is provided and exists
        if not is_exempt:
            if not profile_id:
                return JSONResponse(
                    status_code=400,
                    content={"detail": "X-Profile-ID header or ?profile= query parameter required"}
                )
            if not registry.has_profile(profile_id):
                return JSONResponse(
                    status_code=400,
                    content={"detail": f"Invalid profile: {profile_id}"}
                )

            # Check PIN for protected profiles (unless PIN-exempt route)
            if not is_pin_exempt:
                denial = pin_denial(profile_id, request_pin(request))
                if denial is not None:
                    return JSONResponse(status_code=403, content=denial)
            validated_profile_id = profile_id
        elif path.startswith("/api/db/"):
            # The URL names its database, so the PIN that matters is that
            # database's profile's, whatever profile the caller is on.
            db_guid, path_pin = _db_guid_pin(path)
            target = registry.get_profile_by_db_guid(db_guid) if db_guid else None
            if target:
                denial = pin_denial(target, path_pin or request_pin(request))
                if denial is not None:
                    return JSONResponse(status_code=403, content=denial)
                profile_id = target
                validated_profile_id = target
                target_config = get_settings().get_profile(target)
                no_store = bool(target_config and target_config.pin_hash)
                profile_open = not no_store
            elif not profile_id or not registry.has_profile(profile_id):
                profile_id = self._resolve_fallback_profile_id(registry)
        else:
            # For exempt routes, fall back to first available profile if missing/invalid
            if not profile_id or not registry.has_profile(profile_id):
                profile_id = self._resolve_fallback_profile_id(registry)

        # Preserve the validated profile on request.state so Starlette's outer
        # exception handler can still attribute unhandled crashes after our
        # finally block resets profile_context.
        request.state.profile_id = validated_profile_id

        # Set profile context for this request
        token = profile_context.set(profile_id)
        try:
            response = await call_next(request)
            if no_store:
                # Never leave a protected profile's media in the HTTP cache.
                response.headers["Cache-Control"] = "no-store"
                if "X-Stimma-Profile-Open" in response.headers:
                    del response.headers["X-Stimma-Profile-Open"]
                if "X-Stimma-Media-Cacheable" in response.headers:
                    del response.headers["X-Stimma-Media-Cacheable"]
            elif profile_open and response.status_code == 200:
                response.headers["X-Stimma-Profile-Open"] = "1"
            return response
        except Exception as e:
            # Log the full exception with traceback
            log.error(
                f"EXCEPTION in {request.method} {request.url.path}: {e}\n"
                f"{''.join(traceback.format_exception(type(e), e, e.__traceback__))}"
            )
            raise
        finally:
            profile_context.reset(token)
