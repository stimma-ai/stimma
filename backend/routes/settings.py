"""
Settings API routes for managing application configuration.

Provides endpoints for:
- Reading all settings for the UI
- Updating profile-scoped settings (folders, markers)
- Updating global settings (tool providers, background work)
- Profile CRUD operations
"""
import asyncio
import os
import re
import shutil
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

import app_dirs
from app_context import get_bundle_id, get_sandbox
from config import (
    FolderConfig,
    LLMEndpointConfig,
    LLMModelPromptConfig,
    LLMRoleConfig,
    PromptSegmentEntry,
    WildcardEntry,
    generate_profile_id,
    get_settings,
)
from database_registry import get_database_registry
from database import MediaItem
from sqlalchemy import select, func
from ingestion import sync_auto_markers_for_items
from utils.query_builder import path_has_prefix
from llm_resolver import normalize_model_slug
from tool_provider_identity import (
    STIMMA_TOOL_PROVIDER_DISPLAY_NAME,
    STIMMA_TOOL_PROVIDER_ID,
    tool_provider_display_name,
)
from utils.websocket import ws_manager
from memory_store import read_global_memory, write_global_memory
from utils.http_headers import content_disposition
from config_writer import (
    patch_profile_section,
    patch_global_section,
    update_tool_provider,
    create_profile,
    delete_profile as delete_profile_config,
    rename_profile,
    validate_folder_path,
    validate_marker,
    validate_markers,
    validate_folders,
    validate_parallelism,
    validate_confidence,
    validate_max_faces,
    ValidationError,
)

# Builtin providers that should always be shown in settings, even if not configured.
# These have required props (like api_key) so they appear disabled until configured.
ALWAYS_SHOW_BUILTIN_PROVIDERS = []

# Provider ID for Stimma Cloud - used for special handling in settings
STIMMA_CLOUD_PROVIDER_ID = STIMMA_TOOL_PROVIDER_ID
from core.logging import get_logger
from core.profile_context import get_current_profile
from providers.sidecars import available_sidecars, installed_sidecars

log = get_logger(__name__)

router = APIRouter(prefix="/api/settings", tags=["settings"])


# =============================================================================
# Response/Request Models
# =============================================================================


class FolderResponse(BaseModel):
    """Folder configuration response."""
    path: str
    refresh_interval_seconds: Optional[int] = 300
    markers: List[str] = []
    media_count: int = 0


class MarkerResponse(BaseModel):
    """Marker configuration response."""
    id: Optional[str] = None  # Stable config ID for safe renaming
    name: str
    icon_svg: str
    color: str


class WildcardResponse(BaseModel):
    """Wildcard configuration response."""
    name: str
    values: List[str] = []


class PromptSegmentResponse(BaseModel):
    """Prompt segment configuration response."""
    name: str
    content: str = ""


class FaceDetectionResponse(BaseModel):
    """Face detection settings response."""
    enabled: bool
    min_confidence: float
    max_faces: int
    parallelism: int
    similarity_threshold: float = 0.55


class ClipResponse(BaseModel):
    """CLIP settings response."""
    enabled: bool

class SpeechResponse(BaseModel):
    """Speech settings response."""
    enabled: bool

class BackgroundWorkResponse(BaseModel):
    """Background work settings response."""
    face_detection: FaceDetectionResponse
    clip: ClipResponse
    speech: SpeechResponse

class ToolProviderResponse(BaseModel):
    """Tool provider response (for settings UI)."""
    id: str
    name: str
    type: str  # "builtin", "stdio", "websocket"
    enabled: bool = True
    has_api_key: bool = False
    has_auth_token: bool = False
    status: str = "unknown"  # Will be populated from provider registry
    error_message: Optional[str] = None  # Connection error message if any
    tool_count: int = 0  # Number of tools from this provider
    max_concurrent: int = 1  # Max concurrent jobs (from provider registration)
    queue_status: Optional[Dict[str, int]] = None  # Current queue status (dev mode)
    # For stdio providers
    command: Optional[str] = None
    args: Optional[List[str]] = None
    working_dir: Optional[str] = None
    # For websocket providers
    url: Optional[str] = None
    # Bundled local engine launched by Stimma (providers/sidecars.py)
    sidecar: Optional[str] = None


# Current AI-setup-wizard version. Bump this when the wizard changes enough
# that existing installs should see it again; anyone whose persisted
# setup_wizard_seen_version is behind gets the wizard on next launch.
SETUP_WIZARD_VERSION = 1

# Current first-run-tour version (the three-coachmark sidebar tour shown
# after the setup wizard). Bump when the tour changes enough that existing
# installs should see it again; anyone whose persisted tour_seen_version is
# behind gets the tour on next launch.
FIRST_RUN_TOUR_VERSION = 1


class ReadinessResponse(BaseModel):
    """App-entry readiness (OOBE entitlement flow).

    ready = has_agent_llm AND has_generation. `missing` lists which
    ingredient(s) are absent so the UI can show only relevant guidance.
    Config presence counts for tool providers; live connection status does
    not (connections are async and this runs at a startup moment).

    The setup wizard shows when wizard_seen_version < wizard_version; the
    frontend marks it seen via POST /api/settings/setup-wizard-seen.
    """
    ready: bool
    has_agent_llm: bool
    has_generation: bool
    missing: List[str] = []  # subset of ["agent_llm", "generation"]
    wizard_version: int = SETUP_WIZARD_VERSION
    wizard_seen_version: int = 0
    # First-run tour: shows when tour_seen_version < tour_version; the
    # frontend marks it seen via POST /api/settings/tour-seen.
    tour_version: int = FIRST_RUN_TOUR_VERSION
    tour_seen_version: int = 0


class ProfileResponse(BaseModel):
    """Profile summary for settings."""
    id: str
    name: str
    media_count: int
    has_pin: bool = False
    pin_idle_timeout_minutes: int = 30


# =============================================================================
# LLM Settings Models
# =============================================================================


class LLMEndpointResponse(BaseModel):
    """OpenAI-compatible endpoint configuration response."""
    url: str
    model: str
    api_key_set: bool = False
    max_context_tokens: int = 128_000
    # Local-endpoint extras
    content_policy_enabled: bool = True
    extra_system_prompt: str = ""
    extra_body: Optional[Dict[str, Any]] = None
    reasoning_method: Optional[str] = None
    reasoning_method_source: str = "auto"
    detected_runtime: Optional[str] = None
    reasoning_mode: Optional[str] = None
    reasoning_output: Optional[str] = None
    last_tested_at: Optional[str] = None
    last_test_passed: Optional[bool] = None
    input_modalities: Optional[List[str]] = None
    supports_tools: Optional[bool] = None


class LLMRoleResponse(BaseModel):
    """Per-role LLM configuration response."""
    role: str  # 'agent', 'agent-fast'
    source: str  # 'stimma_cloud' or 'endpoint'
    endpoint: Optional[LLMEndpointResponse] = None


class LLMUpdateRequest(BaseModel):
    """Request to update LLM configuration for a role.

    Only include the fields you want to update.
    """
    source: Optional[str] = None  # 'stimma_cloud' or 'endpoint'
    # Endpoint config fields:
    endpoint_url: Optional[str] = None
    endpoint_model: Optional[str] = None
    endpoint_api_key: Optional[str] = None
    endpoint_max_context_tokens: Optional[int] = None
    # Local-endpoint extras:
    endpoint_content_policy_enabled: Optional[bool] = None
    endpoint_extra_system_prompt: Optional[str] = None
    endpoint_extra_body: Optional[Dict[str, Any]] = None
    endpoint_reasoning_method: Optional[str] = None
    endpoint_reasoning_method_source: Optional[str] = None


class LLMScenarioResult(BaseModel):
    """Result of a single LLM test scenario."""
    passed: bool
    elapsed_ms: int = 0
    detail: Optional[str] = None  # Short description of what happened
    error: Optional[str] = None  # Error message if failed


class LLMDetected(BaseModel):
    """What the connection profiler learned about the endpoint/model."""
    runtime: Optional[str] = None          # e.g. 'vLLM 0.22'
    reasoning_method: Optional[str] = None  # how thinking is toggled
    reasoning_mode: Optional[str] = None    # 'always' | 'toggleable' | 'none'
    reasoning_output: Optional[str] = None  # 'field' | 'tags'
    reasoning_levels: Optional[List[str]] = None  # accepted reasoning_effort values


class LLMTestResponse(BaseModel):
    """Response from LLM test endpoint."""
    success: bool
    response: Optional[str] = None  # The LLM response text (truncated)
    error: Optional[str] = None  # Error message if failed
    elapsed_ms: Optional[int] = None  # Response time in milliseconds
    scenarios: Optional[dict[str, LLMScenarioResult]] = None
    detected: Optional[LLMDetected] = None


class LLMEndpointModelsRequest(BaseModel):
    """Request to list the models advertised by an OpenAI-compatible endpoint."""
    url: str
    # Plaintext key from the form. If omitted or the masked placeholder, the
    # saved agent endpoint key is used instead.
    api_key: Optional[str] = None


class LLMEndpointModelsResponse(BaseModel):
    """Models advertised by an endpoint's /models route."""
    models: List[str] = []
    error: Optional[str] = None


def _endpoint_response(ep: dict) -> LLMEndpointResponse:
    """Build an LLMEndpointResponse from a stored endpoint dict (or model_dump)."""
    return LLMEndpointResponse(
        url=ep.get("url", ""),
        model=ep.get("model", ""),
        api_key_set=bool(ep.get("api_key")),
        max_context_tokens=int(ep.get("max_context_tokens") or 128_000),
        content_policy_enabled=ep.get("content_policy_enabled", True),
        extra_system_prompt=ep.get("extra_system_prompt") or "",
        extra_body=ep.get("extra_body"),
        reasoning_method=ep.get("reasoning_method"),
        reasoning_method_source=ep.get("reasoning_method_source") or "auto",
        detected_runtime=ep.get("detected_runtime"),
        reasoning_mode=ep.get("reasoning_mode"),
        reasoning_output=ep.get("reasoning_output"),
        last_tested_at=ep.get("last_tested_at"),
        last_test_passed=ep.get("last_test_passed"),
        input_modalities=ep.get("input_modalities"),
        supports_tools=ep.get("supports_tools"),
    )


class SettingsResponse(BaseModel):
    """Complete settings response for the UI."""
    profiles: List[ProfileResponse]
    current_profile: str
    folders: List[FolderResponse]
    markers: List[MarkerResponse]
    wildcards: List[WildcardResponse]
    prompt_segments: List[PromptSegmentResponse]
    background_work: BackgroundWorkResponse
    tool_providers: List[ToolProviderResponse]
    llm_settings: List[LLMRoleResponse]  # LLM configurations by role
    workspace_sync: int = 1  # Tabs and tool state live on this server (protocol version)
    bundle_id: str  # e.g., "ai.stimma.stimma" for prod, "ai.stimma.stimma.debug" for dev
    sandbox: str  # e.g., "default" or a named dev/test sandbox
    cloud_base_url: str  # Base URL for stimma.ai cloud services
    developer_mode: bool  # Show debug tools and developer options in the UI
    show_image_generation_previews: bool = False  # Live previews on image jobs
    show_video_generation_previews: bool = False  # Live previews on video jobs
    debug_force_ffmpeg_missing: bool = False  # Dev-only: pretend ffmpeg/ffprobe aren't installed
    # Bundled local engines this build can launch (e.g. ['drawthings'] on macOS)
    available_sidecars: List[str] = []
    # Subset whose engine runtime is already on this machine
    installed_sidecars: List[str] = []
    theme: str  # UI theme preference: light, dark, system
    # Usage telemetry consent: True/False, or None while
    # undetermined (onboarding not completed). Official builds only —
    # dev builds have no telemetry regardless of this value.
    telemetry_enabled: Optional[bool] = None
    distribution: str = "dev"  # Build distribution: 'dev' | 'official'
    # Release channel: 'production' | 'beta' | 'canary' | 'dev'.
    app_branch: str = "dev"
    privacy_lockdown_active: bool = False
    llm_reasoning_levels: Dict[str, str] = Field(default_factory=dict)
    llm_model_prompts: Dict[str, Dict[str, Any]] = Field(default_factory=dict)
    llm_content_policy: str = 'stimma'
    llm_extra_system_prompt: str = ''
    readiness: ReadinessResponse  # App-entry readiness gate (OOBE entitlement flow)


class FolderUpdate(BaseModel):
    """Folder update request."""
    path: str
    refresh_interval_seconds: Optional[int] = 300
    markers: List[str] = []


class MarkerUpdate(BaseModel):
    """Marker update request."""
    id: Optional[str] = None  # Stable config ID (auto-generated if missing)
    name: str
    icon_svg: str
    color: str


class FolderRelocation(BaseModel):
    """Explicit old/new root pair for an identity-preserving Source move."""
    old_path: str
    new_path: str


class UpdateFoldersRequest(BaseModel):
    """Request to update profile folders."""
    folders: List[FolderUpdate]
    relocation: Optional[FolderRelocation] = None


class UpdateMarkersRequest(BaseModel):
    """Request to update profile markers."""
    markers: List[MarkerUpdate]


class WildcardUpdate(BaseModel):
    """Wildcard update request."""
    name: str
    values: List[str] = []


class UpdateWildcardsRequest(BaseModel):
    """Request to update profile wildcards."""
    wildcards: List[WildcardUpdate]


class PromptSegmentUpdate(BaseModel):
    """Prompt segment update request."""
    name: str
    content: str = ""


class UpdatePromptSegmentsRequest(BaseModel):
    """Request to update profile prompt segments."""
    prompt_segments: List[PromptSegmentUpdate]


class UpdateToolProviderRequest(BaseModel):
    """Request to update a tool provider."""
    enabled: Optional[bool] = None
    api_key: Optional[str] = None
    # Fields for editing provider config
    name: Optional[str] = None
    command: Optional[str] = None
    args: Optional[List[str]] = None
    working_dir: Optional[str] = None
    url: Optional[str] = None
    auth_token: Optional[str] = None


class CreateToolProviderRequest(BaseModel):
    """Request to create a new tool provider."""
    id: str = Field(..., min_length=1, max_length=50, pattern=r'^[a-z0-9-]+$')
    name: Optional[str] = None
    type: str = Field(..., pattern=r'^(stdio|websocket)$')
    # For stdio providers
    command: Optional[str] = None
    args: List[str] = []
    working_dir: Optional[str] = None
    # For websocket providers
    url: Optional[str] = None
    auth_token: Optional[str] = None
    # Bundled local engine (macOS): Stimma launches it and fills in the URL.
    sidecar: Optional[str] = Field(None, pattern=r'^[a-z0-9-]+$')


class UpdateBackgroundWorkRequest(BaseModel):
    """Request to update background work settings."""
    face_detection: Optional[Dict[str, Any]] = None
    clip: Optional[Dict[str, Any]] = None
    speech: Optional[Dict[str, Any]] = None

class CreateProfileRequest(BaseModel):
    """Request to create a new profile."""
    name: str = Field(..., min_length=1, max_length=100)


class RenameProfileRequest(BaseModel):
    """Request to rename a profile."""
    name: str = Field(..., min_length=1, max_length=100)


class DatabaseMaintenanceGroup(BaseModel):
    """One grouped SQLite foreign-key violation."""
    child_table: str
    child_columns: List[str]
    parent_table: str
    parent_columns: List[str]
    on_delete: str
    count: int
    repairable: bool
    repair_action: Optional[str] = None
    reason: str


class DatabaseMaintenanceAnalysis(BaseModel):
    """Read-only foreign-key analysis for the current profile."""
    profile_id: str
    total_findings: int
    repairable_count: int
    report_only_count: int
    groups: List[DatabaseMaintenanceGroup]


class DatabaseMaintenanceCleanupRequest(BaseModel):
    """Explicit confirmation for database maintenance cleanup."""
    confirm: bool = False


class DatabaseMaintenanceCleanupResponse(BaseModel):
    """Before/after result from transactional foreign-key cleanup."""
    profile_id: str
    before: DatabaseMaintenanceAnalysis
    after: DatabaseMaintenanceAnalysis
    repaired_count: int
    deleted_count: int
    nullified_count: int


class HeroiconResponse(BaseModel):
    """Heroicon entry for the picker."""
    name: str
    ref: str  # e.g., "heroicons:heart"


# =============================================================================
# Common Heroicons for Picker
# =============================================================================

# List of ~30 common heroicons for the marker icon picker
COMMON_HEROICONS = [
    "heart", "star", "bookmark", "flag", "check-circle",
    "x-circle", "bell", "chat-bubble-left", "envelope", "eye",
    "fire", "gift", "globe-alt", "hand-thumb-up", "bolt",
    "lock-closed", "photo", "plus", "minus", "trash",
    "pencil", "document", "folder", "archive-box", "tag",
    "clock", "calendar", "camera", "musical-note", "sparkles",
    "shield-check", "trophy", "light-bulb", "beaker", "cube",
]


# =============================================================================
# Read Endpoints
# =============================================================================


@router.get("", response_model=SettingsResponse)
async def get_settings_all():
    """Get all settings for the UI.

    Returns profile-scoped settings for the current profile and global settings.
    """
    from providers import ProviderRegistry
    from distribution import get_distribution, is_privacy_lockdown
    from user_agent import get_app_branch

    settings = get_settings()
    current_profile_id = get_current_profile()

    # Get profile list with media counts
    registry = get_database_registry()
    profiles = []
    for p in settings.profiles:
        # Get media count from the profile's database
        media_count = 0
        try:
            db = registry.get_database(p.id)
            async with db.async_session_maker() as session:
                result = await session.execute(
                    select(func.count(MediaItem.id)).where(MediaItem.deleted_at.is_(None))
                )
                media_count = result.scalar() or 0
        except Exception:
            pass  # Profile database may not be initialized yet

        profiles.append(ProfileResponse(
            id=p.id,
            name=p.name,
            media_count=media_count,
            has_pin=p.pin_hash is not None,
            pin_idle_timeout_minutes=p.pin_idle_timeout_minutes,
        ))

    # Get folders and markers for current profile
    # Also count media items per folder
    folder_configs = settings.get_folders_for_profile(current_profile_id)
    folders = []

    # Get database for current profile to count media
    try:
        db = registry.get_database(current_profile_id)
        async with db.async_session_maker() as session:
            for f in folder_configs:
                # Count media items where file_path starts with this folder
                # Ensure we match the folder prefix properly (add trailing slash if needed)
                folder_prefix = f.path if f.path.endswith('/') else f.path + '/'
                result = await session.execute(
                    select(func.count(MediaItem.id)).where(
                        MediaItem.deleted_at.is_(None),
                        path_has_prefix(MediaItem.file_path, folder_prefix)
                    )
                )
                media_count = result.scalar() or 0

                folders.append(FolderResponse(
                    path=f.path,
                    refresh_interval_seconds=f.refresh_interval_seconds,
                    markers=f.markers,
                    media_count=media_count,
                ))
    except Exception:
        # Fallback if database not available
        folders = [
            FolderResponse(
                path=f.path,
                refresh_interval_seconds=f.refresh_interval_seconds,
                markers=f.markers,
                media_count=0,
            )
            for f in folder_configs
        ]

    markers = [
        MarkerResponse(
            id=m.id,
            name=m.name,
            icon_svg=m.icon_svg,
            color=m.color,
        )
        for m in settings.get_markers_for_profile(current_profile_id)
    ]

    wildcards = [
        WildcardResponse(name=w.name, values=w.values)
        for w in settings.get_wildcards_for_profile(current_profile_id)
    ]

    prompt_segments = [
        PromptSegmentResponse(name=s.name, content=s.content)
        for s in settings.get_prompt_segments_for_profile(current_profile_id)
    ]

    # Background work settings
    background_work = BackgroundWorkResponse(
        face_detection=FaceDetectionResponse(
            enabled=settings.face_detection.enabled,
            min_confidence=settings.face_detection.min_confidence,
            max_faces=settings.face_detection.max_faces,
            parallelism=settings.face_detection.parallelism,
            similarity_threshold=settings.face_detection.similarity_threshold,
        ),
        clip=ClipResponse(
            enabled=settings.clip.enabled,
        ),
        speech=SpeechResponse(
            enabled=settings.speech.enabled,
        ),
    )

    # Tool providers (all types)
    registry = ProviderRegistry.get_instance()
    tool_providers = []

    # Get manager for error messages (persists even when provider not registered)
    from providers.jsonrpc_manager import get_jsonrpc_manager
    manager = get_jsonrpc_manager()

    for provider_config in settings.tool_providers:
        # Get status from provider registry
        provider = registry.get_provider(provider_config.id)
        status = provider.status.value if provider else "disconnected"
        # Get error message from manager (persists even when provider fails to connect)
        error_message = manager.get_error_message(provider_config.id)
        # Get tool count if provider is connected
        tool_count = 0
        if provider:
            try:
                tools = await provider.list_tools()
                tool_count = len(tools)
            except Exception:
                pass  # Provider may be disconnected or errored

        # Get max_concurrent and queue_status if provider is connected
        max_concurrent = provider.max_concurrent if provider else 1
        queue_status = provider.queue_status if provider and hasattr(provider, 'queue_status') else None

        tool_providers.append(ToolProviderResponse(
            id=provider_config.id,
            name=tool_provider_display_name(provider_config.id, provider_config.name),
            type=provider_config.type,
            enabled=provider_config.enabled,
            has_api_key=bool(provider_config.api_key),
            has_auth_token=bool(provider_config.auth_token),
            status=status,
            error_message=error_message,
            tool_count=tool_count,
            max_concurrent=max_concurrent,
            queue_status=queue_status,
            command=provider_config.command if provider_config.type == "stdio" else None,
            args=provider_config.args if provider_config.type == "stdio" and provider_config.args else None,
            working_dir=provider_config.working_dir if provider_config.type == "stdio" else None,
            url=provider_config.url if provider_config.type == "websocket" and not provider_config.sidecar else None,
            sidecar=provider_config.sidecar,
        ))

    # Add unconfigured builtin providers that should always be shown
    # They default to enabled=True; connection error state shows if API key is missing
    configured_ids = {p.id for p in tool_providers}
    for builtin in ALWAYS_SHOW_BUILTIN_PROVIDERS:
        if builtin["id"] not in configured_ids:
            # Check if provider is registered (connected via env var)
            provider = registry.get_provider(builtin["id"])
            status = provider.status.value if provider else "disconnected"
            error_message = manager.get_error_message(builtin["id"])
            tool_count = 0
            if provider:
                try:
                    tools = await provider.list_tools()
                    tool_count = len(tools)
                except Exception:
                    pass
            max_concurrent = provider.max_concurrent if provider else 1
            queue_status = provider.queue_status if provider and hasattr(provider, 'queue_status') else None
            tool_providers.append(ToolProviderResponse(
                id=builtin["id"],
                name=builtin["name"],
                type=builtin["type"],
                enabled=True,
                has_api_key=provider is not None,  # True if connected (has working key)
                status=status,
                error_message=error_message,
                tool_count=tool_count,
                max_concurrent=max_concurrent,
                queue_status=queue_status,
            ))

    # Add Stimma Cloud provider if registered (dynamically connected on login)
    # or if user is authenticated (so they can enable/disable it)
    if STIMMA_CLOUD_PROVIDER_ID not in configured_ids:
        provider = registry.get_provider(STIMMA_CLOUD_PROVIDER_ID)
        if provider:
            # Provider is connected
            status = provider.status.value
            error_message = manager.get_error_message(STIMMA_CLOUD_PROVIDER_ID)
            tool_count = 0
            try:
                tools = await provider.list_tools()
                tool_count = len(tools)
            except Exception:
                pass
            max_concurrent = provider.max_concurrent if provider else 1
            queue_status = provider.queue_status if provider and hasattr(provider, 'queue_status') else None
            tool_providers.append(ToolProviderResponse(
                id=STIMMA_CLOUD_PROVIDER_ID,
                name=provider.provider_name,
                type="websocket",
                enabled=True,
                status=status,
                error_message=error_message,
                tool_count=tool_count,
                max_concurrent=max_concurrent,
                queue_status=queue_status,
            ))

    # Build LLM settings response
    llm_settings = []
    for role, role_config in settings.llms.items():
        endpoint_response = None
        if role_config.endpoint:
            endpoint_response = _endpoint_response(role_config.endpoint.model_dump())
        llm_settings.append(LLMRoleResponse(
            role=role,
            source=role_config.source,
            endpoint=endpoint_response,
        ))

    readiness = _compute_readiness(settings)

    return SettingsResponse(
        profiles=profiles,
        current_profile=current_profile_id,
        folders=folders,
        markers=markers,
        wildcards=wildcards,
        prompt_segments=prompt_segments,
        background_work=background_work,
        tool_providers=tool_providers,
        llm_settings=llm_settings,
        bundle_id=get_bundle_id(),
        sandbox=get_sandbox(),
        cloud_base_url=settings.cloud.base_url,
        developer_mode=settings.developer_mode,
        available_sidecars=available_sidecars(),
        installed_sidecars=installed_sidecars(),
        show_image_generation_previews=settings.show_image_generation_previews,
        show_video_generation_previews=settings.show_video_generation_previews,
        debug_force_ffmpeg_missing=settings.debug_force_ffmpeg_missing,
        theme=settings.theme,
        telemetry_enabled=settings.telemetry.enabled,
        distribution=get_distribution(),
        app_branch=get_app_branch(),
        privacy_lockdown_active=is_privacy_lockdown(),
        llm_reasoning_levels=settings.llm_reasoning_levels,
        llm_model_prompts={
            slug: prompt.model_dump()
            for slug, prompt in settings.llm_model_prompts.items()
        },
        llm_content_policy=settings.llm_content_policy,
        llm_extra_system_prompt=settings.llm_extra_system_prompt,
        readiness=readiness,
    )


def _has_cloud_balance() -> bool:
    from auth_storage import load_auth_state

    auth_state = load_auth_state()
    if not auth_state:
        return False
    return (auth_state.get('credits') or 0) > 0


def _has_local_agent_llm_configured(settings) -> bool:
    """Config presence for the 'agent' role's custom endpoint, regardless of
    which source ('auto'/'stimma_cloud'/'endpoint') is currently selected —
    a filled-in endpoint is a real fallback either way (see llm_resolver's
    'auto' handling).
    """
    role_config = settings.llms.get('agent')
    if not role_config or not role_config.endpoint:
        return False
    return bool(role_config.endpoint.url and role_config.endpoint.model)


def _has_connected_ai(settings) -> bool:
    """A model that is on (a local server, an API key, a plan's models) or a connected plan."""
    for provider in getattr(settings, "llm_providers", None) or []:
        if provider.deleted_at or not provider.enabled:
            continue
        if any(provider.model_available(model) for model in provider.models):
            return True
    try:
        from ai_connections import programs
        from ai_connections.picker import PROGRAM_KINDS

        return any(programs.is_enabled(kind) for kind in PROGRAM_KINDS)
    except Exception:
        return False


def _has_local_generation_provider_configured(settings) -> bool:
    """Any enabled external STP provider (stdio/websocket transport).
    Excludes Stimma Cloud, the always-registered 'builtin' (in-process filter
    tools), and 'user-tools' pseudo-providers. Stimma readiness is determined
    by account balance, not by a saved cloud transport entry.
    Enabled-in-config counts; live connection status does not.
    """
    return any(
        tp.id != STIMMA_CLOUD_PROVIDER_ID
        and tp.enabled
        and tp.type in ('stdio', 'websocket')
        for tp in settings.tool_providers
    )


def _compute_readiness(settings) -> ReadinessResponse:
    """App-entry readiness gate.

    Agent LLM = a connected AI (plan, local model, API key) OR the older local
    endpoint configured OR, for a profile that kept Stimma Cloud chat models,
    cloud balance > 0.
    Way to generate = cloud balance > 0 OR any non-cloud STP/ComfyUI
    provider configured.
    """
    from llm_resolver import cloud_chat_enabled

    has_cloud_balance = _has_cloud_balance()

    has_agent_llm = (
        (has_cloud_balance and cloud_chat_enabled())
        or _has_connected_ai(settings)
        or _has_local_agent_llm_configured(settings)
    )
    has_generation = (
        has_cloud_balance
        or _has_local_generation_provider_configured(settings)
    )

    missing = []
    if not has_agent_llm:
        missing.append('agent_llm')
    if not has_generation:
        missing.append('generation')

    return ReadinessResponse(
        ready=not missing,
        has_agent_llm=has_agent_llm,
        has_generation=has_generation,
        missing=missing,
        wizard_version=SETUP_WIZARD_VERSION,
        wizard_seen_version=settings.setup_wizard_seen_version,
        tour_version=FIRST_RUN_TOUR_VERSION,
        tour_seen_version=settings.tour_seen_version,
    )


@router.get("/heroicons", response_model=List[HeroiconResponse])
async def list_heroicons():
    """List available heroicons for the marker icon picker."""
    return [
        HeroiconResponse(name=name, ref=f"heroicons:{name}")
        for name in COMMON_HEROICONS
    ]


# =============================================================================
# Global Settings Endpoints
# =============================================================================


class UpdateDeveloperModeRequest(BaseModel):
    """Request to update developer mode setting."""
    enabled: bool


@router.patch("/developer-mode")
async def update_developer_mode(request: UpdateDeveloperModeRequest):
    """Update the developer mode setting (global)."""
    from config import reload_settings

    patch_global_section("developer_mode", request.enabled)
    # Developer-only endpoints must reflect the toggle immediately instead of
    # waiting for the one-second config watcher interval.
    reload_settings()
    log.info("developer_mode updated", enabled=request.enabled)
    return {"status": "success", "developer_mode": request.enabled}


class UpdateGenerationPreviewsRequest(BaseModel):
    """Request to update the live generation preview settings.

    Each field is optional so a caller can flip one kind without restating
    the other.
    """
    images: Optional[bool] = None
    videos: Optional[bool] = None


@router.patch("/generation-previews")
async def update_generation_previews(request: UpdateGenerationPreviewsRequest):
    """Update the live generation preview settings (global)."""
    from config import reload_settings

    if request.images is not None:
        patch_global_section("show_image_generation_previews", request.images)
    if request.videos is not None:
        patch_global_section("show_video_generation_previews", request.videos)
    reload_settings()
    log.info(
        "generation previews updated",
        images=request.images,
        videos=request.videos,
    )

    # Deliberately NOT restarting providers. The setting is enforced host-side
    # per job (the executor stops forwarding frames immediately), and the
    # provider reads it per execution via tools.execute — so a reconnect
    # cycle, which drops the tool catalog and disrupts running work, buys
    # nothing.
    settings = get_settings()
    return {
        "status": "success",
        "show_image_generation_previews": settings.show_image_generation_previews,
        "show_video_generation_previews": settings.show_video_generation_previews,
    }


@router.post("/setup-wizard-seen")
async def mark_setup_wizard_seen():
    """Persist that this install has seen the current AI setup wizard."""
    settings = get_settings()
    patch_global_section("setup_wizard_seen_version", SETUP_WIZARD_VERSION)
    settings.setup_wizard_seen_version = SETUP_WIZARD_VERSION
    log.info("setup wizard marked seen", version=SETUP_WIZARD_VERSION)
    return {"status": "success", "wizard_seen_version": SETUP_WIZARD_VERSION}


@router.post("/tour-seen")
async def mark_tour_seen():
    """Persist that this install has seen the current first-run tour."""
    settings = get_settings()
    patch_global_section("tour_seen_version", FIRST_RUN_TOUR_VERSION)
    settings.tour_seen_version = FIRST_RUN_TOUR_VERSION
    log.info("first-run tour marked seen", version=FIRST_RUN_TOUR_VERSION)
    return {"status": "success", "tour_seen_version": FIRST_RUN_TOUR_VERSION}


class UpdateDebugForceFFmpegMissingRequest(BaseModel):
    """Request to update the debug ffmpeg-missing override setting."""
    enabled: bool


@router.patch("/debug-force-ffmpeg-missing")
async def update_debug_force_ffmpeg_missing(request: UpdateDebugForceFFmpegMissingRequest):
    """Dev-only: force FFmpeg to appear missing so its warning UI can be exercised."""
    from config import reload_settings
    from ffmpeg_checker import get_ffmpeg_checker

    patch_global_section("debug_force_ffmpeg_missing", request.enabled)
    reload_settings()
    log.info("debug_force_ffmpeg_missing updated", enabled=request.enabled)

    get_ffmpeg_checker().clear_cache()

    return {"status": "success", "debug_force_ffmpeg_missing": request.enabled}


class UpdateThemeRequest(BaseModel):
    """Request to update theme setting."""
    theme: str


@router.patch("/theme")
async def update_theme(request: UpdateThemeRequest):
    """Update the theme setting (global)."""
    if request.theme not in ("light", "dark", "system"):
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="Theme must be 'light', 'dark', or 'system'")
    patch_global_section("theme", request.theme)
    log.info("theme updated", theme=request.theme)
    from telemetry import get_telemetry_client
    get_telemetry_client().track("theme_changed", {"theme": request.theme})
    return {"status": "success", "theme": request.theme}


class UpdateTelemetryRequest(BaseModel):
    """Request to update telemetry setting."""
    enabled: bool


@router.patch("/telemetry")
async def update_telemetry(request: UpdateTelemetryRequest):
    """Update the telemetry consent setting (global).

    The telemetry client handles the transition: a consent-on flushes the
    pre-consent buffer; a consent-off clears anything buffered locally and
    sends nothing.
    """
    settings = get_settings()
    section = settings.telemetry.model_dump()
    section["enabled"] = request.enabled
    patch_global_section("telemetry", section)
    settings.telemetry.enabled = request.enabled
    log.info("telemetry updated", enabled=request.enabled)
    from telemetry import get_telemetry_client
    get_telemetry_client().on_consent_changed(request.enabled)
    return {"status": "success", "telemetry_enabled": request.enabled}


class UpdateModelReasoningRequest(BaseModel):
    model: str
    level: str


@router.patch("/model-reasoning")
async def update_model_reasoning(request: UpdateModelReasoningRequest):
    settings = get_settings()
    model_slug = normalize_model_slug(request.model)
    available = None
    for provider in settings.llm_providers:
        for model in provider.models:
            if model.id == model_slug:
                available = model.reasoning.levels
                break
    if available is None:
        from llm_resolver import _lookup_catalog
        entry = _lookup_catalog(model_slug) or {}
        available = (entry.get("reasoning") or {}).get("levels")
    if not available or request.level not in available:
        raise HTTPException(status_code=400, detail="Reasoning level is not available for this model.")
    levels = dict(settings.llm_reasoning_levels)
    levels[model_slug] = request.level
    patch_global_section("llm_reasoning_levels", levels)
    # Keep the process-local copy coherent, as the model-prompt route does, so
    # a second edit before the config reload cannot drop the first.
    settings.llm_reasoning_levels = levels
    return {"status": "success", "model": model_slug, "level": request.level}


class UpdateLLMPromptPolicyRequest(BaseModel):
    content_policy: str
    extra_system_prompt: str = ""


@router.patch("/llm-prompt-policy")
async def update_llm_prompt_policy(request: UpdateLLMPromptPolicyRequest):
    if request.content_policy not in {"stimma", "provider"}:
        raise HTTPException(status_code=400, detail="Unknown policy option.")
    patch_global_section("llm_content_policy", request.content_policy)
    patch_global_section("llm_extra_system_prompt", request.extra_system_prompt)
    return {"status": "success"}


class UpdateModelPromptRequest(BaseModel):
    model: str
    content_policy_enabled: bool = True
    extra_system_prompt: str = ""


@router.patch("/model-prompt")
async def update_model_prompt(request: UpdateModelPromptRequest):
    model_slug = normalize_model_slug(request.model)
    settings = get_settings()
    prompts = {
        slug: prompt.model_dump()
        for slug, prompt in settings.llm_model_prompts.items()
    }
    prompts[model_slug] = {
        "content_policy_enabled": request.content_policy_enabled,
        "extra_system_prompt": request.extra_system_prompt,
    }
    patch_global_section("llm_model_prompts", prompts)
    # Keep the process-local settings cache coherent so two model edits made in
    # one settings session cannot overwrite each other before config reloads.
    settings.llm_model_prompts[model_slug] = LLMModelPromptConfig(
        content_policy_enabled=request.content_policy_enabled,
        extra_system_prompt=request.extra_system_prompt,
    )
    return {"status": "success", "model": model_slug, **prompts[model_slug]}


@router.get("/content-policy")
async def read_content_policy():
    """Return the exact policy text currently used for model requests."""
    from content_policy import get_content_policy

    text = await get_content_policy()
    if not text:
        raise HTTPException(status_code=503, detail="The content policy is not available right now.")
    return {"text": text}


# =============================================================================
# Profile-Scoped Endpoints
# =============================================================================


@router.patch("/folders")
async def update_folders(request: UpdateFoldersRequest):
    """Update folders for the current profile.

    Replaces all folders with the provided list.
    """
    current_profile_id = get_current_profile()

    # Capture old folder paths for telemetry comparison
    settings = get_settings()
    old_folder_paths = set()
    old_folders_data = []
    legacy_managed_roots = []
    for p in settings.profiles:
        if p.id == current_profile_id:
            old_folder_paths = {f.path for f in p.folders}
            old_folders_data = [
                {
                    "path": f.path,
                    "refresh_interval_seconds": f.refresh_interval_seconds,
                    "markers": f.markers,
                }
                for f in p.folders
            ]
            legacy_managed_roots = p.legacy_managed_roots
            break

    # Convert to dict format for config writer
    folders_data = [
        {
            "path": f.path,
            "refresh_interval_seconds": f.refresh_interval_seconds,
            "markers": f.markers,
        }
        for f in request.folders
    ]

    # Validate folders
    try:
        validate_folders(folders_data)
    except ValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))

    new_folder_paths = {f["path"] for f in folders_data}
    removed_paths = old_folder_paths - new_folder_paths
    added_paths = new_folder_paths - old_folder_paths
    relocation = request.relocation
    if relocation is None and len(old_folder_paths) == len(new_folder_paths):
        if removed_paths and added_paths:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Changing a Source path requires relocation metadata so "
                    "Stimma can preserve Asset and Media identity"
                ),
            )

    relocation_result = None
    if relocation is not None:
        if (
            len(old_folder_paths) != len(new_folder_paths)
            or removed_paths != {relocation.old_path}
            or added_paths != {relocation.new_path}
        ):
            raise HTTPException(
                status_code=400,
                detail="Relocation must replace exactly the declared old Source path",
            )

        from source_relocation_service import (
            SourceRelocationError,
            canonical_source_root,
            relocate_source_folder,
        )

        try:
            new_root = canonical_source_root(relocation.new_path, must_exist=True)
            for folder in old_folders_data:
                if folder["path"] == relocation.old_path:
                    continue
                other_root = canonical_source_root(folder["path"])
                if (
                    new_root == other_root
                    or new_root in other_root.parents
                    or other_root in new_root.parents
                ):
                    raise SourceRelocationError(
                        "The relocated Source must not overlap another configured Source"
                    )

            registry = get_database_registry()
            db = registry.get_database(current_profile_id)
            config_patched = False
            async with db.async_session_maker() as session:
                try:
                    relocation_result = await relocate_source_folder(
                        session,
                        old_path=relocation.old_path,
                        new_path=relocation.new_path,
                    )
                    if legacy_managed_roots:
                        patch_profile_section(
                            current_profile_id,
                            "legacy_managed_roots",
                            legacy_managed_roots,
                        )
                    patch_profile_section(current_profile_id, "folders", folders_data)
                    config_patched = True
                    await session.commit()
                except Exception:
                    await session.rollback()
                    if config_patched:
                        try:
                            patch_profile_section(
                                current_profile_id, "folders", old_folders_data
                            )
                        except Exception:
                            log.exception(
                                "failed to restore Source config after relocation rollback",
                                profile=current_profile_id,
                            )
                    raise
        except SourceRelocationError as e:
            raise HTTPException(status_code=409, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))

    else:
        try:
            if legacy_managed_roots:
                patch_profile_section(
                    current_profile_id,
                    "legacy_managed_roots",
                    legacy_managed_roots,
                )
            patch_profile_section(current_profile_id, "folders", folders_data)
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))

    deactivation_result = None
    if removed_paths and relocation is None:
        from source_visibility_service import deactivate_removed_sources

        registry = get_database_registry()
        db = registry.get_database(current_profile_id)
        async with db.async_session_maker() as session:
            deactivation_result = await deactivate_removed_sources(
                session,
                removed_paths=removed_paths,
                active_paths=new_folder_paths,
            )
            await session.commit()

        # Config watching also signals this, but doing it here closes the race
        # before the watcher notices the file change and prevents new work from
        # being selected from the removed Source.
        from core.app import get_reload_config_event

        reload_event = get_reload_config_event()
        if reload_event is not None:
            reload_event.set()

        if deactivation_result.asset_ids:
            await ws_manager.broadcast(
                "assets_updated",
                {
                    "asset_ids": deactivation_result.asset_ids,
                    "fields": ["source_visibility"],
                },
            )

    log.info("folders updated", profile=current_profile_id, count=len(folders_data))

    # Track folder add/remove telemetry
    added_count = len(new_folder_paths - old_folder_paths)
    removed_count = len(old_folder_paths - new_folder_paths)
    if relocation is not None:
        added_count -= 1
        removed_count -= 1
    if added_count > 0 or removed_count > 0:
        from telemetry import get_telemetry_client
        tc = get_telemetry_client()
        if added_count > 0:
            tc.track("folder_added", {"count": added_count})
        if removed_count > 0:
            tc.track("folder_removed", {"count": removed_count})

    # Immediately sync auto-markers for all media in folders with markers
    await _sync_folder_auto_markers(current_profile_id, folders_data)

    response = {"status": "success", "message": "Folders updated"}
    if deactivation_result is not None:
        response["deactivated_media_count"] = len(deactivation_result.media_ids)
    if relocation_result is not None:
        response["relocation"] = relocation_result.to_dict()
    return response


async def _sync_folder_auto_markers(profile_id: str, folders_data: list[dict]):
    """Sync auto-markers for all media in folders after config change."""
    # Build FolderConfig objects for sync function
    profile_folders = [FolderConfig(**f) for f in folders_data]

    if not profile_folders:
        log.info("No folders configured, skipping auto-marker sync")
        return

    try:
        registry = get_database_registry()
        db = registry.get_database(profile_id)
        async with db.async_session_maker() as session:
            # Get all media items in ALL folders (needed for both adding and removing)
            media_items = []
            for folder in profile_folders:
                folder_prefix = folder.path if folder.path.endswith('/') else folder.path + '/'
                result = await session.execute(
                    select(MediaItem.id, MediaItem.file_path).where(
                        MediaItem.deleted_at.is_(None),
                        path_has_prefix(MediaItem.file_path, folder_prefix)
                    )
                )
                media_items.extend([(row.id, row.file_path) for row in result.all()])

            if not media_items:
                log.info("No media items in any folders")
                return

            log.info(f"Syncing auto-markers for {len(media_items)} media items")

            # Sync auto-markers (handles both adding and removing)
            await sync_auto_markers_for_items(session, media_items, profile_folders)
            await session.commit()

            # Broadcast a single event to tell clients to refresh their marker caches
            # (much more efficient than sending individual media_updated for each item)
            await ws_manager.broadcast("auto_markers_synced", {
                "folder_paths": [f.path for f in profile_folders],
                "media_count": len(media_items)
            })

            log.info(f"Auto-marker sync complete for {len(media_items)} items")
    except Exception as e:
        log.error(f"Failed to sync auto-markers: {e}")


@router.patch("/markers")
async def update_markers(request: UpdateMarkersRequest):
    """Update markers for the current profile.

    Replaces all markers with the provided list. New markers without an ID
    will have one auto-generated. Existing markers keep their ID for stable
    database references.
    """
    import uuid
    import re
    current_profile_id = get_current_profile()

    # Convert to dict format for config writer, generating IDs for new markers
    markers_data = []
    for m in request.markers:
        marker_dict = {
            "name": m.name,
            "icon_svg": m.icon_svg,
            "color": m.color,
        }
        # Preserve existing ID or generate new one
        if m.id:
            marker_dict["id"] = m.id
        else:
            # Generate stable ID from name
            slug = re.sub(r'[^a-z0-9-]', '', m.name.lower().replace(' ', '-'))
            marker_dict["id"] = f"{slug}-{str(uuid.uuid4())[:8]}" if slug else str(uuid.uuid4())[:8]
        markers_data.append(marker_dict)

    # Validate markers
    try:
        validate_markers(markers_data)
    except ValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))

    try:
        patch_profile_section(current_profile_id, "markers", markers_data)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    log.info("markers updated", profile=current_profile_id, count=len(markers_data))
    return {"status": "success", "message": "Markers updated"}


@router.patch("/wildcards")
async def update_wildcards(request: UpdateWildcardsRequest):
    """Update wildcards for the current profile.

    Replaces all wildcards with the provided list.
    """
    current_profile_id = get_current_profile()

    wildcards_data = [
        {"name": w.name, "values": w.values}
        for w in request.wildcards
    ]

    try:
        patch_profile_section(current_profile_id, "wildcards", wildcards_data)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    log.info("wildcards updated", profile=current_profile_id, count=len(wildcards_data))
    return {"status": "success", "message": "Wildcards updated"}


@router.patch("/prompt-segments")
async def update_prompt_segments(request: UpdatePromptSegmentsRequest):
    """Update prompt segments for the current profile.

    Replaces all prompt segments with the provided list.
    """
    current_profile_id = get_current_profile()

    segments_data = [
        {"name": s.name, "content": s.content}
        for s in request.prompt_segments
    ]

    try:
        patch_profile_section(current_profile_id, "prompt_segments", segments_data)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    log.info("prompt_segments updated", profile=current_profile_id, count=len(segments_data))
    return {"status": "success", "message": "Prompt segments updated"}


# =============================================================================
# Global Endpoints
# =============================================================================


@router.patch("/tool-providers/{provider_id}")
async def update_tool_provider_endpoint(
    provider_id: str,
    request: UpdateToolProviderRequest,
):
    """Update a tool provider.

    Supports updating enabled status, API key, and provider configuration.
    When connection-critical fields change (url, command, args), the provider
    is automatically reconnected with the new settings.
    """
    updates = {}

    # Handle enabled toggle
    if request.enabled is not None:
        updates["enabled"] = request.enabled

    # Only update API key if a new value is provided (not the masked placeholder)
    if request.api_key is not None and not request.api_key.startswith("***"):
        updates["api_key"] = request.api_key

    # Handle provider configuration updates
    if request.name is not None:
        updates["name"] = request.name
    if request.command is not None:
        updates["command"] = request.command
    if request.args is not None:
        updates["args"] = request.args
    if request.working_dir is not None:
        updates["working_dir"] = request.working_dir
    if request.url is not None:
        updates["url"] = request.url
    if request.auth_token is not None:
        updates["auth_token"] = request.auth_token

    if not updates:
        return {"status": "success", "message": "No changes"}

    try:
        update_tool_provider(provider_id, updates)
    except ValueError as e:
        # If the provider doesn't exist but it's in ALWAYS_SHOW_BUILTIN_PROVIDERS,
        # create it first then apply updates
        builtin_match = next(
            (b for b in ALWAYS_SHOW_BUILTIN_PROVIDERS if b["id"] == provider_id),
            None
        )
        if builtin_match:
            from config_writer import add_tool_provider
            new_provider = {
                "id": builtin_match["id"],
                "name": builtin_match["name"],
                "type": builtin_match["type"],
                "enabled": updates.get("enabled", True),
                **{k: v for k, v in updates.items() if k != "enabled"},
            }
            add_tool_provider(new_provider)
            log.info("created builtin provider config", provider=provider_id)
        elif provider_id == STIMMA_CLOUD_PROVIDER_ID:
            # Handle stimma-cloud specially - create minimal config entry when disabling
            from config_writer import add_tool_provider
            new_provider = {
                "id": STIMMA_CLOUD_PROVIDER_ID,
                "name": STIMMA_TOOL_PROVIDER_DISPLAY_NAME,
                "type": "websocket",
                "enabled": updates.get("enabled", True),
            }
            add_tool_provider(new_provider)
            log.info("created stimma-cloud provider config", provider=provider_id)
        else:
            raise HTTPException(status_code=404, detail=str(e))

    log.info("tool provider updated", provider=provider_id, updates=list(updates.keys()))

    # Handle stimma-cloud enable/disable - need to connect/disconnect immediately
    if provider_id == STIMMA_CLOUD_PROVIDER_ID and "enabled" in updates:
        from routes.cloud import reconcile_cloud_connection

        connected = await reconcile_cloud_connection()
        log.info(
            "stimma-cloud setting reconciled",
            enabled=updates["enabled"],
            connected=connected,
        )

    return {"status": "success", "message": "Provider updated"}


@router.post("/tool-providers", response_model=ToolProviderResponse)
async def create_tool_provider_endpoint(request: CreateToolProviderRequest):
    """Create a new tool provider (stdio or websocket only).

    Builtin providers cannot be created via API.
    """
    settings = get_settings()

    # Check if ID already exists
    for provider in settings.tool_providers:
        if provider.id == request.id:
            raise HTTPException(status_code=400, detail=f"Provider with ID '{request.id}' already exists")

    # Validate type-specific fields
    if request.type == "stdio" and not request.command:
        raise HTTPException(status_code=400, detail="Command is required for stdio providers")
    if request.sidecar:
        if request.type != "websocket":
            raise HTTPException(status_code=400, detail="Bundled engines use the websocket type")
        if request.sidecar not in available_sidecars():
            raise HTTPException(status_code=400, detail="This engine is not included in this build")
        for provider in settings.tool_providers:
            if provider.sidecar == request.sidecar:
                raise HTTPException(status_code=400, detail="This engine is already set up")
    elif request.type == "websocket" and not request.url:
        raise HTTPException(status_code=400, detail="URL is required for websocket providers")

    # Create provider config
    new_provider = {
        "id": request.id,
        "name": request.name or request.id,
        "type": request.type,
        "enabled": True,
    }

    if request.type == "stdio":
        new_provider["command"] = request.command
        new_provider["args"] = request.args
        if request.working_dir:
            new_provider["working_dir"] = request.working_dir
    elif request.sidecar:
        new_provider["sidecar"] = request.sidecar
    else:  # websocket
        new_provider["url"] = request.url
        if request.auth_token:
            new_provider["auth_token"] = request.auth_token

    # Add to config
    from config_writer import add_tool_provider
    add_tool_provider(new_provider)

    log.info("tool provider created", provider=request.id, type=request.type)
    # providerType only — the user-entered label never egresses (fix #6).
    from telemetry import get_telemetry_client
    get_telemetry_client().track("tool_provider_added", {
        "providerType": request.type,
    }, category="generation")

    return ToolProviderResponse(
        id=request.id,
        name=request.name or request.id,
        type=request.type,
        enabled=True,
        has_auth_token=bool(request.auth_token),
        status="disconnected",
        command=request.command if request.type == "stdio" else None,
        url=request.url if request.type == "websocket" and not request.sidecar else None,
        sidecar=request.sidecar,
    )


@router.delete("/tool-providers/{provider_id}")
async def delete_tool_provider_endpoint(provider_id: str):
    """Delete a tool provider.

    Only stdio and websocket providers can be deleted. Builtin providers cannot be deleted.
    """
    settings = get_settings()

    # Find the provider
    provider = None
    for p in settings.tool_providers:
        if p.id == provider_id:
            provider = p
            break

    if not provider:
        raise HTTPException(status_code=404, detail=f"Provider '{provider_id}' not found")

    if provider.type == "builtin":
        raise HTTPException(status_code=400, detail="Cannot delete builtin providers")

    # Remove from config
    from config_writer import remove_tool_provider
    remove_tool_provider(provider_id)

    log.info("tool provider deleted", provider=provider_id)
    from telemetry import get_telemetry_client
    get_telemetry_client().track("tool_provider_removed", category="generation")
    return {"status": "success", "message": "Provider deleted"}


@router.patch("/background-work")
async def update_background_work(request: UpdateBackgroundWorkRequest):
    """Update background work settings (face detection, CLIP and speech).

    After updating settings, signals the ingestion worker to reload its config
    so the new enabled flags take effect immediately.
    """
    from core.app import get_reload_config_event

    settings = get_settings()

    # Update face detection
    if request.face_detection is not None:
        face_data = settings.face_detection.model_dump()

        for key, value in request.face_detection.items():
            if key == "enabled":
                face_data["enabled"] = bool(value)
            elif key == "min_confidence":
                try:
                    validate_confidence(value)
                except ValidationError as e:
                    raise HTTPException(status_code=400, detail=str(e))
                face_data["min_confidence"] = value
            elif key == "max_faces":
                try:
                    validate_max_faces(value)
                except ValidationError as e:
                    raise HTTPException(status_code=400, detail=str(e))
                face_data["max_faces"] = value
            elif key == "parallelism":
                try:
                    validate_parallelism(value)
                except ValidationError as e:
                    raise HTTPException(status_code=400, detail=str(e))
                face_data["parallelism"] = value

        patch_global_section("face_detection", face_data)

    # Update CLIP
    if request.clip is not None:
        clip_data = settings.clip.model_dump()

        for key, value in request.clip.items():
            if key == "enabled":
                clip_data["enabled"] = bool(value)

        patch_global_section("clip", clip_data)

    # Update speech
    if request.speech is not None:
        speech_data = settings.speech.model_dump()

        for key, value in request.speech.items():
            if key == "enabled":
                speech_data["enabled"] = bool(value)

        patch_global_section("speech", speech_data)

    # Signal ingestion worker to reload config so new settings take effect
    reload_event = get_reload_config_event()
    if reload_event is not None:
        reload_event.set()
        log.info("signaled ingestion worker to reload config")

    log.info("background work settings updated")
    return {"status": "success", "message": "Background work settings updated"}


# =============================================================================
# LLM Settings Endpoints
# =============================================================================


VALID_LLM_ROLES = {"agent", "agent-fast"}
VALID_LLM_SOURCES = {"auto", "stimma_cloud", "endpoint"}


@router.patch("/llms/{role}", response_model=LLMRoleResponse)
async def update_llm_settings(role: str, request: LLMUpdateRequest):
    """Update LLM configuration for a specific role.

    Supports three independent sources:
    - stimma_cloud: Uses Stimma Cloud LLM endpoint
    - litellm: Uses a LiteLLM provider (openrouter, anthropic, etc.)
    - endpoint: Uses an OpenAI-compatible custom endpoint

    Each source config is updated independently and preserved for easy switching.
    """
    if role not in VALID_LLM_ROLES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid role '{role}'. Must be one of: {', '.join(VALID_LLM_ROLES)}"
        )

    # Validate source if provided
    if request.source is not None and request.source not in VALID_LLM_SOURCES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid source '{request.source}'. Must be one of: {', '.join(VALID_LLM_SOURCES)}"
        )

    settings = get_settings()

    # Get existing config or create default
    if role in settings.llms:
        role_config = settings.llms[role]
        existing_data = {
            "source": role_config.source,
            "endpoint": role_config.endpoint.model_dump() if role_config.endpoint else None,
        }
    else:
        existing_data = {
            "source": "stimma_cloud",
            "endpoint": None,
        }

    # Update source if provided
    if request.source is not None:
        existing_data["source"] = request.source

    # Update endpoint config if any endpoint fields provided
    has_endpoint_updates = any([
        request.endpoint_url is not None,
        request.endpoint_model is not None,
        request.endpoint_api_key is not None,
        request.endpoint_max_context_tokens is not None,
        request.endpoint_content_policy_enabled is not None,
        request.endpoint_extra_system_prompt is not None,
        request.endpoint_extra_body is not None,
        request.endpoint_reasoning_method is not None,
        request.endpoint_reasoning_method_source is not None,
    ])

    if has_endpoint_updates:
        if existing_data["endpoint"] is None:
            existing_data["endpoint"] = {"url": "", "model": ""}

        endpoint = existing_data["endpoint"]

        if request.endpoint_url is not None:
            endpoint["url"] = request.endpoint_url

        if request.endpoint_model is not None:
            endpoint["model"] = request.endpoint_model

        # Only update API key if not masked placeholder
        if request.endpoint_api_key is not None and not request.endpoint_api_key.startswith("***"):
            if request.endpoint_api_key:
                endpoint["api_key"] = request.endpoint_api_key
            else:
                endpoint.pop("api_key", None)

        if request.endpoint_max_context_tokens is not None:
            # Clamp to a sane band; matches the UI slider (32k..256k).
            endpoint["max_context_tokens"] = max(32_000, min(262_144, int(request.endpoint_max_context_tokens)))

        if request.endpoint_content_policy_enabled is not None:
            endpoint["content_policy_enabled"] = bool(request.endpoint_content_policy_enabled)

        if request.endpoint_extra_system_prompt is not None:
            endpoint["extra_system_prompt"] = request.endpoint_extra_system_prompt

        if request.endpoint_extra_body is not None:
            # Empty dict clears it.
            endpoint["extra_body"] = request.endpoint_extra_body or None

        if request.endpoint_reasoning_method is not None:
            endpoint["reasoning_method"] = request.endpoint_reasoning_method or None

        if request.endpoint_reasoning_method_source is not None:
            endpoint["reasoning_method_source"] = request.endpoint_reasoning_method_source

    # Write updated config
    _update_llm_config(role, existing_data)

    log.info("llm settings updated", role=role, source=existing_data["source"])

    # Build response
    endpoint_response = None
    if existing_data["endpoint"]:
        endpoint_response = _endpoint_response(existing_data["endpoint"])

    return LLMRoleResponse(
        role=role,
        source=existing_data["source"],
        endpoint=endpoint_response,
    )


@router.post("/llms/{role}/test", response_model=LLMTestResponse)
async def test_llm_connection(role: str):
    """Test the LLM connection for a specific role.

    Runs scenarios against the endpoint to verify text completion, thinking/reasoning
    extraction, tool calling, and vision capabilities.
    """
    import time
    import json
    import base64
    import struct
    import zlib
    from llm_resolver import LLMUnavailableError, get_effective_llm_config
    from llm import llm_completion, strip_thinking_tags

    if role not in VALID_LLM_ROLES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid role '{role}'. Must be one of: {', '.join(VALID_LLM_ROLES)}"
        )

    # Profile the configured endpoint directly when one exists — this screen is
    # about the local endpoint, regardless of which source the role resolves to.
    role_config = get_settings().llms.get(role)
    if role_config and role_config.endpoint and role_config.endpoint.url:
        config = role_config.endpoint
    else:
        try:
            config = await get_effective_llm_config(role)
        except (ValueError, LLMUnavailableError) as e:
            return LLMTestResponse(
                success=False,
                error=f"No valid configuration: {str(e)}"
            )

    overall_start = time.time()
    scenarios, detected = await _profile_endpoint(config)
    total_elapsed = int((time.time() - overall_start) * 1000)
    text_passed = scenarios.get("text", LLMScenarioResult(passed=False)).passed

    tested_endpoint = bool(role_config and role_config.endpoint and role_config.endpoint.url) \
        and "stimma.ai" not in (config.get_api_base() or "")
    if tested_endpoint:
        # Remember when this endpoint was last tested (pass or fail) so the UI can
        # show "tested N days ago" instead of re-testing on every startup.
        try:
            _persist_test_meta(text_passed, scenarios)
        except Exception as e:
            log.warning(f"failed to persist test meta: {e}")
    if detected:
        # Persist auto-detected reasoning so the agent/utility path uses the right
        # dialect. Manual overrides are respected inside _persist_detection.
        try:
            _persist_detection(detected.reasoning_method, detected.runtime, detected.reasoning_mode, detected.reasoning_output)
        except Exception as e:
            log.warning(f"failed to persist endpoint detection: {e}")
    log.info("llm test complete", role=role, elapsed_ms=total_elapsed,
             scenarios={k: v.passed for k, v in scenarios.items()})
    return LLMTestResponse(success=text_passed, elapsed_ms=total_elapsed, scenarios=scenarios, detected=detected)


async def _profile_endpoint(config) -> "tuple[dict, Optional[LLMDetected]]":
    """Probe an endpoint for capabilities + reasoning behavior (pure; no persistence).

    Returns (scenarios, detected). Used by the test route and reusable for
    profiling arbitrary endpoints.
    """
    import json, time, base64, struct, zlib
    from llm import llm_completion
    from llm_http import classify_provider_http_error

    scenarios: dict[str, LLMScenarioResult] = {}

    def _profile_error(exc: Exception) -> str:
        classified = classify_provider_http_error(exc)
        return (classified[1] if classified else str(exc))[:200]

    # Cloud configs resolve+inject reasoning server-side; only profile local ones.
    is_local = "stimma.ai" not in (config.get_api_base() or "")
    is_openrouter = "openrouter.ai" in (config.get_api_base() or "")
    is_together = "together.xyz" in (config.get_api_base() or "")
    is_fireworks = "fireworks.ai" in (config.get_api_base() or "")
    runtime: Optional[str] = None
    reasoning_output: Optional[str] = None
    reasoning_off: Optional[bool] = None  # did it reason when asked NOT to?
    reasoning_on: Optional[bool] = None   # did it reason when asked to?

    def _ms(start: float) -> int:
        return int((time.time() - start) * 1000)

    # Strict OpenAI-compatible providers (Fireworks, OpenAI) 400 on the
    # vLLM/Qwen chat_template_kwargs flag. Try with it (to keep scratchpad out
    # of content on template-thinking models), and on rejection retry bare and
    # skip the flag for the rest of the profile.
    _ctk_rejected = False

    async def _completion_thinking_off(**kw):
        nonlocal _ctk_rejected
        if not _ctk_rejected:
            try:
                return await llm_completion(
                    config,
                    extra_body={"chat_template_kwargs": {"enable_thinking": False}},
                    apply_endpoint_extras=False,
                    **kw,
                )
            except Exception as e:
                msg = str(e).lower()
                if "chat_template_kwargs" not in msg and "extra inputs" not in msg:
                    raise
                _ctk_rejected = True
        return await llm_completion(config, apply_endpoint_extras=False, **kw)

    # --- Probe 1: thinking OFF (also the "text" capability) ---
    t0 = time.time()
    try:
        off = await _completion_thinking_off(
            messages=[
                {"role": "system", "content": "You are a helpful assistant. Reply concisely."},
                {"role": "user", "content": "What is the capital of France? Reply in one sentence."},
            ],
            max_tokens=1024, temperature=0.1,
        )
        elapsed = _ms(t0)
        runtime = _detect_runtime(off) or runtime
        reasoning_off = bool(off.thinking)
        if off.content:
            scenarios["text"] = LLMScenarioResult(passed=True, elapsed_ms=elapsed, detail=off.content[:80])
        elif off.thinking:
            # Model works but spent the turn reasoning — fine, just an always-on reasoner.
            scenarios["text"] = LLMScenarioResult(passed=True, elapsed_ms=elapsed, detail="Reasons before answering")
        else:
            scenarios["text"] = LLMScenarioResult(passed=False, elapsed_ms=elapsed, error="Empty response")
    except Exception as e:
        scenarios["text"] = LLMScenarioResult(passed=False, elapsed_ms=_ms(t0), error=_profile_error(e))

    # --- Probe 2: thinking ON (also the "thinking" capability) ---
    # Each dialect is sent ALONE — strict gateways (OpenRouter) 400 when you mix
    # reasoning_effort with chat_template_kwargs/thinking. reasoning_effort is the
    # broadest (OpenAI/OpenRouter/vLLM), so try it first; fall back to the
    # vLLM/Qwen enable_thinking template flag only if it didn't reason.
    reasoning_method: Optional[str] = None
    THINK_Q = [{"role": "user", "content": "A bat and ball cost $1.10. The bat costs $1.00 more than the ball. How much is the ball? Think it through."}]

    async def _think_probe(extra: dict):
        return await llm_completion(config, messages=THINK_Q, max_tokens=2048,
                                    temperature=0.3, extra_body=extra, apply_endpoint_extras=False)

    def _advertised_reasoning_efforts(exc: Exception) -> list[str]:
        """Extract an OpenAI-compatible server's rejected-effort hint.

        vLLM exposes model-specific effort enums in its 400 response.  In
        particular, some models support xhigh but not the profiler's historic
        choice of high, so treating that rejection as "no reasoning" loses a
        capability the endpoint explicitly advertised.
        """
        response = getattr(exc, "response", None)
        message = ""
        if response is not None:
            try:
                payload = response.json()
                error = payload.get("error", {}) if isinstance(payload, dict) else {}
                message = str(error.get("message") or "") if isinstance(error, dict) else ""
            except Exception:
                pass
        if not message:
            message = getattr(exc, "upstream_message", None) or str(exc)
        lower = message.lower().replace("reasoning_effort", "reasoning effort")
        if "reasoning effort" not in lower:
            return []
        # vLLM: "... supported: low, high"; others: "must be ... none, low, ..., or max".
        for marker in ("supported", "must be", "should be", "one of"):
            if marker in lower:
                lower = lower.split(marker, 1)[1]
                break
        else:
            return []
        order = ["minimal", "low", "medium", "high", "xhigh", "max"]
        return [level for level in order if re.search(rf"\b{level}\b", lower)]

    detected_reasoning_levels: list[str] = []
    t0 = time.time()
    try:
        requested_effort = "high"
        try:
            on = await _think_probe({"reasoning_effort": requested_effort})
        except Exception as first_error:
            detected_reasoning_levels = _advertised_reasoning_efforts(first_error)
            if not detected_reasoning_levels:
                raise
            requested_effort = next(
                level for level in reversed(detected_reasoning_levels)
            )
            on = await _think_probe({"reasoning_effort": requested_effort})
        runtime = _detect_runtime(on) or runtime
        reasoning_on = bool(on.thinking)
        if reasoning_on:
            reasoning_method = "reasoning_effort"
            if not detected_reasoning_levels and is_local and not is_openrouter:
                # Accepting "high" says nothing about the other levels. A value no
                # server accepts makes many of them list the ones they do.
                try:
                    await _think_probe({"reasoning_effort": "stimma-probe"})
                except Exception as listed:
                    detected_reasoning_levels = _advertised_reasoning_efforts(listed)
                if requested_effort not in detected_reasoning_levels:
                    detected_reasoning_levels = []
            if not detected_reasoning_levels:
                detected_reasoning_levels = [requested_effort]
        elif on.content and is_fireworks:
            # Fireworks' current multimodal agent models may emit the reasoning
            # trace in ordinary content instead of reasoning_content. A
            # successful reasoning_effort request is still a positive provider
            # signal; vision and tools are independently catalog-checked.
            reasoning_on = True
            reasoning_method = "reasoning_effort"
            reasoning_output = "content"
        elif on.content and is_local:
            # Didn't reason via reasoning_effort — try the vLLM/Qwen template flag.
            try:
                alt = await _think_probe({"chat_template_kwargs": {"enable_thinking": True}})
                if alt.thinking:
                    on = alt
                    reasoning_on = True
                    reasoning_method = "enable_thinking"
            except Exception:
                pass
        reasoning_output = _reasoning_location(on) or reasoning_output
        elapsed = _ms(t0)
        if on.thinking and on.content:
            scenarios["thinking"] = LLMScenarioResult(passed=True, elapsed_ms=elapsed, detail="Content + reasoning extracted")
        elif on.content:
            scenarios["thinking"] = LLMScenarioResult(passed=True, elapsed_ms=elapsed, detail="Answered without separate reasoning")
        else:
            scenarios["thinking"] = LLMScenarioResult(passed=False, elapsed_ms=elapsed, error="No content extracted")
    except Exception as e:
        reasoning_on = False
        scenarios["thinking"] = LLMScenarioResult(passed=False, elapsed_ms=_ms(t0), error=_profile_error(e))

    # --- Verify the OFF switch for the chosen method ---
    # Probe 2 picks the dialect that turns reasoning ON, but the utility path
    # mostly needs it OFF. Some self-hosted vLLM/Qwen builds honor
    # reasoning_effort:"high" for ON yet ignore reasoning_effort:"none" for OFF —
    # they blank the reasoning field but still spend the full token budget
    # reasoning, or omit <think> tags and spill chain-of-thought straight into
    # content (e.g. GLM-5.3-flash), which breaks JSON/structured callers.
    # Verify both that thinking is empty AND that a strict JSON-only prompt
    # returns clean output without leaked CoT prose before accepting OFF.
    JSON_OFF_Q = [
        {"role": "system", "content": "Reply with JSON only. No explanation."},
        {"role": "user", "content": 'Return {"ok": true}'},
    ]

    _fenced_json_re = re.compile(r"^```(?:[a-zA-Z0-9_-]+)?[ \t]*\r?\n(.*?)\r?\n```[ \t]*$", re.DOTALL)

    def _clean_json_payload(raw_text: Optional[str]) -> Optional[dict]:
        raw = (raw_text or "").strip()
        if not raw:
            return None
        if raw.startswith("```"):
            m = _fenced_json_re.match(raw)
            if not m:
                return None
            raw = m.group(1).strip()
        if not raw.startswith("{"):
            return None
        def _no_dup_keys(pairs):
            obj = {}
            for k, v in pairs:
                if k in obj:
                    raise ValueError(f"duplicate key: {k}")
                obj[k] = v
            return obj

        try:
            parsed = json.loads(raw, object_pairs_hook=_no_dup_keys)
        except Exception:
            return None
        return parsed if isinstance(parsed, dict) else None

    def _is_exact_ok_json(raw_text: Optional[str]) -> bool:
        parsed = _clean_json_payload(raw_text)
        return (
            parsed is not None
            and len(parsed) == 1
            and parsed.get("ok") is True
        )

    def _off_reply_leaks_cot(resp) -> bool:
        if getattr(resp, "thinking", None):
            return True
        return not _is_exact_ok_json(getattr(resp, "content", None))

    async def _json_off_probe(extra: dict, *, max_tokens: int = 128):
        return await llm_completion(
            config,
            messages=JSON_OFF_Q,
            max_tokens=max_tokens,
            temperature=0.0,
            extra_body=extra,
            apply_endpoint_extras=False,
        )

    if reasoning_on and reasoning_method == "reasoning_effort" and is_local and not is_openrouter:
        try:
            effort_off_check = await _think_probe({"reasoning_effort": "none"})
            effort_has_off = bool(effort_off_check.content) and not effort_off_check.thinking
            if effort_has_off:
                json_check = await _json_off_probe({"reasoning_effort": "none"})
                if _off_reply_leaks_cot(json_check):
                    effort_has_off = False
        except Exception:
            effort_has_off = False
        reasoning_off = not effort_has_off
        if not effort_has_off:
            try:
                off_check = await _think_probe({"chat_template_kwargs": {"enable_thinking": False}})
                if off_check.content and not off_check.thinking:
                    et_json_check = await _json_off_probe({"chat_template_kwargs": {"enable_thinking": False}})
                    if not _off_reply_leaks_cot(et_json_check):
                        reasoning_off = False
                        reasoning_method = "enable_thinking"
                        detected_reasoning_levels = []
            except Exception:
                pass
        # Always-on reasoning_effort models (e.g. GLM-5.3-flash) can't turn thinking off
        # cleanly, but often accept "low" for fast, clean quick tasks with reasoning kept
        # separated in reasoning_content instead of leaking into content.
        if reasoning_off and reasoning_method == "reasoning_effort" and "low" not in detected_reasoning_levels:
            try:
                low_check = await _json_off_probe({"reasoning_effort": "low"}, max_tokens=512)
                if _is_exact_ok_json(getattr(low_check, "content", None)):
                    order = ["minimal", "low", "medium", "high", "xhigh", "max"]
                    merged = set(detected_reasoning_levels) | {"low"}
                    detected_reasoning_levels = [lvl for lvl in order if lvl in merged]
            except Exception:
                pass
    elif reasoning_on and reasoning_method == "enable_thinking" and is_local and not is_openrouter:
        try:
            et_json_check = await _json_off_probe({"chat_template_kwargs": {"enable_thinking": False}})
            if _off_reply_leaks_cot(et_json_check):
                reasoning_off = True
        except Exception:
            pass

    # --- Classify reasoning mode (method was set above by whichever probe reasoned) ---
    reasoning_mode: Optional[str] = None
    if is_local:
        if reasoning_off or reasoning_on:
            # If reasoning showed up even when asked off, it's always-on; otherwise
            # it's controllable. OpenRouter gets its own method (it has a real
            # off-switch); elsewhere reasoning_effort is the default lever.
            if is_openrouter:
                reasoning_method = "openrouter"
            else:
                reasoning_method = reasoning_method or "reasoning_effort"
            reasoning_mode = "always" if reasoning_off else "toggleable"
        else:
            reasoning_method, reasoning_mode = "none", "none"
        if is_openrouter and not runtime:
            runtime = "OpenRouter"

    # --- Tools scenario ---
    t0 = time.time()
    try:
        weather_tool = {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "Get the current weather for a location",
                "parameters": {
                    "type": "object",
                    "properties": {"location": {"type": "string", "description": "City name"}},
                    "required": ["location"],
                },
            },
        }
        resp = await _completion_thinking_off(
            messages=[
                {"role": "system", "content": "Use the provided tools when appropriate."},
                {"role": "user", "content": "What's the weather in Tokyo?"},
            ],
            tools=[weather_tool], max_tokens=1024, temperature=0.1,
        )
        elapsed = int((time.time() - t0) * 1000)
        if resp.tool_calls:
            scenarios["tools"] = LLMScenarioResult(passed=True, elapsed_ms=elapsed, detail=f"Called {resp.tool_calls[0].name}")
        else:
            scenarios["tools"] = LLMScenarioResult(passed=False, elapsed_ms=elapsed, error=f"No tool call — got text: {resp.content[:80]}")
    except Exception as e:
        error_str = _profile_error(e)
        elapsed = int((time.time() - t0) * 1000)
        if "tool" in error_str.lower() and "auto" in error_str.lower():
            scenarios["tools"] = LLMScenarioResult(passed=False, elapsed_ms=elapsed, error="Tool calling not enabled on this endpoint")
        else:
            scenarios["tools"] = LLMScenarioResult(passed=False, elapsed_ms=elapsed, error=error_str)

    # --- Vision scenario ---
    t0 = time.time()
    try:
        # Generate a 16x16 red square PNG
        w, h = 16, 16
        raw_data = b""
        for _ in range(h):
            raw_data += b"\x00" + b"\xff\x00\x00" * w
        def _chunk(ct, d):
            c = ct + d
            return struct.pack(">I", len(d)) + c + struct.pack(">I", zlib.crc32(c) & 0xFFFFFFFF)
        ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
        png = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw_data)) + _chunk(b"IEND", b"")
        b64 = base64.b64encode(png).decode()

        resp = await _completion_thinking_off(
            messages=[{
                "role": "user",
                "content": [
                    {"type": "text", "text": "Describe this image in one sentence."},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                ],
            }],
            max_tokens=1024, temperature=0.1,
        )
        elapsed = int((time.time() - t0) * 1000)
        if resp.content:
            scenarios["vision"] = LLMScenarioResult(passed=True, elapsed_ms=elapsed, detail=resp.content[:80])
        else:
            scenarios["vision"] = LLMScenarioResult(passed=False, elapsed_ms=elapsed, error="Empty response")
    except Exception as e:
        elapsed = int((time.time() - t0) * 1000)
        error_str = _profile_error(e)
        if "image" in error_str.lower() or "vision" in error_str.lower() or "multimodal" in error_str.lower():
            scenarios["vision"] = LLMScenarioResult(passed=False, elapsed_ms=elapsed, error="Vision not supported by this model")
        else:
            scenarios["vision"] = LLMScenarioResult(passed=False, elapsed_ms=elapsed, error=error_str)

    # --- Context window scenario (local only — cloud configs are catalog-stamped) ---
    if is_local and not (is_openrouter or is_together or is_fireworks):
        t0 = time.time()
        configured_tokens = int(getattr(config, "max_context_tokens", 0) or 128_000)
        # Half the configured window is enough to catch the common failure
        # (server started with a much smaller -c/context-length than the UI
        # claims) without paying for a full-window prefill on every test.
        probe_tokens = min(max(configured_tokens // 2, 4096), 32_000)
        filler = ("The quick brown fox jumps over the lazy dog. " * ((probe_tokens * 4) // 46 + 1))[: probe_tokens * 4]
        try:
            resp = await _completion_thinking_off(
                messages=[
                    {"role": "system", "content": "Reply with a single word."},
                    {"role": "user", "content": f"{filler}\n\nIgnore the text above. Reply with exactly: OK"},
                ],
                max_tokens=8, temperature=0.1,
            )
            elapsed = int((time.time() - t0) * 1000)
            sent_tokens = resp.usage.prompt_tokens or 0
            if sent_tokens and sent_tokens < probe_tokens * 0.6:
                # Endpoint accepted the request but silently truncated instead
                # of erroring — the configured window isn't actually honored.
                scenarios["context"] = LLMScenarioResult(
                    passed=False, elapsed_ms=elapsed,
                    error=(
                        f"Endpoint reported only {sent_tokens} prompt tokens for a "
                        f"~{probe_tokens}-token request — it may be silently truncating "
                        f"context below the configured {configured_tokens:,}."
                    ),
                )
            else:
                scenarios["context"] = LLMScenarioResult(
                    passed=True, elapsed_ms=elapsed,
                    detail=f"Accepted ~{sent_tokens or probe_tokens:,} prompt tokens",
                )
        except Exception as e:
            elapsed = int((time.time() - t0) * 1000)
            error_str = str(e)[:200]
            scenarios["context"] = LLMScenarioResult(
                passed=False, elapsed_ms=elapsed,
                error=f"Rejected a ~{probe_tokens}-token request — real context window is smaller than the configured {configured_tokens:,}: {error_str}",
            )

    # At minimum, text must pass for detection to be meaningful.
    text_passed = scenarios.get("text", LLMScenarioResult(passed=False)).passed
    detected = None
    if is_local and text_passed:
        detected = LLMDetected(
            runtime=runtime,
            reasoning_method=reasoning_method,
            reasoning_mode=reasoning_mode,
            reasoning_output=reasoning_output,
            reasoning_levels=detected_reasoning_levels or None,
        )
    return scenarios, detected


@router.post("/llms/endpoint/models", response_model=LLMEndpointModelsResponse)
async def list_endpoint_models(request: LLMEndpointModelsRequest):
    """List model IDs advertised by an OpenAI-compatible endpoint's /models route.

    Lets the settings UI auto-fill the model name when an endpoint serves a
    single model. Probed server-side to avoid browser CORS limits against
    local endpoints (vLLM, Ollama, LM Studio, etc.).
    """
    import httpx

    url = (request.url or "").strip().rstrip("/")
    if not url:
        return LLMEndpointModelsResponse(models=[], error="No endpoint URL")
    try:
        from privacy_lockdown import raise_for_stimma_url_if_enabled
        raise_for_stimma_url_if_enabled(url, "Stimma endpoint checks")
    except Exception as e:
        return LLMEndpointModelsResponse(models=[], error=str(e)[:200])

    # Resolve the API key: prefer the plaintext value from the form; if it's
    # absent or the masked placeholder, fall back to the saved agent key.
    api_key = request.api_key
    if not api_key or api_key.startswith("•") or api_key.startswith("***"):
        role_config = get_settings().llms.get("agent")
        api_key = role_config.endpoint.api_key if role_config and role_config.endpoint else None

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=3.0)) as client:
            resp = await client.get(f"{url}/models", headers=headers)
    except Exception as e:
        return LLMEndpointModelsResponse(models=[], error=str(e)[:200])

    if resp.status_code >= 400:
        return LLMEndpointModelsResponse(models=[], error=f"HTTP {resp.status_code}")

    try:
        data = resp.json()
    except Exception:
        return LLMEndpointModelsResponse(models=[], error="Invalid response")

    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return LLMEndpointModelsResponse(models=[], error="Unexpected response shape")

    models = [m["id"] for m in items if isinstance(m, dict) and m.get("id")]
    return LLMEndpointModelsResponse(models=models)


def _detect_runtime(resp) -> Optional[str]:
    """Best-effort runtime name from a response's system_fingerprint."""
    import re
    raw = getattr(resp, "_raw", None)
    fp = (getattr(raw, "system_fingerprint", "") or "").lower() if raw else ""
    if "vllm" in fp:
        m = re.search(r"vllm-(\d+\.\d+)", fp)
        return f"vLLM {m.group(1)}" if m else "vLLM"
    if "llama" in fp or "llamacpp" in fp:
        return "llama.cpp"
    if "ollama" in fp:
        return "Ollama"
    return None


def _reasoning_location(resp) -> Optional[str]:
    """Where the model put its reasoning: a structured field, or inline tags."""
    raw = getattr(resp, "_raw", None)
    try:
        msg = raw.choices[0].message
        for attr in ("reasoning_content", "reasoning", "thinking"):
            v = getattr(msg, attr, None)
            if v and isinstance(v, str) and v.strip():
                return "field"
    except Exception:
        pass
    return "tags" if getattr(resp, "thinking", None) else None


def _persist_detection(reasoning_method, runtime, reasoning_mode, reasoning_output):
    """Save profiler results to every endpoint config whose reasoning method is
    still on auto. Manual overrides are never touched."""
    settings = get_settings()
    for r in ("agent", "agent-fast"):
        rc = settings.llms.get(r)
        if not rc or not rc.endpoint or not rc.endpoint.url:
            continue
        ep = rc.endpoint.model_dump()
        if (ep.get("reasoning_method_source") or "auto") == "manual":
            continue
        ep["reasoning_method"] = reasoning_method
        ep["reasoning_method_source"] = "auto"
        ep["detected_runtime"] = runtime
        ep["reasoning_mode"] = reasoning_mode
        ep["reasoning_output"] = reasoning_output
        _update_llm_config(r, {"source": rc.source, "endpoint": ep})


def _persist_test_meta(passed: bool, scenarios: dict[str, LLMScenarioResult]):
    """Persist test metadata and learned capabilities for the shared endpoint.

    Older builds only saved whether basic text completion passed. Persisting the
    actual vision/tool results keeps the chat catalog aligned with the green
    capability checks shown in Settings.
    """
    from datetime import datetime, timezone
    now_iso = datetime.now(timezone.utc).isoformat()
    settings = get_settings()
    for r in ("agent", "agent-fast"):
        rc = settings.llms.get(r)
        if not rc or not rc.endpoint or not rc.endpoint.url:
            continue
        ep = rc.endpoint.model_dump()
        ep["last_tested_at"] = now_iso
        ep["last_test_passed"] = bool(passed)
        vision = scenarios.get("vision")
        if vision is not None:
            ep["input_modalities"] = ["text", "image"] if vision.passed else ["text"]
        tools = scenarios.get("tools")
        if tools is not None:
            ep["supports_tools"] = bool(tools.passed)
        _update_llm_config(r, {"source": rc.source, "endpoint": ep})


def _update_llm_config(role: str, data: dict):
    """Update LLM config in the config file.

    Uses ruamel.yaml to preserve comments and formatting.
    """
    from ruamel.yaml import YAML
    import tempfile

    yaml_parser = YAML()
    yaml_parser.preserve_quotes = True
    yaml_parser.width = 120

    config_path = app_dirs.get_config_path()

    with open(config_path, 'r') as f:
        config = yaml_parser.load(f)

    # Ensure llms section exists
    if "llms" not in config:
        config["llms"] = {}

    # Update the specific role
    config["llms"][role] = data

    # Write atomically
    import config_writer
    config_writer._app_initiated_write = True
    fd, temp_path = tempfile.mkstemp(suffix='.yaml', dir=config_path.parent)
    try:
        with os.fdopen(fd, 'w') as f:
            yaml_parser.dump(config, f)

        # Backup existing config
        backup_path = config_path.with_suffix('.yaml.bak')
        if config_path.exists():
            shutil.copy2(config_path, backup_path)

        # Atomic rename
        os.replace(temp_path, config_path)
    except Exception:
        if os.path.exists(temp_path):
            os.unlink(temp_path)
        raise

    # Reload settings
    from config import reload_settings
    reload_settings()


# =============================================================================
# Profile CRUD Endpoints
# =============================================================================


def _generate_unique_profile_id() -> str:
    """Generate a unique nanoid-based profile ID.

    Format: profile-<6 chars from a-zA-Z0-9> (e.g., profile-k3Rm9x).
    Retries if there's a collision with existing profiles.
    """
    settings = get_settings()
    existing_ids = {p.id for p in settings.profiles}

    # Retry until unique (collision is astronomically unlikely)
    for _ in range(10):
        profile_id = generate_profile_id()
        if profile_id not in existing_ids:
            return profile_id

    # Fallback should never be reached
    return generate_profile_id()


@router.post("/profiles", response_model=ProfileResponse)
async def create_profile_endpoint(request: CreateProfileRequest):
    """Create a new profile.

    Auto-generates an ID from the name. Creates the profile directory.
    """
    profile_id = _generate_unique_profile_id()

    try:
        create_profile(profile_id, request.name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Create profile directory
    profile_dir = app_dirs.get_profile_dir(profile_id)
    profile_dir.mkdir(parents=True, exist_ok=True)

    from telemetry import get_telemetry_client
    get_telemetry_client().track("profile_created")

    log.info("profile created", profile_id=profile_id, name=request.name)

    return ProfileResponse(
        id=profile_id,
        name=request.name,
        media_count=0,
    )


# Left in a deleted profile's folder until the folder is gone.
PROFILE_DELETED_MARKER = app_dirs.PROFILE_DELETED_MARKER
PROFILE_REMOVAL_ATTEMPTS = 30
PROFILE_REMOVAL_DELAY_SECONDS = 1.0
_profile_removals: set = set()


def _remove_profile_dir(profile_dir) -> bool:
    """Remove a deleted profile's folder, its marker last so that a removal
    stopped partway is still finished later."""
    from image_stack_service import profile_render_lock

    with profile_render_lock:
        return _remove_profile_files(profile_dir)


def _remove_profile_files(profile_dir) -> bool:
    from image_stack_service import discard_render_cache, profile_render_cache, ImageStackError

    try:
        discard_render_cache(profile_render_cache(profile_dir.name))
        for child in list(profile_dir.iterdir()):
            if child.name == PROFILE_DELETED_MARKER:
                continue
            try:
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child)
                else:
                    child.unlink()
            except FileNotFoundError:
                pass  # SQLite removes its -wal/-shm files on close
        shutil.rmtree(profile_dir)
    except FileNotFoundError:
        pass
    except (OSError, ImageStackError) as e:
        log.info("profile folder not removed yet", error_type=type(e).__name__)
        return False
    return not profile_dir.exists()


async def _retry_profile_dir_removal(profile_id: str, profile_dir) -> None:
    """The ingestion process closes the profile's database when it next
    reloads its config; until then the folder may be in use."""
    for _ in range(PROFILE_REMOVAL_ATTEMPTS):
        await asyncio.sleep(PROFILE_REMOVAL_DELAY_SECONDS)
        if get_settings().get_profile(profile_id) is not None:
            return
        if await asyncio.to_thread(_remove_profile_dir, profile_dir):
            return
    log.warning("deleted profile's folder still in use; it is removed at next launch", profile_id=profile_id)


def remove_deleted_profile_dirs() -> None:
    """At launch, before any database opens: finish removing the folders of
    profiles deleted while their files were in use."""
    data_dir = app_dirs.get_data_dir()
    if not data_dir.is_dir():
        return
    configured = {p.id for p in get_settings().profiles}
    for child in data_dir.iterdir():
        if child.name not in configured and (child / PROFILE_DELETED_MARKER).is_file():
            _remove_profile_dir(child)


@router.delete("/profiles/{profile_id}")
async def delete_profile_endpoint(profile_id: str, request: Request):
    """Delete a profile and its database.

    Cannot delete the only remaining profile or the current profile. A
    PIN-protected profile needs its PIN (X-Target-Profile-PIN).
    """
    current_profile_id = get_current_profile()

    if profile_id == current_profile_id:
        raise HTTPException(
            status_code=400,
            detail="Cannot delete the currently active profile"
        )

    settings = get_settings()
    if len(settings.profiles) <= 1:
        raise HTTPException(
            status_code=400,
            detail="Cannot delete the only remaining profile"
        )

    # Check profile exists
    profile = settings.get_profile(profile_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Profile not found")
    from core.middleware import require_profile_pin
    require_profile_pin(request, profile_id)

    # Marked before the config changes, so a folder whose removal can't
    # finish now (or is interrupted) is finished later: retried shortly, and
    # at the next launch.
    profile_dir = app_dirs.get_profile_dir(profile_id)
    marker = profile_dir / PROFILE_DELETED_MARKER
    marked_here = False
    if profile_dir.exists():
        try:
            marker.touch(exist_ok=False)
            marked_here = True
        except FileExistsError:
            pass  # a delete already under way
        except OSError:
            raise HTTPException(status_code=500, detail="Could not delete the profile's folder")

    # Delete from config
    try:
        delete_profile_config(profile_id)
    except ValueError as e:
        if marked_here:
            marker.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=str(e))

    # Close its database here and in the ingestion process before removing
    # its files: Windows refuses to delete a database that is still open.
    # The config watcher does the same later; both are idempotent.
    await get_database_registry().unregister_profile(profile_id)
    from core.app import get_reload_config_event
    reload_event = get_reload_config_event()
    if reload_event is not None:
        reload_event.set()

    if profile_dir.exists():
        if not await asyncio.to_thread(_remove_profile_dir, profile_dir):
            task = asyncio.create_task(_retry_profile_dir_removal(profile_id, profile_dir))
            _profile_removals.add(task)
            task.add_done_callback(_profile_removals.discard)

    log.info("profile deleted", profile_id=profile_id)

    from telemetry import get_telemetry_client
    get_telemetry_client().track("profile_deleted", category="settings")

    return {"status": "success", "message": "Profile deleted"}


@router.patch("/profiles/{profile_id}")
async def rename_profile_endpoint(profile_id: str, request: RenameProfileRequest, http_request: Request):
    """Rename a profile. A PIN-protected profile needs its PIN (X-Target-Profile-PIN)."""
    from core.middleware import require_profile_pin
    if get_settings().get_profile(profile_id) is None:
        raise HTTPException(status_code=404, detail="Profile not found")
    require_profile_pin(http_request, profile_id)
    try:
        rename_profile(profile_id, request.name)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    log.info("profile renamed", profile_id=profile_id, new_name=request.name)
    return {"status": "success", "message": "Profile renamed"}


# =============================================================================
# Database Maintenance Endpoints (developer-only, never automatic)
# =============================================================================


def _require_developer_mode() -> None:
    if not get_settings().developer_mode:
        raise HTTPException(status_code=403, detail="Database maintenance requires developer mode")


def _maintenance_analysis(profile_id: str, result: Dict[str, Any]) -> DatabaseMaintenanceAnalysis:
    return DatabaseMaintenanceAnalysis(profile_id=profile_id, **result)


@router.get("/database/maintenance/analyze", response_model=DatabaseMaintenanceAnalysis)
async def analyze_database_maintenance():
    """Run read-only PRAGMA foreign_key_check for the current profile."""
    _require_developer_mode()
    from services.database_maintenance import analyze_database

    profile_id = get_current_profile()
    db = get_database_registry().get_database(profile_id)
    result = await analyze_database(db.db_path)
    return _maintenance_analysis(profile_id, result)


@router.post("/database/maintenance/cleanup", response_model=DatabaseMaintenanceCleanupResponse)
async def cleanup_database_maintenance(request: DatabaseMaintenanceCleanupRequest):
    """Explicitly repair safe FK debris in one transaction for this profile."""
    _require_developer_mode()
    if not request.confirm:
        raise HTTPException(status_code=400, detail="Cleanup must be explicitly confirmed")

    from services.database_maintenance import cleanup_database

    profile_id = get_current_profile()
    db = get_database_registry().get_database(profile_id)
    try:
        result = await cleanup_database(db.db_path)
    except Exception as exc:
        log.exception("database maintenance cleanup failed", profile=profile_id)
        raise HTTPException(status_code=500, detail="Database cleanup failed; all changes were rolled back") from exc

    log.info(
        "database maintenance cleanup completed",
        profile=profile_id,
        repaired_count=result["repaired_count"],
        remaining_count=result["after"]["total_findings"],
    )
    return DatabaseMaintenanceCleanupResponse(
        profile_id=profile_id,
        before=_maintenance_analysis(profile_id, result["before"]),
        after=_maintenance_analysis(profile_id, result["after"]),
        repaired_count=result["repaired_count"],
        deleted_count=result["deleted_count"],
        nullified_count=result["nullified_count"],
    )


# =============================================================================
# Agent Settings Endpoints (per-profile)
# =============================================================================


class AgentToolConfigResponse(BaseModel):
    """Tool configuration for agent settings."""
    allowed_tools: List[str] = []
    denied_tools: List[str] = []
    # Providers allowed wholesale. None on an update means "leave as is", so a
    # client that only edits the tool lists never drops provider grants.
    allowed_providers: Optional[List[str]] = None
    v2_permissions: Dict[str, str] = {}  # V2 tool permissions: tool_name -> "allow" | "deny"


class RoleSelectionResponse(BaseModel):
    """One role's model and reasoning effort. "auto" / null = pick for me."""
    model_config = {"protected_namespaces": ()}

    model: str = "auto"
    effort: Optional[str] = None


class AgentModelsResponse(BaseModel):
    """Per-profile model selection: the Agent slot and the Fast slot."""
    agent: RoleSelectionResponse = RoleSelectionResponse()
    fast: RoleSelectionResponse = RoleSelectionResponse()


class AgentSettingsResponse(BaseModel):
    """Per-profile agent settings response."""
    additional_instructions: str
    memory: str
    tool_config: AgentToolConfigResponse
    models: AgentModelsResponse = AgentModelsResponse()


class AgentSettingsUpdate(BaseModel):
    """Request to update per-profile agent settings."""
    additional_instructions: Optional[str] = None
    memory: Optional[str] = None
    tool_config: Optional[AgentToolConfigResponse] = None
    # Partial by design: only the slots present are touched. Sending the whole
    # map would let a stale tab reset a slot the user never opened. A role name
    # ("chat", "quick_task", ...) is accepted and sets that role's slot.
    models: Optional[Dict[str, RoleSelectionResponse]] = None


class CloudChatModelsSetting(BaseModel):
    """Whether this profile keeps Stimma Cloud chat models."""
    enabled: bool


@router.get("/cloud-chat-models", response_model=CloudChatModelsSetting)
async def get_cloud_chat_models():
    from llm_resolver import cloud_chat_enabled

    return CloudChatModelsSetting(enabled=cloud_chat_enabled())


@router.put("/cloud-chat-models", response_model=CloudChatModelsSetting)
async def put_cloud_chat_models(request: CloudChatModelsSetting):
    from ai_connections.cloud_chat import set_cloud_chat_models

    try:
        set_cloud_chat_models(get_current_profile(), request.enabled)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    # Other windows and devices re-read their model lists.
    await ws_manager.broadcast("llm_providers_updated", {}, include_profile=False)
    return CloudChatModelsSetting(enabled=request.enabled)


@router.get("/agent", response_model=AgentSettingsResponse)
async def get_agent_settings():
    """Get agent settings for the current profile."""
    settings = get_settings()
    current_profile_id = get_current_profile()
    agent_config = settings.get_agent_for_profile(current_profile_id)

    return AgentSettingsResponse(
        additional_instructions=agent_config.additional_instructions,
        memory=read_global_memory(current_profile_id),
        tool_config=AgentToolConfigResponse(
            allowed_tools=agent_config.tool_config.allowed_tools,
            denied_tools=agent_config.tool_config.denied_tools,
            allowed_providers=agent_config.tool_config.allowed_providers,
            v2_permissions=agent_config.tool_config.v2_permissions,
        ),
        models=AgentModelsResponse(**agent_config.models.model_dump()),
    )


@router.patch("/agent", response_model=AgentSettingsResponse)
async def update_agent_settings(request: AgentSettingsUpdate):
    """Update agent settings for the current profile.

    Updates the profile's agent section in config.yaml and triggers a config reload.
    """
    settings = get_settings()
    current_profile_id = get_current_profile()
    agent_config = settings.get_agent_for_profile(current_profile_id)

    # Build updated agent config (profile-level, no llm_params)
    agent_data = agent_config.model_dump()

    # Apply updates
    if request.additional_instructions is not None:
        agent_data["additional_instructions"] = request.additional_instructions
    if request.memory is not None:
        write_global_memory(request.memory, current_profile_id)
    if request.tool_config is not None:
        agent_data["tool_config"] = {
            "allowed_tools": request.tool_config.allowed_tools,
            "denied_tools": request.tool_config.denied_tools,
            "allowed_providers": (
                request.tool_config.allowed_providers
                if request.tool_config.allowed_providers is not None
                else agent_config.tool_config.allowed_providers
            ),
            "v2_permissions": request.tool_config.v2_permissions,
        }
    prev_fast_model = (agent_data.get("models", {}).get("fast") or {}).get("model")
    prev_fast_identity = None
    if request.models is not None:
        from prompt_programs import session as fluent_session
        prev_fast_identity = await fluent_session._current_model_identity(current_profile_id, None)

    if request.models is not None:
        from config import MODEL_SLOTS, slot_for_role
        from llm_resolver import SETTINGS_ROLES, normalize_model_slug
        merged = dict(agent_data["models"])
        for role, selection in request.models.items():
            if role not in SETTINGS_ROLES and role not in MODEL_SLOTS:
                raise HTTPException(status_code=400, detail=f"Unknown model slot: {role}")
            merged[slot_for_role(role)] = {
                "model": normalize_model_slug(selection.model) or "auto",
                # "" from a picker means "no pin" — store it as absent, not as a
                # level name no model has.
                "effort": selection.effort or None,
            }
        agent_data["models"] = merged

    # Write to profile's agent section in config
    try:
        patch_profile_section(current_profile_id, "agent", agent_data)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    # Reload settings to pick up the changes immediately
    from config import reload_settings
    reload_settings()

    if request.models is not None:
        from prompt_programs import session as fluent_session
        next_fast_model = (agent_data.get("models", {}).get("fast") or {}).get("model")
        next_fast_identity = await fluent_session._current_model_identity(current_profile_id, None)
        if next_fast_model != prev_fast_model or next_fast_identity != prev_fast_identity:
            await fluent_session.end_all_sessions(
                profile_id=current_profile_id,
                reason="agent_settings_updated",
            )

    log.info("agent settings updated", profile=current_profile_id)

    # Return updated settings
    return AgentSettingsResponse(
        additional_instructions=agent_data["additional_instructions"],
        memory=read_global_memory(current_profile_id),
        models=AgentModelsResponse(**agent_data.get("models", {})),
        tool_config=AgentToolConfigResponse(
            allowed_tools=agent_data["tool_config"]["allowed_tools"],
            denied_tools=agent_data["tool_config"]["denied_tools"],
            allowed_providers=agent_data["tool_config"].get("allowed_providers", []),
            v2_permissions=agent_data["tool_config"].get("v2_permissions", {}),
        ),
    )


# =============================================================================
# Stimpacks Endpoints
# =============================================================================

from fastapi import UploadFile, File as FastAPIFile
from fastapi.responses import Response


def _stimpacks_api():
    # Import lazily: importing agent.v2.stimpacks runs agent.v2.__init__, which
    # registers all agent tools and can pull heavy image/ML modules into startup.
    from agent.v2 import stimpacks
    return stimpacks


class SkillResponse(BaseModel):
    """One skill inside a stimpack — the flat, agent-facing capability unit."""
    slug: str
    qualified_name: str
    display_name: str
    description: str
    environments: dict  # {chat: bool, flow: bool, tool: bool | {task_types: [...]}}
    provides: list[str] = []
    pack_name: str
    pack_display_name: str


class StimpackResponse(BaseModel):
    name: str
    display_name: str
    description: str
    author: str
    tags: list[str]
    tier: str  # "local" | "marketplace"
    source: str  # "profile" | "dev"
    is_dev: bool = False
    marketplace_version: int | None = None  # version number if from marketplace
    marketplace_author: str | None = None  # marketplace author username
    marketplace_author_avatar_key: str | None = None
    skills: list[SkillResponse] = []
    personal_skill: bool = False  # one personal skill, managed on the Skills page


class StimpackDetailResponse(StimpackResponse):
    content: str


class StimpackCreateRequest(BaseModel):
    name: str
    display_name: str = ""
    description: str = ""
    tags: list[str] = []
    content: str


class StimpackUpdateRequest(BaseModel):
    display_name: str | None = None
    description: str | None = None
    tags: list[str] | None = None
    content: str | None = None


def _skill_info_to_response(skill) -> SkillResponse:
    return SkillResponse(
        slug=skill.slug,
        qualified_name=skill.qualified_name,
        display_name=skill.display_name,
        description=skill.description,
        environments=skill.environments.to_dict(),
        provides=skill.provides,
        pack_name=skill.pack_name,
        pack_display_name=skill.pack_display_name,
    )


def _stimpack_info_to_response(s) -> StimpackResponse:
    return StimpackResponse(
        name=s.name,
        display_name=s.display_name,
        description=s.description,
        author=s.author,
        tags=s.tags,
        tier=s.tier,
        source="dev" if getattr(s, "is_dev", False) else "profile",
        is_dev=bool(getattr(s, "is_dev", False)),
        marketplace_version=s.marketplace.version if s.marketplace else None,
        marketplace_author=s.marketplace.author if s.marketplace else None,
        marketplace_author_avatar_key=s.marketplace.author_avatar_key if s.marketplace and s.marketplace.author_avatar_key else None,
        skills=[_skill_info_to_response(sk) for sk in s.skills],
        personal_skill=_is_personal_skill_pack(s),
    )


def _is_personal_skill_pack(s) -> bool:
    """A local pack that only holds one skill: the Skills page owns it."""
    import skill_workspace as ws

    return (
        s.tier == "local"
        and not getattr(s, "is_dev", False)
        and len(s.skills) == 1
        and ws.single_skill_folder(s.dir_path, s.skills[0].dir_path) is not None
    )


def _stimpack_detail_response(info, content: str) -> StimpackDetailResponse:
    return StimpackDetailResponse(
        name=info.name,
        display_name=info.display_name,
        description=info.description,
        author=info.author,
        tags=info.tags,
        tier=info.tier,
        source="dev" if getattr(info, "is_dev", False) else "profile",
        is_dev=bool(getattr(info, "is_dev", False)),
        marketplace_version=info.marketplace.version if info.marketplace else None,
        marketplace_author=info.marketplace.author if info.marketplace else None,
        marketplace_author_avatar_key=info.marketplace.author_avatar_key if info.marketplace and info.marketplace.author_avatar_key else None,
        content=content,
    )


@router.get("/stimpacks", response_model=list[StimpackResponse])
async def list_stimpacks_endpoint():
    """List installed stimpacks for the current profile."""
    profile_id = get_current_profile()
    stimpacks = _stimpacks_api().list_installed_stimpacks(profile_id=profile_id)
    return [_stimpack_info_to_response(s) for s in stimpacks]


class SkillOverrideResponse(BaseModel):
    name: str  # qualified name of the user's version
    display_name: str
    overrides: str  # qualified name of the built-in skill it replaces
    original_display_name: str
    original_pack_display_name: str


@router.get("/skill-overrides", response_model=list[SkillOverrideResponse])
async def list_skill_overrides_endpoint():
    """The user's own versions of built-in skills (they replace the built-in one)."""
    profile_id = get_current_profile()
    return _stimpacks_api().list_overrides(profile_id=profile_id)


@router.post("/skill-overrides/{name:path}/reset", status_code=204)
async def reset_skill_override_endpoint(name: str):
    """Set aside the user's version so the built-in skill is used again."""
    profile_id = get_current_profile()
    archived = _stimpacks_api().reset_override(name, profile_id=profile_id)
    if archived is None:
        raise HTTPException(status_code=404, detail=f"No override named '{name}'")


@router.get("/stimpacks-dir")
async def get_stimpacks_dir():
    """Path of the profile's stimpacks folder — packs dropped/edited here load live."""
    from agent.v2.stimpacks import get_user_stimpacks_dir
    profile_id = get_current_profile()
    return {"path": str(get_user_stimpacks_dir(profile_id))}


@router.post("/stimpacks/{name}/validate")
async def validate_stimpack_endpoint(name: str):
    """Run the stimpack validator against an installed pack's directory."""
    from agent.v2.stimpack_validate import pack_summary, validate_pack
    profile_id = get_current_profile()
    installed = _stimpacks_api().list_installed_stimpacks(profile_id=profile_id)
    info = next((s for s in installed if s.name == name), None)
    if not info:
        raise HTTPException(status_code=404, detail=f"Stimpack '{name}' not found")
    report, warnings, errors = validate_pack(info.dir_path)
    return {
        "valid": not errors,
        "report": report,
        "warnings": warnings,
        "errors": errors,
        "summary": pack_summary(info.dir_path),
    }


@router.get("/skills", response_model=list[SkillResponse])
async def list_skills_endpoint():
    """List all skills across installed stimpacks, flat."""
    profile_id = get_current_profile()
    skills = _stimpacks_api().list_skills(profile_id=profile_id)
    return [_skill_info_to_response(s) for s in skills]


@router.get("/skills/{name:path}/content")
async def get_skill_content_endpoint(name: str):
    """Return one skill's markdown body (frontmatter stripped) by qualified name."""
    profile_id = get_current_profile()
    loaded = _stimpacks_api().load_skill(name, profile_id=profile_id)
    if not loaded:
        raise HTTPException(status_code=404, detail=f"Skill '{name}' not found")
    return {
        "qualified_name": loaded.skill.qualified_name,
        "display_name": loaded.skill.display_name,
        "content": loaded.content,
    }


@router.get("/stimpacks/{name}/download")
async def download_stimpack_zip(name: str):
    """Download a stimpack packaged as a zip file."""
    profile_id = get_current_profile()
    zip_bytes = _stimpacks_api().package_stimpack_as_zip(name, profile_id=profile_id)
    if not zip_bytes:
        raise HTTPException(status_code=404, detail=f"Stimpack '{name}' not found")
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={"Content-Disposition": content_disposition('attachment', f'{name}.zip')},
    )


@router.get("/stimpacks/{name}", response_model=StimpackDetailResponse)
async def get_stimpack_endpoint(name: str):
    profile_id = get_current_profile()
    loaded = _stimpacks_api().load_stimpack(name, profile_id=profile_id)
    if not loaded:
        raise HTTPException(status_code=404, detail=f"Stimpack '{name}' not found")
    return _stimpack_detail_response(loaded.info, loaded.content)


@router.post("/stimpacks", response_model=StimpackDetailResponse, status_code=201)
async def create_stimpack_endpoint(data: StimpackCreateRequest):
    profile_id = get_current_profile()
    stimpacks_api = _stimpacks_api()
    existing = stimpacks_api.load_stimpack(data.name, profile_id=profile_id)
    if existing:
        raise HTTPException(status_code=409, detail=f"Stimpack '{data.name}' already exists")
    stimpacks_api.save_stimpack(
        data.name,
        data.content,
        description=data.description,
        display_name=data.display_name,
        tags=data.tags,
        profile_id=profile_id,
    )
    loaded = stimpacks_api.load_stimpack(data.name, profile_id=profile_id)
    return _stimpack_detail_response(loaded.info, loaded.content)


@router.post("/stimpacks/upload", response_model=StimpackResponse)
async def upload_stimpack_endpoint(file: UploadFile = FastAPIFile(...)):
    """Upload and install a stimpack from a .md or .zip file."""
    profile_id = get_current_profile()
    if not file.filename:
        raise HTTPException(status_code=400, detail="No filename provided")

    from pathlib import Path
    suffix = Path(file.filename).suffix.lower()
    if suffix not in (".md", ".zip"):
        raise HTTPException(status_code=400, detail="Only .md and .zip files are supported")

    import tempfile as _tempfile
    with _tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        content = await file.read()
        tmp.write(content)
        tmp_path = Path(tmp.name)

    try:
        info = _stimpacks_api().install_stimpack_from_file(tmp_path, profile_id=profile_id)
        if not info:
            raise HTTPException(status_code=400, detail="Failed to parse stimpack file")
        return _stimpack_info_to_response(info)
    finally:
        tmp_path.unlink(missing_ok=True)


@router.put("/stimpacks/{name}", response_model=StimpackDetailResponse)
async def update_stimpack_endpoint(name: str, data: StimpackUpdateRequest):
    profile_id = get_current_profile()
    stimpacks_api = _stimpacks_api()
    existing = stimpacks_api.load_stimpack(name, profile_id=profile_id)
    if not existing:
        raise HTTPException(status_code=404, detail=f"Stimpack '{name}' not found")
    if existing.info.is_dev:
        raise HTTPException(
            status_code=400,
            detail="Dev stimpacks are read-only here. Edit the sibling stimma-skills repository instead.",
        )

    # Merge: use existing values for any None fields
    new_display_name = data.display_name if data.display_name is not None else existing.info.display_name
    new_description = data.description if data.description is not None else existing.info.description
    new_tags = data.tags if data.tags is not None else existing.info.tags
    new_content = data.content if data.content is not None else existing.content
    stimpacks_api.save_stimpack(
        name,
        new_content,
        description=new_description,
        display_name=new_display_name,
        tags=new_tags,
        profile_id=profile_id,
    )
    loaded = stimpacks_api.load_stimpack(name, profile_id=profile_id)
    # D17: this editor route fires for user-authored stimpacks too — the name
    # passes only when the stimpack is a marketplace install (catalog data).
    from telemetry import get_telemetry_client
    _source = stimpacks_api.telemetry_stimpack_source(loaded.info if loaded else None)
    _props = {"stimpackSource": _source}
    if _source == "marketplace":
        _props["stimpackName"] = name
    get_telemetry_client().track("stimpack_updated", _props, category="stimpacks")
    return _stimpack_detail_response(loaded.info, loaded.content)


@router.delete("/stimpacks/{name}", status_code=204)
async def delete_stimpack_endpoint(name: str):
    """Uninstall a stimpack from the current profile."""
    profile_id = get_current_profile()
    stimpacks_api = _stimpacks_api()
    # Classify before deletion (the sidecar is gone afterwards).
    existing = stimpacks_api.load_stimpack(name, profile_id=profile_id)
    if existing and existing.info.is_dev:
        raise HTTPException(
            status_code=400,
            detail="Dev stimpacks are read-only here. Remove or edit them in the sibling stimma-skills repository.",
        )
    deleted = stimpacks_api.delete_stimpack(name, profile_id=profile_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Stimpack '{name}' not found")

    from telemetry import get_telemetry_client
    _source = stimpacks_api.telemetry_stimpack_source(existing.info if existing else None)
    _props = {"stimpackSource": _source}
    if _source == "marketplace":
        _props["stimpackName"] = name
    get_telemetry_client().track("stimpack_uninstalled", _props, category="stimpacks")
