from __future__ import annotations

from typing import Any

try:
    from motionstage_sdk.delegates import SceneUpdateDelegate
except Exception:  # pragma: no cover
    class SceneUpdateDelegate:  # type: ignore[override]
        def on_scene_snapshot(self, snapshot: dict[str, Any]) -> None:
            raise NotImplementedError

        def on_attribute_batch(self, batch: list[dict[str, Any]]) -> None:
            raise NotImplementedError

        def on_mapping_event(self, event: dict[str, Any]) -> None:
            raise NotImplementedError

        def on_mode_event(self, event: dict[str, Any]) -> None:
            raise NotImplementedError

        def on_client_event(self, event: dict[str, Any]) -> None:
            raise NotImplementedError

        def on_recording_event(self, event: dict[str, Any]) -> None:
            raise NotImplementedError


class MotionStageDelegate(SceneUpdateDelegate):
    """Bridges the SDK's event stream into MotionStageService.

    Every callback runs on the SDK's background drain thread and ONLY records
    the payload into the service's thread-safe queues; state application
    happens on Blender's main thread when the live-update timer calls
    MotionStageService.apply_pending_server_events() (single-writer rule).
    """

    def __init__(self, service: Any):
        self._service = service

    def on_scene_snapshot(self, snapshot: dict[str, Any]) -> None:
        self._service.capture_event("scene_snapshot", snapshot)
        self._service.capture_scene_snapshot(snapshot)

    def on_attribute_batch(self, batch: list[dict[str, Any]]) -> None:
        self._service.capture_event("attribute_batch", batch)
        self._service.capture_attribute_batch(batch)

    def on_mapping_event(self, event: dict[str, Any]) -> None:
        self._service.capture_event("mapping_event", event)
        self._service.capture_mapping_event(event)

    def on_mode_event(self, event: dict[str, Any]) -> None:
        self._service.capture_event("mode_event", event)
        self._service.capture_mode_event(event)

    def on_client_event(self, event: dict[str, Any]) -> None:
        self._service.capture_event("client_event", event)
        self._service.capture_client_event(event)

    def on_recording_event(self, event: dict[str, Any]) -> None:
        self._service.capture_event("recording_event", event)
        self._service.capture_recording_event(event)
