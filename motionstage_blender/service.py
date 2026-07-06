from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import importlib.util
import inspect
import logging
import os
from pathlib import Path
from typing import Any, Callable
from uuid import UUID, uuid4
import sys
import time

from .models import (
    KeyframePoint,
    MappingDefinition,
    MotionStageRun,
    RunMode,
    TrackSample,
    parse_component_mask,
)
from .storage import load_run as load_run_file
from .storage import save_run as save_run_file

LOGGER = logging.getLogger("motionstage_blender.service")


def _default_now_ns() -> int:
    return time.time_ns()


def _default_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class ServiceSnapshot:
    is_connected: bool
    endpoint: str | None
    mode: RunMode
    mapping_count: int
    sample_count: int
    loaded_run_name: str | None
    video_streaming: bool = False
    video_peer_count: int = 0
    video_status: str = "unavailable"
    video_last_frame_age_ms: int | None = None
    last_sources_refresh: float | None = None
    last_sources_error: str | None = None
    last_runtime_refresh: float | None = None
    last_runtime_error: str | None = None


VIDEO_STATUS_UNAVAILABLE = "unavailable"
VIDEO_STATUS_CONFIGURED = "configured"
VIDEO_STATUS_STREAMING = "streaming"
VIDEO_STREAM_ACTIVITY_WINDOW_NS = 2_000_000_000

# Runtime state (mode + metrics) is polled every ~0.25s; if no runtime refresh
# has succeeded for this long the connection is considered unhealthy and the
# UI shows a warning row.
REFRESH_STALE_AFTER_S = 2.0
# The source/client catalog is polled every ~1.0s (it only changes on
# connect/disconnect), so it gets a proportionally longer staleness budget.
SOURCES_STALE_AFTER_S = 3.0


def _poller_health_warning(
    label: str,
    last_refresh: float | None,
    last_error: str | None,
    now_monotonic: float,
    stale_after_s: float,
) -> str | None:
    if last_error:
        return f"{label} refresh failing: {last_error}"
    if last_refresh is None:
        # Not polled yet (just started); persistent failure sets last_error.
        return None
    age = now_monotonic - last_refresh
    if age > stale_after_s:
        return f"{label} not responding ({age:.1f}s since last refresh)"
    return None


def refresh_health_warning(
    is_connected: bool,
    last_sources_refresh: float | None,
    last_sources_error: str | None,
    last_runtime_refresh: float | None,
    last_runtime_error: str | None,
    now_monotonic: float,
    sources_stale_after_s: float = SOURCES_STALE_AFTER_S,
    runtime_stale_after_s: float = REFRESH_STALE_AFTER_S,
) -> str | None:
    """Human-readable connection-health warning, or None when healthy.

    The sources poller (~1.0s) and runtime poller (~0.25s) each track their own
    error slot and last-success timestamp; the warning fires when EITHER has a
    standing error or has gone stale, so a persistent sources-only failure is
    not masked by succeeding runtime polls (and vice versa). bpy-free so the
    staleness/error policy is unit-testable; the panel draw code passes
    snapshot fields plus time.monotonic().
    """
    if not is_connected:
        return None
    runtime_warning = _poller_health_warning(
        "Runtime",
        last_runtime_refresh,
        last_runtime_error,
        now_monotonic,
        runtime_stale_after_s,
    )
    if runtime_warning:
        return runtime_warning
    return _poller_health_warning(
        "Sources",
        last_sources_refresh,
        last_sources_error,
        now_monotonic,
        sources_stale_after_s,
    )


def mapping_from_persisted_row(row: dict[str, Any]) -> MappingDefinition | None:
    """Rebuild one mapping's INTENT from a persisted row (plain dict).

    Rows carry target object id/attribute, source device/output and component
    mask. The remote registration is never persisted — a rehydrated mapping
    always starts with remote_mapping_id=None and is re-registered against the
    server when the runtime starts. Returns None for rows missing the minimum
    intent (target object id + attribute).
    """
    target_object_id = str(row.get("target_object_id") or "").strip()
    target_attribute = str(row.get("target_attribute") or "").strip()
    if not target_object_id or not target_attribute:
        return None

    mapping_id = str(row.get("mapping_id") or "").strip() or str(uuid4())
    source_output = str(row.get("source_output") or "").strip()
    source_device = str(row.get("source_device") or "").strip() or None

    raw_mask = row.get("component_mask")
    if isinstance(raw_mask, str):
        try:
            component_mask = parse_component_mask(raw_mask)
        except ValueError:
            component_mask = ()
    elif isinstance(raw_mask, (list, tuple)):
        component_mask = tuple(int(part) for part in raw_mask)
    else:
        component_mask = ()

    return MappingDefinition(
        mapping_id=mapping_id,
        source_output=source_output,
        source_device=source_device,
        target_object_id=target_object_id,
        target_object_name=str(row.get("target_object_name") or "").strip(),
        target_attribute=target_attribute,
        component_mask=component_mask,
        remote_mapping_id=None,
    )


def mappings_from_persisted_rows(rows: list[dict[str, Any]]) -> dict[str, MappingDefinition]:
    """Rebuild the mappings dict from persisted rows, skipping invalid rows."""
    mappings: dict[str, MappingDefinition] = {}
    for row in rows:
        mapping = mapping_from_persisted_row(row)
        if mapping is not None:
            mappings[mapping.mapping_id] = mapping
    return mappings


# Default MotionStage target attributes to auto-create per Blender object type.
# Keyed by `bpy.types.Object.type`. Add new object types here as they gain
# sensible defaults; the lookup falls back to DEFAULT_MAPPING_ATTRIBUTES for
# any type not listed explicitly.
DEFAULT_MAPPING_ATTRIBUTES: tuple[str, ...] = ("position", "rotation_quaternion")
DEFAULT_MAPPINGS_BY_OBJECT_TYPE: dict[str, tuple[str, ...]] = {
    "CAMERA": ("position", "rotation_quaternion"),
}

# Keywords used to match a Blender target attribute to a device-advertised
# source output (matched against the output's tail, e.g. "motion.position").
# Devices advertise `motion.position` (vec3f) and `motion.rotation` (quatf).
_DEFAULT_SOURCE_OUTPUT_KEYWORDS: dict[str, tuple[str, ...]] = {
    "position": ("position",),
    "rotation_quaternion": ("rotation", "quaternion", "quat"),
    "rotation_euler": ("rotation", "euler"),
    "scale": ("scale",),
}


@dataclass
class DefaultMappingTarget:
    """A single (object) target for which default mappings should be created."""

    object_id: str
    object_name: str


@dataclass
class DefaultMappingResult:
    """Structured outcome of create_default_mappings, for the operator to report."""

    created: list[MappingDefinition]
    skipped_existing: list[str]
    unresolved: list[str]
    resolution_error: str | None = None

    @property
    def any_created(self) -> bool:
        return bool(self.created)


class MotionStageService:
    def __init__(
        self,
        server_factory: Callable[..., Any] | None = None,
        now_ns: Callable[[], int] = _default_now_ns,
        now_iso: Callable[[], str] = _default_now_iso,
        source_device_factory: Callable[[], UUID] = uuid4,
    ):
        self._server_factory = server_factory or self._build_server_from_sdk
        self._uses_sdk_server_factory = server_factory is None
        self._now_ns = now_ns
        self._now_iso = now_iso
        self._source_device_factory = source_device_factory

        self.server: Any | None = None
        self.delegate: Any | None = None
        self.mode: RunMode = RunMode.STOPPED
        self.endpoint: str | None = None
        self.scene_id: str | None = None
        self.source_device: UUID = source_device_factory()
        self.mappings: dict[str, MappingDefinition] = {}
        # Re-registration failures keyed by local mapping_id, surfaced on the
        # persisted rows so the UI can mark mappings that could not be recreated
        # on the server after a restart/reload.
        self.mapping_sync_errors: dict[str, str] = {}
        self.samples: list[TrackSample] = []
        self.loaded_run: MotionStageRun | None = None
        self._pending_samples: deque[TrackSample] = deque()
        self._event_log: deque[dict[str, Any]] = deque(maxlen=1024)
        self._active_recording_path: str | None = None
        self._client_names: dict[str, str] = {}
        self._client_source_outputs: dict[str, set[str]] = {}
        self._source_outputs: set[str] = set()
        self._source_catalog_revision: int = 0
        self._source_catalog_dirty: bool = True
        self._last_metrics: tuple[int, int, int, int, int, int, int] | None = None
        self._seen_attribute_batches: bool = False

        # Connection health, tracked per poller: monotonic timestamp of the
        # last successful poll and the last poll error (None while healthy) for
        # the sources poller (refresh_sources_from_server) and the runtime
        # poller (refresh_runtime_state_from_server). Written only by the
        # main-thread refresh_* methods (single-writer discipline).
        self.last_sources_refresh: float | None = None
        self.last_sources_error: str | None = None
        self.last_runtime_refresh: float | None = None
        self.last_runtime_error: str | None = None

        # Video streaming state
        self._video_capture: Any | None = None
        self._video_streaming: bool = False
        self._video_width: int = 1280
        self._video_height: int = 720
        self._video_fps: int = 24
        self._video_pixel_format: str = "rgba"
        self._video_source_object_name: str | None = None
        self._last_video_push_ns: int | None = None

        # Companion UI (browser-served operator surface) state
        self._companion_ui_port: int | None = None

    def attach_delegate(self, delegate: Any) -> None:
        self.delegate = delegate
        if self.server is not None:
            self.server.bind_delegate(delegate)

    def start(
        self,
        server_name: str = "motionstage-blender",
        scene_name: str = "motionstage_scene",
        sdk_path: str | None = None,
    ) -> str:
        if self.server is not None:
            return self.endpoint or ""

        if self._uses_sdk_server_factory:
            self._ensure_sdk_importable(sdk_path)
        self.server = self._build_server(server_name)
        if self.delegate is not None:
            self.server.bind_delegate(self.delegate)
        self.endpoint = str(self.server.start())
        self.scene_id = None
        self.mode = RunMode.STOPPED
        self._source_catalog_dirty = True
        self._seen_attribute_batches = False
        self._reset_refresh_health()
        LOGGER.info("MotionStage service started at %s", self.endpoint)
        return self.endpoint

    def _build_server(self, server_name: str) -> Any:
        kwargs: dict[str, Any] = {"name": server_name}
        if self._supports_server_kwarg("discoverable"):
            kwargs["discoverable"] = True
        if self._supports_server_kwarg("bind_addr"):
            kwargs["bind_addr"] = "0.0.0.0:0"
        try:
            return self._server_factory(**kwargs)
        except TypeError as err:
            # Compatibility fallback for wrappers/lambdas that advertise **kwargs
            # but delegate to constructors that only accept `name`.
            if len(kwargs) == 1:
                raise
            message = str(err)
            if "unexpected keyword argument" not in message:
                raise
            return self._server_factory(name=server_name)

    def _supports_server_kwarg(self, kwarg_name: str) -> bool:
        try:
            signature = inspect.signature(self._server_factory)
        except (TypeError, ValueError):
            # Conservative fallback: unknown signature, avoid passing optional kwargs.
            return False
        parameters = signature.parameters.values()
        if any(parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters):
            return True
        return kwarg_name in signature.parameters

    def stop(self) -> None:
        if self.server is None:
            return
        if self.mode == RunMode.RECORDING:
            self.stop_recording()

        self.server.stop()
        self.server = None
        self.endpoint = None
        self.scene_id = None
        self.mode = RunMode.STOPPED
        self._active_recording_path = None
        self._last_metrics = None
        self._source_catalog_dirty = True
        self._seen_attribute_batches = False
        self._companion_ui_port = None
        self._reset_refresh_health()
        # Server-side registrations died with the server; keep the mapping
        # intent but forget the dead remote ids so a later start re-registers.
        self.invalidate_remote_mappings()
        self.mapping_sync_errors.clear()
        LOGGER.info("MotionStage service stopped")

    def _reset_refresh_health(self) -> None:
        self.last_sources_refresh = None
        self.last_sources_error = None
        self.last_runtime_refresh = None
        self.last_runtime_error = None

    def start_companion_ui(self) -> int:
        """Start the browser-served companion UI (idempotent) and return its port.

        The companion UI is a DCC-agnostic operator surface served directly from
        the embedded runtime over an ephemeral localhost port. Lazily started on
        first request so users who never open it pay no cost.
        """
        self._require_server()
        if self._companion_ui_port is not None:
            return self._companion_ui_port
        # Dev convenience: if the source UI build is present (sibling cinemotion repo),
        # serve it from disk so UI changes show on a browser refresh with no wheel
        # rebuild. Harmless in shipped installs where the path doesn't exist.
        if "MOTIONSTAGE_UI_DIR" not in os.environ:
            dev_dist = Path(__file__).resolve().parents[2] / "cinemotion" / "crates" / "motionstage-server" / "ui" / "dist"
            if dev_dist.is_dir():
                os.environ["MOTIONSTAGE_UI_DIR"] = str(dev_dist)
                LOGGER.info("Dev UI dir: %s", dev_dist)
        port = int(self.server.start_companion_ui())
        self._companion_ui_port = port
        LOGGER.info("Companion UI started on port %d", port)
        return port

    def companion_ui_url(self) -> str:
        """The token-bearing URL to open the companion UI in a browser."""
        self._require_server()
        self.start_companion_ui()
        return str(self.server.companion_ui_url())

    def sync_scene(self, scene_spec: dict[str, Any]) -> str:
        self._require_server()
        scene_id = str(self.server.upsert_scene(scene_spec))
        self.server.set_active_scene(scene_id)
        self.scene_id = scene_id
        LOGGER.info("Scene synchronized to server: scene_id=%s", scene_id)
        return scene_id

    def set_live_mode(self) -> None:
        self._require_server()
        self.server.set_mode("live")
        self.mode = RunMode.LIVE
        LOGGER.info("Mode changed to live")

    def set_stopped_mode(self) -> None:
        self._require_server()
        if self.mode == RunMode.RECORDING:
            self.stop_recording()
        self.server.set_mode("idle")
        self.mode = RunMode.STOPPED
        LOGGER.info("Mode changed to stopped")

    def reset_scene_baseline(self) -> int:
        self._require_server()
        self._require_baseline_controls()
        changed_attributes = int(self.server.reset_scene_to_baseline(self.scene_id))
        LOGGER.info("Scene reset to baseline: changed_attributes=%d", changed_attributes)
        return changed_attributes

    def commit_scene_baseline(self) -> int:
        self._require_server()
        self._require_baseline_controls()
        changed_attributes = int(self.server.commit_scene_baseline(self.scene_id))
        LOGGER.info("Scene baseline committed: changed_attributes=%d", changed_attributes)
        return changed_attributes

    def commit_object_baseline(self, object_id: str) -> int:
        self._require_server()
        self._require_baseline_controls()
        normalized_object_id = str(object_id).strip()
        if not normalized_object_id:
            raise ValueError("object_id is required")
        changed_attributes = int(self.server.commit_object_baseline(normalized_object_id, self.scene_id))
        LOGGER.info(
            "Object baseline committed: object_id=%s changed_attributes=%d",
            normalized_object_id,
            changed_attributes,
        )
        return changed_attributes

    def set_mode_control_allowlist(self, device_ids: list[str]) -> None:
        self._require_server()
        normalized: list[UUID] = []
        for raw in device_ids:
            text = str(raw).strip()
            if not text:
                continue
            normalized.append(UUID(text))
        self.server.set_mode_control_allowlist(normalized)
        LOGGER.info("Mode control allowlist updated (%d devices)", len(normalized))

    def mode_control_allowlist(self) -> list[str]:
        self._require_server()
        return [str(device_id) for device_id in self.server.mode_control_allowlist()]

    def start_recording(self, path: str) -> None:
        self._require_server()
        if self.mode != RunMode.LIVE:
            self.set_live_mode()

        self.server.recording.start_recording(path)

        self.mode = RunMode.RECORDING
        self._active_recording_path = path
        LOGGER.info("Recording started: %s", path)

    def stop_recording(self) -> str | None:
        self._require_server()
        self.server.recording.stop_recording()

        self.mode = RunMode.LIVE
        path = self._active_recording_path
        self._active_recording_path = None
        LOGGER.info("Recording stopped: %s", path)
        return path

    def add_mapping(
        self,
        source_output: str,
        source_device: str | None,
        target_object_id: str,
        target_object_name: str,
        target_attribute: str,
        component_mask: tuple[int, ...] = (),
    ) -> MappingDefinition:
        self._require_server()
        normalized_source_device = self._normalize_source_device(source_device)
        normalized_source_output = self._normalize_source_output(source_output, client_id=normalized_source_device)
        remote_mapping_id: str | None = None
        if normalized_source_output:
            if not normalized_source_device:
                raise ValueError("source device is required when assigning a source output")
            remote_mapping_id = self._create_remote_mapping(
                source_device=normalized_source_device,
                source_output=normalized_source_output,
                target_object_id=target_object_id,
                target_attribute=target_attribute,
                component_mask=component_mask,
            )

        local_mapping_id = str(uuid4())
        mapping = MappingDefinition(
            mapping_id=local_mapping_id,
            source_output=normalized_source_output,
            source_device=normalized_source_device,
            target_object_id=target_object_id,
            target_object_name=target_object_name,
            target_attribute=target_attribute,
            component_mask=component_mask,
            remote_mapping_id=remote_mapping_id,
        )
        self.mappings[local_mapping_id] = mapping
        LOGGER.info(
            "Mapping added: %s -> %s.%s",
            mapping.source_output or "(unassigned)",
            mapping.target_object_name,
            mapping.target_attribute,
        )
        return mapping

    def remove_mapping(self, mapping_id: str) -> None:
        self._require_server()
        mapping = self.mappings.pop(mapping_id, None)
        self.mapping_sync_errors.pop(mapping_id, None)
        if mapping is None:
            return
        if mapping.remote_mapping_id:
            self._remove_remote_mapping(mapping.remote_mapping_id)
        LOGGER.info(
            "Mapping removed: %s -> %s.%s",
            mapping.source_output or "(unassigned)",
            mapping.target_object_name,
            mapping.target_attribute,
        )

    def rehydrate_mappings(self, rows: list[dict[str, Any]]) -> int:
        """Replace the in-memory mappings with intent rebuilt from persisted rows.

        Used after a .blend file load: the persisted CollectionProperty is the
        only surviving record of the user's mapping intent, and any remote
        registrations belong to a scene the server no longer has, so every
        rehydrated mapping starts with remote_mapping_id=None.
        """
        self.mappings = mappings_from_persisted_rows(rows)
        self.mapping_sync_errors.clear()
        LOGGER.info("Mappings rehydrated from persisted rows: %d", len(self.mappings))
        return len(self.mappings)

    def resync_mappings_from_rows(self, rows: list[dict[str, Any]]) -> bool:
        """Re-sync the in-memory mappings from persisted rows (undo/redo path).

        Cheap rebuild from intent: mappings whose intent is unchanged keep their
        live remote registration; changed or removed mappings drop theirs (the
        stale remote mapping is removed from the server when one is connected),
        and new/changed mappings are re-registered immediately when the runtime
        is running (failures land in mapping_sync_errors, never raise) or left
        unregistered for the next reregister_unbound_mappings() pass otherwise.
        Returns True when anything changed.
        """
        desired = mappings_from_persisted_rows(rows)
        changed = False

        rebuilt: dict[str, MappingDefinition] = {}
        for mapping_id, mapping in desired.items():
            existing = self.mappings.get(mapping_id)
            if existing is not None and self._same_mapping_intent(existing, mapping):
                rebuilt[mapping_id] = existing
                continue
            if existing is not None and existing.remote_mapping_id and self.server is not None:
                try:
                    self._remove_remote_mapping(existing.remote_mapping_id)
                except Exception:
                    LOGGER.exception(
                        "Failed to remove stale remote mapping during resync: %s",
                        existing.remote_mapping_id,
                    )
            rebuilt[mapping_id] = mapping
            changed = True

        for mapping_id, existing in self.mappings.items():
            if mapping_id in desired:
                continue
            changed = True
            self.mapping_sync_errors.pop(mapping_id, None)
            if existing.remote_mapping_id and self.server is not None:
                try:
                    self._remove_remote_mapping(existing.remote_mapping_id)
                except Exception:
                    LOGGER.exception(
                        "Failed to remove dropped remote mapping during resync: %s",
                        existing.remote_mapping_id,
                    )

        self.mappings = rebuilt
        if changed:
            LOGGER.info("Mappings re-synced from persisted rows: %d", len(self.mappings))
            if self.server is not None:
                # Undo/redo during a LIVE session: restored/changed mappings
                # start with remote_mapping_id=None and would otherwise stay
                # dead until the next runtime restart. Re-register them now;
                # per-mapping failures are recorded in mapping_sync_errors.
                registered, failures = self.reregister_unbound_mappings()
                if failures:
                    LOGGER.warning(
                        "Failed to re-register %d mapping(s) after resync: %s",
                        len(failures),
                        ", ".join(sorted(failures)),
                    )
                elif registered:
                    LOGGER.info("Re-registered %d mapping(s) after resync", registered)
        return changed

    @staticmethod
    def _same_mapping_intent(lhs: MappingDefinition, rhs: MappingDefinition) -> bool:
        return (
            lhs.source_output == rhs.source_output
            and lhs.source_device == rhs.source_device
            and lhs.target_object_id == rhs.target_object_id
            and lhs.target_attribute == rhs.target_attribute
            and lhs.component_mask == rhs.component_mask
        )

    def invalidate_remote_mappings(self) -> None:
        """Forget remote registrations (they are dead once the server stops)."""
        if not self.mappings:
            return
        self.mappings = {
            mapping_id: replace(mapping, remote_mapping_id=None)
            for mapping_id, mapping in self.mappings.items()
        }

    def unregister_all_remote_mappings(self) -> int:
        """Best-effort removal of every live remote registration from the server.

        Used before adopting a different file's mapping intent while the
        runtime keeps running (File > Open): without this, the previous file's
        registrations leak on the still-running server. Removal failures are
        tolerated (logged) — the remote id is forgotten either way. Returns the
        number of registrations that were dropped.
        """
        if self.server is None:
            return 0
        dropped = 0
        for mapping_id, mapping in list(self.mappings.items()):
            if not mapping.remote_mapping_id:
                continue
            try:
                self._remove_remote_mapping(mapping.remote_mapping_id)
            except Exception:
                LOGGER.exception(
                    "Failed to remove remote mapping %s during unregister-all",
                    mapping.remote_mapping_id,
                )
            self.mappings[mapping_id] = replace(mapping, remote_mapping_id=None)
            dropped += 1
        if dropped:
            LOGGER.info("Unregistered %d remote mapping(s) from server", dropped)
        return dropped

    def reregister_unbound_mappings(self) -> tuple[int, dict[str, str]]:
        """Re-register mappings that carry a source but no remote registration.

        Called after the runtime (re)starts: rehydrated/invalidated mappings
        have remote_mapping_id=None and must be recreated on the server via the
        normal create-mapping path. Failures never raise — they are recorded in
        mapping_sync_errors (keyed by mapping_id) so the persisted rows can be
        marked. Returns (registered_count, failures).
        """
        failures: dict[str, str] = {}
        if self.server is None:
            return (0, failures)

        registered = 0
        for mapping_id, mapping in list(self.mappings.items()):
            if mapping.remote_mapping_id is not None:
                continue
            if not mapping.source_output:
                # Unassigned mapping: nothing to register (not an error).
                continue
            if not mapping.source_device:
                # Rows persisted by older addon versions lack source_device;
                # recover it from the "<device-id>.<attribute>" output prefix
                # when possible, otherwise surface a sync error instead of
                # silently skipping.
                recovered_device = self._recover_source_device_from_output(mapping.source_output)
                if recovered_device is None:
                    message = (
                        "source device missing and not recoverable from "
                        f"source output '{mapping.source_output}'"
                    )
                    failures[mapping_id] = message
                    self.mapping_sync_errors[mapping_id] = message
                    LOGGER.warning(
                        "Cannot re-register mapping %s (%s -> %s.%s): %s",
                        mapping_id,
                        mapping.source_output,
                        mapping.target_object_name,
                        mapping.target_attribute,
                        message,
                    )
                    continue
                mapping = replace(mapping, source_device=recovered_device)
                self.mappings[mapping_id] = mapping
                LOGGER.info(
                    "Recovered source device %s for mapping %s from output prefix",
                    recovered_device,
                    mapping_id,
                )
            try:
                remote_mapping_id = self._create_remote_mapping(
                    source_device=mapping.source_device,
                    source_output=mapping.source_output,
                    target_object_id=mapping.target_object_id,
                    target_attribute=mapping.target_attribute,
                    component_mask=mapping.component_mask,
                )
            except Exception as err:
                message = str(err) or err.__class__.__name__
                failures[mapping_id] = message
                self.mapping_sync_errors[mapping_id] = message
                LOGGER.exception(
                    "Failed to re-register mapping %s (%s -> %s.%s)",
                    mapping_id,
                    mapping.source_output,
                    mapping.target_object_name,
                    mapping.target_attribute,
                )
                continue
            self.mappings[mapping_id] = replace(mapping, remote_mapping_id=remote_mapping_id)
            self.mapping_sync_errors.pop(mapping_id, None)
            registered += 1

        if registered:
            LOGGER.info("Re-registered %d mapping(s) with server", registered)
        return (registered, failures)

    @staticmethod
    def _recover_source_device_from_output(source_output: str) -> str | None:
        """Device id from a "<device-id>.<attribute>" source output, or None.

        Only a prefix that parses as the expected id format (UUID — the same
        check _normalize_source_output uses to detect an already-prefixed
        output) is trusted; anything else is unrecoverable.
        """
        prefix, separator, tail = source_output.partition(".")
        if not separator or not tail:
            return None
        try:
            UUID(prefix)
        except ValueError:
            return None
        return prefix

    def set_mapping_source(
        self,
        mapping_id: str,
        source_output: str,
        source_device: str | None,
    ) -> MappingDefinition:
        self._require_server()
        mapping = self.mappings.get(mapping_id)
        if mapping is None:
            raise KeyError(f"mapping not found: {mapping_id}")

        normalized_source_device = self._normalize_source_device(source_device) or mapping.source_device
        normalized_source_output = self._normalize_source_output(
            source_output,
            client_id=normalized_source_device,
        )
        if (
            normalized_source_output == mapping.source_output
            and normalized_source_device == mapping.source_device
        ):
            return mapping

        new_remote_mapping_id: str | None = None
        if normalized_source_output:
            if not normalized_source_device:
                raise ValueError("source device is required when assigning a source output")
            new_remote_mapping_id = self._create_remote_mapping(
                source_device=normalized_source_device,
                source_output=normalized_source_output,
                target_object_id=mapping.target_object_id,
                target_attribute=mapping.target_attribute,
                component_mask=mapping.component_mask,
            )

        if mapping.remote_mapping_id:
            self._remove_remote_mapping(mapping.remote_mapping_id)

        updated_mapping = MappingDefinition(
            mapping_id=mapping.mapping_id,
            source_output=normalized_source_output,
            source_device=normalized_source_device if normalized_source_output else None,
            target_object_id=mapping.target_object_id,
            target_object_name=mapping.target_object_name,
            target_attribute=mapping.target_attribute,
            component_mask=mapping.component_mask,
            remote_mapping_id=new_remote_mapping_id,
        )
        self.mappings[mapping_id] = updated_mapping

        LOGGER.info(
            "Mapping source updated: %s -> %s.%s",
            normalized_source_output or "(unassigned)",
            updated_mapping.target_object_name,
            updated_mapping.target_attribute,
        )
        return updated_mapping

    def default_mappings_for_object_type(self, object_type: str) -> tuple[str, ...]:
        """Return the default target attributes to map for a Blender object type.

        Falls back to a generic position + rotation default for object types that
        do not have an explicit entry in DEFAULT_MAPPINGS_BY_OBJECT_TYPE.
        """
        normalized = str(object_type or "").strip().upper()
        return DEFAULT_MAPPINGS_BY_OBJECT_TYPE.get(normalized, DEFAULT_MAPPING_ATTRIBUTES)

    def create_default_mappings(
        self,
        targets: list[DefaultMappingTarget],
        object_type: str,
        client_id: str | None = None,
    ) -> DefaultMappingResult:
        """Create the standard set of mappings for one or more objects of a type.

        Source resolution: if `client_id` is provided it is used directly;
        otherwise, if exactly one connected client advertises any outputs, that
        client is used. Each target attribute is wired to the advertising
        client's output whose name matches the attribute kind (e.g. `position`
        -> `<client>.motion.position`, `rotation_quaternion` ->
        `<client>.motion.rotation`). Existing mappings for the same
        (object, attribute) are skipped, never duplicated. If a source cannot be
        resolved at all, nothing is created and `resolution_error` is set.
        """
        self._require_server()

        result = DefaultMappingResult(created=[], skipped_existing=[], unresolved=[])

        resolved_client = self._resolve_default_source_client(client_id)
        if resolved_client is None:
            result.resolution_error = (
                "No source could be resolved. Connect a device and select a client, "
                "or ensure exactly one device is advertising attributes."
            )
            return result

        attributes = self.default_mappings_for_object_type(object_type)
        client_outputs = set(self._client_source_outputs.get(resolved_client) or ())
        existing_targets = {
            (mapping.target_object_id, mapping.target_attribute)
            for mapping in self.mappings.values()
        }

        for target in targets:
            for target_attribute in attributes:
                key = (target.object_id, target_attribute)
                if key in existing_targets:
                    result.skipped_existing.append(
                        f"{target.object_name}.{target_attribute}"
                    )
                    continue

                source_output = self._match_default_source_output(
                    target_attribute,
                    client_outputs,
                )
                if not source_output:
                    result.unresolved.append(f"{target.object_name}.{target_attribute}")
                    continue

                mapping = self.add_mapping(
                    source_output=source_output,
                    source_device=resolved_client,
                    target_object_id=target.object_id,
                    target_object_name=target.object_name,
                    target_attribute=target_attribute,
                    component_mask=(),
                )
                result.created.append(mapping)
                existing_targets.add(key)

        if not result.created and not result.skipped_existing and result.unresolved:
            result.resolution_error = (
                "Connected device does not advertise outputs for the default "
                "attributes; no mappings were created."
            )

        return result

    def _resolve_default_source_client(self, client_id: str | None) -> str | None:
        normalized = self._normalize_source_device(client_id)
        if normalized:
            if normalized in self._client_names:
                return normalized
            return None

        # Auto-resolve to the sole client that advertises at least one output.
        advertising = [
            cid
            for cid, outputs in self._client_source_outputs.items()
            if outputs
        ]
        if len(advertising) == 1:
            return advertising[0]
        return None

    def _match_default_source_output(
        self,
        target_attribute: str,
        client_outputs: set[str],
    ) -> str:
        keywords = _DEFAULT_SOURCE_OUTPUT_KEYWORDS.get(target_attribute)
        if not keywords:
            return ""
        # Deterministic: sort so a multi-match never flaps between runs.
        for source_output in sorted(client_outputs):
            tail = source_output.partition(".")[2] or source_output
            tail_lower = tail.lower()
            if any(keyword in tail_lower for keyword in keywords):
                return source_output
        return ""

    def capture_event(self, kind: str, payload: Any) -> None:
        self._event_log.append(
            {
                "timestamp_ns": self._now_ns(),
                "kind": kind,
                "payload": payload,
            }
        )
        LOGGER.debug("Event captured: %s", kind)

    def capture_mode_event(self, event: dict[str, Any]) -> None:
        # Log-only. `self.mode` is owned by the Blender main thread via
        # refresh_runtime_state_from_server(), which polls the authoritative
        # server.mode() every timer tick (~8ms). This handler runs on the SDK
        # event-poller *background* thread; mutating self.mode here made it a
        # second writer and the source of cross-thread mode races. The
        # main-thread poll is both faster and the single source of truth, so we
        # no longer mutate state here — we only surface the event for diagnostics.
        mode_value = str(event.get("mode") or "").strip()
        mapped_mode = self._mode_from_server_value(mode_value)
        if mapped_mode is not None and mapped_mode != self.mode:
            LOGGER.debug("Mode event from server (applied on main thread): %s", mapped_mode.value)

    def capture_client_event(self, event: dict[str, Any]) -> None:
        # Log-only. The source/client catalog (_client_names,
        # _client_source_outputs, _source_outputs) is owned by the Blender main
        # thread via refresh_sources_from_server(), which rebuilds it from the
        # authoritative server.sessions() every timer tick. This handler runs on
        # the SDK event-poller *background* thread; mutating the catalog here was
        # a redundant second writer and the root of the cross-thread catalog
        # races (KeyError / dict-changed-size, ping-ponging entries). It is now a
        # no-op signal — the main-thread refresh is the single source of truth.
        client_id = self._extract_client_id(event) or "unknown"
        kind = str(event.get("kind") or event.get("event") or "unknown").strip().lower()
        LOGGER.debug(
            "Client event from server (applied on main thread): kind=%s client_id=%s",
            kind,
            client_id,
        )

    def capture_attribute_batch(
        self,
        batch: list[dict[str, Any]],
        timestamp_ns: int | None = None,
    ) -> list[TrackSample]:
        batch_ts = timestamp_ns or self._now_ns()
        captured: list[TrackSample] = []
        persist_samples = self.mode == RunMode.RECORDING
        for event in batch:
            object_id = str(event.get("object_id") or "").strip() or None
            object_name = str(event.get("object") or "").strip()
            attribute_name = str(event.get("attribute") or "").strip()
            if not (object_name or object_id) or not attribute_name:
                continue

            value = event.get("value")
            if isinstance(value, tuple):
                value = list(value)

            sample = TrackSample(
                timestamp_ns=batch_ts,
                object_name=object_name or (object_id or ""),
                attribute_name=attribute_name,
                value=value,
                object_id=object_id,
            )
            if persist_samples:
                self.samples.append(sample)
            self._pending_samples.append(sample)
            captured.append(sample)

        if captured:
            if not self._seen_attribute_batches:
                self._seen_attribute_batches = True
                LOGGER.info("Receiving runtime attribute updates")
            LOGGER.debug("Captured attribute batch samples: %d", len(captured))

        return captured

    def client_items(self) -> list[tuple[str, str, str]]:
        # The SDK event-pump thread may mutate _client_names concurrently, so
        # snapshot it atomically (dict(...) is a single GIL-held copy) before
        # iterating. Iterating the live dict risks a KeyError between sorted()
        # and the lookup, or "dictionary changed size during iteration",
        # leaking out of Blender's enum callbacks. See state-sync stability work.
        names = dict(self._client_names)
        return [
            (client_id, names[client_id], f"Advertised client {names[client_id]}")
            for client_id in sorted(names)
        ]

    def source_output_items(self, client_id: str | None = None) -> list[tuple[str, str, str]]:
        if client_id:
            # Atomic dict snapshot, then atomic set copy of the entry.
            by_client = dict(self._client_source_outputs)
            outputs = set(by_client.get(client_id) or ())
        else:
            outputs = set(self._source_outputs)

        items: list[tuple[str, str, str]] = []
        for source_output in sorted(outputs):
            display_label, description = self._format_source_output_display(source_output)
            items.append((source_output, display_label, description))
        return items

    def source_catalog_revision(self) -> int:
        return self._source_catalog_revision

    def source_catalog_dirty(self) -> bool:
        return self._source_catalog_dirty

    def refresh_sources_from_server(self) -> bool:
        if self.server is None:
            return False

        try:
            sessions = self.server.sessions()
        except Exception as err:
            self.last_sources_error = f"sessions: {str(err) or err.__class__.__name__}"
            LOGGER.exception("Failed to refresh sessions from server")
            return False

        if not isinstance(sessions, list):
            self.last_sources_error = "sessions: unexpected payload"
            return False

        merged_names: dict[str, str] = {}
        merged_outputs: dict[str, set[str]] = {}
        for session in sessions:
            if not isinstance(session, dict):
                continue
            state = str(session.get("state") or "").strip().lower()
            if state == "closed":
                continue

            client_id = self._extract_client_id(session)
            if not client_id:
                continue

            client_name = str(session.get("device_name") or client_id).strip() or client_id
            if client_id not in merged_names or merged_names[client_id] == client_id:
                merged_names[client_id] = client_name

            raw_advertised = session.get("advertised_attributes") or []
            if isinstance(raw_advertised, dict):
                raw_advertised = list(raw_advertised.values())
            elif not isinstance(raw_advertised, (list, tuple, set)):
                raw_advertised = [raw_advertised] if raw_advertised else []

            normalized_outputs = merged_outputs.setdefault(client_id, set())
            for attribute in raw_advertised:
                source_output = self._normalize_source_output(str(attribute), client_id=client_id)
                if source_output:
                    normalized_outputs.add(source_output)

        flattened_outputs: set[str] = set()
        for outputs in merged_outputs.values():
            flattened_outputs.update(outputs)

        changed = (
            merged_names != self._client_names
            or merged_outputs != self._client_source_outputs
            or flattened_outputs != self._source_outputs
        )
        mapping_changed = self._clear_disconnected_mapping_sources(set(merged_names.keys()))
        changed = changed or mapping_changed
        if changed:
            self._client_names = merged_names
            self._client_source_outputs = merged_outputs
            self._rebuild_source_outputs()
            self._bump_source_catalog_revision()
            self._source_catalog_dirty = False
            LOGGER.info(
                "Source catalog replaced from server sessions: clients=%d attributes=%d",
                len(self._client_names),
                len(self._source_outputs),
            )
        else:
            self._source_catalog_dirty = False
        self.last_sources_refresh = time.monotonic()
        self.last_sources_error = None
        return changed

    def refresh_runtime_state_from_server(self) -> bool:
        if self.server is None:
            return False

        changed = False
        refresh_failed = False

        try:
            mode_value = str(self.server.mode()).strip()
        except Exception as err:
            mode_value = ""
            refresh_failed = True
            self.last_runtime_error = f"mode: {str(err) or err.__class__.__name__}"
            LOGGER.exception("Failed to read server mode")
        mapped_mode = self._mode_from_server_value(mode_value)
        if mapped_mode is not None and mapped_mode != self.mode:
            self.mode = mapped_mode
            changed = True
            LOGGER.info("Mode synchronized from server poll: %s", self.mode.value)

        try:
            raw_metrics = self.server.metrics()
        except Exception as err:
            raw_metrics = None
            refresh_failed = True
            self.last_runtime_error = f"metrics: {str(err) or err.__class__.__name__}"
            LOGGER.exception("Failed to read server metrics")
        if hasattr(raw_metrics, 'accepted_sessions'):
            # ServerMetrics dataclass from modern SDK
            metrics = (
                int(raw_metrics.accepted_sessions),
                int(raw_metrics.rejected_sessions),
                int(raw_metrics.motion_datagrams),
                int(raw_metrics.motion_updates),
                int(raw_metrics.signaling_messages),
                int(raw_metrics.scheduler_ticks),
                int(raw_metrics.publish_ticks),
            )
        elif isinstance(raw_metrics, tuple) and len(raw_metrics) == 7:
            metrics = tuple(int(value) for value in raw_metrics)
            previous_metrics = self._last_metrics
            self._last_metrics = metrics

            # Avoid noisy per-tick INFO logs: ticks/publishes advance continuously.
            # Log INFO only when high-signal counters change.
            if previous_metrics is not None and metrics[:5] != previous_metrics[:5]:
                LOGGER.info(
                    "Server metrics: accepted=%d rejected=%d datagrams=%d updates=%d signaling=%d",
                    metrics[0],
                    metrics[1],
                    metrics[2],
                    metrics[3],
                    metrics[4],
                )
            # Keep occasional lifecycle heartbeat at DEBUG when tick buckets advance.
            elif (
                previous_metrics is None
                or (metrics[5] // 1200) != (previous_metrics[5] // 1200)
            ):
                LOGGER.debug(
                    "Server metrics heartbeat: ticks=%d publishes=%d",
                    metrics[5],
                    metrics[6],
                )

        if not refresh_failed:
            self.last_runtime_refresh = time.monotonic()
            self.last_runtime_error = None

        return changed

    def drain_pending_samples(self, limit: int = 256) -> list[TrackSample]:
        drained: list[TrackSample] = []
        for _ in range(limit):
            if not self._pending_samples:
                break
            drained.append(self._pending_samples.popleft())
        return drained

    def clear_samples(self) -> None:
        self.samples.clear()
        self._pending_samples.clear()

    def drain_host_requests(self) -> list[dict[str, Any]]:
        """Pull DCC-side actions the companion UI requested (resync, video, bake).

        These are executed by the addon on Blender's main thread — the runtime can
        only enqueue them. Returns [] when no server is running.
        """
        if self.server is None:
            return []
        try:
            return list(self.server.drain_host_requests())
        except Exception:
            LOGGER.exception("Failed to drain host requests")
            return []

    def build_run(self, name: str, metadata: dict[str, Any] | None = None) -> MotionStageRun:
        return MotionStageRun(
            name=name,
            created_at=self._now_iso(),
            mappings=list(self.mappings.values()),
            samples=list(self.samples),
            metadata=metadata or {},
        )

    def save_run(
        self,
        path: str | Path,
        name: str,
        metadata: dict[str, Any] | None = None,
    ) -> MotionStageRun:
        run = self.build_run(name=name, metadata=metadata)
        save_run_file(path, run)
        return run

    def load_run(self, path: str | Path) -> MotionStageRun:
        run = load_run_file(path)
        self.loaded_run = run
        self.mappings = {
            mapping.mapping_id: MappingDefinition(
                mapping_id=mapping.mapping_id,
                source_output=mapping.source_output,
                source_device=mapping.source_device,
                target_object_id=mapping.target_object_id,
                target_object_name=mapping.target_object_name,
                target_attribute=mapping.target_attribute,
                component_mask=mapping.component_mask,
                remote_mapping_id=None,
            )
            for mapping in run.mappings
        }
        self.clear_samples()
        self.samples.extend(run.samples)
        return run

    def build_loaded_run_keyframes(
        self,
        fps: int = 24,
        start_frame: int = 1,
    ) -> list[KeyframePoint]:
        if self.loaded_run is None:
            return []
        return build_keyframe_plan(self.loaded_run.samples, fps=fps, start_frame=start_frame)

    # --- Video streaming ---

    def start_video_streaming(
        self,
        width: int,
        height: int,
        fps: int,
        source_object_name: str | None = None,
    ) -> None:
        """Initialize the encoder and viewport capture for video streaming."""
        self._require_server()
        from .capture import ViewportCapture
        from motionstage_sdk import (
            ColorPrimaries,
            DynamicRange,
            TransferFunction,
            VideoStreamDescriptor,
        )

        self._video_width = width
        self._video_height = height
        self._video_fps = fps
        requested_pixel_format = os.environ.get("MOTIONSTAGE_VIDEO_PIXEL_FORMAT", "").strip().lower()
        self._video_pixel_format = "bgra" if requested_pixel_format == "bgra" else "rgba"
        self._video_source_object_name = (source_object_name or "").strip() or None

        self.server.set_master_video_descriptor(
            VideoStreamDescriptor(
                width=width,
                height=height,
                fps=fps,
                dynamic_range=DynamicRange.SDR,
                color_primaries=ColorPrimaries.BT709,
                transfer=TransferFunction.SRGB,
                bit_depth=8,
            )
        )

        self._video_capture = ViewportCapture(
            width,
            height,
            camera_object_name=self._video_source_object_name,
        )
        self._video_streaming = True
        self._last_video_push_ns = None
        if self._video_source_object_name:
            LOGGER.info(
                "Video streaming started: %dx%d @ %dfps (source=%s)",
                width,
                height,
                fps,
                self._video_source_object_name,
            )
        else:
            LOGGER.info("Video streaming started: %dx%d @ %dfps", width, height, fps)
        LOGGER.info("Video pixel format: %s", self._video_pixel_format.upper())

    def stop_video_streaming(self) -> None:
        """Tear down viewport capture."""
        self._video_streaming = False
        self._last_video_push_ns = None
        if self._video_capture is not None:
            self._video_capture.free()
            self._video_capture = None
        LOGGER.info("Video streaming stopped")

    @property
    def video_streaming(self) -> bool:
        return self._video_streaming

    @property
    def video_capture(self) -> Any | None:
        return self._video_capture

    def push_captured_frame(self, context: Any) -> None:
        """Render the scene, read pixels, and push to the encoder.

        Call from the POST_PIXEL draw handler.
        """
        if not self._video_streaming or self._video_capture is None:
            return
        if self.server is None:
            return

        frame_data = self._video_capture.capture_frame(context)
        if frame_data is None:
            return

        try:
            timestamp_ns = time.time_ns()
            push_bgra = getattr(self.server, "push_video_frame_bgra", None)
            if self._video_pixel_format == "bgra" and callable(push_bgra):
                push_bgra(frame_data, timestamp_ns)
            else:
                self.server.push_video_frame(frame_data, timestamp_ns)
            self._last_video_push_ns = timestamp_ns
        except Exception:
            LOGGER.debug("Failed to push video frame", exc_info=True)

    def video_peer_count(self) -> int:
        if self.server is None:
            return 0
        try:
            return self.server.video_peer_count()
        except Exception:
            return 0

    def video_stream_status(self) -> tuple[str, int | None]:
        if self.server is None or not self._video_streaming or self._video_capture is None:
            return (VIDEO_STATUS_UNAVAILABLE, None)

        now_ns = time.time_ns()
        last_frame_age_ms: int | None = None
        if self._last_video_push_ns is not None:
            last_frame_age_ms = max(0, int((now_ns - self._last_video_push_ns) / 1_000_000))

        has_recent_frame = (
            self._last_video_push_ns is not None
            and (now_ns - self._last_video_push_ns) <= VIDEO_STREAM_ACTIVITY_WINDOW_NS
        )
        has_viewers = self.video_peer_count() > 0
        if has_viewers and has_recent_frame:
            return (VIDEO_STATUS_STREAMING, last_frame_age_ms)

        return (VIDEO_STATUS_CONFIGURED, last_frame_age_ms)

    def snapshot(self) -> ServiceSnapshot:
        video_peer_count = self.video_peer_count()
        video_status, video_last_frame_age_ms = self.video_stream_status()
        return ServiceSnapshot(
            is_connected=self.server is not None,
            endpoint=self.endpoint,
            mode=self.mode,
            mapping_count=len(self.mappings),
            sample_count=len(self.samples),
            loaded_run_name=self.loaded_run.name if self.loaded_run else None,
            video_streaming=self._video_streaming,
            video_peer_count=video_peer_count,
            video_status=video_status,
            video_last_frame_age_ms=video_last_frame_age_ms,
            last_sources_refresh=self.last_sources_refresh,
            last_sources_error=self.last_sources_error,
            last_runtime_refresh=self.last_runtime_refresh,
            last_runtime_error=self.last_runtime_error,
        )

    def _ensure_sdk_importable(self, sdk_path: str | None) -> None:
        candidates = self._sdk_path_candidates(sdk_path)
        # Insert in reverse so the first candidate retains highest priority at sys.path[0].
        for candidate in reversed(candidates):
            if candidate not in sys.path:
                sys.path.insert(0, candidate)

        if self._sdk_importable():
            return

        raise RuntimeError(
            "motionstage_sdk is not importable. Install it into Blender Python, "
            "or set MOTIONSTAGE_SDK_PATH, or set MotionStage SDK Path in the panel."
        )

    def _sdk_path_candidates(self, sdk_path: str | None) -> list[str]:
        candidates: list[str] = []
        if sdk_path:
            candidates.append(str(Path(sdk_path).expanduser()))

        # Prefer bundled SDK payload when available to avoid accidentally importing
        # stale system/user installs that may be ABI-incompatible with Blender.
        candidates.extend(self._bundled_sdk_path_candidates())

        for env_name in ("MOTIONSTAGE_SDK_PATH", "CINEMOTION_PYTHON_PATH"):
            env_value = os.environ.get(env_name, "").strip()
            if env_value:
                candidates.append(str(Path(env_value).expanduser()))

        deduped: list[str] = []
        seen: set[str] = set()
        for candidate in candidates:
            if candidate not in seen:
                seen.add(candidate)
                deduped.append(candidate)
        return deduped

    def _bundled_sdk_path_candidates(self) -> list[str]:
        addon_root = self._addon_root()
        bundled_site_packages = addon_root / "vendor" / "site-packages"
        if bundled_site_packages.exists():
            return [str(bundled_site_packages)]
        return []

    def _addon_root(self) -> Path:
        return Path(__file__).resolve().parent.parent

    def _sdk_importable(self) -> bool:
        return importlib.util.find_spec("motionstage_sdk") is not None

    def _build_server_from_sdk(self, **kwargs: Any) -> Any:
        try:
            from motionstage_sdk import MotionStageServer
        except Exception as err:  # pragma: no cover
            raise RuntimeError("motionstage_sdk failed to import") from err

        return MotionStageServer(**kwargs)

    def _require_server(self) -> None:
        if self.server is None:
            raise RuntimeError("MotionStage server is not connected")

    def _require_baseline_controls(self) -> None:
        missing = [
            method_name
            for method_name in (
                "reset_scene_to_baseline",
                "commit_scene_baseline",
                "commit_object_baseline",
            )
            if not hasattr(self.server, method_name)
        ]
        if missing:
            raise RuntimeError(
                "Connected MotionStage SDK build does not support baseline controls; rebuild SDK pydeps."
            )

    def _build_mapping_request(
        self,
        source_device: str,
        source_output: str,
        target_object_id: str,
        target_attribute: str,
        component_mask: tuple[int, ...],
    ) -> dict[str, Any]:
        if not self.scene_id:
            raise RuntimeError("scene is not synchronized; resync scene before creating mappings")
        return {
            "source_device": str(source_device),
            "source_output": source_output,
            "target_scene": str(self.scene_id),
            "target_object_id": str(target_object_id),
            "target_attribute": target_attribute,
            "component_mask": list(component_mask) if component_mask else None,
        }

    def _create_remote_mapping(
        self,
        source_device: str,
        source_output: str,
        target_object_id: str,
        target_attribute: str,
        component_mask: tuple[int, ...],
    ) -> str | None:
        request = self._build_mapping_request(
            source_device=source_device,
            source_output=source_output,
            target_object_id=target_object_id,
            target_attribute=target_attribute,
            component_mask=component_mask,
        )
        remote_mapping_id = self.server.create_mapping(request)
        return str(remote_mapping_id)

    def _remove_remote_mapping(self, remote_mapping_id: str) -> None:
        self.server.remove_mapping(str(remote_mapping_id))

    def _extract_client_id(self, event: dict[str, Any]) -> str | None:
        for key in ("device_id", "device", "client_id", "source_device"):
            raw_value = event.get(key)
            if raw_value is None:
                continue
            client_id = str(raw_value).strip()
            if client_id:
                return client_id
        return None

    def _normalize_source_output(self, source_output: str, client_id: str | None) -> str:
        normalized = source_output.strip()
        if not normalized:
            return ""
        if client_id:
            expected_prefix = f"{client_id}."
            if normalized.startswith(expected_prefix):
                return normalized
            prefix = normalized.split(".", 1)[0]
            try:
                UUID(prefix)
                return normalized
            except ValueError:
                return f"{client_id}.{normalized}"
        if "." in normalized:
            return normalized
        return normalized

    def _normalize_source_device(self, source_device: str | None) -> str | None:
        if source_device is None:
            return None
        normalized = str(source_device).strip()
        if normalized in {"", "__all__", "__none__"}:
            return None
        return normalized

    def _mode_from_server_value(self, value: str) -> RunMode | None:
        normalized = value.strip().lower()
        if normalized in {"idle", "stopped", "stop"}:
            return RunMode.STOPPED
        if normalized == "live":
            return RunMode.LIVE
        if normalized in {"recording", "record"}:
            return RunMode.RECORDING
        return None

    def _clear_disconnected_mapping_sources(self, connected_client_ids: set[str]) -> bool:
        changed = False
        for mapping_id, mapping in list(self.mappings.items()):
            source_device = (mapping.source_device or "").strip()
            if not source_device or source_device in connected_client_ids:
                continue

            if mapping.remote_mapping_id:
                self._remove_remote_mapping(mapping.remote_mapping_id)

            self.mappings[mapping_id] = MappingDefinition(
                mapping_id=mapping.mapping_id,
                source_output="",
                source_device=None,
                target_object_id=mapping.target_object_id,
                target_object_name=mapping.target_object_name,
                target_attribute=mapping.target_attribute,
                component_mask=mapping.component_mask,
                remote_mapping_id=None,
            )
            changed = True
            LOGGER.info(
                "Mapping source cleared due to disconnected client: mapping=%s target=%s.%s source_device=%s",
                mapping.mapping_id,
                mapping.target_object_name,
                mapping.target_attribute,
                source_device,
            )
        return changed

    def _rebuild_source_outputs(self) -> None:
        rebuilt: set[str] = set()
        for outputs in self._client_source_outputs.values():
            rebuilt.update(outputs)
        self._source_outputs = rebuilt

    def _bump_source_catalog_revision(self) -> None:
        self._source_catalog_revision += 1

    def _format_source_output_display(self, source_output: str) -> tuple[str, str]:
        prefix, separator, tail = source_output.partition(".")
        if separator and prefix in self._client_names:
            client_name = self._client_names[prefix]
            if tail:
                return (
                    f"{client_name}.{tail}",
                    f"Advertised source {client_name}.{tail} ({prefix})",
                )
            return (client_name, f"Advertised source {client_name} ({prefix})")
        return (source_output, f"Advertised source {source_output}")


def build_keyframe_plan(
    samples: list[TrackSample],
    fps: int,
    start_frame: int,
) -> list[KeyframePoint]:
    if fps <= 0:
        raise ValueError("fps must be greater than zero")
    if start_frame < 0:
        raise ValueError("start_frame must be >= 0")
    if not samples:
        return []

    first_timestamp = min(sample.timestamp_ns for sample in samples)
    points: list[KeyframePoint] = []
    for sample in samples:
        offset_seconds = (sample.timestamp_ns - first_timestamp) / 1_000_000_000
        frame = start_frame + int(round(offset_seconds * fps))
        points.append(
            KeyframePoint(
                frame=frame,
                object_name=sample.object_name,
                attribute_name=sample.attribute_name,
                value=sample.value,
            )
        )

    points.sort(key=lambda point: point.frame)
    return points
