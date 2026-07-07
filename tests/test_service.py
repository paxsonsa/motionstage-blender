from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import time
from uuid import UUID

import pytest

from motionstage_blender.delegate import MotionStageDelegate
from motionstage_blender.models import RunMode
from motionstage_blender.service import (
    DefaultMappingTarget,
    MotionStageService,
    build_keyframe_plan,
)


class FakeRecording:
    def __init__(self) -> None:
        self.is_recording = False
        self.active_path: str | None = None

    def start_recording(self, path: str) -> None:
        self.is_recording = True
        self.active_path = path

    def stop_recording(self) -> None:
        self.is_recording = False
        self.active_path = None


class FakeServer:
    def __init__(self, name: str = "motionstage"):
        self.name = name
        self.recording = FakeRecording()
        self.started = False
        self.delegate = None
        self._mode = "idle"
        self._allowlist: list[UUID] = []
        self._sessions: list[dict[str, object]] = []
        self._metrics = (0, 0, 0, 0, 0, 0, 0)
        self.created_requests: list[dict[str, object]] = []
        self.removed_ids: list[str] = []
        self.reset_scene_calls: list[str | None] = []
        self.commit_scene_calls: list[str | None] = []
        self.commit_object_calls: list[tuple[str, str | None]] = []
        self._video_peer_count = 0

    def bind_delegate(self, delegate):
        self.delegate = delegate

    def start(self) -> str:
        self.started = True
        return "127.0.0.1:7788"

    def stop(self) -> None:
        self.started = False

    def upsert_scene(self, scene_spec: dict[str, object]) -> str:
        return str(scene_spec.get("id") or "00000000-0000-0000-0000-000000000001")

    def set_active_scene(self, _scene_id: str) -> None:
        return None

    def set_mode(self, mode: str) -> str:
        self._mode = mode
        return mode

    def mode(self) -> str:
        return self._mode

    def set_mode_control_allowlist(self, device_ids: list[UUID]) -> None:
        self._allowlist = list(device_ids)

    def mode_control_allowlist(self) -> list[UUID]:
        return list(self._allowlist)

    def sessions(self):
        return list(self._sessions)

    def metrics(self):
        return self._metrics

    def create_mapping(self, request: dict[str, object]) -> str:
        self.created_requests.append(request)
        return "00000000-0000-0000-0000-000000000123"

    def remove_mapping(self, mapping_id: str) -> None:
        self.removed_ids.append(str(mapping_id))

    def runtime_attribute_values(self):
        return []

    def reset_scene_to_baseline(self, scene_id: str | None = None) -> int:
        self.reset_scene_calls.append(scene_id)
        return 7

    def commit_scene_baseline(self, scene_id: str | None = None) -> int:
        self.commit_scene_calls.append(scene_id)
        return 11

    def commit_object_baseline(self, object_id: str, scene_id: str | None = None) -> int:
        self.commit_object_calls.append((str(object_id), scene_id))
        return 3

    def video_peer_count(self) -> int:
        return int(self._video_peer_count)


class FakeServerWithDiscoveryArgs(FakeServer):
    def __init__(
        self,
        name: str = "motionstage",
        discoverable: bool = False,
        bind_addr: str | None = None,
    ):
        super().__init__(name=name)
        self.discoverable = discoverable
        self.bind_addr = bind_addr


class IncrementingClock:
    def __init__(self, initial: int = 1_000_000_000):
        self.value = initial

    def __call__(self) -> int:
        self.value += 100_000_000
        return self.value


def _service(tmp_path: Path) -> MotionStageService:
    clock = IncrementingClock()
    service = MotionStageService(
        server_factory=lambda **kwargs: FakeServer(**kwargs),
        now_ns=clock,
        now_iso=lambda: "2026-02-28T00:00:00+00:00",
        source_device_factory=lambda: UUID("00000000-0000-0000-0000-000000000999"),
    )
    delegate = MotionStageDelegate(service)
    service.attach_delegate(delegate)
    service.start(server_name="unit", scene_name="shot")
    service.sync_scene(
        {
            "id": "00000000-0000-0000-0000-000000000001",
            "name": "shot",
            "objects": [],
        }
    )
    return service


def test_service_lifecycle_and_mode_transitions(tmp_path: Path):
    service = _service(tmp_path)
    assert service.mode == RunMode.STOPPED
    assert service.data_flow == "idle"
    assert service.recording_state == "inactive"

    service.set_data_flow(True)
    assert service.mode == RunMode.LIVE
    assert service.data_flow == "live"
    assert service.server.mode() == "live"

    service.start_recording("/tmp/take.cmtrk")
    assert service.mode == RunMode.RECORDING
    assert service.recording_state == "recording"
    assert service.data_flow == "live"
    assert service.server.recording.is_recording

    service.stop_recording()
    assert service.mode == RunMode.LIVE
    assert service.recording_state == "inactive"

    service.set_data_flow(False)
    assert service.mode == RunMode.STOPPED
    assert service.data_flow == "idle"
    assert service.server.mode() == "idle"

    service.stop()
    assert service.server is None
    assert service.data_flow == "idle"


def test_start_recording_requires_live_data_flow(tmp_path: Path):
    """Record is the second mode axis: it must NOT auto-enable data flow."""
    service = _service(tmp_path)
    assert service.data_flow == "idle"

    with pytest.raises(RuntimeError, match="data flow must be live"):
        service.start_recording("/tmp/take.cmtrk")
    assert not service.server.recording.is_recording
    assert service.mode == RunMode.STOPPED


def test_data_flow_idle_stops_active_recording(tmp_path: Path):
    service = _service(tmp_path)
    service.set_data_flow(True)
    service.start_recording("/tmp/take.cmtrk")
    assert service.server.recording.is_recording

    service.set_data_flow(False)

    assert not service.server.recording.is_recording
    assert service.recording_state == "inactive"
    assert service.mode == RunMode.STOPPED


def test_set_data_flow_prefers_sdk_two_axis_setter_when_present(tmp_path: Path):
    class TwoAxisServer(FakeServer):
        def __init__(self, name: str = "motionstage"):
            super().__init__(name=name)
            self.data_flow_calls: list[str] = []

        def set_data_flow(self, state: str) -> None:
            self.data_flow_calls.append(state)

    server = TwoAxisServer()
    service = MotionStageService(server_factory=lambda **kwargs: server)
    service.start(server_name="unit", scene_name="shot")

    service.set_data_flow(True)
    service.set_data_flow(False)

    assert server.data_flow_calls == ["live", "idle"]
    # The legacy set_mode fallback was not used.
    assert server.mode() == "idle"


def test_legacy_mode_wrappers_drive_the_data_flow_axis(tmp_path: Path):
    service = _service(tmp_path)

    service.set_live_mode()
    assert service.data_flow == "live"
    assert service.mode == RunMode.LIVE

    service.set_stopped_mode()
    assert service.data_flow == "idle"
    assert service.mode == RunMode.STOPPED


def test_mode_allowlist_roundtrip(tmp_path: Path):
    service = _service(tmp_path)
    allow = ["00000000-0000-0000-0000-000000000111"]
    service.set_mode_control_allowlist(allow)
    assert service.mode_control_allowlist() == allow


def test_service_start_passes_discovery_kwargs_when_supported():
    service = MotionStageService(server_factory=lambda **kwargs: FakeServerWithDiscoveryArgs(**kwargs))
    endpoint = service.start(server_name="unit")

    assert endpoint == "127.0.0.1:7788"
    assert isinstance(service.server, FakeServerWithDiscoveryArgs)
    assert service.server.discoverable is True
    assert service.server.bind_addr == "0.0.0.0:0"


def test_service_mapping_crud(tmp_path: Path):
    service = _service(tmp_path)
    source_device = "00000000-0000-0000-0000-000000000111"

    mapping = service.add_mapping(
        source_output="demo.position",
        source_device=source_device,
        target_object_id="00000000-0000-0000-0000-000000000222",
        target_object_name="Camera",
        target_attribute="position",
        component_mask=(0, 1, 2),
    )
    assert mapping.mapping_id in service.mappings
    assert mapping.source_output == f"{source_device}.demo.position"
    assert service.server.created_requests
    assert "target_object_id" in service.server.created_requests[0]
    assert service.server.created_requests[0]["source_output"] == f"{source_device}.demo.position"

    service.remove_mapping(mapping.mapping_id)
    assert mapping.mapping_id not in service.mappings
    assert service.server.removed_ids


def test_baseline_actions_forward_to_server(tmp_path: Path):
    service = _service(tmp_path)
    scene_id = service.scene_id
    object_id = "00000000-0000-0000-0000-000000000333"

    reset_count = service.reset_scene_baseline()
    scene_commit_count = service.commit_scene_baseline()
    object_commit_count = service.commit_object_baseline(object_id)

    assert reset_count == 7
    assert scene_commit_count == 11
    assert object_commit_count == 3
    assert service.server.reset_scene_calls == [scene_id]
    assert service.server.commit_scene_calls == [scene_id]
    assert service.server.commit_object_calls == [(object_id, scene_id)]


def test_mapping_assignment_does_not_populate_advertised_catalog(tmp_path: Path):
    service = _service(tmp_path)
    source_device = "00000000-0000-0000-0000-000000000111"

    service.add_mapping(
        source_output="demo.position",
        source_device=source_device,
        target_object_id="00000000-0000-0000-0000-000000000222",
        target_object_name="Camera",
        target_attribute="position",
        component_mask=(0, 1, 2),
    )

    assert service.client_items() == []
    assert service.source_output_items() == []


def test_run_save_and_load_roundtrip(tmp_path: Path):
    service = _service(tmp_path)
    service.add_mapping(
        source_output="demo.position",
        source_device="00000000-0000-0000-0000-000000000111",
        target_object_id="00000000-0000-0000-0000-000000000222",
        target_object_name="Camera",
        target_attribute="position",
    )
    service.mode = RunMode.RECORDING
    service.capture_attribute_batch(
        [
            {
                "object_id": "00000000-0000-0000-0000-000000000222",
                "object": "Camera",
                "attribute": "position",
                "value": [1.0, 2.0, 3.0],
            }
        ]
    )

    run_path = tmp_path / "take_a.msrun.json"
    saved = service.save_run(path=run_path, name="take_a", metadata={"source": "test"})

    assert saved.name == "take_a"
    assert run_path.exists()

    loaded = service.load_run(run_path)
    assert loaded.name == "take_a"
    assert len(loaded.samples) == 1
    assert loaded.samples[0].object_name == "Camera"
    assert loaded.samples[0].object_id == "00000000-0000-0000-0000-000000000222"
    assert loaded.mappings[0].target_object_id == "00000000-0000-0000-0000-000000000222"


def test_live_mode_attribute_batch_is_ephemeral_not_persisted():
    service = MotionStageService(server_factory=lambda **kwargs: FakeServer(**kwargs))
    service.mode = RunMode.LIVE
    captured = service.capture_attribute_batch(
        [
            {
                "object_id": "00000000-0000-0000-0000-000000000222",
                "object": "Camera",
                "attribute": "position",
                "value": [1.0, 2.0, 3.0],
            }
        ]
    )
    assert len(captured) == 1
    assert len(service.samples) == 0
    drained = service.drain_pending_samples(limit=16)
    assert len(drained) == 1


def test_video_snapshot_status_transitions(tmp_path: Path):
    service = _service(tmp_path)
    assert service.server is not None

    snapshot = service.snapshot()
    assert snapshot.video_status == "unavailable"
    assert snapshot.video_last_frame_age_ms is None

    service._video_streaming = True  # noqa: SLF001 - deliberate test setup
    service._video_capture = object()  # noqa: SLF001 - deliberate test setup
    snapshot = service.snapshot()
    assert snapshot.video_status == "configured"

    service.server._video_peer_count = 1
    service._last_video_push_ns = time.time_ns()  # noqa: SLF001 - deliberate test setup
    snapshot = service.snapshot()
    assert snapshot.video_status == "streaming"
    assert snapshot.video_peer_count == 1


def test_build_keyframe_plan_uses_relative_time_offsets():
    samples = [
        service_sample(1_000_000_000, [0.0, 0.0, 0.0]),
        service_sample(1_500_000_000, [1.0, 0.0, 0.0]),
        service_sample(2_000_000_000, [2.0, 0.0, 0.0]),
    ]

    points = build_keyframe_plan(samples=samples, fps=24, start_frame=10)
    assert [point.frame for point in points] == [10, 22, 34]


def _ipad_session_row() -> dict[str, object]:
    return {
        "device_id": "ipad-9",
        "device_name": "iPad 9",
        "advertised_attributes": ["demo.position"],
        "state": "Active",
        "session_id": "00000000-0000-0000-0000-000000000001",
    }


def test_client_event_is_enqueued_and_applied_on_main_thread_drain():
    """Delegate callbacks (background thread) only enqueue; the catalog is
    mutated exclusively when the main-thread timer drains the queues."""
    server = FakeServer()
    server._sessions = [_ipad_session_row()]
    service = MotionStageService(server_factory=lambda **kwargs: server)
    service.start(server_name="unit", scene_name="shot")
    revision_before = service.source_catalog_revision()

    # Background-thread side: enqueue only, no state mutation yet.
    service.capture_client_event(
        {"kind": "upsert", "device_id": "ipad-9", "device_name": "iPad 9", "state": "Active"}
    )
    assert service.client_items() == []
    assert service.source_catalog_revision() == revision_before

    # Main-thread side: the drain applies the event.
    result = service.apply_pending_server_events()
    assert result.applied_events == 1
    assert result.catalog_changed is True
    assert [item[0] for item in service.client_items()] == ["ipad-9"]
    # Advertised outputs are enriched from the server's client catalog
    # (join events carry identity only).
    assert [item[0] for item in service.source_output_items(client_id="ipad-9")] == [
        "ipad-9.demo.position"
    ]
    # The catalog revision was bumped so cached enum items rebuild.
    assert service.source_catalog_revision() > revision_before

    # A second drain with no queued events changes nothing.
    assert service.apply_pending_server_events().applied_events == 0


def test_client_event_with_inline_advertised_attributes_needs_no_lookup():
    server = FakeServer()
    service = MotionStageService(server_factory=lambda **kwargs: server)
    service.start(server_name="unit", scene_name="shot")

    service.capture_client_event(
        {
            "kind": "upsert",
            "device_id": "ipad-9",
            "device_name": "iPad 9",
            "advertised_attributes": ["demo.position"],
        }
    )
    result = service.apply_pending_server_events()

    assert result.catalog_changed is True
    assert [item[0] for item in service.source_output_items()] == ["ipad-9.demo.position"]


def test_source_output_items_use_human_readable_labels():
    server = FakeServer()
    server._sessions = [_ipad_session_row()]
    service = MotionStageService(server_factory=lambda **kwargs: server)
    service.start(server_name="unit", scene_name="shot")
    service.capture_client_event({"kind": "upsert", "device_id": "ipad-9", "device_name": "iPad 9"})
    assert service.apply_pending_server_events().catalog_changed is True

    output_id, output_label, output_desc = service.source_output_items(client_id="ipad-9")[0]
    assert output_id == "ipad-9.demo.position"
    assert output_label == "iPad 9.demo.position"
    assert "(ipad-9)" in output_desc


def test_manual_resync_sources_rebuilds_catalog_from_sessions():
    """resync_sources_from_server is the manual "Refresh Clients" recovery
    path; the catalog is otherwise event-driven (no periodic sessions poll)."""
    server = FakeServer()
    server._sessions = [_ipad_session_row()]
    service = MotionStageService(server_factory=lambda **kwargs: server)
    service.start(server_name="unit", scene_name="shot")

    assert service.resync_sources_from_server() is True
    assert [item[0] for item in service.client_items()] == ["ipad-9"]
    assert [item[0] for item in service.source_output_items()] == ["ipad-9.demo.position"]

    # Unchanged catalog: no-op.
    assert service.resync_sources_from_server() is False


def test_client_removed_event_clears_mapping_source_for_disconnected_client(tmp_path: Path):
    server = FakeServer()
    server._sessions = [_ipad_session_row()]
    service = MotionStageService(server_factory=lambda **kwargs: server)
    service.start(server_name="unit", scene_name="shot")
    service.sync_scene(
        {
            "id": "00000000-0000-0000-0000-000000000001",
            "name": "shot",
            "objects": [],
        }
    )
    service.capture_client_event({"kind": "upsert", "device_id": "ipad-9", "device_name": "iPad 9"})
    assert service.apply_pending_server_events().catalog_changed is True

    mapping = service.add_mapping(
        source_output="demo.position",
        source_device="ipad-9",
        target_object_id="00000000-0000-0000-0000-000000000222",
        target_object_name="Camera",
        target_attribute="position",
        component_mask=(0, 1, 2),
    )
    assert mapping.source_output == "ipad-9.demo.position"

    server._sessions = []
    service.capture_client_event(
        {"kind": "removed", "device_id": "ipad-9", "device_name": "iPad 9", "reason": "idle timeout"}
    )
    result = service.apply_pending_server_events()

    assert result.catalog_changed is True
    assert service.client_items() == []
    updated = service.mappings[mapping.mapping_id]
    assert updated.source_output == ""
    assert updated.source_device is None
    assert updated.remote_mapping_id is None
    assert service.server.removed_ids


def test_mode_events_drive_the_two_axis_state():
    server = FakeServer()
    service = MotionStageService(server_factory=lambda **kwargs: server)
    service.start(server_name="unit", scene_name="shot")
    assert service.mode == RunMode.STOPPED

    service.capture_mode_event(
        {"type": "mode_changed", "mode": "live", "data_flow": "live", "recording": "inactive"}
    )
    result = service.apply_pending_server_events()
    assert result.mode_changed is True
    assert service.data_flow == "live"
    assert service.recording_state == "inactive"
    assert service.mode == RunMode.LIVE

    # Same axes again: applied but no change reported.
    service.capture_mode_event(
        {"type": "mode_changed", "mode": "live", "data_flow": "live", "recording": "inactive"}
    )
    assert service.apply_pending_server_events().mode_changed is False

    service.capture_mode_event(
        {"type": "mode_changed", "mode": "recording", "data_flow": "live", "recording": "recording"}
    )
    assert service.apply_pending_server_events().mode_changed is True
    assert service.recording_state == "recording"
    assert service.mode == RunMode.RECORDING

    # Playback is a recording-axis state; it rides as LIVE for RunMode.
    service.capture_mode_event(
        {"type": "mode_changed", "mode": "playback", "data_flow": "live", "recording": "playback"}
    )
    assert service.apply_pending_server_events().mode_changed is True
    assert service.recording_state == "playback"
    assert service.mode == RunMode.LIVE

    service.capture_mode_event(
        {"type": "mode_changed", "mode": "idle", "data_flow": "idle", "recording": "inactive"}
    )
    assert service.apply_pending_server_events().mode_changed is True
    assert service.data_flow == "idle"
    assert service.mode == RunMode.STOPPED


def test_legacy_mode_only_event_maps_onto_the_axes():
    """The SDK pump's initial synthetic event carries only the composite
    "mode" string; it must still land on both axes."""
    server = FakeServer()
    service = MotionStageService(server_factory=lambda **kwargs: server)
    service.start(server_name="unit", scene_name="shot")

    service.capture_mode_event({"type": "mode_changed", "mode": "recording", "initial": True})
    assert service.apply_pending_server_events().mode_changed is True
    assert service.data_flow == "live"
    assert service.recording_state == "recording"
    assert service.mode == RunMode.RECORDING


def test_attribute_batch_does_not_discover_source_outputs():
    service = MotionStageService(server_factory=lambda **kwargs: FakeServer(**kwargs))
    service.capture_attribute_batch(
        [
            {
                "device_id": "phone-1",
                "source_output": "imu.position",
                "object": "Camera",
                "attribute": "position",
                "value": [0.0, 0.0, 0.0],
            }
        ]
    )
    assert service.source_output_items() == []


def test_sdk_path_candidates_include_bundled_vendor_site_packages(tmp_path: Path, monkeypatch):
    service = MotionStageService(server_factory=lambda **kwargs: FakeServer(**kwargs))
    bundled_site_packages = tmp_path / "vendor" / "site-packages"
    bundled_site_packages.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(service, "_addon_root", lambda: tmp_path)
    candidates = service._sdk_path_candidates(None)

    assert str(bundled_site_packages) in candidates


def test_sdk_path_candidates_prioritize_explicit_then_bundled_then_env(tmp_path: Path, monkeypatch):
    explicit = tmp_path / "explicit-sdk"
    bundled_site_packages = tmp_path / "vendor" / "site-packages"
    env_sdk = tmp_path / "env-sdk"
    env_cinemotion = tmp_path / "cinemotion-sdk"

    explicit.mkdir(parents=True, exist_ok=True)
    bundled_site_packages.mkdir(parents=True, exist_ok=True)
    env_sdk.mkdir(parents=True, exist_ok=True)
    env_cinemotion.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("MOTIONSTAGE_SDK_PATH", str(env_sdk))
    monkeypatch.setenv("CINEMOTION_PYTHON_PATH", str(env_cinemotion))

    service = MotionStageService(server_factory=lambda **kwargs: FakeServer(**kwargs))
    monkeypatch.setattr(service, "_addon_root", lambda: tmp_path)
    candidates = service._sdk_path_candidates(str(explicit))

    assert candidates[:4] == [
        str(explicit),
        str(bundled_site_packages),
        str(env_sdk),
        str(env_cinemotion),
    ]


def test_unassigned_mapping_can_be_bound_and_unbound_later(tmp_path: Path):
    service = _service(tmp_path)

    mapping = service.add_mapping(
        source_output="",
        source_device=None,
        target_object_id="00000000-0000-0000-0000-000000000222",
        target_object_name="Camera",
        target_attribute="position",
        component_mask=(0, 1, 2),
    )
    assert mapping.source_output == ""
    assert mapping.remote_mapping_id is None
    assert len(service.server.created_requests) == 0

    source_device = "00000000-0000-0000-0000-000000000111"
    assigned = service.set_mapping_source(mapping.mapping_id, "ipad.position", source_device)
    assert assigned.source_output == f"{source_device}.ipad.position"
    assert assigned.source_device == source_device
    assert assigned.remote_mapping_id == "00000000-0000-0000-0000-000000000123"
    assert len(service.server.created_requests) == 1
    assert str(service.server.created_requests[0]["source_device"]) == source_device

    cleared = service.set_mapping_source(mapping.mapping_id, "", None)
    assert cleared.source_output == ""
    assert cleared.source_device is None
    assert cleared.remote_mapping_id is None
    assert service.server.removed_ids


def _service_with_advertising_device(
    tmp_path: Path,
    sessions: list[dict[str, object]],
) -> MotionStageService:
    service = _service(tmp_path)
    service.server._sessions = sessions
    # Catalog is event-driven: feed one upsert per session through the queue
    # (advertised outputs are enriched from server.sessions()).
    for session in sessions:
        service.capture_client_event(
            {
                "kind": "upsert",
                "device_id": session["device_id"],
                "device_name": session.get("device_name") or session["device_id"],
            }
        )
    service.apply_pending_server_events()
    return service


_CAMERA_TARGET = DefaultMappingTarget(
    object_id="00000000-0000-0000-0000-0000000000aa",
    object_name="Camera",
)


def test_default_mappings_registry_returns_camera_attributes():
    service = MotionStageService(server_factory=lambda **kwargs: FakeServer(**kwargs))
    assert service.default_mappings_for_object_type("CAMERA") == (
        "position",
        "rotation_quaternion",
    )
    # Case-insensitive lookup.
    assert service.default_mappings_for_object_type("camera") == (
        "position",
        "rotation_quaternion",
    )
    # Unknown types fall back to a sensible generic default.
    assert service.default_mappings_for_object_type("EMPTY") == (
        "position",
        "rotation_quaternion",
    )


def test_create_default_mappings_wires_position_and_rotation(tmp_path: Path):
    service = _service_with_advertising_device(
        tmp_path,
        [
            {
                "device_id": "ipad-9",
                "device_name": "iPad 9",
                "advertised_attributes": ["motion.position", "motion.rotation"],
                "state": "Active",
            }
        ],
    )

    result = service.create_default_mappings(
        targets=[_CAMERA_TARGET],
        object_type="CAMERA",
    )

    assert result.resolution_error is None
    created = {mapping.target_attribute: mapping for mapping in result.created}
    assert set(created) == {"position", "rotation_quaternion"}
    assert created["position"].source_output == "ipad-9.motion.position"
    assert created["rotation_quaternion"].source_output == "ipad-9.motion.rotation"
    for mapping in result.created:
        assert mapping.source_device == "ipad-9"
        assert mapping.remote_mapping_id is not None
        assert mapping.mapping_id in service.mappings


def test_create_default_mappings_reports_when_no_source_resolvable(tmp_path: Path):
    # No devices advertising at all.
    service = _service(tmp_path)

    result = service.create_default_mappings(
        targets=[_CAMERA_TARGET],
        object_type="CAMERA",
    )

    assert result.created == []
    assert result.resolution_error is not None
    assert service.mappings == {}
    assert service.server.created_requests == []


def test_create_default_mappings_bails_when_multiple_devices_and_no_selection(tmp_path: Path):
    service = _service_with_advertising_device(
        tmp_path,
        [
            {
                "device_id": "ipad-9",
                "device_name": "iPad 9",
                "advertised_attributes": ["motion.position", "motion.rotation"],
                "state": "Active",
            },
            {
                "device_id": "ipad-10",
                "device_name": "iPad 10",
                "advertised_attributes": ["motion.position", "motion.rotation"],
                "state": "Active",
            },
        ],
    )

    # Ambiguous: two advertising devices and no client selected -> bail cleanly.
    result = service.create_default_mappings(
        targets=[_CAMERA_TARGET],
        object_type="CAMERA",
    )
    assert result.created == []
    assert result.resolution_error is not None
    assert service.mappings == {}

    # Selecting a client disambiguates.
    selected = service.create_default_mappings(
        targets=[_CAMERA_TARGET],
        object_type="CAMERA",
        client_id="ipad-10",
    )
    assert selected.resolution_error is None
    assert {m.source_device for m in selected.created} == {"ipad-10"}


def test_create_default_mappings_does_not_duplicate_existing(tmp_path: Path):
    service = _service_with_advertising_device(
        tmp_path,
        [
            {
                "device_id": "ipad-9",
                "device_name": "iPad 9",
                "advertised_attributes": ["motion.position", "motion.rotation"],
                "state": "Active",
            }
        ],
    )

    # Pre-existing position mapping for the same object (even via the manual flow).
    service.add_mapping(
        source_output="motion.position",
        source_device="ipad-9",
        target_object_id=_CAMERA_TARGET.object_id,
        target_object_name=_CAMERA_TARGET.object_name,
        target_attribute="position",
        component_mask=(),
    )

    result = service.create_default_mappings(
        targets=[_CAMERA_TARGET],
        object_type="CAMERA",
    )

    # position is skipped (already exists); only rotation_quaternion is created.
    assert [m.target_attribute for m in result.created] == ["rotation_quaternion"]
    assert "Camera.position" in result.skipped_existing
    position_mappings = [
        m for m in service.mappings.values() if m.target_attribute == "position"
    ]
    assert len(position_mappings) == 1


# ---------------------------------------------------------------------------
# Mapping / recording / snapshot event application (main-thread drain)
# ---------------------------------------------------------------------------


def _mapping_with_remote(service: MotionStageService):
    mapping = service.add_mapping(
        source_output="demo.position",
        source_device="00000000-0000-0000-0000-000000000111",
        target_object_id="00000000-0000-0000-0000-000000000222",
        target_object_name="Camera",
        target_attribute="position",
        component_mask=(0, 1, 2),
    )
    assert mapping.remote_mapping_id == "00000000-0000-0000-0000-000000000123"
    return mapping


def test_remote_mapping_removed_event_unbinds_row_and_sets_sync_error(tmp_path: Path):
    service = _service(tmp_path)
    mapping = _mapping_with_remote(service)

    service.capture_mapping_event(
        {"type": "mapping_removed", "kind": "removed", "mapping_id": mapping.remote_mapping_id}
    )
    result = service.apply_pending_server_events()

    assert result.mappings_changed is True
    updated = service.mappings[mapping.mapping_id]
    # Intent survives; only the dead remote registration is cleared.
    assert updated.remote_mapping_id is None
    assert updated.source_output == mapping.source_output
    assert "removed on server" in service.mapping_sync_errors[mapping.mapping_id]


def test_remote_mapping_released_event_unbinds_row_with_reason(tmp_path: Path):
    service = _service(tmp_path)
    mapping = _mapping_with_remote(service)

    service.capture_mapping_event(
        {
            "type": "mapping_released",
            "kind": "released",
            "mapping_id": mapping.remote_mapping_id,
            "reason": "source disconnected",
        }
    )
    result = service.apply_pending_server_events()

    assert result.mappings_changed is True
    assert service.mappings[mapping.mapping_id].remote_mapping_id is None
    assert "source disconnected" in service.mapping_sync_errors[mapping.mapping_id]


def test_remote_mapping_created_event_adopts_matching_unbound_mapping(tmp_path: Path):
    service = _service(tmp_path)
    mapping = _mapping_with_remote(service)
    # Simulate a lost registration (e.g. a released event already applied).
    service.capture_mapping_event(
        {"type": "mapping_removed", "kind": "removed", "mapping_id": mapping.remote_mapping_id}
    )
    service.apply_pending_server_events()
    assert service.mappings[mapping.mapping_id].remote_mapping_id is None

    # Another operator surface re-registers the same intent on the server.
    service.capture_mapping_event(
        {
            "type": "mapping_created",
            "kind": "created",
            "mapping": {
                "mapping_id": "00000000-0000-0000-0000-000000000456",
                "source_device": "00000000-0000-0000-0000-000000000111",
                "source_output": "00000000-0000-0000-0000-000000000111.demo.position",
                "target_object": "00000000-0000-0000-0000-000000000222",
                "target_attribute": "position",
                "component_mask": [0, 1, 2],
                "lock": False,
            },
        }
    )
    result = service.apply_pending_server_events()

    assert result.mappings_changed is True
    updated = service.mappings[mapping.mapping_id]
    assert updated.remote_mapping_id == "00000000-0000-0000-0000-000000000456"
    assert mapping.mapping_id not in service.mapping_sync_errors


def test_mapping_created_event_for_own_registration_is_a_noop(tmp_path: Path):
    """The server echoes locally-created mappings back as events; a row that
    already holds that remote id must not change (or flap sync state)."""
    service = _service(tmp_path)
    mapping = _mapping_with_remote(service)

    service.capture_mapping_event(
        {
            "type": "mapping_created",
            "kind": "created",
            "mapping": {
                "mapping_id": mapping.remote_mapping_id,
                "source_device": "00000000-0000-0000-0000-000000000111",
                "source_output": mapping.source_output,
                "target_object": mapping.target_object_id,
                "target_attribute": mapping.target_attribute,
            },
        }
    )
    result = service.apply_pending_server_events()

    assert result.mappings_changed is False
    assert service.mappings[mapping.mapping_id].remote_mapping_id == mapping.remote_mapping_id


def test_recording_events_update_recording_status(tmp_path: Path):
    service = _service(tmp_path)
    assert service.recording_status == ""

    service.capture_recording_event(
        {"type": "recording_started", "kind": "recording_started", "take_id": "t-1"}
    )
    result = service.apply_pending_server_events()
    assert result.recording_changed is True
    assert service.recording_status == "Recording"
    assert service.snapshot().recording_status == "Recording"

    service.capture_recording_event(
        {"type": "recording_stopped", "kind": "recording_stopped", "take_id": "t-1", "frame_count": 42}
    )
    assert service.apply_pending_server_events().recording_changed is True
    assert "42" in service.recording_status

    service.capture_recording_event(
        {"type": "playback_changed", "kind": "playback_changed", "state": "playing", "take_id": "t-1"}
    )
    assert service.apply_pending_server_events().recording_changed is True
    assert service.recording_status == "Playback: playing"

    service.capture_recording_event(
        {"type": "playback_changed", "kind": "playback_changed", "state": "stopped", "take_id": "t-1"}
    )
    assert service.apply_pending_server_events().recording_changed is True
    assert service.recording_status == ""


def test_scene_snapshot_wholesale_initializes_catalog_mode_and_mappings(tmp_path: Path):
    service = _service(tmp_path)
    mapping = service.add_mapping(
        source_output="demo.position",
        source_device="ipad-9",
        target_object_id="00000000-0000-0000-0000-000000000222",
        target_object_name="Camera",
        target_attribute="position",
    )
    assert mapping.remote_mapping_id is not None
    service.server._sessions = [_ipad_session_row()]

    service.capture_scene_snapshot(
        {
            "seq": 7,
            "mode": "live",
            "data_flow": "live",
            "recording": "inactive",
            "scenes": [],
            # The registered device session plus the host (which must be
            # excluded from the client catalog).
            "sessions": [
                {
                    "session_id": "00000000-0000-0000-0000-00000000host",
                    "device_id": "00000000-0000-0000-0000-000000000h0d",
                    "device_name": "host",
                    "roles": ["scene_author"],
                    "is_host": True,
                },
                {
                    "session_id": "00000000-0000-0000-0000-000000000001",
                    "device_id": "ipad-9",
                    "device_name": "iPad 9",
                    "roles": ["motion_source"],
                    "is_host": False,
                },
            ],
            # The authoritative remote mapping set no longer contains the
            # local mapping's registration.
            "mappings": [],
            "takes": [],
            "playback": None,
        }
    )
    result = service.apply_pending_server_events()

    assert result.catalog_changed is True
    assert result.mode_changed is True
    assert result.mappings_changed is True
    assert [item[0] for item in service.client_items()] == ["ipad-9"]
    # Advertised outputs enriched from server.sessions() (snapshot session
    # rows carry identity only).
    assert [item[0] for item in service.source_output_items()] == ["ipad-9.demo.position"]
    assert service.data_flow == "live"
    assert service.mode == RunMode.LIVE
    assert service.mappings[mapping.mapping_id].remote_mapping_id is None
    assert mapping.mapping_id in service.mapping_sync_errors


def test_scene_snapshot_adopts_remote_mapping_matching_local_intent(tmp_path: Path):
    service = _service(tmp_path)
    mapping = service.add_mapping(
        source_output="demo.position",
        source_device="00000000-0000-0000-0000-000000000111",
        target_object_id="00000000-0000-0000-0000-000000000222",
        target_object_name="Camera",
        target_attribute="position",
    )
    # Simulate a rehydrated mapping: intent without a live registration.
    from dataclasses import replace as dc_replace

    service.mappings[mapping.mapping_id] = dc_replace(mapping, remote_mapping_id=None)
    service.mapping_sync_errors[mapping.mapping_id] = "stale"

    service.capture_scene_snapshot(
        {
            "seq": 9,
            "mode": "idle",
            "data_flow": "idle",
            "recording": "inactive",
            "scenes": [],
            # The mapping's source device is still connected, so its intent
            # survives the disconnected-client sweep.
            "sessions": [
                {
                    "session_id": "00000000-0000-0000-0000-000000000002",
                    "device_id": "00000000-0000-0000-0000-000000000111",
                    "device_name": "Tracker",
                    "roles": ["motion_source"],
                    "is_host": False,
                }
            ],
            "mappings": [
                {
                    "mapping_id": "00000000-0000-0000-0000-000000000789",
                    "source_device": "00000000-0000-0000-0000-000000000111",
                    "source_output": "00000000-0000-0000-0000-000000000111.demo.position",
                    "target_object": "00000000-0000-0000-0000-000000000222",
                    "target_attribute": "position",
                    "component_mask": None,
                    "lock": False,
                }
            ],
            "takes": [],
            "playback": None,
        }
    )
    result = service.apply_pending_server_events()

    assert result.mappings_changed is True
    updated = service.mappings[mapping.mapping_id]
    assert updated.remote_mapping_id == "00000000-0000-0000-0000-000000000789"
    assert mapping.mapping_id not in service.mapping_sync_errors


# ---------------------------------------------------------------------------
# Single ordered queue: true cross-kind arrival order (finding 1)
# ---------------------------------------------------------------------------


def test_single_queue_preserves_cross_kind_arrival_order(tmp_path: Path):
    """A delta that arrived BEFORE a recovery snapshot must be applied before
    it — never re-ordered after the snapshot and clobbered by older state.

    Client A joins, then a wholesale snapshot resets the catalog to {B}, then
    client C joins. In true arrival order the snapshot wipes A but not C, so the
    final catalog is {B, C}. A per-domain drain (snapshots first) would wrongly
    leave A in the catalog."""
    service = _service(tmp_path)

    service.capture_client_event(
        {
            "kind": "upsert",
            "device_id": "A",
            "device_name": "A",
            "advertised_attributes": ["A.motion.position"],
        }
    )
    service.capture_scene_snapshot(
        {
            "seq": 1,
            "data_flow": "idle",
            "recording": "inactive",
            "sessions": [
                {
                    "session_id": "s-b",
                    "device_id": "B",
                    "device_name": "B",
                    "is_host": False,
                    "advertised_attributes": ["B.motion.position"],
                }
            ],
            "mappings": [],
        }
    )
    service.capture_client_event(
        {
            "kind": "upsert",
            "device_id": "C",
            "device_name": "C",
            "advertised_attributes": ["C.motion.position"],
        }
    )

    service.apply_pending_server_events()

    ids = {item[0] for item in service.client_items()}
    assert ids == {"B", "C"}


# ---------------------------------------------------------------------------
# start() clears queues BEFORE the pump can enqueue (finding 2)
# ---------------------------------------------------------------------------


class SnapshotOnStartServer(FakeServer):
    """FakeServer whose start() emits an initial snapshot via the bound
    delegate, exactly as the real SDK pump does the moment start() runs."""

    def start(self) -> str:
        endpoint = super().start()
        if self.delegate is not None:
            self.delegate.on_scene_snapshot(
                {
                    "seq": 1,
                    "data_flow": "idle",
                    "recording": "inactive",
                    "sessions": [
                        {
                            "session_id": "s-1",
                            "device_id": "ipad-9",
                            "device_name": "iPad 9",
                            "is_host": False,
                            "advertised_attributes": ["ipad-9.motion.position"],
                        }
                    ],
                    "mappings": [],
                }
            )
        return endpoint


def test_start_does_not_wipe_initial_snapshot():
    server = SnapshotOnStartServer()
    service = MotionStageService(server_factory=lambda **kwargs: server)
    delegate = MotionStageDelegate(service)
    service.attach_delegate(delegate)

    service.start(server_name="unit", scene_name="shot")

    # The initial snapshot emitted during start() survived the sync-state
    # reset (which now runs BEFORE the pump can enqueue).
    result = service.apply_pending_server_events()
    assert result.applied_events >= 1
    assert [item[0] for item in service.client_items()] == ["ipad-9"]


# ---------------------------------------------------------------------------
# Stale snapshot must not unbind a freshly reregistered mapping (finding 3)
# ---------------------------------------------------------------------------


def test_stale_snapshot_does_not_unbind_freshly_reregistered_mapping(tmp_path: Path):
    service = _service(tmp_path)
    service.rehydrate_mappings(
        [
            {
                "mapping_id": "m-1",
                "source_output": "ipad-9.motion.position",
                "source_device": "ipad-9",
                "target_object_id": "00000000-0000-0000-0000-000000000222",
                "target_object_name": "Camera",
                "target_attribute": "position",
                "component_mask": "0,1,2",
            }
        ]
    )

    # A snapshot with EMPTY mappings is received (enqueued) first — it was
    # produced by the server before the local reregister below.
    service.capture_scene_snapshot(
        {
            "seq": 3,
            "data_flow": "idle",
            "recording": "inactive",
            "sessions": [
                {
                    "session_id": "s-1",
                    "device_id": "ipad-9",
                    "device_name": "iPad 9",
                    "is_host": False,
                    "advertised_attributes": ["ipad-9.motion.position"],
                }
            ],
            "mappings": [],
        }
    )

    # ...then we locally reregister, binding a fresh remote id AFTER the
    # snapshot was received.
    registered, failures = service.reregister_unbound_mappings()
    assert registered == 1 and failures == {}
    assert service.mappings["m-1"].remote_mapping_id is not None

    service.apply_pending_server_events()

    # The stale snapshot must NOT unbind the fresh registration or stamp an error.
    assert service.mappings["m-1"].remote_mapping_id is not None
    assert "m-1" not in service.mapping_sync_errors


# ---------------------------------------------------------------------------
# Overflow flags a resync instead of silently dropping events (finding 5)
# ---------------------------------------------------------------------------


def test_server_event_queue_overflow_triggers_resync(tmp_path: Path):
    from motionstage_blender.service import PENDING_SERVER_EVENTS_MAXLEN

    server = FakeServer()
    server._sessions = [_ipad_session_row()]
    service = MotionStageService(server_factory=lambda **kwargs: server)
    service.start(server_name="unit", scene_name="shot")

    for _ in range(PENDING_SERVER_EVENTS_MAXLEN + 5):
        service.capture_mode_event({"type": "mode_changed", "mode": "idle"})

    assert service._pending_events_overflow is True

    result = service.apply_pending_server_events()

    # The overflow was noticed and a one-shot resync rebuilt the catalog.
    assert service._overflow_resync_count == 1
    assert service._pending_events_overflow is False
    assert result.catalog_changed is True
    assert [item[0] for item in service.client_items()] == ["ipad-9"]


# ---------------------------------------------------------------------------
# Host / closed / unknown client events never enter the catalog (finding 6)
# ---------------------------------------------------------------------------


def test_client_event_ignores_host_closed_and_unknown_kinds(tmp_path: Path):
    service = _service(tmp_path)

    service.capture_client_event(
        {"kind": "upsert", "device_id": "host-d", "device_name": "Host", "is_host": True}
    )
    service.capture_client_event(
        {
            "kind": "upsert",
            "device_id": "closed-d",
            "device_name": "Closed",
            "state": "closed",
            "advertised_attributes": ["closed-d.motion.position"],
        }
    )
    service.capture_client_event(
        {"kind": "some_unknown_kind", "device_id": "ghost", "device_name": "Ghost"}
    )

    result = service.apply_pending_server_events()

    assert result.applied_events == 3
    assert result.catalog_changed is False
    assert service.client_items() == []


@dataclass
class _Sample:
    timestamp_ns: int
    object_name: str
    attribute_name: str
    value: object


def service_sample(timestamp_ns: int, value: object) -> _Sample:
    return _Sample(
        timestamp_ns=timestamp_ns,
        object_name="Camera",
        attribute_name="position",
        value=value,
    )
