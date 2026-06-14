from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import time
from uuid import UUID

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

    service.set_live_mode()
    assert service.mode == RunMode.LIVE

    service.start_recording("/tmp/take.cmtrk")
    assert service.mode == RunMode.RECORDING
    assert service.server.recording.is_recording

    service.stop_recording()
    assert service.mode == RunMode.LIVE

    service.set_stopped_mode()
    assert service.mode == RunMode.STOPPED

    service.stop()
    assert service.server is None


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


def test_refresh_sources_from_server_pulls_advertised_attributes():
    server = FakeServer()
    server._sessions = [
        {
            "device_id": "ipad-9",
            "device_name": "iPad 9",
            "advertised_attributes": ["demo.position"],
            "state": "Active",
            "session_id": "00000000-0000-0000-0000-000000000001",
        }
    ]
    service = MotionStageService(server_factory=lambda **kwargs: server)
    service.start(server_name="unit", scene_name="shot")

    changed = service.refresh_sources_from_server()
    assert changed is True
    assert [item[0] for item in service.client_items()] == ["ipad-9"]
    assert [item[0] for item in service.source_output_items(client_id="ipad-9")] == [
        "ipad-9.demo.position"
    ]


def test_source_output_items_use_human_readable_labels():
    server = FakeServer()
    server._sessions = [
        {
            "device_id": "ipad-9",
            "device_name": "iPad 9",
            "advertised_attributes": ["demo.position"],
            "state": "Active",
        }
    ]
    service = MotionStageService(server_factory=lambda **kwargs: server)
    service.start(server_name="unit", scene_name="shot")
    assert service.refresh_sources_from_server() is True

    output_id, output_label, output_desc = service.source_output_items(client_id="ipad-9")[0]
    assert output_id == "ipad-9.demo.position"
    assert output_label == "iPad 9.demo.position"
    assert "(ipad-9)" in output_desc


def test_poller_client_event_is_log_only_refresh_is_catalog_authority():
    server = FakeServer()
    server._sessions = [
        {
            "device_id": "ipad-9",
            "device_name": "iPad 9",
            "advertised_attributes": ["demo.position"],
            "state": "Active",
        }
    ]
    service = MotionStageService(server_factory=lambda **kwargs: server)
    service.start(server_name="unit", scene_name="shot")

    # capture_client_event runs on the SDK poller's background thread and is now
    # log-only: it must NOT mutate the catalog. A spurious "ghost" client event
    # therefore cannot leak into the local catalog.
    service.capture_client_event({"kind": "upsert", "device_id": "ghost-device"})
    assert "ghost-device" not in [item[0] for item in service.client_items()]

    # refresh_sources_from_server() is the single writer; it rebuilds the catalog
    # from the authoritative server sessions on the Blender main thread.
    assert service.refresh_sources_from_server() is True
    assert [item[0] for item in service.client_items()] == ["ipad-9"]
    assert [item[0] for item in service.source_output_items()] == ["ipad-9.demo.position"]


def test_refresh_sources_from_server_clears_mapping_source_for_disconnected_client(tmp_path: Path):
    server = FakeServer()
    server._sessions = [
        {
            "device_id": "ipad-9",
            "device_name": "iPad 9",
            "advertised_attributes": ["demo.position"],
            "state": "Active",
        }
    ]
    service = MotionStageService(server_factory=lambda **kwargs: server)
    service.start(server_name="unit", scene_name="shot")
    service.sync_scene(
        {
            "id": "00000000-0000-0000-0000-000000000001",
            "name": "shot",
            "objects": [],
        }
    )
    mapping = service.add_mapping(
        source_output="demo.position",
        source_device="ipad-9",
        target_object_id="00000000-0000-0000-0000-000000000222",
        target_object_name="Camera",
        target_attribute="position",
        component_mask=(0, 1, 2),
    )
    assert mapping.source_output == "ipad-9.demo.position"

    assert service.refresh_sources_from_server() is True
    assert [item[0] for item in service.client_items()] == ["ipad-9"]

    server._sessions = []
    assert service.refresh_sources_from_server() is True
    updated = service.mappings[mapping.mapping_id]
    assert updated.source_output == ""
    assert updated.source_device is None
    assert updated.remote_mapping_id is None
    assert service.server.removed_ids


def test_refresh_runtime_state_from_server_updates_mode_and_metrics():
    server = FakeServer()
    service = MotionStageService(server_factory=lambda **kwargs: server)
    service.start(server_name="unit", scene_name="shot")
    assert service.mode == RunMode.STOPPED

    server._mode = "live"
    server._metrics = (1, 0, 4, 8, 0, 32, 16)
    assert service.refresh_runtime_state_from_server() is True
    assert service.mode == RunMode.LIVE

    assert service.refresh_runtime_state_from_server() is False

    server._mode = "recording"
    assert service.refresh_runtime_state_from_server() is True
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
    service.refresh_sources_from_server()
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
