"""
Pytest fixtures for backend integration tests.

Provides:
- Fresh temp appdata directory per module
- Test FastAPI app with isolated database
- httpx AsyncClient for HTTP requests
- WebSocket client helper for event verification
"""

import asyncio
import os
import tempfile

# The real data and cache directories are kept out of every test run by the
# conftest.py beside pyproject.toml, which loads before this one.
import pytest
import pytest_asyncio
import shutil
from pathlib import Path
from typing import AsyncGenerator
from unittest.mock import patch, MagicMock

import httpx
from sqlalchemy import select

# Minimal config template for testing
MINIMAL_CONFIG = """
server:
  port: 0
  log_level: WARNING

clip:
  model: ViT-g-14
  pretrained: laion2b_s12b_b42k
  batch_size: 50

face_detection:
  enabled: false

profiles:
  - id: default
    name: Test Profile
    database: stimma_test.db
    folders: []
    markers:
      - id: favorite-test-id
        name: favorite
        icon_svg: heroicon:heart
        color: "#ef4444"
      - id: library-test-id
        name: library
        icon_svg: heroicon:bookmark
        color: "#3b82f6"

generators: []
tool_providers: []
llms: {}
"""


@pytest.fixture(scope="session", autouse=True)
def no_fluent_background_generation():
    """Fluent never writes variants with a real model or calls a judge during tests: sync
    tests resolve to whatever profile and config the machine has, and a queued write or a
    configured judge server must never be reached from there, and the pinned fix judge never
    starts its download. Tests of writing and judging pass their own writer, judge and settings."""
    from prompt_programs import pick_judge, variant_pools

    async def no_model(*args, **kwargs):
        raise RuntimeError("no chat model in tests")
    was_ask, variant_pools.ASK = variant_pools.ASK, no_model   # a profile's pool writes fail: slots stand as written
    pinned = {"STIMMA_FLUENT_JUDGE": "none",
              # the pinned pick judge (fix_model: default) is never fetched from settings()
              "STIMMA_FLUENT_FIX_MODEL": "off",
              # plan model lists use the bundled series list, never Stimma Cloud's or a cached one
              "STIMMA_MODEL_SERIES_URL": "off"}
    old = {k: os.environ.get(k) for k in pinned}
    os.environ.update(pinned)
    was_enabled, pick_judge.ENABLED = pick_judge.ENABLED, False   # tests of the pick judge turn it on
    yield
    pick_judge.ENABLED = was_enabled
    variant_pools.ASK = was_ask
    for k, v in old.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


_REAL_MODEL_DOWNLOAD: list = []


@pytest.fixture
def local_model_mirror(tmp_path, monkeypatch):
    """A models mirror on loopback for download tests: files written under
    `mirror.root` are served at `mirror.url`, STIMMA_MODELS_BASE_URL points at it,
    the model cache is a fresh temp dir, and the real `model_cache._download` runs
    for this mirror's URLs only (anything else still fails the suite guard).
    `mirror.hits` lists the paths requested and `mirror.ranges` the (path, first
    byte) of each resumed request (HTTP Range, answered 206); `mirror.handler` can
    be replaced to misbehave (truncate, stall, corrupt)."""
    import http.server
    import threading
    import model_cache

    root = tmp_path / "mirror"
    root.mkdir()
    cache = tmp_path / "cache"
    cache.mkdir()

    class Mirror:
        pass

    mirror = Mirror()
    mirror.root = root
    mirror.hits = []
    mirror.ranges = []
    mirror.handler = None  # optional (handler, path) -> bool: True when it answered

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            path = self.path.lstrip("/")
            mirror.hits.append(path)
            if mirror.handler is not None and mirror.handler(self, path):
                return
            f = root / path
            if not f.is_file():
                self.send_error(404)
                return
            data = f.read_bytes()
            want = self.headers.get("Range") or ""
            if want.startswith("bytes=") and want.endswith("-") and want[6:-1].isdigit():
                start = int(want[6:-1])
                mirror.ranges.append((path, start))
                if start >= len(data):
                    self.send_error(416)
                    return
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
                data = data[start:]
            else:
                self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    mirror.url = f"http://127.0.0.1:{server.server_address[1]}"
    real = _REAL_MODEL_DOWNLOAD[0]
    guard = model_cache._download

    def download(url, tmp, on_chunk=None, offset=0):
        if not url.startswith(mirror.url + "/"):
            return guard(url, tmp, on_chunk)
        return real(url, tmp, on_chunk, offset=offset)

    monkeypatch.setenv("STIMMA_MODELS_BASE_URL", mirror.url)
    monkeypatch.setattr(model_cache, "_download", download)
    monkeypatch.setattr(model_cache.app_dirs, "get_cache_dir", lambda: cache)
    monkeypatch.setattr(model_cache, "_RETRY_BASE_SECONDS", 0.01)
    yield mirror
    server.shutdown()
    server.server_close()


@pytest.fixture(scope="session", autouse=True)
def no_model_downloads():
    """Suite-wide guard: tests must NEVER download ML model weights.

    Session-scoped (not per-test) so background work that outlives a single
    test — e.g. asset processing kicked off by an API call — is covered too.
    Two layers:

    - `model_cache._download` raises AssertionError, so any code path that
      would fetch weights from models.stimma.ai fails fast instead of
      silently pulling hundreds of MB into the temp cache dir. The real
      `ensure_model()` logic above this seam (cache hits, legacy adoption,
      privacy lockdown) still runs, so tests/test_privacy.py keeps exercising
      the real code path.
    - `clip_service.get_clip_service` returns a lightweight fake with the
      same embedding contract (CLIP_EMBEDDING_DIM, normalized float32), so
      code that encodes/compares embeddings works without ONNX runtime.
      Tests that monkeypatch their own fakes still win: their function-scoped
      patches apply on top of this one.
    """
    import numpy as np
    import clip_service
    import model_cache
    from clip_service import CLIP_EMBEDDING_DIM

    def forbid_download(url: str, tmp: Path, on_chunk=None, offset: int = 0) -> None:
        raise AssertionError(
            f"tests must not download models (attempted fetch of {url}); "
            "patch clip_service.get_clip_service / model_cache instead"
        )

    class FakeClipService:
        def load_model(self):
            pass

        def is_loaded(self) -> bool:
            return True

        def is_loading(self) -> bool:
            return False

        def wait_for_model(self, timeout: float = 60.0) -> bool:
            return True

        def encode_image(self, image) -> np.ndarray:
            embedding = np.zeros(CLIP_EMBEDDING_DIM, dtype=np.float32)
            embedding[0] = 1.0
            return embedding

        def encode_text(self, text: str) -> np.ndarray:
            embedding = np.zeros(CLIP_EMBEDDING_DIM, dtype=np.float32)
            embedding[0] = 1.0
            return embedding

        def compute_similarity(self, embedding1, embedding2) -> float:
            embedding1 = embedding1 / np.linalg.norm(embedding1)
            embedding2 = embedding2 / np.linalg.norm(embedding2)
            return float(np.dot(embedding1, embedding2))

        def find_similar(self, query_embedding, candidate_embeddings, top_k: int = 100):
            similarities = [
                (idx, self.compute_similarity(query_embedding, candidate))
                for idx, candidate in enumerate(candidate_embeddings)
            ]
            similarities.sort(key=lambda x: x[1], reverse=True)
            return similarities[:top_k]

    fake = FakeClipService()
    mp = pytest.MonkeyPatch()
    _REAL_MODEL_DOWNLOAD.append(model_cache._download)
    mp.setattr(model_cache, "_download", forbid_download)
    mp.setattr(clip_service, "get_clip_service", lambda *args, **kwargs: fake)
    yield
    mp.undo()


def _create_app_dirs_patches(temp_dir: Path):
    """Create mock functions for app_dirs that use the temp directory."""

    def mock_get_data_dir(modifier: str = "") -> Path:
        return temp_dir

    def mock_get_cache_dir(modifier: str = "") -> Path:
        cache_dir = temp_dir / "cache"
        cache_dir.mkdir(exist_ok=True)
        return cache_dir

    def mock_get_config_path(modifier: str = "") -> Path:
        return temp_dir / "config.yaml"

    def mock_get_profile_dir(modifier: str = "", profile_id: str = "default") -> Path:
        profile_dir = temp_dir / profile_id
        profile_dir.mkdir(exist_ok=True)
        return profile_dir

    def mock_get_database_path(modifier: str = "", profile_id: str = "default") -> Path:
        return mock_get_profile_dir(modifier, profile_id) / "stimma_v1.db"

    def mock_get_thumbnail_cache_dir(modifier: str = "") -> Path:
        thumb_dir = mock_get_cache_dir(modifier) / "thumbnails"
        thumb_dir.mkdir(exist_ok=True)
        return thumb_dir

    def mock_get_uploads_dir(modifier: str = "") -> Path:
        uploads_dir = mock_get_cache_dir(modifier) / "uploads"
        uploads_dir.mkdir(exist_ok=True)
        return uploads_dir

    return {
        "get_data_dir": mock_get_data_dir,
        "get_cache_dir": mock_get_cache_dir,
        "get_config_path": mock_get_config_path,
        "get_profile_dir": mock_get_profile_dir,
        "get_database_path": mock_get_database_path,
        "get_thumbnail_cache_dir": mock_get_thumbnail_cache_dir,
        "get_uploads_dir": mock_get_uploads_dir,
    }


@pytest.fixture(scope="module")
def temp_appdata_dir(tmp_path_factory) -> Path:
    """Create a fresh temp directory for the test module.

    This directory serves as the app data directory, containing:
    - config.yaml
    - profile databases
    - cache directories
    """
    base_dir = tmp_path_factory.mktemp("stimma_test")

    # Create config.yaml
    config_path = base_dir / "config.yaml"
    config_path.write_text(MINIMAL_CONFIG)

    # Create required subdirectories
    (base_dir / "default").mkdir(exist_ok=True)

    return base_dir


@pytest.fixture(scope="module")
async def test_app(temp_appdata_dir: Path):
    """Create a FastAPI test app with isolated database.

    This creates a minimal app suitable for testing:
    - Uses temp appdata directory
    - Skips heavy initialization (ingestion, generation queue)
    - Runs migrations and sets up database
    """
    # Create patches for app_dirs
    patches = _create_app_dirs_patches(temp_appdata_dir)

    # Apply patches before importing anything that uses app_dirs
    with patch.multiple("app_dirs", **patches):
        # Reset the database registry singleton
        import database_registry
        database_registry._registry = None

        # Reset settings cache
        import config
        config.settings = None

        # Reset equation store singleton so each test module gets a fresh
        # store rooted at its own temp data dir.
        from flow_runtime.equation_store import reset_equation_store_singleton
        reset_equation_store_singleton()

        # Now import and initialize
        from config import reload_settings
        from database import Base
        from database_registry import get_database_registry
        from utils.migrations import run_all_migrations
        from core.app import create_app

        # Force reload settings from our temp config
        settings = reload_settings()

        # Run migrations
        run_all_migrations()

        # Initialize database registry
        registry = get_database_registry()
        for profile in settings.profiles:
            registry.register_profile(profile)
        await registry.init_all_databases()

        # Create app (without running full lifespan)
        app = create_app()

        # Import and include routers
        from routes import (
            assets, collections, chats, generation, image_stack, media, media_files, markers, projects,
            workspace, flows, tags, trash, saved_views, search, profiles, processing,
            settings as settings_routes, sprite_media, svg_media, package_media, contact_sheets,
        )
        from routes import tasks as flow_tasks
        from routes.presets import router as presets_router
        from routes.lora_notes import router as lora_notes_router
        from routes.preferences import router as preferences_router
        app.include_router(media.router)
        from routes import skills
        app.include_router(skills.router)
        app.include_router(assets.router)
        app.include_router(media_files.router)
        app.include_router(svg_media.router)
        from routes import scalable_images as scalable_image_routes
        app.include_router(scalable_image_routes.router)
        app.include_router(sprite_media.router)
        app.include_router(package_media.router)
        from routes import elements as element_routes
        app.include_router(element_routes.router)
        app.include_router(contact_sheets.router)
        app.include_router(collections.router)
        from routes import home as home_routes
        app.include_router(home_routes.router)
        app.include_router(chats.router)
        from routes import prompt_assistant as prompt_assistant_routes
        app.include_router(prompt_assistant_routes.router)
        app.include_router(generation.router)
        app.include_router(image_stack.router)
        app.include_router(markers.router)
        app.include_router(projects.router)
        app.include_router(flows.router)
        app.include_router(flow_tasks.router)
        app.include_router(tags.router)
        app.include_router(trash.router)
        app.include_router(saved_views.router)
        app.include_router(workspace.router)
        app.include_router(search.router)
        app.include_router(profiles.router)
        app.include_router(processing.router)
        app.include_router(presets_router)
        app.include_router(lora_notes_router)
        app.include_router(preferences_router)
        app.include_router(settings_routes.router)

        # Sync markers from config (normally done in lifespan)
        from database import Marker
        from heroicons import resolve_icon_svg
        for profile in settings.profiles:
            profile_markers = profile.markers or []
            db = registry.get_database(profile.id)
            async with db.async_session_maker() as session:
                for marker_config in profile_markers:
                    resolved_svg = resolve_icon_svg(marker_config.icon_svg)
                    result = await session.execute(
                        select(Marker).where(Marker.name == marker_config.name)
                    )
                    existing = result.scalar_one_or_none()
                    if existing:
                        # Update config_id if missing (migration may have created without it)
                        if not existing.config_id:
                            existing.config_id = marker_config.id
                    else:
                        new_marker = Marker(
                            name=marker_config.name,
                            icon_svg=resolved_svg,
                            color=marker_config.color,
                            config_id=marker_config.id
                        )
                        session.add(new_marker)
                await session.commit()

        # Add health check
        @app.get("/")
        async def root():
            return {"status": "ok"}

        yield app

        # Cleanup
        await _end_chat_work()
        from delete_operations import stop_delete_worker
        await stop_delete_worker()
        await registry.dispose_all()


async def _end_chat_work() -> None:
    """Chat actors and background runs are process-wide, and chat ids restart in every module's database.

    None outlives its module: otherwise an actor left by one module (a turn,
    a pending retry) runs a turn on the next module's chat with the same id,
    and a background run still going there blocks that chat's moves.
    """
    from agent.v2 import background
    from agent_runtime.actor import actors

    keys = list(actors._actors)
    if keys:
        await asyncio.wait_for(asyncio.gather(*(actors.forget(*key) for key in keys), return_exceptions=True), 30)
    tasks = [run.task for runs in background._runs.values() for run in runs.values() if not run.task.done()]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.wait(tasks, timeout=10)
    for registry in (background._runs, background._foreground, background._next_id, background._started_here):
        registry.clear()
    from agent_runtime import admission, scoped
    from prompt_programs import session as fluent_session
    admission._gates.clear()
    scoped.reset()
    fluent_session.reset()


@pytest.fixture(scope="module")
async def client(test_app) -> AsyncGenerator[httpx.AsyncClient, None]:
    """Create an httpx AsyncClient for making requests to the test app.

    Uses ASGI transport to call the app directly without a real server.
    """
    from httpx import ASGITransport

    transport = ASGITransport(app=test_app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        headers={"X-Profile-ID": "default"},
    ) as ac:
        yield ac


@pytest.fixture(scope="module")
async def db_session(test_app):
    """Get a database session for the test module.

    This returns a session factory that can be used to create sessions.
    """
    from database_registry import get_database_registry

    registry = get_database_registry()
    db = registry.get_database("default")
    return db.async_session_maker


@pytest_asyncio.fixture(autouse=True, loop_scope="function")
async def delete_worker_test_lifetime():
    """Close worker sessions on the test's loop, before that loop shuts down.

    Databases are module-scoped, but async tests use function-scoped loops.
    Waiting until test_app's module teardown is too late to await a worker
    from a previous test; cancellation during loop shutdown can leave its
    SQLite connections holding locks against the next test's checkpoint.
    """
    yield
    from delete_operations import stop_delete_worker

    await stop_delete_worker()


@pytest.fixture(autouse=True)
def fresh_plan_pacing():
    """Each test starts with no plan call waiting, running or held (a plan limit holds new calls)."""
    from agent_runtime import plan_pacing

    plan_pacing.reset()
    yield
    plan_pacing.reset()


@pytest.fixture(scope="module")
def event_loop():
    """Create an event loop for the test module."""
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


# =============================================================================
# Generation Test Fixtures
# =============================================================================

# Historical destination-role config, retained as a compatibility fixture.
GENERATION_CONFIG_TEMPLATE = """
server:
  port: 0
  log_level: WARNING

clip:
  model: ViT-g-14
  pretrained: laion2b_s12b_b42k
  batch_size: 50

face_detection:
  enabled: false

profiles:
  - id: default
    name: Test Profile
    database: stimma_test.db
    folders:
      - path: "{output_folder}"
        allow_generate: true
        is_uploads_folder: true
    markers:
      - id: favorite-test-id
        name: favorite
        icon_svg: heroicon:heart
        color: "#ef4444"
      - id: library-test-id
        name: library
        icon_svg: heroicon:bookmark
        color: "#3b82f6"

generators: []
tool_providers: []
llms: {{}}
"""


@pytest.fixture(scope="module")
def generation_temp_appdata_dir(tmp_path_factory) -> Path:
    """Create a fresh temp directory for generation tests.

    Includes an output folder configured for generation.
    """
    base_dir = tmp_path_factory.mktemp("stimma_generation_test")

    # Create output folder
    output_folder = base_dir / "output"
    output_folder.mkdir(exist_ok=True)

    # Create config.yaml with output folder path
    config_content = GENERATION_CONFIG_TEMPLATE.format(output_folder=str(output_folder))
    config_path = base_dir / "config.yaml"
    config_path.write_text(config_content)

    # Create required subdirectories
    (base_dir / "default").mkdir(exist_ok=True)

    return base_dir


@pytest.fixture(scope="module")
async def generation_app(generation_temp_appdata_dir: Path):
    """Create a FastAPI test app with generation support.

    Extends test_app with:
    - Generation routes
    - Tools routes
    - TestToolProvider registered
    - Generation queue initialized
    - Backend registry configured
    """
    patches = _create_app_dirs_patches(generation_temp_appdata_dir)

    with patch.multiple("app_dirs", **patches):
        # Reset singletons
        import database_registry
        database_registry._registry = None

        import config
        config.settings = None

        # Reset provider registry
        from providers import ProviderRegistry
        ProviderRegistry.reset()

        # Reset test provider singleton
        from providers.test_provider import reset_test_provider
        reset_test_provider()

        # Reset backend registry singleton
        import backend_registry
        backend_registry._backend_registry = None

        # Reset generation queue singleton
        import generation_queue as gq_module
        gq_module._generation_queue = None

        # Reset generation scheduler singleton
        import generation_scheduler
        generation_scheduler._scheduler = None

        # Now import and initialize
        from config import reload_settings
        from database_registry import get_database_registry
        from utils.migrations import run_all_migrations
        from core.app import create_app

        settings = reload_settings()
        run_all_migrations()

        registry = get_database_registry()
        for profile in settings.profiles:
            registry.register_profile(profile)
        await registry.init_all_databases()

        app = create_app()

        # Import and include routers (including generation and tools)
        from routes import (
            collections, media, markers, projects, tags, trash,
            workspace, saved_views, profiles, generation, tools,
            postprocessing,
        )
        app.include_router(media.router)
        app.include_router(collections.router)
        app.include_router(projects.router)
        app.include_router(markers.router)
        app.include_router(tags.router)
        app.include_router(trash.router)
        app.include_router(saved_views.router)
        app.include_router(workspace.router)
        app.include_router(profiles.router)
        app.include_router(generation.router)
        app.include_router(postprocessing.router)
        app.include_router(tools.router)

        # Sync markers
        from database import Marker
        from heroicons import resolve_icon_svg
        for profile in settings.profiles:
            profile_markers = profile.markers or []
            db = registry.get_database(profile.id)
            async with db.async_session_maker() as session:
                for marker_config in profile_markers:
                    resolved_svg = resolve_icon_svg(marker_config.icon_svg)
                    result = await session.execute(
                        select(Marker).where(Marker.name == marker_config.name)
                    )
                    existing = result.scalar_one_or_none()
                    if existing:
                        # Update config_id if missing (migration may have created without it)
                        if not existing.config_id:
                            existing.config_id = marker_config.id
                    else:
                        new_marker = Marker(
                            name=marker_config.name,
                            icon_svg=resolved_svg,
                            color=marker_config.color,
                            config_id=marker_config.id
                        )
                        session.add(new_marker)
                await session.commit()

        # Initialize provider registry and test provider
        from providers import ProviderRegistry
        from providers.test_provider import get_test_provider
        from backend_registry import get_backend_registry

        provider_registry = ProviderRegistry.get_instance()
        backend_registry = get_backend_registry()

        test_provider = get_test_provider()
        await test_provider.connect()
        await provider_registry.register(test_provider)
        await backend_registry.register_backend(
            test_provider.provider_id,
            test_provider.max_concurrent
        )

        # Builtin lightweight provider (in-process filter tools etc.)
        from providers import get_lightweight_provider
        builtin_provider = get_lightweight_provider()
        await builtin_provider.connect()
        await provider_registry.register(builtin_provider)
        await backend_registry.register_backend(
            builtin_provider.provider_id,
            builtin_provider.max_concurrent
        )

        # Initialize generation queue with mock WebSocket manager
        from generation_queue import get_generation_queue
        from tests.helpers.ws import MockWebSocketManager

        mock_ws = MockWebSocketManager()
        generation_queue = get_generation_queue()
        generation_queue.set_websocket_manager(mock_ws)
        await generation_queue.cleanup_stale_jobs()
        # Note: We don't start background workers for tests
        # Instead, we'll process jobs manually for deterministic testing

        # Store references for fixtures
        app.state.test_provider = test_provider
        app.state.mock_ws = mock_ws
        app.state.generation_queue = generation_queue
        app.state.output_folder = str(generation_temp_appdata_dir / "output")
        app.state.backend_registry = backend_registry

        @app.get("/")
        async def root():
            return {"status": "ok"}

        yield app

        # Cleanup
        await provider_registry.unregister(test_provider.provider_id)
        await provider_registry.unregister(builtin_provider.provider_id)
        from delete_operations import stop_delete_worker
        await stop_delete_worker()
        await registry.dispose_all()


@pytest.fixture(scope="module")
async def generation_client(generation_app) -> AsyncGenerator[httpx.AsyncClient, None]:
    """Create an httpx AsyncClient for generation tests."""
    from httpx import ASGITransport

    transport = ASGITransport(app=generation_app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        headers={"X-Profile-ID": "default"},
    ) as ac:
        yield ac


@pytest.fixture(scope="module")
async def generation_db_session(generation_app):
    """Get a database session for generation tests."""
    from database_registry import get_database_registry

    registry = get_database_registry()
    db = registry.get_database("default")
    return db.async_session_maker


@pytest.fixture(scope="module")
def test_provider(generation_app):
    """Access to the TestToolProvider for configuration."""
    return generation_app.state.test_provider


@pytest.fixture(scope="module")
def mock_ws(generation_app):
    """Access to the MockWebSocketManager for verification."""
    return generation_app.state.mock_ws


@pytest.fixture(scope="module")
def output_folder(generation_app) -> str:
    """Path to the generation output folder."""
    return generation_app.state.output_folder


@pytest.fixture(scope="module")
def generation_queue(generation_app):
    """Access to the GenerationQueue."""
    return generation_app.state.generation_queue


@pytest.fixture(scope="session", autouse=True)
def fixture_stimpack_recipes():
    """Expose the recipes of ``tests/fixtures/stimpacks`` to every test.

    Core ships no app-shaped recipe any more (those live in stimpacks), so the
    package, SDK and flow tests use the ``tiles`` fixture recipe, which also
    proves a stimpack recipe can import its pack's ``lib/``.
    """
    from agent.v2 import stimpacks as stimpacks_mod

    fixtures = Path(__file__).parent / "fixtures" / "stimpacks"
    original = stimpacks_mod.list_stimpack_recipe_files

    def with_fixtures(profile_id=None):
        found = list(original(profile_id=profile_id))
        for pack in sorted(p for p in fixtures.iterdir() if p.is_dir()):
            for path in sorted((pack / "recipes").glob("*.py")):
                if not path.name.startswith("_"):
                    found.append((pack.name, path))
        return found

    with patch.object(stimpacks_mod, "list_stimpack_recipe_files", with_fixtures):
        yield
