from motionstage_blender.delegate import MotionStageDelegate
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


def test_delegate_captures_attribute_batches_to_service_queue():
    service = MotionStageService(server_factory=lambda **kwargs: FakeServer(**kwargs))
    delegate = MotionStageDelegate(service)
    service.attach_delegate(delegate)

    service.start(server_name="unit", scene_name="shot")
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
