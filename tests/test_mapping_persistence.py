from __future__ import annotations

from pathlib import Path

from test_service import FakeServer

from motionstage_blender.delegate import MotionStageDelegate
from motionstage_blender.service import (
    MotionStageService,
    mapping_from_persisted_row,
    mappings_from_persisted_rows,
)


class FailingCreateMappingServer(FakeServer):
    """FakeServer whose create_mapping rejects outputs containing 'bad'."""

    def create_mapping(self, request: dict[str, object]) -> str:
        if "bad" in str(request.get("source_output") or ""):
            raise RuntimeError("device rejected mapping")
        return super().create_mapping(request)


class FailingRemoveMappingServer(FakeServer):
    """FakeServer whose remove_mapping always fails (e.g. registration already gone)."""

    def remove_mapping(self, mapping_id: str) -> None:
        raise RuntimeError("registration already gone")


def _started_service(server_factory=None) -> MotionStageService:
    service = MotionStageService(
        server_factory=server_factory or (lambda **kwargs: FakeServer(**kwargs)),
        now_iso=lambda: "2026-02-28T00:00:00+00:00",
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


def _row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "mapping_id": "m-1",
        "source_output": "ipad-9.motion.position",
        "source_device": "ipad-9",
        "target_object_id": "00000000-0000-0000-0000-000000000222",
        "target_object_name": "Camera",
        "target_attribute": "position",
        "component_mask": "0,1,2",
    }
    row.update(overrides)
    return row


# ---------------------------------------------------------------------------
# Rebuilding mapping intent from persisted rows (bpy-free)
# ---------------------------------------------------------------------------


def test_mapping_from_persisted_row_rebuilds_full_intent():
    mapping = mapping_from_persisted_row(_row())

    assert mapping is not None
    assert mapping.mapping_id == "m-1"
    assert mapping.source_output == "ipad-9.motion.position"
    assert mapping.source_device == "ipad-9"
    assert mapping.target_object_id == "00000000-0000-0000-0000-000000000222"
    assert mapping.target_object_name == "Camera"
    assert mapping.target_attribute == "position"
    assert mapping.component_mask == (0, 1, 2)
    # Remote registrations are never persisted; rehydration always starts unbound.
    assert mapping.remote_mapping_id is None


def test_mapping_from_persisted_row_rejects_rows_without_target():
    assert mapping_from_persisted_row(_row(target_object_id="")) is None
    assert mapping_from_persisted_row(_row(target_attribute=" ")) is None


def test_mapping_from_persisted_row_tolerates_missing_optional_fields():
    mapping = mapping_from_persisted_row(
        _row(mapping_id="", source_output="", source_device="", component_mask="not,numbers")
    )

    assert mapping is not None
    assert mapping.mapping_id  # generated
    assert mapping.source_output == ""
    assert mapping.source_device is None
    assert mapping.component_mask == ()


def test_mappings_from_persisted_rows_skips_invalid_rows():
    rows = [_row(), _row(mapping_id="m-2", target_object_id="")]
    mappings = mappings_from_persisted_rows(rows)
    assert list(mappings) == ["m-1"]


# ---------------------------------------------------------------------------
# Rehydration after file load
# ---------------------------------------------------------------------------


def test_rehydrate_mappings_replaces_in_memory_state():
    service = _started_service()
    stale = service.add_mapping(
        source_output="stale.position",
        source_device="stale-device",
        target_object_id="00000000-0000-0000-0000-000000000333",
        target_object_name="Old",
        target_attribute="position",
    )
    assert stale.mapping_id in service.mappings

    count = service.rehydrate_mappings([_row()])

    assert count == 1
    assert list(service.mappings) == ["m-1"]
    assert service.mappings["m-1"].remote_mapping_id is None
    assert service.mapping_sync_errors == {}


# ---------------------------------------------------------------------------
# Remote ids die with the server
# ---------------------------------------------------------------------------


def test_stop_invalidates_remote_mapping_ids_but_keeps_intent(tmp_path: Path):
    service = _started_service()
    mapping = service.add_mapping(
        source_output="motion.position",
        source_device="ipad-9",
        target_object_id="00000000-0000-0000-0000-000000000222",
        target_object_name="Camera",
        target_attribute="position",
        component_mask=(0, 1, 2),
    )
    assert mapping.remote_mapping_id is not None

    service.stop()

    survived = service.mappings[mapping.mapping_id]
    assert survived.remote_mapping_id is None
    assert survived.source_output == mapping.source_output
    assert survived.source_device == mapping.source_device
    assert survived.component_mask == (0, 1, 2)


# ---------------------------------------------------------------------------
# Re-registration on runtime start
# ---------------------------------------------------------------------------


def test_reregister_unbound_mappings_recreates_remote_registrations():
    service = _started_service()
    service.rehydrate_mappings(
        [
            _row(),
            # Unassigned mapping: no source, must be left alone (not an error).
            _row(mapping_id="m-2", source_output="", source_device=""),
        ]
    )

    registered, failures = service.reregister_unbound_mappings()

    assert registered == 1
    assert failures == {}
    assert service.mappings["m-1"].remote_mapping_id is not None
    assert service.mappings["m-2"].remote_mapping_id is None
    assert len(service.server.created_requests) == 1
    request = service.server.created_requests[0]
    assert request["source_output"] == "ipad-9.motion.position"
    assert request["source_device"] == "ipad-9"
    assert request["target_object_id"] == "00000000-0000-0000-0000-000000000222"


def test_reregister_unbound_mappings_skips_already_registered():
    service = _started_service()
    service.add_mapping(
        source_output="motion.position",
        source_device="ipad-9",
        target_object_id="00000000-0000-0000-0000-000000000222",
        target_object_name="Camera",
        target_attribute="position",
    )
    baseline_requests = len(service.server.created_requests)

    registered, failures = service.reregister_unbound_mappings()

    assert (registered, failures) == (0, {})
    assert len(service.server.created_requests) == baseline_requests


def test_reregister_unbound_mappings_marks_failures_without_crashing():
    service = _started_service(
        server_factory=lambda **kwargs: FailingCreateMappingServer(**kwargs)
    )
    service.rehydrate_mappings(
        [
            _row(mapping_id="ok", source_output="ipad-9.motion.position"),
            _row(mapping_id="broken", source_output="ipad-9.bad.output"),
        ]
    )

    registered, failures = service.reregister_unbound_mappings()

    assert registered == 1
    assert set(failures) == {"broken"}
    assert "device rejected mapping" in failures["broken"]
    assert service.mapping_sync_errors == failures
    assert service.mappings["ok"].remote_mapping_id is not None
    assert service.mappings["broken"].remote_mapping_id is None


def test_reregister_unbound_mappings_without_server_is_a_noop():
    service = MotionStageService(server_factory=lambda **kwargs: FakeServer(**kwargs))
    service.rehydrate_mappings([_row()])
    assert service.reregister_unbound_mappings() == (0, {})


# ---------------------------------------------------------------------------
# Re-sync after undo/redo
# ---------------------------------------------------------------------------


def test_resync_preserves_remote_registration_for_unchanged_intent():
    service = _started_service()
    mapping = service.add_mapping(
        source_output="motion.position",
        source_device="ipad-9",
        target_object_id="00000000-0000-0000-0000-000000000222",
        target_object_name="Camera",
        target_attribute="position",
        component_mask=(0, 1, 2),
    )
    row = _row(
        mapping_id=mapping.mapping_id,
        source_output=mapping.source_output,
        source_device=mapping.source_device,
    )

    changed = service.resync_mappings_from_rows([row])

    assert changed is False
    assert service.mappings[mapping.mapping_id].remote_mapping_id == mapping.remote_mapping_id
    assert service.server.removed_ids == []


def test_resync_drops_mappings_missing_from_rows_and_removes_remote():
    service = _started_service()
    mapping = service.add_mapping(
        source_output="motion.position",
        source_device="ipad-9",
        target_object_id="00000000-0000-0000-0000-000000000222",
        target_object_name="Camera",
        target_attribute="position",
    )

    changed = service.resync_mappings_from_rows([])

    assert changed is True
    assert service.mappings == {}
    assert service.server.removed_ids == [mapping.remote_mapping_id]


def test_resync_replaces_changed_intent_and_clears_stale_remote():
    service = _started_service(
        # Creation fails so the changed mapping stays unbound after the
        # resync's automatic reregistration pass.
        server_factory=lambda **kwargs: FailingCreateMappingServer(**kwargs)
    )
    mapping = service.add_mapping(
        source_output="motion.position",
        source_device="ipad-9",
        target_object_id="00000000-0000-0000-0000-000000000222",
        target_object_name="Camera",
        target_attribute="position",
        component_mask=(0, 1, 2),
    )
    row = _row(
        mapping_id=mapping.mapping_id,
        source_output="ipad-9.bad.output",
        source_device=mapping.source_device,
        target_attribute="rotation_quaternion",
    )

    changed = service.resync_mappings_from_rows([row])

    assert changed is True
    updated = service.mappings[mapping.mapping_id]
    assert updated.target_attribute == "rotation_quaternion"
    assert updated.remote_mapping_id is None
    assert service.server.removed_ids == [mapping.remote_mapping_id]


# ---------------------------------------------------------------------------
# Undo/redo resync during a LIVE session re-registers restored mappings
# ---------------------------------------------------------------------------


def test_resync_reregisters_restored_mappings_while_runtime_running():
    service = _started_service()

    changed = service.resync_mappings_from_rows([_row()])

    assert changed is True
    # Restored during a live session: registered immediately, not left dead
    # with remote_mapping_id=None until the next runtime restart.
    assert service.mappings["m-1"].remote_mapping_id is not None
    assert service.mapping_sync_errors == {}
    request = service.server.created_requests[-1]
    assert request["source_output"] == "ipad-9.motion.position"
    assert request["source_device"] == "ipad-9"


def test_resync_reregistration_failure_lands_in_sync_errors():
    service = _started_service(
        server_factory=lambda **kwargs: FailingCreateMappingServer(**kwargs)
    )

    changed = service.resync_mappings_from_rows(
        [_row(source_output="ipad-9.bad.output")]
    )

    assert changed is True
    assert service.mappings["m-1"].remote_mapping_id is None
    assert "device rejected mapping" in service.mapping_sync_errors["m-1"]


def test_resync_without_server_leaves_mappings_unbound():
    service = MotionStageService(server_factory=lambda **kwargs: FakeServer(**kwargs))

    changed = service.resync_mappings_from_rows([_row()])

    assert changed is True
    assert service.mappings["m-1"].remote_mapping_id is None
    assert service.mapping_sync_errors == {}


# ---------------------------------------------------------------------------
# File > Open while the runtime keeps running
# ---------------------------------------------------------------------------


def test_unregister_all_remote_mappings_removes_registrations():
    service = _started_service()
    mapping = service.add_mapping(
        source_output="motion.position",
        source_device="ipad-9",
        target_object_id="00000000-0000-0000-0000-000000000222",
        target_object_name="Camera",
        target_attribute="position",
    )
    remote_id = mapping.remote_mapping_id
    assert remote_id is not None

    dropped = service.unregister_all_remote_mappings()

    assert dropped == 1
    assert service.server.removed_ids == [remote_id]
    assert service.mappings[mapping.mapping_id].remote_mapping_id is None


def test_unregister_all_remote_mappings_tolerates_remove_failures():
    service = _started_service(
        server_factory=lambda **kwargs: FailingRemoveMappingServer(**kwargs)
    )
    mapping = service.add_mapping(
        source_output="motion.position",
        source_device="ipad-9",
        target_object_id="00000000-0000-0000-0000-000000000222",
        target_object_name="Camera",
        target_attribute="position",
    )

    dropped = service.unregister_all_remote_mappings()

    # The server-side removal failed but the dead remote id is forgotten anyway.
    assert dropped == 1
    assert service.mappings[mapping.mapping_id].remote_mapping_id is None


def test_unregister_all_remote_mappings_without_server_is_a_noop():
    service = MotionStageService(server_factory=lambda **kwargs: FakeServer(**kwargs))
    service.rehydrate_mappings([_row()])
    assert service.unregister_all_remote_mappings() == 0


def test_file_open_while_live_swaps_remote_registrations():
    # The load_post handler's sequence when the runtime keeps running:
    # unregister the old file's remote mappings, rehydrate the new file's
    # rows, then re-register so the new mappings go live.
    service = _started_service()
    old = service.add_mapping(
        source_output="motion.position",
        source_device="old-ipad",
        target_object_id="00000000-0000-0000-0000-000000000333",
        target_object_name="OldCamera",
        target_attribute="position",
    )
    old_remote_id = old.remote_mapping_id
    assert old_remote_id is not None

    service.unregister_all_remote_mappings()
    service.rehydrate_mappings([_row()])
    registered, failures = service.reregister_unbound_mappings()

    assert old_remote_id in service.server.removed_ids
    assert (registered, failures) == (1, {})
    assert list(service.mappings) == ["m-1"]
    assert service.mappings["m-1"].remote_mapping_id is not None


# ---------------------------------------------------------------------------
# Legacy rows with empty source_device
# ---------------------------------------------------------------------------


_DEVICE_UUID = "550e8400-e29b-41d4-a716-446655440000"


def test_reregister_recovers_missing_source_device_from_uuid_prefix():
    service = _started_service()
    service.rehydrate_mappings(
        [_row(source_device="", source_output=f"{_DEVICE_UUID}.motion.position")]
    )

    registered, failures = service.reregister_unbound_mappings()

    assert (registered, failures) == (1, {})
    assert service.mapping_sync_errors == {}
    assert service.mappings["m-1"].source_device == _DEVICE_UUID
    assert service.mappings["m-1"].remote_mapping_id is not None
    assert service.server.created_requests[-1]["source_device"] == _DEVICE_UUID


def test_reregister_records_sync_error_when_source_device_unrecoverable():
    service = _started_service()
    # No "<device-id>." prefix on the output: the device id cannot be recovered.
    service.rehydrate_mappings(
        [_row(source_device="", source_output="motion.position")]
    )

    registered, failures = service.reregister_unbound_mappings()

    assert registered == 0
    assert "not recoverable" in failures["m-1"]
    assert service.mapping_sync_errors == failures
    assert service.server.created_requests == []
    assert service.mappings["m-1"].remote_mapping_id is None
