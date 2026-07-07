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
    data_flow: str = "idle"
    recording_state: str = "inactive"
    recording_status: str = ""
    video_streaming: bool = False
    video_peer_count: int = 0
    video_status: str = "unavailable"
    video_last_frame_age_ms: int | None = None
    video_capture_warning: str | None = None
    last_event_time: float | None = None
    last_metrics_refresh: float | None = None
    last_metrics_error: str | None = None
    connected_since: float | None = None
    pump_alive: bool | None = None


@dataclass
class ServerEventApplication:
    """Outcome of one main-thread drain of the queued server events."""

    applied_events: int = 0
    catalog_changed: bool = False
    mode_changed: bool = False
    mappings_changed: bool = False
    recording_changed: bool = False

    @property
    def any_changed(self) -> bool:
        return bool(
            self.catalog_changed
            or self.mode_changed
            or self.mappings_changed
            or self.recording_changed
        )


VIDEO_STATUS_UNAVAILABLE = "unavailable"
VIDEO_STATUS_CONFIGURED = "configured"
VIDEO_STATUS_STREAMING = "streaming"
VIDEO_STREAM_ACTIVITY_WINDOW_NS = 2_000_000_000

# No-viewport blind spot: video capture only happens from a VIEW_3D POST_PIXEL
# draw handler (see addon.py), so if streaming is enabled while no VIEW_3D
# area is visible anywhere, that handler never fires and zero frames are ever
# produced even though video_status keeps reading "configured"/"streaming"
# forever. addon.py polls area visibility from its own (bpy-dependent)
# main-thread timer -- which keeps running regardless of viewport visibility
# -- and reports it here via note_view3d_area_presence(). This is
# staleness-based, not a one-shot latch: a viewport that closes mid-stream
# (after frames were already flowing) must warn too, so the policy always
# measures elapsed time since the LAST successful frame push (falling back to
# the streaming-start time when no frame has ever been pushed) rather than
# permanently disarming after the first frame. Grace period before warning:
# gives a legitimately-just-enabled stream (or a viewport that is about to be
# opened / reopened) time to produce a frame.
VIDEO_NO_VIEWPORT_GRACE_S = 5.0

# Pixel format pushed to the encoder. RGBA is correct-by-default: capture.py's
# GPU readback (`fb.read_color(..., 4, 0, 'UBYTE')`) always yields R,G,B,A
# byte order, and the SDK's default push_video_frame path expects RGBA
# (encode_rgba). Override with MOTIONSTAGE_VIDEO_PIXEL_FORMAT=bgra only if a
# downstream encoder specifically requires BGRA -- doing so performs a real
# byte-level channel swap (capture.rgba_to_bgra) before pushing via
# push_video_frame_bgra, rather than just relabeling the same RGBA bytes.
DEFAULT_VIDEO_PIXEL_FORMAT = "rgba"
_VIDEO_PIXEL_FORMAT_ENV = "MOTIONSTAGE_VIDEO_PIXEL_FORMAT"
_VALID_VIDEO_PIXEL_FORMATS = frozenset({"rgba", "bgra"})


def resolve_video_pixel_format(
    env: Any = None,
    *,
    env_var: str = _VIDEO_PIXEL_FORMAT_ENV,
    default: str = DEFAULT_VIDEO_PIXEL_FORMAT,
) -> str:
    """The pixel format to push frames as: 'rgba' unless explicitly overridden.

    bpy-free / side-effect-free so the default and override behavior are
    unit-testable; ``env`` defaults to ``os.environ`` when not supplied (tests
    pass a plain dict). An unrecognized value is treated as unset (logged and
    ignored) rather than silently mismatching the actual buffer layout.
    """
    source = os.environ if env is None else env
    requested = str(source.get(env_var, "") or "").strip().lower()
    if not requested:
        return default
    if requested not in _VALID_VIDEO_PIXEL_FORMATS:
        LOGGER.warning(
            "Ignoring invalid %s=%r (expected 'rgba' or 'bgra'); using default '%s'",
            env_var,
            requested,
            default,
        )
        return default
    return requested


def compute_video_capture_warning(
    streaming: bool,
    has_view3d_area: bool,
    last_frame_monotonic: float | None,
    streaming_started_monotonic: float | None,
    now_monotonic: float,
    grace_s: float = VIDEO_NO_VIEWPORT_GRACE_S,
) -> str | None:
    """Warning for the "no VIEW_3D area visible" video-capture blind spot.

    Staleness-based, not a one-shot latch: this must also fire if a viewport
    that was open (and streaming frames fine) closes mid-stream, not just when
    zero frames were ever captured. So the reference point is always "how
    long ago did we last see healthy capture activity":

    * ``last_frame_monotonic`` -- monotonic time of the last successfully
      pushed frame, or None if none has ever been pushed yet.
    * Falls back to ``streaming_started_monotonic`` when no frame has ever
      been pushed, so a stream that never got its first frame still warns
      once the grace period elapses.

    Returns None while healthy: not streaming, a VIEW_3D area is currently
    visible (the capture handler can run, whatever is slow/wrong is a
    different problem), or the reference point above is still within
    ``grace_s``. Otherwise returns a human-readable warning instead of
    leaving the status silently reading "configured"/"streaming" forever.

    bpy-free so the policy is unit-testable; addon.py supplies
    ``has_view3d_area`` from a real area scan, and service.py supplies
    ``last_frame_monotonic`` updated on every successful frame push.
    """
    if not streaming or has_view3d_area:
        return None
    reference = last_frame_monotonic if last_frame_monotonic is not None else streaming_started_monotonic
    if reference is None:
        return None
    if (now_monotonic - reference) < grace_s:
        return None
    return (
        "No VIEW_3D viewport is visible; video capture is paused (the capture "
        "draw handler only runs while a 3D viewport is on screen)"
    )


# The control plane is event-driven: server state changes arrive as delegate
# callbacks (drained on the SDK's background thread, applied by the main-thread
# timer). Only metrics — which have no events — are still polled, at ~1 Hz.
# Connection health is therefore "recent activity": healthy while EITHER an
# event was applied recently OR the metrics poll keeps succeeding. The warning
# fires on a standing metrics error, or when no activity at all lands within
# this budget.
ACTIVITY_STALE_AFTER_S = 3.0

# Bounded size of the single ordered server-event queue. Generous headroom for
# a burst between two main-thread drains; hitting it flags an overflow resync
# rather than silently dropping the oldest event.
PENDING_SERVER_EVENTS_MAXLEN = 1024

# The SDK's event pump emits an initial scene snapshot at start, so at least
# one event lands within moments of a live connection. If none has EVER arrived
# this long after connecting, the drain thread is presumed frozen/dead even
# though the (independent) metrics poll may keep succeeding.
PUMP_STARTUP_GRACE_S = 5.0

# Composite server mode axes ({data_flow} x {recording}).
DATA_FLOW_IDLE = "idle"
DATA_FLOW_LIVE = "live"
RECORDING_INACTIVE = "inactive"
RECORDING_ACTIVE = "recording"
RECORDING_PLAYBACK = "playback"

_DATA_FLOW_VALUES = {DATA_FLOW_IDLE, DATA_FLOW_LIVE}
_RECORDING_VALUES = {RECORDING_INACTIVE, RECORDING_ACTIVE, RECORDING_PLAYBACK}

# Legacy composite mode string -> (data_flow, recording) axes. Emitted by
# older payloads that predate the explicit two-axis fields.
_LEGACY_MODE_AXES: dict[str, tuple[str, str]] = {
    "idle": (DATA_FLOW_IDLE, RECORDING_INACTIVE),
    "stopped": (DATA_FLOW_IDLE, RECORDING_INACTIVE),
    "stop": (DATA_FLOW_IDLE, RECORDING_INACTIVE),
    "live": (DATA_FLOW_LIVE, RECORDING_INACTIVE),
    "recording": (DATA_FLOW_LIVE, RECORDING_ACTIVE),
    "record": (DATA_FLOW_LIVE, RECORDING_ACTIVE),
    "playback": (DATA_FLOW_LIVE, RECORDING_PLAYBACK),
    "play": (DATA_FLOW_LIVE, RECORDING_PLAYBACK),
}


def refresh_health_warning(
    is_connected: bool,
    last_event_time: float | None,
    last_metrics_refresh: float | None,
    last_metrics_error: str | None,
    now_monotonic: float,
    connected_since: float | None = None,
    pump_alive: bool | None = None,
    stale_after_s: float = ACTIVITY_STALE_AFTER_S,
    pump_startup_grace_s: float = PUMP_STARTUP_GRACE_S,
) -> str | None:
    """Human-readable connection-health warning, or None when healthy.

    Event-driven semantics: events only fire when server state changes, so a
    quiet event plane is NOT unhealthy by itself — the ~1 Hz metrics poll acts
    as the liveness heartbeat. The warning fires when the metrics poll has a
    standing error, or when neither an event was applied nor a metrics poll
    succeeded within the staleness budget. bpy-free so the policy is
    unit-testable; the panel draw code passes snapshot fields plus
    time.monotonic().

    The metrics poll runs on the main thread and succeeds regardless of the
    SDK's background event-drain thread, so it is NOT a heartbeat for a frozen
    event pump. Two independent signals catch a dead pump:

    * ``pump_alive`` — a direct liveness probe of the SDK drain thread (True/
      False when determinable, None when the SDK exposes no signal); False
      while connected is an immediate warning.
    * the startup guard — the pump emits an initial snapshot on connect, so if
      ``connected_since`` is known and NO event has EVER been applied within
      ``pump_startup_grace_s`` of connecting, the pump is presumed frozen even
      while metrics keep polling.
    """
    if not is_connected:
        return None
    if pump_alive is False:
        return "Server event pump not running (control-plane updates frozen)"
    if last_metrics_error:
        return f"Metrics poll failing: {last_metrics_error}"
    if (
        last_event_time is None
        and connected_since is not None
        and (now_monotonic - connected_since) > pump_startup_grace_s
    ):
        return "No server events since connect (event pump may be frozen)"
    activity_times = [
        timestamp
        for timestamp in (last_event_time, last_metrics_refresh)
        if timestamp is not None
    ]
    if not activity_times:
        # Nothing drained or polled yet (just started); a persistent metrics
        # failure sets last_metrics_error instead.
        return None
    age = now_monotonic - max(activity_times)
    if age > stale_after_s:
        return f"Server not responding ({age:.1f}s since last event or metrics poll)"
    return None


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
        # Composite server mode: two axes plus the derived legacy RunMode kept
        # for the sample-apply / timer-cadence paths (playback rides as LIVE).
        self.mode: RunMode = RunMode.STOPPED
        self.data_flow: str = DATA_FLOW_IDLE
        self.recording_state: str = RECORDING_INACTIVE
        # Human-readable transport status from recording events ("Recording",
        # "Playback: playing", ...); empty when idle.
        self.recording_status: str = ""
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

        # Server events arrive on the SDK's background drain thread; the
        # delegate ONLY enqueues them here (single-writer rule: addon state is
        # mutated exclusively by the main-thread timer, which applies these
        # queues via apply_pending_server_events). deque append/popleft are
        # atomic, so no extra locking is needed.
        #
        # ONE ordered queue for every control-plane server event, tagged with
        # its kind and stamped with a local receive time. A single queue is
        # load-bearing for correctness: draining preserves true cross-kind
        # ARRIVAL ORDER, so a delta that arrived before a recovery snapshot is
        # applied before it (and does not get clobbered by the older snapshot).
        # Entries are (kind, payload, recv_monotonic).
        self._pending_server_events: deque[tuple[str, dict[str, Any], float]] = deque(
            maxlen=PENDING_SERVER_EVENTS_MAXLEN
        )
        # Set on the drain thread when the bounded queue is full and the oldest
        # event is about to be evicted. A poll-free design cannot silently drop
        # events (permanent divergence), so the next main-thread drain requests
        # a fresh resync to rebuild state wholesale.
        self._pending_events_overflow: bool = False
        # Count of resyncs triggered by queue overflow (diagnostics / tests).
        self._overflow_resync_count: int = 0
        # Highest snapshot seq applied so far (when the SDK stamps a seq on
        # snapshots); used to ignore stale deltas that predate a wholesale
        # reset. None until the first seq-bearing snapshot is applied.
        self._last_applied_snapshot_seq: int | None = None
        # Local monotonic time each mapping's CURRENT remote registration was
        # bound. A snapshot received BEFORE a mapping was (re)bound is stale
        # relative to that registration and must not unbind it (see
        # _reconcile_remote_mappings).
        self._mapping_bound_at: dict[str, float] = {}
        # Client-event kinds we have already warned about (log-once).
        self._logged_unknown_client_kinds: set[str] = set()

        # Connection health: monotonic timestamp of the last APPLIED server
        # event (set by the main-thread drain) and of the last successful
        # metrics poll (metrics have no events, so the ~1 Hz poll doubles as
        # the liveness heartbeat), plus the standing metrics-poll error (None
        # while healthy). Written only on the main thread (single-writer).
        self.last_event_time: float | None = None
        self.last_metrics_refresh: float | None = None
        self.last_metrics_error: str | None = None
        # Monotonic time the runtime connected (server started). Used by the
        # health policy's frozen-pump startup guard. None while disconnected.
        self._connected_at: float | None = None

        # Video streaming state
        self._video_capture: Any | None = None
        self._video_streaming: bool = False
        self._video_width: int = 1280
        self._video_height: int = 720
        self._video_fps: int = 24
        self._video_pixel_format: str = DEFAULT_VIDEO_PIXEL_FORMAT
        self._video_source_object_name: str | None = None
        self._last_video_push_ns: int | None = None
        # No-viewport blind-spot tracking (see compute_video_capture_warning).
        # has_view3d_area defaults True (optimistic) so a stream is never
        # falsely flagged before addon.py's timer has reported real area
        # visibility at least once. _last_video_frame_monotonic is the
        # staleness reference: it is stamped on every successful frame push
        # (not just the first) so a viewport that closes mid-stream re-arms
        # the warning instead of it staying permanently disarmed.
        self._video_streaming_started_monotonic: float | None = None
        self._video_has_view3d_area: bool = True
        self._last_video_frame_monotonic: float | None = None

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
        self.scene_id = None
        self._source_catalog_dirty = True
        self._seen_attribute_batches = False
        # Clear the event queue and sync/health state BEFORE binding the
        # delegate or starting the pump. Both bind_delegate() and start() emit
        # the initial scene snapshot (and early session_joined events) onto the
        # SDK drain thread the instant they run; resetting afterwards raced and
        # wiped that first snapshot, leaving the catalog/mode empty until the
        # next unrelated event.
        self._reset_runtime_sync_state()
        if self.delegate is not None:
            self.server.bind_delegate(self.delegate)
        self.endpoint = str(self.server.start())
        self._connected_at = time.monotonic()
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
        self._active_recording_path = None
        self._last_metrics = None
        self._source_catalog_dirty = True
        self._seen_attribute_batches = False
        self._companion_ui_port = None
        self._reset_runtime_sync_state()
        # Server-side registrations died with the server; keep the mapping
        # intent but forget the dead remote ids so a later start re-registers.
        self.invalidate_remote_mappings()
        self.mapping_sync_errors.clear()
        LOGGER.info("MotionStage service stopped")

    def _reset_runtime_sync_state(self) -> None:
        """Reset event/mode/health state on runtime start and stop."""
        self.mode = RunMode.STOPPED
        self.data_flow = DATA_FLOW_IDLE
        self.recording_state = RECORDING_INACTIVE
        self.recording_status = ""
        self.last_event_time = None
        self.last_metrics_refresh = None
        self.last_metrics_error = None
        self._connected_at = None
        self._pending_server_events.clear()
        self._pending_events_overflow = False
        self._last_applied_snapshot_seq = None
        self._mapping_bound_at.clear()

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

    def set_data_flow(self, live: bool) -> None:
        """Flip the data-flow axis (idle <-> live).

        Recording requires live data flow, so dropping to idle stops an active
        recording first. Uses the SDK's two-axis set_data_flow when present;
        current SDK builds only expose the legacy composite set_mode, whose
        "live"/"idle" values are exact data-flow-axis equivalents.
        """
        self._require_server()
        if not live and self.recording_state == RECORDING_ACTIVE:
            self.stop_recording()
        target = DATA_FLOW_LIVE if live else DATA_FLOW_IDLE
        setter = getattr(self.server, "set_data_flow", None)
        if callable(setter):
            setter(target)
        else:
            self.server.set_mode(target)
        # Optimistic local update; the authoritative mode_changed event
        # confirms (or corrects) it on the next main-thread drain.
        self.data_flow = target
        if not live:
            self.recording_state = RECORDING_INACTIVE
        self.mode = self._mode_from_axes(self.data_flow, self.recording_state)
        LOGGER.info("Data flow set to %s", target)

    def set_live_mode(self) -> None:
        self.set_data_flow(True)

    def set_stopped_mode(self) -> None:
        self.set_data_flow(False)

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
        """Start recording (requires the data-flow axis to already be live).

        Recording is the second mode axis and is deliberately NOT auto-enabled
        from idle: the UI disables Record while data flow is idle, and this
        guard keeps programmatic callers honest.
        """
        self._require_server()
        if self.data_flow != DATA_FLOW_LIVE:
            raise RuntimeError("data flow must be live before recording (set data flow to live first)")

        self.server.recording.start_recording(path)

        self.recording_state = RECORDING_ACTIVE
        self.mode = self._mode_from_axes(self.data_flow, self.recording_state)
        self._active_recording_path = path
        LOGGER.info("Recording started: %s", path)

    def stop_recording(self) -> str | None:
        self._require_server()
        self.server.recording.stop_recording()

        self.recording_state = RECORDING_INACTIVE
        self.mode = self._mode_from_axes(self.data_flow, self.recording_state)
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
        if remote_mapping_id:
            self._mark_mapping_bound(local_mapping_id)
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
        self._mark_mapping_unbound(mapping_id)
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
        self._mapping_bound_at.clear()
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
        # Drop bind stamps for mappings that no longer exist or lost their
        # registration; kept-intent mappings retain theirs, reregister restamps.
        for stale_id in [
            mid
            for mid in self._mapping_bound_at
            if mid not in rebuilt or not rebuilt[mid].remote_mapping_id
        ]:
            self._mapping_bound_at.pop(stale_id, None)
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
        self._mapping_bound_at.clear()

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
            self._mark_mapping_unbound(mapping_id)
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
            self._mark_mapping_bound(mapping_id)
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
        if new_remote_mapping_id:
            self._mark_mapping_bound(mapping_id)
        else:
            self._mark_mapping_unbound(mapping_id)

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

    # --- Server event intake (SDK drain thread: enqueue ONLY) ---------------
    #
    # The delegate callbacks run on the SDK's background drain thread. To keep
    # the single-writer rule (only the main-thread timer mutates addon state),
    # they append the raw payloads to thread-safe queues; the main thread
    # applies them via apply_pending_server_events(). The SDK pump is now a
    # real event stream (not the old racy poller), so events are the catalog /
    # mode / mapping / recording authority — the old per-tick polls are gone.

    def _enqueue_server_event(self, kind: str, payload: dict[str, Any]) -> None:
        """Append one tagged, receive-stamped event to the single ordered queue.

        Runs on the SDK drain thread. The queue is bounded; when it is full the
        oldest event would be silently evicted, so we flag an overflow instead
        and let the next main-thread drain recover with a fresh resync.
        """
        queue = self._pending_server_events
        if queue.maxlen is not None and len(queue) >= queue.maxlen:
            self._pending_events_overflow = True
        queue.append((kind, dict(payload), time.monotonic()))

    def capture_scene_snapshot(self, snapshot: dict[str, Any]) -> None:
        self._enqueue_server_event("scene_snapshot", snapshot)

    def capture_client_event(self, event: dict[str, Any]) -> None:
        self._enqueue_server_event("client_event", event)

    def capture_mapping_event(self, event: dict[str, Any]) -> None:
        self._enqueue_server_event("mapping_event", event)

    def capture_mode_event(self, event: dict[str, Any]) -> None:
        self._enqueue_server_event("mode_event", event)

    def capture_recording_event(self, event: dict[str, Any]) -> None:
        self._enqueue_server_event("recording_event", event)

    # --- Server event application (MAIN THREAD ONLY) ------------------------

    def apply_pending_server_events(self, limit: int = 256) -> ServerEventApplication:
        """Drain the queued server events and apply them (main thread only).

        Everything rides ONE ordered queue, so events are applied in true
        arrival order regardless of kind: a snapshot wholesale (re)initializes
        the client catalog, mode axes and mapping remote state, while deltas
        (client/mapping/mode/recording) patch incrementally — and a delta that
        arrived before a snapshot is applied before it, never clobbered by the
        older snapshot. Returns which state domains changed so the timer syncs
        UI properties / redraws only when needed.
        """
        result = ServerEventApplication()

        # Overflow recovery first: the bounded queue evicted the oldest
        # event(s), so surviving deltas may be against dropped state. Rebuild
        # wholesale before applying what remains.
        if self._pending_events_overflow:
            self._pending_events_overflow = False
            self._request_resync_after_overflow(result)

        dispatch: dict[str, Callable[[dict[str, Any], ServerEventApplication], None]] = {
            "scene_snapshot": self._apply_scene_snapshot,
            "client_event": self._apply_client_event,
            "mapping_event": self._apply_mapping_event,
            "mode_event": self._apply_mode_event,
            "recording_event": self._apply_recording_event,
        }
        queue = self._pending_server_events
        for _ in range(limit):
            if not queue:
                break
            kind, payload, recv_monotonic = queue.popleft()
            apply_one = dispatch.get(kind)
            if apply_one is None:
                LOGGER.debug("Dropping server event with unknown kind tag: %s", kind)
                continue
            # Stash the receive time so snapshot reconciliation can tell a stale
            # snapshot from a fresh one (see _reconcile_remote_mappings).
            payload["__recv_monotonic__"] = recv_monotonic
            # Defensive staleness guard: when the SDK stamps a seq, a delta
            # whose seq predates our last wholesale snapshot reset describes
            # state the snapshot already superseded — skip it.
            if kind != "scene_snapshot" and self._is_stale_delta(payload):
                continue
            result.applied_events += 1
            try:
                apply_one(payload, result)
            except Exception:
                LOGGER.exception(
                    "Failed to apply server event: %s",
                    payload.get("type") or payload.get("kind") or kind or "<unknown>",
                )
        if result.applied_events:
            self.last_event_time = time.monotonic()
        return result

    def _is_stale_delta(self, payload: dict[str, Any]) -> bool:
        """True when payload carries a seq at/below the last applied snapshot."""
        if self._last_applied_snapshot_seq is None:
            return False
        seq = payload.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool):
            return False
        if seq <= self._last_applied_snapshot_seq:
            LOGGER.debug(
                "Ignoring stale delta seq=%d (last snapshot seq=%d)",
                seq,
                self._last_applied_snapshot_seq,
            )
            return True
        return False

    def _request_resync_after_overflow(self, result: ServerEventApplication) -> None:
        """Recover from a dropped-event overflow by rebuilding state wholesale.

        The SDK exposes no public "re-request snapshot" entry point, so the
        catalog — the domain most affected by dropped client events — is rebuilt
        directly from the server's session list. (Mode/recording/mapping deltas
        lost to the overflow re-converge on the next natural snapshot; see
        caveats.)
        """
        self._overflow_resync_count += 1
        LOGGER.warning(
            "Server-event queue overflowed (cap=%d); requesting resync to recover dropped state",
            PENDING_SERVER_EVENTS_MAXLEN,
        )
        try:
            if self.resync_sources_from_server():
                result.catalog_changed = True
        except Exception:
            LOGGER.exception("Resync after server-event overflow failed")

    def _apply_scene_snapshot(
        self,
        snapshot: dict[str, Any],
        result: ServerEventApplication,
    ) -> None:
        """Wholesale (re)initialization from a full world snapshot.

        Fires at pump start, on delegate (re)bind, after scene loads and after
        event-stream lag: catalog, mode axes and mapping remote state are all
        rebuilt from the snapshot rather than patched incrementally.
        """
        seq = snapshot.get("seq")
        if isinstance(seq, int) and not isinstance(seq, bool):
            if self._last_applied_snapshot_seq is None or seq > self._last_applied_snapshot_seq:
                self._last_applied_snapshot_seq = seq

        sessions = snapshot.get("sessions") or []
        if not isinstance(sessions, list):
            sessions = []
        merged_names, merged_outputs = self._merge_session_rows(
            sessions,
            advertised_by_device=self._advertised_outputs_by_device(),
        )
        if self._replace_source_catalog(merged_names, merged_outputs):
            result.catalog_changed = True

        axes = self._axes_from_payload(snapshot)
        if axes is not None and self._apply_mode_axes(*axes):
            result.mode_changed = True

        remote_rows = snapshot.get("mappings") or []
        recv_monotonic = snapshot.get("__recv_monotonic__")
        if isinstance(remote_rows, list) and self._reconcile_remote_mappings(
            remote_rows,
            snapshot_recv_monotonic=recv_monotonic if isinstance(recv_monotonic, (int, float)) else None,
        ):
            result.mappings_changed = True

    # Client-event kind vocabularies. Only these upsert/remove kinds mutate the
    # catalog; any other kind is ignored (and warned about once) rather than
    # fabricating a ghost catalog entry.
    _CLIENT_UPSERT_KINDS = frozenset({"upsert", "session_joined", "joined", "added"})
    _CLIENT_REMOVE_KINDS = frozenset({"removed", "session_left", "left"})

    def _apply_client_event(
        self,
        event: dict[str, Any],
        result: ServerEventApplication,
    ) -> None:
        """Patch the client/source catalog from one session_joined/left delta.

        Only explicit join/upsert and remove kinds touch the catalog. Host
        sessions (the in-process DCC) and closed sessions are never clients, so
        they must not enter the catalog; unknown kinds are ignored (logged once)
        rather than fabricating a ghost entry from an event of unknown meaning.
        """
        kind = str(event.get("kind") or event.get("event") or "").strip().lower()
        client_id = self._extract_client_id(event)
        if not client_id:
            LOGGER.debug("Ignoring client event without a device id: %s", event)
            return

        if kind in self._CLIENT_REMOVE_KINDS:
            merged_names = dict(self._client_names)
            merged_outputs = {
                existing_id: set(outputs)
                for existing_id, outputs in self._client_source_outputs.items()
            }
            merged_names.pop(client_id, None)
            merged_outputs.pop(client_id, None)
            if self._replace_source_catalog(merged_names, merged_outputs):
                result.catalog_changed = True
            return

        if kind not in self._CLIENT_UPSERT_KINDS:
            if kind not in self._logged_unknown_client_kinds:
                self._logged_unknown_client_kinds.add(kind)
                LOGGER.warning(
                    "Ignoring client event with unrecognized kind: %s", kind or "<none>"
                )
            return

        # An upsert for the host session or a closed session is not a client;
        # never let it into the catalog.
        if event.get("is_host"):
            LOGGER.debug("Ignoring host session in client event: %s", client_id)
            return
        if str(event.get("state") or "").strip().lower() == "closed":
            LOGGER.debug("Ignoring closed session in client event: %s", client_id)
            return

        merged_names = dict(self._client_names)
        merged_outputs = {
            existing_id: set(outputs)
            for existing_id, outputs in self._client_source_outputs.items()
        }
        client_name = str(event.get("device_name") or client_id).strip() or client_id
        merged_names[client_id] = client_name
        raw_advertised = self._normalize_advertised(event.get("advertised_attributes"))
        if not raw_advertised:
            # Join events carry identity but not the advertised outputs; enrich
            # from the server's client catalog (one lookup per event —
            # event-triggered, not a poll).
            raw_advertised = self._advertised_outputs_by_device().get(client_id, [])
        outputs = merged_outputs.setdefault(client_id, set())
        for attribute in raw_advertised:
            source_output = self._normalize_source_output(attribute, client_id=client_id)
            if source_output:
                outputs.add(source_output)

        if self._replace_source_catalog(merged_names, merged_outputs):
            result.catalog_changed = True

    def _apply_mode_event(
        self,
        event: dict[str, Any],
        result: ServerEventApplication,
    ) -> None:
        axes = self._axes_from_payload(event)
        if axes is None:
            LOGGER.debug("Ignoring mode event without usable axes: %s", event)
            return
        if self._apply_mode_axes(*axes):
            result.mode_changed = True

    def _apply_mapping_event(
        self,
        event: dict[str, Any],
        result: ServerEventApplication,
    ) -> None:
        """Reconcile local mapping rows with one remote mapping event.

        Local rows are persisted INTENT; the remote registration is runtime
        state. A remote removal/release unbinds the dead remote id and surfaces
        a sync_error on the row; a remote creation matching an unbound local
        mapping's intent adopts the remote id (e.g. another operator surface
        re-registered it) and clears the error.
        """
        kind = str(event.get("kind") or event.get("type") or "").strip().lower()
        kind = kind.removeprefix("mapping_")

        if kind in {"removed", "released"}:
            remote_id = str(event.get("mapping_id") or "").strip()
            if not remote_id:
                return
            if kind == "removed":
                message = "mapping removed on server"
            else:
                reason = str(event.get("reason") or "").strip()
                message = f"mapping released by server: {reason}" if reason else "mapping released by server"
            if self._unbind_remote_mapping(remote_id, message):
                result.mappings_changed = True
            return

        if kind in {"created", "updated"}:
            summary = event.get("mapping")
            if isinstance(summary, dict) and self._adopt_remote_mapping(summary):
                result.mappings_changed = True
            return

        # lock_changed and unknown kinds carry no local state to reconcile.
        LOGGER.debug("Ignoring mapping event kind: %s", kind or "<none>")

    def _apply_recording_event(
        self,
        event: dict[str, Any],
        result: ServerEventApplication,
    ) -> None:
        kind = str(event.get("kind") or event.get("type") or "").strip().lower()
        if kind == "recording_started":
            status = "Recording"
        elif kind == "recording_stopped":
            frame_count = event.get("frame_count")
            try:
                status = f"Recorded {int(frame_count)} frame(s)" if frame_count is not None else ""
            except (TypeError, ValueError):
                status = ""
        elif kind == "playback_changed":
            state = str(event.get("state") or "").strip().lower()
            status = "" if state in {"", "stopped"} else f"Playback: {state}"
        else:
            # Take catalog changes (take_registered/selected/deleted) and
            # unknown kinds don't affect the transport status line.
            return
        if status != self.recording_status:
            self.recording_status = status
            result.recording_changed = True

    def _apply_mode_axes(self, data_flow: str, recording_state: str) -> bool:
        if data_flow == self.data_flow and recording_state == self.recording_state:
            return False
        self.data_flow = data_flow
        self.recording_state = recording_state
        self.mode = self._mode_from_axes(data_flow, recording_state)
        LOGGER.info(
            "Mode synchronized from server event: data_flow=%s recording=%s",
            data_flow,
            recording_state,
        )
        return True

    @staticmethod
    def _mode_from_axes(data_flow: str, recording_state: str) -> RunMode:
        if data_flow != DATA_FLOW_LIVE:
            return RunMode.STOPPED
        if recording_state == RECORDING_ACTIVE:
            return RunMode.RECORDING
        # Playback keeps the data plane flowing; RunMode has no playback value,
        # so it rides as LIVE for the timer-cadence / sample-apply paths.
        return RunMode.LIVE

    @staticmethod
    def _axes_from_payload(payload: dict[str, Any]) -> tuple[str, str] | None:
        """(data_flow, recording) axes from a mode event/snapshot payload.

        Modern payloads carry both axes explicitly; legacy ones only the
        composite "mode" string, which maps 1:1 onto the axes.
        """
        data_flow = str(payload.get("data_flow") or "").strip().lower()
        recording = str(payload.get("recording") or "").strip().lower()
        if data_flow in _DATA_FLOW_VALUES and recording in _RECORDING_VALUES:
            return (data_flow, recording)
        mode_value = str(payload.get("mode") or "").strip().lower()
        return _LEGACY_MODE_AXES.get(mode_value)

    def _mark_mapping_bound(self, mapping_id: str) -> None:
        """Record when a mapping's current remote registration was bound."""
        self._mapping_bound_at[mapping_id] = time.monotonic()

    def _mark_mapping_unbound(self, mapping_id: str) -> None:
        self._mapping_bound_at.pop(mapping_id, None)

    def _unbind_remote_mapping(self, remote_id: str, message: str) -> bool:
        """Clear a dead remote registration from any local mapping holding it."""
        changed = False
        for mapping_id, mapping in list(self.mappings.items()):
            if mapping.remote_mapping_id != remote_id:
                continue
            self.mappings[mapping_id] = replace(mapping, remote_mapping_id=None)
            self._mark_mapping_unbound(mapping_id)
            self.mapping_sync_errors[mapping_id] = message
            changed = True
            LOGGER.info(
                "Remote mapping %s gone (%s); local mapping %s unbound",
                remote_id,
                message,
                mapping_id,
            )
        return changed

    def _adopt_remote_mapping(self, summary: dict[str, Any]) -> bool:
        """Bind a remote mapping row to a matching unbound local mapping."""
        remote_id = str(summary.get("mapping_id") or "").strip()
        if not remote_id:
            return False
        if any(m.remote_mapping_id == remote_id for m in self.mappings.values()):
            return False
        source_device = str(summary.get("source_device") or "").strip()
        normalized_output = self._normalize_source_output(
            str(summary.get("source_output") or ""),
            client_id=source_device or None,
        )
        target_object = str(summary.get("target_object") or summary.get("target_object_id") or "").strip()
        target_attribute = str(summary.get("target_attribute") or "").strip()
        for mapping_id, mapping in self.mappings.items():
            if mapping.remote_mapping_id is not None:
                continue
            if (
                mapping.target_object_id == target_object
                and mapping.target_attribute == target_attribute
                and mapping.source_output == normalized_output
                and (mapping.source_device or "") == source_device
            ):
                self.mappings[mapping_id] = replace(mapping, remote_mapping_id=remote_id)
                self._mark_mapping_bound(mapping_id)
                self.mapping_sync_errors.pop(mapping_id, None)
                LOGGER.info(
                    "Adopted remote mapping %s for local mapping %s",
                    remote_id,
                    mapping_id,
                )
                return True
        return False

    def _reconcile_remote_mappings(
        self,
        remote_rows: list[Any],
        snapshot_recv_monotonic: float | None = None,
    ) -> bool:
        """Wholesale remote-registration reconcile from a snapshot's mappings.

        The snapshot's mapping list is the authoritative remote set, BUT a
        snapshot is produced asynchronously and can be stale: it may have been
        generated by the server before we locally (re)registered a mapping
        (e.g. reregister_unbound_mappings() runs at runtime start, after the
        initial snapshot was already emitted). Unbinding a fresh local
        registration merely because it is absent from an older snapshot fights
        the rehydration flow and stamps a false sync_error.

        Guard: only unbind a locally-registered mapping on ABSENCE when we can
        prove the snapshot is at least as new as that registration — i.e. the
        snapshot was received at/after the mapping was bound. When the snapshot
        predates the local bind (or its receive time is unknown), the mapping is
        left intact and marked for re-verify instead. Remote rows matching an
        unbound local mapping's intent are always adopted.
        """
        remote_by_id: dict[str, dict[str, Any]] = {}
        for row in remote_rows:
            if not isinstance(row, dict):
                continue
            remote_id = str(row.get("mapping_id") or "").strip()
            if remote_id:
                remote_by_id[remote_id] = row

        changed = False
        for mapping_id, mapping in list(self.mappings.items()):
            if not mapping.remote_mapping_id or mapping.remote_mapping_id in remote_by_id:
                continue
            bound_at = self._mapping_bound_at.get(mapping_id)
            snapshot_newer_than_bind = (
                snapshot_recv_monotonic is not None
                and (bound_at is None or snapshot_recv_monotonic > bound_at)
            )
            if not snapshot_newer_than_bind:
                # Snapshot predates (or is unordered relative to) the local
                # registration: it simply had not learned of it yet. Do not
                # unbind on this stale evidence; a later snapshot that is truly
                # newer will confirm or drop it.
                LOGGER.debug(
                    "Skipping unbind of mapping %s: snapshot older than local registration",
                    mapping_id,
                )
                continue
            self.mappings[mapping_id] = replace(mapping, remote_mapping_id=None)
            self._mark_mapping_unbound(mapping_id)
            self.mapping_sync_errors[mapping_id] = "mapping no longer registered on server"
            changed = True
            LOGGER.info(
                "Local mapping %s unbound: remote registration missing from snapshot",
                mapping_id,
            )

        for summary in remote_by_id.values():
            if self._adopt_remote_mapping(summary):
                changed = True
        return changed

    @staticmethod
    def _normalize_advertised(raw: Any) -> list[str]:
        if isinstance(raw, dict):
            raw = list(raw.values())
        elif raw is None:
            raw = []
        elif not isinstance(raw, (list, tuple, set)):
            raw = [raw]
        return [str(item) for item in raw if str(item).strip()]

    def _advertised_outputs_by_device(self) -> dict[str, list[str]]:
        """advertised_attributes per device_id from the server's client catalog.

        Snapshot session rows and session_joined events carry client identity
        but not the advertised outputs, so applying them consults the server's
        sessions() catalog once per applied event (event-triggered, not a
        poll).
        """
        if self.server is None:
            return {}
        try:
            sessions = self.server.sessions()
        except Exception:
            LOGGER.debug("sessions() enrichment lookup failed", exc_info=True)
            return {}
        if not isinstance(sessions, list):
            return {}
        outputs: dict[str, list[str]] = {}
        for session in sessions:
            if not isinstance(session, dict) or session.get("is_host"):
                continue
            client_id = self._extract_client_id(session)
            if not client_id:
                continue
            outputs[client_id] = self._normalize_advertised(session.get("advertised_attributes"))
        return outputs

    def _merge_session_rows(
        self,
        rows: list[Any],
        advertised_by_device: dict[str, list[str]] | None = None,
    ) -> tuple[dict[str, str], dict[str, set[str]]]:
        """(names, outputs-per-client) from session rows (snapshot or sessions())."""
        merged_names: dict[str, str] = {}
        merged_outputs: dict[str, set[str]] = {}
        for session in rows:
            if not isinstance(session, dict) or session.get("is_host"):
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
            raw_advertised = self._normalize_advertised(session.get("advertised_attributes"))
            if not raw_advertised and advertised_by_device is not None:
                raw_advertised = advertised_by_device.get(client_id, [])
            normalized_outputs = merged_outputs.setdefault(client_id, set())
            for attribute in raw_advertised:
                source_output = self._normalize_source_output(attribute, client_id=client_id)
                if source_output:
                    normalized_outputs.add(source_output)
        return merged_names, merged_outputs

    def _replace_source_catalog(
        self,
        merged_names: dict[str, str],
        merged_outputs: dict[str, set[str]],
    ) -> bool:
        """Swap in a rebuilt catalog; returns True when anything changed.

        Also clears mapping sources that point at now-disconnected clients and
        bumps the catalog revision so cached enum items rebuild.
        """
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
            self._source_outputs = flattened_outputs
            self._bump_source_catalog_revision()
            LOGGER.info(
                "Source catalog replaced: clients=%d attributes=%d",
                len(self._client_names),
                len(self._source_outputs),
            )
        self._source_catalog_dirty = False
        return changed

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

    def resync_sources_from_server(self) -> bool:
        """One-shot catalog rebuild from server.sessions() (manual refresh).

        The catalog is normally event-driven (client events + scene
        snapshots); this exists for the explicit "Refresh Clients" operator as
        a recovery affordance and is NOT called on a poll cadence.
        """
        if self.server is None:
            return False
        try:
            sessions = self.server.sessions()
        except Exception:
            LOGGER.exception("Failed to list sessions from server")
            return False
        if not isinstance(sessions, list):
            return False
        merged_names, merged_outputs = self._merge_session_rows(sessions)
        return self._replace_source_catalog(merged_names, merged_outputs)

    def refresh_metrics_from_server(self) -> bool:
        """Low-rate metrics poll (main thread, ~1 Hz).

        Metrics are the one server domain with no events. A successful poll
        also doubles as the connection-health heartbeat while the event plane
        is quiet. Returns True when the high-signal counters changed.
        """
        if self.server is None:
            return False

        try:
            raw_metrics = self.server.metrics()
        except Exception as err:
            self.last_metrics_error = f"metrics: {str(err) or err.__class__.__name__}"
            LOGGER.exception("Failed to read server metrics")
            return False

        if hasattr(raw_metrics, "accepted_sessions"):
            # ServerMetrics dataclass from the modern SDK wrapper.
            metrics: tuple[int, ...] | None = (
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
        else:
            metrics = None

        changed = False
        if metrics is not None:
            previous_metrics = self._last_metrics
            self._last_metrics = metrics

            # Avoid noisy per-poll INFO logs: ticks/publishes advance
            # continuously. Log INFO only when high-signal counters change.
            if previous_metrics is not None and metrics[:5] != previous_metrics[:5]:
                changed = True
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

        self.last_metrics_refresh = time.monotonic()
        self.last_metrics_error = None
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
        self._mapping_bound_at.clear()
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
        self._video_pixel_format = resolve_video_pixel_format()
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
        self._last_video_frame_monotonic = None
        self._video_streaming_started_monotonic = time.monotonic()
        # Optimistic default: assume a viewport is present until addon.py's
        # main-thread timer reports otherwise (it polls independently of the
        # POST_PIXEL draw handler, so it keeps running even with no VIEW_3D
        # area visible).
        self._video_has_view3d_area = True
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
        self._last_video_frame_monotonic = None
        self._video_streaming_started_monotonic = None
        self._video_has_view3d_area = True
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

    def note_view3d_area_presence(self, present: bool) -> None:
        """Record whether any VIEW_3D area is currently visible.

        Called from addon.py's main-thread timer (which keeps polling even
        while no viewport exists, unlike the POST_PIXEL draw handler that
        actually performs capture). Feeds compute_video_capture_warning via
        video_capture_warning()/snapshot().
        """
        self._video_has_view3d_area = bool(present)

    def video_capture_warning(self) -> str | None:
        """Human-readable warning for the no-viewport capture blind spot."""
        return compute_video_capture_warning(
            streaming=self._video_streaming,
            has_view3d_area=self._video_has_view3d_area,
            last_frame_monotonic=self._last_video_frame_monotonic,
            streaming_started_monotonic=self._video_streaming_started_monotonic,
            now_monotonic=time.monotonic(),
        )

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
                from .capture import rgba_to_bgra

                push_bgra(rgba_to_bgra(frame_data), timestamp_ns)
            else:
                # Default path, and the fallback when a BGRA override was
                # requested but this server build has no dedicated BGRA sink:
                # push the capture buffer as-is via push_video_frame, which
                # correctly matches its actual RGBA byte order (encode_rgba).
                # Silently mislabeling BGRA-swapped bytes as RGBA (or vice
                # versa) is exactly the red/blue channel corruption this fix
                # removes.
                self.server.push_video_frame(frame_data, timestamp_ns)
            self._last_video_push_ns = timestamp_ns
            # Staleness reference for compute_video_capture_warning: stamped on
            # EVERY successful push (not just the first) so a viewport that
            # closes mid-stream re-arms the warning instead of the old
            # ever-captured latch leaving it permanently disarmed.
            self._last_video_frame_monotonic = time.monotonic()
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
            data_flow=self.data_flow,
            recording_state=self.recording_state,
            recording_status=self.recording_status,
            video_streaming=self._video_streaming,
            video_peer_count=video_peer_count,
            video_status=video_status,
            video_last_frame_age_ms=video_last_frame_age_ms,
            video_capture_warning=self.video_capture_warning(),
            last_event_time=self.last_event_time,
            last_metrics_refresh=self.last_metrics_refresh,
            last_metrics_error=self.last_metrics_error,
            connected_since=self._connected_at,
            pump_alive=self.pump_liveness(),
        )

    def pump_liveness(self) -> bool | None:
        """Best-effort liveness of the SDK's background event-drain thread.

        The metrics poll runs on the main thread and cannot detect a dead pump,
        so the health policy needs an independent signal. Prefer a public SDK
        health probe when one exists; otherwise fall back to the drain thread's
        own is_alive(). Returns True/False when determinable, or None when the
        SDK exposes no signal at all (health falls back to the startup guard).
        """
        if self.server is None:
            return None
        for probe_name in ("pump_alive", "is_pump_alive", "event_pump_alive"):
            probe = getattr(self.server, probe_name, None)
            if callable(probe):
                try:
                    return bool(probe())
                except Exception:
                    LOGGER.debug("pump liveness probe %s failed", probe_name, exc_info=True)
                    return None
        thread = getattr(self.server, "_event_thread", None)
        if thread is not None:
            try:
                return bool(thread.is_alive())
            except Exception:
                return None
        return None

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
            self._mark_mapping_unbound(mapping_id)
            changed = True
            LOGGER.info(
                "Mapping source cleared due to disconnected client: mapping=%s target=%s.%s source_device=%s",
                mapping.mapping_id,
                mapping.target_object_name,
                mapping.target_attribute,
                source_device,
            )
        return changed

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
