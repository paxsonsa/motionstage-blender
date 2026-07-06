from __future__ import annotations

from test_service import FakeServer

from motionstage_blender.service import (
    REFRESH_STALE_AFTER_S,
    SOURCES_STALE_AFTER_S,
    MotionStageService,
    refresh_health_warning,
)


class FlakyServer(FakeServer):
    """FakeServer whose polled endpoints can be made to fail on demand."""

    def __init__(self, name: str = "motionstage"):
        super().__init__(name=name)
        self.fail_sessions = False
        self.fail_mode = False
        self.fail_metrics = False

    def sessions(self):
        if self.fail_sessions:
            raise RuntimeError("socket closed")
        return super().sessions()

    def mode(self) -> str:
        if self.fail_mode:
            raise RuntimeError("mode unavailable")
        return super().mode()

    def metrics(self):
        if self.fail_metrics:
            raise RuntimeError("metrics unavailable")
        return super().metrics()


def _started_service() -> tuple[MotionStageService, FlakyServer]:
    server = FlakyServer()
    service = MotionStageService(server_factory=lambda **kwargs: server)
    service.start(server_name="unit", scene_name="shot")
    return service, server


def _healthy_warning_kwargs(**overrides):
    kwargs = {
        "is_connected": True,
        "last_sources_refresh": 100.0,
        "last_sources_error": None,
        "last_runtime_refresh": 100.0,
        "last_runtime_error": None,
        "now_monotonic": 100.5,
    }
    kwargs.update(overrides)
    return kwargs


# ---------------------------------------------------------------------------
# Service-side tracking (separate slots per poller)
# ---------------------------------------------------------------------------


def test_start_begins_with_no_refresh_health_state():
    service, _server = _started_service()
    assert service.last_sources_refresh is None
    assert service.last_sources_error is None
    assert service.last_runtime_refresh is None
    assert service.last_runtime_error is None


def test_refresh_sources_success_records_timestamp_and_clears_error():
    service, _server = _started_service()
    service.last_sources_error = "sessions: stale error"

    service.refresh_sources_from_server()

    assert service.last_sources_refresh is not None
    assert service.last_sources_error is None


def test_refresh_sources_failure_sets_sources_error():
    service, server = _started_service()
    server.fail_sessions = True

    assert service.refresh_sources_from_server() is False
    assert service.last_sources_error == "sessions: socket closed"
    assert service.last_sources_refresh is None
    # The runtime slot is untouched by a sources failure.
    assert service.last_runtime_error is None


def test_refresh_runtime_success_records_timestamp_and_clears_error():
    service, _server = _started_service()
    service.last_runtime_error = "mode: stale error"

    service.refresh_runtime_state_from_server()

    assert service.last_runtime_refresh is not None
    assert service.last_runtime_error is None


def test_refresh_runtime_mode_failure_sets_error_and_skips_timestamp():
    service, server = _started_service()
    server.fail_mode = True

    service.refresh_runtime_state_from_server()

    assert service.last_runtime_error == "mode: mode unavailable"
    assert service.last_runtime_refresh is None
    # The sources slot is untouched by a runtime failure.
    assert service.last_sources_error is None


def test_refresh_runtime_metrics_failure_sets_error():
    service, server = _started_service()
    server.fail_metrics = True

    service.refresh_runtime_state_from_server()

    assert service.last_runtime_error == "metrics: metrics unavailable"
    assert service.last_runtime_refresh is None


def test_refresh_error_clears_after_recovery():
    service, server = _started_service()
    server.fail_sessions = True
    service.refresh_sources_from_server()
    assert service.last_sources_error is not None

    server.fail_sessions = False
    service.refresh_sources_from_server()

    assert service.last_sources_error is None
    assert service.last_sources_refresh is not None


def test_sources_failure_survives_succeeding_runtime_polls():
    """Regression: a shared error slot let each succeeding runtime poll clear a
    persistent sources-only failure, so the warning flickered or never showed."""
    service, server = _started_service()
    server.fail_sessions = True

    service.refresh_sources_from_server()
    assert service.last_sources_error == "sessions: socket closed"

    # Runtime polls keep succeeding (they run 4x as often as sources polls).
    for _ in range(8):
        service.refresh_runtime_state_from_server()

    assert service.last_runtime_error is None
    assert service.last_runtime_refresh is not None
    # The sources failure still stands and keeps the warning up.
    assert service.last_sources_error == "sessions: socket closed"
    snapshot = service.snapshot()
    warning = refresh_health_warning(
        is_connected=snapshot.is_connected,
        last_sources_refresh=snapshot.last_sources_refresh,
        last_sources_error=snapshot.last_sources_error,
        last_runtime_refresh=snapshot.last_runtime_refresh,
        last_runtime_error=snapshot.last_runtime_error,
        now_monotonic=snapshot.last_runtime_refresh,
    )
    assert warning is not None
    assert "sessions: socket closed" in warning


def test_snapshot_exposes_refresh_health_fields():
    service, server = _started_service()
    service.refresh_sources_from_server()

    snapshot = service.snapshot()
    assert snapshot.last_sources_refresh == service.last_sources_refresh
    assert snapshot.last_sources_error is None
    assert snapshot.last_runtime_refresh is None
    assert snapshot.last_runtime_error is None

    server.fail_mode = True
    service.refresh_runtime_state_from_server()
    snapshot = service.snapshot()
    assert snapshot.last_runtime_error == "mode: mode unavailable"
    assert snapshot.last_sources_error is None


def test_stop_resets_refresh_health():
    service, _server = _started_service()
    service.refresh_sources_from_server()
    service.refresh_runtime_state_from_server()
    assert service.last_sources_refresh is not None
    assert service.last_runtime_refresh is not None

    service.stop()

    assert service.last_sources_refresh is None
    assert service.last_sources_error is None
    assert service.last_runtime_refresh is None
    assert service.last_runtime_error is None


# ---------------------------------------------------------------------------
# Warning policy (used by the Status panel draw)
# ---------------------------------------------------------------------------


def test_health_warning_none_when_disconnected():
    assert (
        refresh_health_warning(
            **_healthy_warning_kwargs(
                is_connected=False,
                last_sources_error="sessions: socket closed",
                last_runtime_error="mode: mode unavailable",
            )
        )
        is None
    )


def test_health_warning_reports_sources_error():
    warning = refresh_health_warning(
        **_healthy_warning_kwargs(last_sources_error="sessions: socket closed")
    )
    assert warning is not None
    assert "sessions: socket closed" in warning
    assert "Sources" in warning


def test_health_warning_reports_runtime_error():
    warning = refresh_health_warning(
        **_healthy_warning_kwargs(last_runtime_error="mode: mode unavailable")
    )
    assert warning is not None
    assert "mode: mode unavailable" in warning
    assert "Runtime" in warning


def test_health_warning_reports_stale_runtime_refresh():
    warning = refresh_health_warning(
        **_healthy_warning_kwargs(
            now_monotonic=100.0 + REFRESH_STALE_AFTER_S + 0.5,
            # Keep the sources poller fresh at that instant.
            last_sources_refresh=100.0 + REFRESH_STALE_AFTER_S,
        )
    )
    assert warning is not None
    assert "not responding" in warning
    assert "Runtime" in warning


def test_health_warning_reports_stale_sources_refresh():
    now = 100.0 + SOURCES_STALE_AFTER_S + 0.5
    warning = refresh_health_warning(
        **_healthy_warning_kwargs(
            now_monotonic=now,
            # Keep the runtime poller fresh at that instant.
            last_runtime_refresh=now - 0.1,
        )
    )
    assert warning is not None
    assert "not responding" in warning
    assert "Sources" in warning


def test_health_warning_none_when_fresh_or_not_yet_polled():
    assert refresh_health_warning(**_healthy_warning_kwargs()) is None
    # Never polled yet (just started): no warning until an error surfaces.
    assert (
        refresh_health_warning(
            **_healthy_warning_kwargs(
                last_sources_refresh=None,
                last_runtime_refresh=None,
                now_monotonic=100.0,
            )
        )
        is None
    )
