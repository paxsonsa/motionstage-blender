from __future__ import annotations

from test_service import FakeServer

from motionstage_blender.service import (
    ACTIVITY_STALE_AFTER_S,
    PUMP_STARTUP_GRACE_S,
    MotionStageService,
    refresh_health_warning,
)


class FlakyServer(FakeServer):
    """FakeServer whose metrics poll can be made to fail on demand.

    Metrics are the only remaining poll (everything else is event-driven), so
    it is the only endpoint that needs a failure switch here.
    """

    def __init__(self, name: str = "motionstage"):
        super().__init__(name=name)
        self.fail_metrics = False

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
        "last_event_time": 100.0,
        "last_metrics_refresh": 100.0,
        "last_metrics_error": None,
        "now_monotonic": 100.5,
    }
    kwargs.update(overrides)
    return kwargs


# ---------------------------------------------------------------------------
# Service-side tracking (event activity + metrics heartbeat)
# ---------------------------------------------------------------------------


def test_start_begins_with_no_health_state():
    service, _server = _started_service()
    assert service.last_event_time is None
    assert service.last_metrics_refresh is None
    assert service.last_metrics_error is None


def test_metrics_poll_success_records_timestamp_and_clears_error():
    service, _server = _started_service()
    service.last_metrics_error = "metrics: stale error"

    service.refresh_metrics_from_server()

    assert service.last_metrics_refresh is not None
    assert service.last_metrics_error is None


def test_metrics_poll_failure_sets_error_and_skips_timestamp():
    service, server = _started_service()
    server.fail_metrics = True

    assert service.refresh_metrics_from_server() is False

    assert service.last_metrics_error == "metrics: metrics unavailable"
    assert service.last_metrics_refresh is None
    # A metrics failure never touches the event-activity slot.
    assert service.last_event_time is None


def test_metrics_error_clears_after_recovery():
    service, server = _started_service()
    server.fail_metrics = True
    service.refresh_metrics_from_server()
    assert service.last_metrics_error is not None

    server.fail_metrics = False
    service.refresh_metrics_from_server()

    assert service.last_metrics_error is None
    assert service.last_metrics_refresh is not None


def test_applying_events_records_event_activity():
    service, _server = _started_service()
    service.capture_mode_event({"type": "mode_changed", "mode": "live"})

    result = service.apply_pending_server_events()

    assert result.applied_events == 1
    assert service.last_event_time is not None


def test_empty_drain_does_not_record_event_activity():
    service, _server = _started_service()

    result = service.apply_pending_server_events()

    assert result.applied_events == 0
    assert service.last_event_time is None


def test_snapshot_exposes_health_fields():
    service, server = _started_service()
    service.refresh_metrics_from_server()

    snapshot = service.snapshot()
    assert snapshot.last_metrics_refresh == service.last_metrics_refresh
    assert snapshot.last_metrics_error is None
    assert snapshot.last_event_time is None

    server.fail_metrics = True
    service.refresh_metrics_from_server()
    service.capture_mode_event({"type": "mode_changed", "mode": "live"})
    service.apply_pending_server_events()

    snapshot = service.snapshot()
    assert snapshot.last_metrics_error == "metrics: metrics unavailable"
    assert snapshot.last_event_time == service.last_event_time


def test_stop_resets_health_state():
    service, _server = _started_service()
    service.refresh_metrics_from_server()
    service.capture_mode_event({"type": "mode_changed", "mode": "live"})
    service.apply_pending_server_events()
    assert service.last_metrics_refresh is not None
    assert service.last_event_time is not None

    service.stop()

    assert service.last_event_time is None
    assert service.last_metrics_refresh is None
    assert service.last_metrics_error is None


# ---------------------------------------------------------------------------
# Warning policy (used by the Status panel draw)
# ---------------------------------------------------------------------------


def test_health_warning_none_when_disconnected():
    assert (
        refresh_health_warning(
            **_healthy_warning_kwargs(
                is_connected=False,
                last_metrics_error="metrics: metrics unavailable",
                last_event_time=None,
                last_metrics_refresh=None,
            )
        )
        is None
    )


def test_health_warning_reports_standing_metrics_error():
    warning = refresh_health_warning(
        **_healthy_warning_kwargs(last_metrics_error="metrics: metrics unavailable")
    )
    assert warning is not None
    assert "metrics: metrics unavailable" in warning


def test_health_warning_none_with_no_events_but_healthy_metrics_poll():
    """Key event-driven semantics: a quiet event plane is NOT unhealthy.

    Events only fire when server state changes; as long as the 1 Hz metrics
    poll keeps succeeding the connection is considered alive even if no event
    was ever drained."""
    assert (
        refresh_health_warning(
            **_healthy_warning_kwargs(
                last_event_time=None,
                last_metrics_refresh=100.0,
                now_monotonic=100.0 + ACTIVITY_STALE_AFTER_S - 0.1,
            )
        )
        is None
    )


def test_health_warning_none_with_recent_events_but_no_metrics_poll_yet():
    assert (
        refresh_health_warning(
            **_healthy_warning_kwargs(
                last_event_time=100.0,
                last_metrics_refresh=None,
            )
        )
        is None
    )


def test_health_warning_uses_most_recent_activity():
    # Metrics poll is stale but a fresh event keeps the connection healthy.
    now = 100.0 + ACTIVITY_STALE_AFTER_S + 5.0
    assert (
        refresh_health_warning(
            **_healthy_warning_kwargs(
                last_metrics_refresh=100.0,
                last_event_time=now - 0.5,
                now_monotonic=now,
            )
        )
        is None
    )


def test_health_warning_reports_stale_activity():
    now = 100.0 + ACTIVITY_STALE_AFTER_S + 0.5
    warning = refresh_health_warning(
        **_healthy_warning_kwargs(
            last_event_time=99.0,
            last_metrics_refresh=100.0,
            now_monotonic=now,
        )
    )
    assert warning is not None
    assert "not responding" in warning


def test_health_warning_none_when_fresh_or_not_yet_active():
    assert refresh_health_warning(**_healthy_warning_kwargs()) is None
    # Nothing drained or polled yet (just started): no warning until a
    # metrics error surfaces.
    assert (
        refresh_health_warning(
            **_healthy_warning_kwargs(
                last_event_time=None,
                last_metrics_refresh=None,
                now_monotonic=100.0,
            )
        )
        is None
    )


# ---------------------------------------------------------------------------
# Frozen / dead event-pump detection (finding 4)
# ---------------------------------------------------------------------------


class DeadPumpServer(FakeServer):
    """FakeServer whose SDK drain thread reports itself dead (is_alive False)."""

    class _DeadThread:
        def is_alive(self) -> bool:
            return False

    def __init__(self, name: str = "motionstage"):
        super().__init__(name=name)
        self._event_thread = self._DeadThread()


def test_health_warning_fires_when_pump_thread_dead():
    """A dead drain thread trips the warning even though metrics still poll —
    the metrics poll runs on the main thread and cannot detect a frozen pump."""
    warning = refresh_health_warning(**_healthy_warning_kwargs(pump_alive=False))
    assert warning is not None
    assert "pump" in warning.lower()


def test_health_warning_fires_when_no_events_since_connect():
    """Startup guard: the pump emits an initial snapshot on connect, so if no
    event has EVER arrived long after connecting the pump is presumed frozen,
    regardless of a healthy metrics poll."""
    warning = refresh_health_warning(
        is_connected=True,
        last_event_time=None,
        last_metrics_refresh=200.0,
        last_metrics_error=None,
        now_monotonic=200.0,
        connected_since=200.0 - (PUMP_STARTUP_GRACE_S + 1.0),
    )
    assert warning is not None
    assert "event" in warning.lower()


def test_health_warning_quiet_during_pump_startup_grace():
    # Freshly connected, within the startup grace: no warning yet.
    warning = refresh_health_warning(
        is_connected=True,
        last_event_time=None,
        last_metrics_refresh=100.0,
        last_metrics_error=None,
        now_monotonic=100.0,
        connected_since=100.0 - 1.0,
    )
    assert warning is None


def test_pump_liveness_uses_event_thread_is_alive_and_reaches_snapshot():
    server = DeadPumpServer()
    service = MotionStageService(server_factory=lambda **kwargs: server)
    service.start(server_name="unit", scene_name="shot")

    assert service.pump_liveness() is False
    snapshot = service.snapshot()
    assert snapshot.pump_alive is False
    assert snapshot.connected_since is not None


def test_pump_liveness_is_none_when_sdk_exposes_no_signal():
    service, _server = _started_service()
    # The plain FakeServer exposes neither a health probe nor a drain thread.
    assert service.pump_liveness() is None
    assert service.snapshot().pump_alive is None
