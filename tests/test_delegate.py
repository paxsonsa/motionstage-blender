from motionstage_blender.delegate import MotionStageDelegate
from motionstage_blender.models import RunMode
from motionstage_blender.service import MotionStageService


class FakeServer:
    def __init__(self, name: str = "motionstage"):
        self.name = name

    def bind_delegate(self, _delegate):
        return None

    def start(self) -> str:
        return "127.0.0.1:7788"

    def stop(self) -> None:
        return None

    def create_default_scene(self, name: str) -> str:
        return f"scene::{name}"

    def set_live_mode(self) -> None:
        return None

    def sessions(self):
        return [
            {
                "device_id": "ipad-9",
                "device_name": "iPad 9",
                "advertised_attributes": ["demo.position"],
                "state": "Active",
                "session_id": "00000000-0000-0000-0000-000000000001",
            }
        ]


def _started_service_with_delegate() -> tuple[MotionStageService, MotionStageDelegate]:
    service = MotionStageService(server_factory=lambda **kwargs: FakeServer(**kwargs))
    delegate = MotionStageDelegate(service)
    service.attach_delegate(delegate)
    service.start(server_name="unit", scene_name="shot")
    return service, delegate


def test_delegate_captures_attribute_batches_to_service_queue():
    service, delegate = _started_service_with_delegate()
    delegate.on_attribute_batch(
        [
            {
                "object": "Camera",
                "attribute": "position",
                "value": [1.0, 2.0, 3.0],
            }
        ]
    )

    drained = service.drain_pending_samples(limit=16)
    assert len(drained) == 1
    assert drained[0].object_name == "Camera"
    assert drained[0].attribute_name == "position"


def test_delegate_callbacks_only_enqueue_until_main_thread_drain():
    """All six SDK callbacks run on the drain thread and must only enqueue;
    state is applied when the (main-thread) timer drains the queues."""
    service, delegate = _started_service_with_delegate()

    delegate.on_scene_snapshot(
        {
            "seq": 1,
            "mode": "idle",
            "data_flow": "idle",
            "recording": "inactive",
            "scenes": [],
            "sessions": [],
            "mappings": [],
            "takes": [],
            "playback": None,
        }
    )
    delegate.on_client_event(
        {"kind": "upsert", "device_id": "ipad-9", "device_name": "iPad 9"}
    )
    delegate.on_mode_event(
        {"type": "mode_changed", "mode": "live", "data_flow": "live", "recording": "inactive"}
    )
    delegate.on_mapping_event(
        {"type": "mapping_removed", "kind": "removed", "mapping_id": "no-such-remote"}
    )
    delegate.on_recording_event(
        {"type": "recording_started", "kind": "recording_started", "take_id": "t-1"}
    )

    # Background-thread side: nothing has been applied yet.
    assert service.client_items() == []
    assert service.mode == RunMode.STOPPED
    assert service.data_flow == "idle"
    assert service.recording_status == ""

    # Main-thread side: the drain applies everything in order.
    result = service.apply_pending_server_events()

    assert result.applied_events == 5
    assert [item[0] for item in service.client_items()] == ["ipad-9"]
    assert [item[0] for item in service.source_output_items()] == ["ipad-9.demo.position"]
    assert service.mode == RunMode.LIVE
    assert service.data_flow == "live"
    assert service.recording_status == "Recording"
    assert service.last_event_time is not None


def test_delegate_events_bump_catalog_revision_for_enum_caches():
    service, delegate = _started_service_with_delegate()
    revision_before = service.source_catalog_revision()

    delegate.on_client_event(
        {"kind": "upsert", "device_id": "ipad-9", "device_name": "iPad 9"}
    )
    assert service.source_catalog_revision() == revision_before

    result = service.apply_pending_server_events()

    assert result.catalog_changed is True
    assert service.source_catalog_revision() > revision_before
