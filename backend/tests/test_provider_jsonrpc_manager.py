"""
Tests for providers.jsonrpc_manager.JsonRpcProviderManager.

Covers:
- _get_backend_name helper
- ProviderState defaults
- Error message get/set/clear (managed + external)
- Stderr log buffer management
- Process uptime query
- add_provider / remove_provider / reconnect_provider
- Health check logic (_check_provider_health)
- Restart retry logic
"""

import asyncio
from collections import deque
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from providers.base import ProviderStatus
from providers.jsonrpc_manager import (
    JsonRpcProviderManager,
    ProviderState,
    STDERR_BUFFER_SIZE,
    MAX_RETRIES,
    _get_backend_name,
)


# ---------------------------------------------------------------------------
# _get_backend_name
# ---------------------------------------------------------------------------


class TestGetBackendName:
    def test_builtin_prefix_stripped(self):
        assert _get_backend_name("builtin:comfyui") == "comfyui"

    def test_other_ids_unchanged(self):
        assert _get_backend_name("mycomfy") == "mycomfy"
        assert _get_backend_name("cloud:provider") == "cloud:provider"

    def test_just_builtin_prefix(self):
        assert _get_backend_name("builtin:") == ""


# ---------------------------------------------------------------------------
# ProviderState defaults
# ---------------------------------------------------------------------------


class TestProviderState:
    def test_defaults(self):
        state = ProviderState(config={"id": "test"})
        assert state.provider is None
        assert state.retry_count == 0
        assert state.is_healthy is False
        assert state.restart_task is None
        assert state.error_message is None
        assert len(state.stderr_buffer) == 0
        assert state.stderr_total_lines == 0
        assert state.process_started_at is None
        assert state.token_refresh_callback is None

    def test_stderr_buffer_respects_maxlen(self):
        state = ProviderState(config={})
        assert state.stderr_buffer.maxlen == STDERR_BUFFER_SIZE


# ---------------------------------------------------------------------------
# Error Message Management
# ---------------------------------------------------------------------------


class TestErrorMessages:
    def test_get_error_for_managed_provider(self):
        mgr = JsonRpcProviderManager()
        mgr._providers["p1"] = ProviderState(
            config={}, error_message="Connection refused"
        )
        assert mgr.get_error_message("p1") == "Connection refused"

    def test_get_error_for_external_provider(self):
        mgr = JsonRpcProviderManager()
        mgr.set_error_message("ext", "Something broke")
        assert mgr.get_error_message("ext") == "Something broke"

    def test_get_error_returns_none_for_unknown(self):
        mgr = JsonRpcProviderManager()
        assert mgr.get_error_message("ghost") is None

    def test_clear_error_message(self):
        mgr = JsonRpcProviderManager()
        mgr.set_error_message("ext", "error")
        mgr.clear_error_message("ext")
        assert mgr.get_error_message("ext") is None

    def test_clear_nonexistent_is_noop(self):
        mgr = JsonRpcProviderManager()
        mgr.clear_error_message("nope")  # Should not raise

    def test_managed_takes_precedence_over_external(self):
        mgr = JsonRpcProviderManager()
        mgr.set_error_message("p1", "external error")
        mgr._providers["p1"] = ProviderState(
            config={}, error_message="managed error"
        )
        assert mgr.get_error_message("p1") == "managed error"


# ---------------------------------------------------------------------------
# Stderr Log Buffer
# ---------------------------------------------------------------------------


class TestStderrLogs:
    def test_add_log_line(self):
        mgr = JsonRpcProviderManager()
        state = ProviderState(config={})
        mgr._add_log_line(state, "line 1")
        mgr._add_log_line(state, "line 2")

        assert list(state.stderr_buffer) == ["line 1", "line 2"]
        assert state.stderr_total_lines == 2

    def test_get_stderr_logs_managed(self):
        mgr = JsonRpcProviderManager()
        state = ProviderState(config={})
        mgr._providers["p1"] = state
        mgr._add_log_line(state, "hello")

        lines, total = mgr.get_stderr_logs("p1")
        assert lines == ["hello"]
        assert total == 1

    def test_get_stderr_logs_external(self):
        mgr = JsonRpcProviderManager()
        mgr.add_provider_log("ext", "log1")
        mgr.add_provider_log("ext", "log2")

        lines, total = mgr.get_stderr_logs("ext")
        assert lines == ["log1", "log2"]
        assert total == 2

    def test_get_stderr_logs_unknown(self):
        mgr = JsonRpcProviderManager()
        lines, total = mgr.get_stderr_logs("unknown")
        assert lines == []
        assert total == 0

    def test_external_log_trimming(self):
        mgr = JsonRpcProviderManager()
        for i in range(15):
            mgr.add_provider_log("ext", f"line {i}", max_lines=10)

        lines, total = mgr.get_stderr_logs("ext")
        assert len(lines) == 10
        assert lines[0] == "line 5"  # First 5 trimmed


# ---------------------------------------------------------------------------
# Process Uptime
# ---------------------------------------------------------------------------


class TestProcessUptime:
    def test_uptime_when_healthy(self):
        mgr = JsonRpcProviderManager()
        state = ProviderState(config={})
        state.process_started_at = datetime.now() - timedelta(hours=1, minutes=30)
        state.is_healthy = True
        mgr._providers["p1"] = state

        uptime = mgr.get_process_uptime("p1")
        assert uptime is not None
        assert "1:30" in uptime

    def test_uptime_when_unhealthy(self):
        mgr = JsonRpcProviderManager()
        state = ProviderState(config={})
        state.process_started_at = datetime.now()
        state.is_healthy = False
        mgr._providers["p1"] = state

        assert mgr.get_process_uptime("p1") is None

    def test_uptime_when_no_start_time(self):
        mgr = JsonRpcProviderManager()
        state = ProviderState(config={})
        state.is_healthy = True
        mgr._providers["p1"] = state

        assert mgr.get_process_uptime("p1") is None

    def test_uptime_unknown_provider(self):
        mgr = JsonRpcProviderManager()
        assert mgr.get_process_uptime("ghost") is None


# ---------------------------------------------------------------------------
# Health Check
# ---------------------------------------------------------------------------


class TestCheckProviderHealth:
    async def test_healthy_provider(self):
        mgr = JsonRpcProviderManager()
        state = ProviderState(config={})

        mock_provider = MagicMock()
        mock_provider.status = ProviderStatus.CONNECTED
        mock_provider.ping = AsyncMock(return_value=True)
        state.provider = mock_provider

        result = await mgr._check_provider_health("p1", state)
        assert result is True

    async def test_no_provider(self):
        mgr = JsonRpcProviderManager()
        state = ProviderState(config={})
        state.provider = None

        result = await mgr._check_provider_health("p1", state)
        assert result is False

    async def test_disconnected_status(self):
        mgr = JsonRpcProviderManager()
        state = ProviderState(config={})

        mock_provider = MagicMock()
        mock_provider.status = ProviderStatus.DISCONNECTED
        state.provider = mock_provider

        result = await mgr._check_provider_health("p1", state)
        assert result is False

    async def test_ping_fails(self):
        mgr = JsonRpcProviderManager()
        state = ProviderState(config={})

        mock_provider = MagicMock()
        mock_provider.status = ProviderStatus.CONNECTED
        mock_provider.ping = AsyncMock(return_value=False)
        state.provider = mock_provider

        result = await mgr._check_provider_health("p1", state)
        assert result is False

    async def test_ping_raises(self):
        mgr = JsonRpcProviderManager()
        state = ProviderState(config={})

        mock_provider = MagicMock()
        mock_provider.status = ProviderStatus.CONNECTED
        mock_provider.ping = AsyncMock(side_effect=RuntimeError("network error"))
        state.provider = mock_provider

        result = await mgr._check_provider_health("p1", state)
        assert result is False


# ---------------------------------------------------------------------------
# add_provider / remove_provider
# ---------------------------------------------------------------------------


class TestAddRemoveProvider:
    async def test_socket_loss_during_discovery_returns_before_retry(self):
        mgr = TestSidecarProviders._manager()
        mgr._restart_provider = AsyncMock()
        config = {"id": "test", "type": "websocket", "url": "ws://example.test"}
        from providers.jsonrpc import WebSocketTransport
        with patch.object(WebSocketTransport, "connect", AsyncMock()), \
             patch.object(WebSocketTransport, "disconnect", AsyncMock()), \
             patch.object(WebSocketTransport, "send", AsyncMock()), \
             patch.object(WebSocketTransport, "is_connected", True), \
             patch.object(WebSocketTransport, "receive", AsyncMock()) as receive:
            receive.side_effect = [{"method": "provider.register", "id": 1}, None]
            async with asyncio.timeout(1):
                assert not await mgr.add_provider(config)
        state = mgr._providers["test"]
        assert "connection lost" in state.error_message
        await state.restart_task
        mgr._restart_provider.assert_awaited_once_with("test")

    async def test_initial_disconnect_already_scheduled_a_retry(self):
        mgr = JsonRpcProviderManager()
        retry = asyncio.get_running_loop().create_future()

        async def fail_connect(provider_id):
            mgr._providers[provider_id].restart_task = retry
            return False

        mgr._connect_provider = fail_connect
        mgr._restart_provider = AsyncMock()
        assert not await mgr.add_provider({"id": "p", "type": "websocket"})
        assert mgr._providers["p"].restart_task is retry
        retry.cancel()

    async def test_auth_refresh_can_block_connection_attempt(self):
        mgr = JsonRpcProviderManager()
        refresh = AsyncMock(return_value=False)
        state = ProviderState(
            config={"id": "cloud", "type": "websocket"},
            token_refresh_callback=refresh,
        )
        mgr._providers["cloud"] = state

        connected = await mgr._connect_provider("cloud")

        assert connected is False
        assert state.error_message == "Authentication required"
        refresh.assert_awaited_once_with(state.config)

    @pytest.mark.parametrize(
        ("retry_count", "expected_method"),
        [(0, "warning"), (1, "debug")],
    )
    async def test_connection_failure_only_warns_on_initial_attempt(
        self, retry_count, expected_method
    ):
        mgr = JsonRpcProviderManager()
        mgr._registry = MagicMock()
        mgr._registry.unregister = AsyncMock()
        mgr._backend_registry = MagicMock()
        mgr._backend_registry.unregister_backend = AsyncMock()

        state = ProviderState(
            config={"id": "p1", "type": "websocket"},
            retry_count=retry_count,
        )
        mgr._providers["p1"] = state
        provider = MagicMock()
        provider.connect = AsyncMock(side_effect=ConnectionError("not there"))

        with (
            patch(
                "providers.jsonrpc_manager.create_provider_from_config",
                return_value=provider,
            ),
            patch("providers.jsonrpc_manager.log") as mock_log,
        ):
            connected = await mgr._connect_provider("p1")

        assert connected is False
        connection_method = "info" if retry_count == 0 else "debug"
        getattr(mock_log, connection_method).assert_any_call(
            "connecting jsonrpc provider",
            provider_id="p1",
            attempt=retry_count + 1,
        )
        getattr(mock_log, expected_method).assert_any_call(
            "jsonrpc provider connection failed",
            provider_id="p1",
            attempt=retry_count + 1,
            error="not there",
        )
        unexpected_method = "debug" if expected_method == "warning" else "warning"
        failure_calls = [
            call
            for call in getattr(mock_log, unexpected_method).call_args_list
            if call.args == ("jsonrpc provider connection failed",)
        ]
        assert failure_calls == []

    async def test_add_provider_no_id(self):
        mgr = JsonRpcProviderManager()
        result = await mgr.add_provider({})
        assert result is False

    async def test_add_provider_duplicate(self):
        mgr = JsonRpcProviderManager()
        mgr._providers["existing"] = ProviderState(config={"id": "existing"})
        result = await mgr.add_provider({"id": "existing"})
        assert result is False

    async def test_remove_nonexistent_is_noop(self):
        mgr = JsonRpcProviderManager()
        await mgr.remove_provider("ghost")  # Should not raise

    async def test_remove_provider_cancels_restart_task(self):
        mgr = JsonRpcProviderManager()
        mgr._registry = MagicMock()
        mgr._registry.unregister = AsyncMock()
        mgr._backend_registry = MagicMock()
        mgr._backend_registry.unregister_backend = AsyncMock()

        state = ProviderState(config={"id": "p1"})
        state.provider = None  # Not connected

        # Create a fake restart task
        async def fake_restart():
            await asyncio.sleep(100)
        state.restart_task = asyncio.create_task(fake_restart())

        mgr._providers["p1"] = state

        await mgr.remove_provider("p1")

        assert "p1" not in mgr._providers
        assert state.restart_task.cancelled()
        mgr._registry.unregister.assert_awaited_once_with("p1")

    async def test_remove_provider_can_run_from_its_own_restart_task(self):
        mgr = JsonRpcProviderManager()
        mgr._registry = MagicMock()
        mgr._registry.unregister = AsyncMock()
        mgr._backend_registry = MagicMock()
        mgr._backend_registry.unregister_backend = AsyncMock()

        state = ProviderState(config={"id": "p1"})
        state.restart_task = asyncio.current_task()
        mgr._providers["p1"] = state

        await mgr.remove_provider("p1")

        assert "p1" not in mgr._providers


# ---------------------------------------------------------------------------
# Restart Logic
# ---------------------------------------------------------------------------


class TestRestartLogic:
    async def test_stdio_retries_limited_to_max(self):
        mgr = JsonRpcProviderManager()
        mgr._shutdown = False

        state = ProviderState(config={"id": "p1", "type": "stdio"})
        mgr._providers["p1"] = state

        # Mock _connect_provider to always fail
        mgr._connect_provider = AsyncMock(return_value=False)

        with patch("providers.jsonrpc_manager.RETRY_INTERVAL_SECONDS", 0):
            await mgr._restart_provider("p1")

        assert state.retry_count == MAX_RETRIES
        assert mgr._connect_provider.call_count == MAX_RETRIES

    async def test_restart_stops_on_shutdown(self):
        mgr = JsonRpcProviderManager()
        mgr._shutdown = False

        state = ProviderState(config={"id": "p1", "type": "stdio"})
        mgr._providers["p1"] = state

        call_count = 0
        original_sleep = asyncio.sleep

        async def fake_connect(pid):
            nonlocal call_count
            call_count += 1
            if call_count >= 2:
                mgr._shutdown = True
            return False

        mgr._connect_provider = fake_connect

        with patch("providers.jsonrpc_manager.asyncio.sleep", new_callable=AsyncMock):
            await mgr._restart_provider("p1")

        assert call_count <= 3  # Should stop early due to shutdown

    async def test_restart_stops_when_successful(self):
        mgr = JsonRpcProviderManager()
        mgr._shutdown = False

        state = ProviderState(config={"id": "p1", "type": "stdio"})
        mgr._providers["p1"] = state

        call_count = 0

        async def fake_connect(pid):
            nonlocal call_count
            call_count += 1
            return call_count == 2  # Succeeds on second attempt

        mgr._connect_provider = fake_connect

        with patch("providers.jsonrpc_manager.asyncio.sleep", new_callable=AsyncMock):
            await mgr._restart_provider("p1")

        assert call_count == 2

    async def test_restart_nonexistent_provider_is_noop(self):
        mgr = JsonRpcProviderManager()
        await mgr._restart_provider("ghost")  # Should not raise

    async def test_websocket_restart_attempts_are_debug_only(self):
        mgr = JsonRpcProviderManager()
        state = ProviderState(config={"id": "p1", "type": "websocket"})
        mgr._providers["p1"] = state

        async def fail_then_stop(provider_id):
            mgr._shutdown = True
            return False

        mgr._connect_provider = fail_then_stop

        with (
            patch("providers.jsonrpc_manager.asyncio.sleep", new_callable=AsyncMock),
            patch("providers.jsonrpc_manager.log") as mock_log,
        ):
            await mgr._restart_provider("p1")

        mock_log.debug.assert_any_call(
            "restarting jsonrpc provider",
            provider_id="p1",
            attempt=1,
            mode="indefinite (websocket)",
        )
        info_calls = [
            call
            for call in mock_log.info.call_args_list
            if call.args == ("restarting jsonrpc provider",)
        ]
        assert info_calls == []


# ---------------------------------------------------------------------------
# Stop
# ---------------------------------------------------------------------------


class TestStop:
    async def test_stop_sets_shutdown_flag(self):
        mgr = JsonRpcProviderManager()
        mgr._shutdown = False
        mgr._monitor_task = None

        await mgr.stop()

        assert mgr._shutdown is True


# ---------------------------------------------------------------------------
# Bundled sidecar engines (providers.sidecars)
# ---------------------------------------------------------------------------


class TestSidecarProviders:
    """A `sidecar` config launches the bundled executable and connects to the
    port it reports; removing the provider stops the process."""

    @staticmethod
    def _fake_sidecar(tmp_path, monkeypatch, script):
        import stat

        path = tmp_path / "stimma-drawthings"
        path.write_text("#!/bin/sh\n" + script)
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        monkeypatch.setenv("STIMMA_SIDECAR_STIMMA_DRAWTHINGS", str(path))
        monkeypatch.setattr("providers.sidecars.sys.platform", "darwin")
        return path

    @staticmethod
    def _manager():
        mgr = JsonRpcProviderManager()
        mgr._registry = MagicMock()
        mgr._registry.unregister = AsyncMock()
        mgr._registry.register = AsyncMock()
        mgr._backend_registry = MagicMock()
        mgr._backend_registry.unregister_backend = AsyncMock()
        mgr._backend_registry.register_backend = AsyncMock()
        return mgr

    async def test_sidecar_url_is_filled_from_the_process(self, tmp_path, monkeypatch):
        self._fake_sidecar(
            tmp_path,
            monkeypatch,
            'echo "Draw Things STP listening on 127.0.0.1:45123" >&2\nexec sleep 30\n',
        )
        mgr = self._manager()
        state = ProviderState(config={"id": "drawthings", "type": "websocket", "sidecar": "drawthings"})
        mgr._providers["drawthings"] = state
        provider = MagicMock()
        provider.connect = AsyncMock(side_effect=ConnectionError("fixture stops here"))

        with patch("providers.jsonrpc_manager.create_provider_from_config", return_value=provider) as factory:
            await mgr._connect_provider("drawthings")

        assert factory.call_args.args[0]["url"] == "ws://127.0.0.1:45123/stp-v1"
        assert state.sidecar is not None and state.sidecar.running
        assert any("listening on" in line for line in state.stderr_buffer)

        # A retry reuses the live process instead of spawning another one.
        first_pid = state.sidecar.pid
        with patch("providers.jsonrpc_manager.create_provider_from_config", return_value=provider):
            await mgr._connect_provider("drawthings")
        assert state.sidecar.pid == first_pid

        sidecar = state.sidecar
        await mgr.remove_provider("drawthings")
        assert "drawthings" not in mgr._providers
        assert not sidecar.running

    async def test_sidecar_startup_failure_is_reported(self, tmp_path, monkeypatch):
        self._fake_sidecar(tmp_path, monkeypatch, 'echo "engine missing" >&2\nexit 7\n')
        mgr = self._manager()
        state = ProviderState(config={"id": "drawthings", "type": "websocket", "sidecar": "drawthings"})
        mgr._providers["drawthings"] = state

        with patch("providers.jsonrpc_manager.create_provider_from_config") as factory:
            connected = await mgr._connect_provider("drawthings")

        assert connected is False
        factory.assert_not_called()
        assert "code 7" in (state.error_message or "")

    async def test_sidecar_restarts_are_bounded(self):
        mgr = JsonRpcProviderManager()
        mgr._shutdown = False
        state = ProviderState(config={"id": "drawthings", "type": "websocket", "sidecar": "drawthings"})
        mgr._providers["drawthings"] = state
        mgr._connect_provider = AsyncMock(return_value=False)

        with patch("providers.jsonrpc_manager.RETRY_INTERVAL_SECONDS", 0):
            await mgr._restart_provider("drawthings")

        assert state.retry_count == MAX_RETRIES

    async def test_stop_terminates_sidecars(self, tmp_path, monkeypatch):
        self._fake_sidecar(
            tmp_path,
            monkeypatch,
            'echo "Draw Things STP listening on 127.0.0.1:45124" >&2\nexec sleep 30\n',
        )
        mgr = self._manager()
        state = ProviderState(config={"id": "drawthings", "type": "websocket", "sidecar": "drawthings"})
        mgr._providers["drawthings"] = state
        provider = MagicMock()
        provider.connect = AsyncMock(side_effect=ConnectionError("fixture"))
        with patch("providers.jsonrpc_manager.create_provider_from_config", return_value=provider):
            await mgr._connect_provider("drawthings")
        sidecar = state.sidecar
        assert sidecar.running

        await mgr.stop()
        assert not sidecar.running


async def test_connect_wakes_generation_workers():
    """Jobs queued while a provider was offline run as soon as it registers."""
    mgr = TestSidecarProviders._manager()
    mgr._providers["fake"] = ProviderState(config={"id": "fake", "type": "websocket", "url": "ws://x"})
    provider = MagicMock()
    provider.connect = AsyncMock()
    provider.list_tools = AsyncMock(return_value=[])
    provider.max_concurrent = 1
    provider.provider_name = "fake"
    queue = MagicMock()
    with patch("providers.jsonrpc_manager.create_provider_from_config", return_value=provider), \
         patch("generation_queue.get_generation_queue", return_value=queue), \
         patch("utils.websocket.ws_manager.broadcast", AsyncMock()):
        assert await mgr._connect_provider("fake") is True
    queue.wake_workers.assert_called_once()


async def test_health_monitor_leaves_a_slow_first_connect_alone():
    """A first connect still in flight is not retried in parallel.

    A second attempt would unregister the first's tools mid-connect, so the
    tool list would vanish and come back right after the provider was added.
    """
    mgr = TestSidecarProviders._manager()
    state = ProviderState(config={"id": "slow", "type": "websocket", "url": "ws://x"})
    mgr._providers["slow"] = state
    release = asyncio.Event()
    provider = MagicMock()

    async def slow_connect():
        await release.wait()

    provider.connect = AsyncMock(side_effect=slow_connect)
    provider.status = ProviderStatus.CONNECTED
    provider.ping = AsyncMock(return_value=True)
    provider.list_tools = AsyncMock(return_value=[])
    provider.max_concurrent = 1
    provider.provider_name = "slow"
    mgr._restart_provider = AsyncMock()
    with patch("providers.jsonrpc_manager.create_provider_from_config", return_value=provider), \
         patch("providers.jsonrpc_manager.HEALTH_CHECK_INTERVAL_SECONDS", 0.01), \
         patch("generation_queue.get_generation_queue", return_value=MagicMock()), \
         patch("utils.websocket.ws_manager.broadcast", AsyncMock()):
        connect = asyncio.create_task(mgr._connect_provider("slow"))
        monitor = asyncio.create_task(mgr._health_monitor())
        await asyncio.sleep(0.1)
        mgr._restart_provider.assert_not_called()
        release.set()
        assert await connect is True
        assert state.connecting is False
        mgr._shutdown = True
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)
