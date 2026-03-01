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
    def __init__(self, service: Any):
        self._service = service

    def on_scene_snapshot(self, snapshot: dict[str, Any]) -> None:
        self._service.capture_event("scene_snapshot", snapshot)

    def on_attribute_batch(self, batch: list[dict[str, Any]]) -> None:
        self._service.capture_event("attribute_batch", batch)
        self._service.capture_attribute_batch(batch)

    def on_mapping_event(self, event: dict[str, Any]) -> None:
        self._service.capture_event("mapping_event", event)

    def on_mode_event(self, event: dict[str, Any]) -> None:
        self._service.capture_event("mode_event", event)
        self._service.capture_mode_event(event)

    def on_client_event(self, event: dict[str, Any]) -> None:
        self._service.capture_event("client_event", event)
        self._service.capture_client_event(event)

    def on_recording_event(self, event: dict[str, Any]) -> None:
        self._service.capture_event("recording_event", event)
