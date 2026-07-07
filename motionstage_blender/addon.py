from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
import re
import time
import webbrowser
from typing import Any
from uuid import UUID, uuid4

import bpy
import mathutils
from bpy.props import (
    BoolProperty,
    CollectionProperty,
    EnumProperty,
    IntProperty,
    PointerProperty,
    StringProperty,
)
from bpy.types import Operator, Panel, PropertyGroup
from bpy_extras.io_utils import ExportHelper, ImportHelper

from .calibration import (
    PositionCalibration,
    RotationCalibration,
    apply_live_position_camera_relative,
    apply_live_rotation,
    quat_wxyz_to_xyzw,
    quat_xyzw_to_wxyz,
)
from .delegate import MotionStageDelegate
from .models import RunMode, parse_component_mask
from .service import (
    DefaultMappingTarget,
    MotionStageService,
    ServiceSnapshot,
    refresh_health_warning,
)


SERVICE = MotionStageService()
DELEGATE = MotionStageDelegate(SERVICE)


def _compute_addon_hash() -> str:
    """Short MD5 hash of all .py files in the addon package for version verification."""
    package_dir = Path(__file__).parent
    h = hashlib.md5()
    for f in sorted(package_dir.glob("*.py")):
        h.update(f.read_bytes())
    return h.hexdigest()[:8]


_ADDON_HASH = _compute_addon_hash()
SERVICE.attach_delegate(DELEGATE)
_TIMER_INTERVAL_SECONDS = 1.0 / 120.0          # active tick (Live/Recording): drain motion fast
_TIMER_INTERVAL_STREAMING_S = 1.0 / 30.0       # idle + video streaming: keep the viewport redrawing
_TIMER_INTERVAL_IDLE_S = 1.0 / 15.0            # idle: only catch mode/catalog changes
# Catalog / mode / mapping / recording state is EVENT-DRIVEN: the SDK drain
# thread enqueues delegate payloads and the timer applies them each tick via
# SERVICE.apply_pending_server_events(). Only metrics — which have no events —
# are still polled, at a low rate (also the connection-health heartbeat).
_METRICS_POLL_INTERVAL_S = 1.0
_last_metrics_poll_time: float = 0.0
_TAKE_PATTERN = re.compile(r"^(?P<base>.+?)_(?P<take>\d+)$")
_LAST_SOURCE_CATALOG_REVISION = -1
_LAST_LOGGED_STATE_SIGNATURE: str | None = None
_POSE_LOG_SAMPLE_MOD = 60
_POSE_LOG_COUNTERS: dict[tuple[str, str], int] = {}
LOGGER = logging.getLogger("motionstage_blender.addon")
_last_diag_log_time: float = 0.0
_last_scene_state_log_time: float = 0.0
_LAST_LIVE_APPLY_MODE: RunMode | None = None
_BASE_TARGET_ATTRIBUTE_ITEMS: list[tuple[str, str, str]] = [
    ("position", "Position", "Object location"),
    ("rotation_quaternion", "Rotation Quaternion", "Object quaternion rotation"),
    ("rotation_euler", "Rotation Euler", "Object Euler rotation"),
    ("scale", "Scale", "Object scale"),
]
_SUPPORTED_BASE_TARGET_ATTRIBUTES = {item[0] for item in _BASE_TARGET_ATTRIBUTE_ITEMS}
_SCENE_ID_PROP = "motionstage_scene_id"
_OBJECT_ID_PROP = "motionstage_object_id"


# Pure calibration state (see calibration.py for the math), keyed by
# (object uuid, attribute name); lifecycle is owned here (cleared on mode change).
_LIVE_ROTATION_CALIBRATIONS: dict[tuple[str, str], RotationCalibration] = {}
_LIVE_POSITION_CALIBRATIONS: dict[tuple[str, str], PositionCalibration] = {}


def _raw_enum_value(settings: PropertyGroup, key: str, default: str = "") -> str:
    # Dynamic enums can leave stale numeric IDProperty indices after item list changes.
    # Check raw storage first to avoid noisy enum warnings from resolved access.
    try:
        raw = settings.get(key, default)  # type: ignore[attr-defined]
    except Exception:
        raw = default

    normalized = str(raw).strip()
    if normalized and not normalized.isdigit():
        return normalized
    if normalized.isdigit():
        return default

    try:
        resolved = getattr(settings, key)  # type: ignore[attr-defined]
    except Exception:
        return default
    resolved_text = str(resolved).strip()
    if resolved_text.isdigit():
        return default
    return resolved_text or default


# Blender does NOT copy the strings returned by dynamic EnumProperty items
# callbacks — it keeps borrowed references into whatever Python objects the
# callback returned. If those lists are rebuilt on every call, the previous
# strings can be garbage-collected while Blender still points at them,
# producing blank/garbage/stale dropdown entries. Each callback therefore
# stores its current items list here and always returns the retained object,
# rebuilding it only when the underlying data actually changed.
_ENUM_ITEMS_CACHE: dict[str, list[tuple[str, str, str]]] = {}


def _retained_enum_items(
    cache_key: str,
    items: list[tuple[str, str, str]],
) -> list[tuple[str, str, str]]:
    cached = _ENUM_ITEMS_CACHE.get(cache_key)
    if cached == items:
        return cached
    _ENUM_ITEMS_CACHE[cache_key] = items
    return items


def _client_enum_items(_self: PropertyGroup, _context: bpy.types.Context):
    # Enum-item callbacks must never raise: an exception here propagates into
    # Blender's C UI code and destabilizes the viewport. Guard defensively.
    try:
        clients = SERVICE.client_items()
    except Exception:
        LOGGER.exception("client enum items failed; returning empty list")
        clients = []
    if not clients:
        items = [("__none__", "No Clients Advertised", "No connected clients have advertised attributes yet")]
    else:
        items = [("__all__", "All Clients", "Show attributes across all clients"), *clients]
    return _retained_enum_items("client", items)


def _source_output_enum_items(self: PropertyGroup, _context: bpy.types.Context):
    selected_client = _raw_enum_value(self, "mapping_source_client", "__all__")
    try:
        client_ids = {client_id for client_id, _name, _desc in SERVICE.client_items()}
        if selected_client not in {"", "__all__", "__none__"} and selected_client not in client_ids:
            selected_client = "__all__" if client_ids else "__none__"
        client_id = None if selected_client in {"", "__all__", "__none__"} else selected_client
        outputs = SERVICE.source_output_items(client_id=client_id)
    except Exception:
        LOGGER.exception("source-output enum items failed; returning empty list")
        outputs = []
    if not outputs:
        items = [("__none__", "No Advertised Attributes", "Switch Source Mode to Manual")]
    else:
        items = list(outputs)
    return _retained_enum_items("source_output", items)


def _video_source_camera_items(_self: PropertyGroup, context: bpy.types.Context):
    items = [("__active__", "Active Scene Camera", "Use the scene's active camera")]
    scene = getattr(context, "scene", None)
    if scene is None:
        return _retained_enum_items("video_source_camera", items)

    cameras = sorted((obj for obj in scene.objects if obj.type == "CAMERA"), key=lambda obj: obj.name)
    for camera in cameras:
        items.append((camera.name, camera.name, f"Use camera '{camera.name}' as stream source"))
    if not cameras:
        items.append(("__none__", "No Cameras In Scene", "Add a camera to stream video"))
    return _retained_enum_items("video_source_camera", items)


def _target_attribute_enum_items(self: PropertyGroup, context: bpy.types.Context):
    items = list(_BASE_TARGET_ATTRIBUTE_ITEMS)

    scene = getattr(context, "scene", None)
    if scene is None:
        return _retained_enum_items("target_attribute", items)

    object_name = getattr(self, "mapping_target_object", "").strip()
    target_object = scene.objects.get(object_name) if object_name else None
    if target_object is None:
        return _retained_enum_items("target_attribute", items)

    for key in _custom_property_keys(target_object):
        items.append((f"custom:{key}", f"Custom: {key}", f"Custom property '{key}'"))
    return _retained_enum_items("target_attribute", items)


def _custom_property_keys(target_object: bpy.types.Object) -> list[str]:
    keys: list[str] = []
    for key in sorted(target_object.keys()):
        if key == "_RNA_UI" or key.startswith("_"):
            continue
        value = target_object.get(key)
        if _is_supported_custom_property_value(value):
            keys.append(key)
    return keys


def _quat_blender_wxyz_to_runtime_xyzw(value: Any) -> list[float]:
    # Blender stores quaternions as [w, x, y, z], while MotionStage uses [x, y, z, w].
    return list(quat_wxyz_to_xyzw(value))


def _quat_runtime_xyzw_to_blender_wxyz(value: Any) -> list[float]:
    return list(quat_xyzw_to_wxyz(value))


def _quat_to_wxyz_tuple(quat: mathutils.Quaternion) -> tuple[float, float, float, float]:
    return (float(quat[0]), float(quat[1]), float(quat[2]), float(quat[3]))


def _rotation_calibration_key(
    obj: bpy.types.Object,
    attribute_name: str,
) -> tuple[str, str]:
    object_id = _ensure_uuid_property(obj, _OBJECT_ID_PROP)
    return (object_id, attribute_name)


def _clear_live_rotation_calibrations(reason: str) -> None:
    if _LIVE_ROTATION_CALIBRATIONS:
        LOGGER.debug("Live rotation calibration reset: %s", reason)
    _LIVE_ROTATION_CALIBRATIONS.clear()


def _clear_live_position_calibrations(reason: str) -> None:
    if _LIVE_POSITION_CALIBRATIONS:
        LOGGER.debug("Live position calibration reset: %s", reason)
    _LIVE_POSITION_CALIBRATIONS.clear()


def _position_camera_relative_enabled() -> bool:
    settings = _state_or_none(bpy.context)
    if settings is None:
        return False
    return getattr(settings, "position_routing", "WORLD") == "CAMERA_RELATIVE"


# Objects whose singular parent matrix has already been logged, so a zero-scale
# parent warns once instead of spamming every timer tick.
_SINGULAR_PARENT_LOGGED: set[str] = set()


def _world_location_to_object_location(
    obj: bpy.types.Object,
    world_location: mathutils.Vector,
) -> mathutils.Vector | None:
    """Convert a world-space point to the value obj.location must hold.

    obj.location lives in the parent-relative frame (through
    matrix_parent_inverse); for unparented objects it IS the world location.
    Returns None when the parent matrix is singular (e.g. zero-scale parent)
    and no safe inverse is available — callers must skip that sample instead
    of letting a ValueError abort the whole timer tick.
    """
    parent = obj.parent
    if parent is None:
        return world_location
    matrix = parent.matrix_world @ obj.matrix_parent_inverse
    inverted_safe = getattr(matrix, "inverted_safe", None)
    if callable(inverted_safe):
        return inverted_safe() @ world_location
    try:
        return matrix.inverted() @ world_location
    except ValueError:
        if obj.name not in _SINGULAR_PARENT_LOGGED:
            _SINGULAR_PARENT_LOGGED.add(obj.name)
            LOGGER.warning(
                "Parent matrix of %s is singular (zero-scale parent?); "
                "skipping live position samples for it",
                obj.name,
            )
        return None


def _apply_live_position_camera_relative(
    obj: bpy.types.Object,
    attribute_name: str,
    value: Any,
) -> None:
    # Route live position through the object's rest orientation so device
    # "forward" follows where the object points, instead of a fixed world axis.
    # The math (baseline/anchor scheme, device->local re-express, re-anchor on
    # translation jumps) lives in calibration.py and runs fully in WORLD space;
    # this wrapper reads the object's world transform, applies one step, and
    # converts the resulting world target back into obj.location.
    key = _rotation_calibration_key(obj, attribute_name)
    previous_calibration = _LIVE_POSITION_CALIBRATIONS.get(key)
    world_matrix = obj.matrix_world
    world_quat = world_matrix.to_quaternion()
    world_quat.normalize()
    result = apply_live_position_camera_relative(
        (float(value[0]), float(value[1]), float(value[2])),
        previous_calibration,
        current_world_location=tuple(float(component) for component in world_matrix.translation),
        current_world_rotation_wxyz=_quat_to_wxyz_tuple(world_quat),
    )
    _LIVE_POSITION_CALIBRATIONS[key] = result.calibration
    if previous_calibration is None:
        LOGGER.debug(
            "Live position calibration anchored object=%s baseline_loc=%s anchor=%s",
            obj.name,
            result.calibration.baseline_world_location,
            result.calibration.anchor_position,
        )
    elif result.reanchored:
        LOGGER.debug(
            "Live position calibration re-anchored object=%s attr=%s anchor=%s",
            obj.name,
            attribute_name,
            result.calibration.anchor_position,
        )

    applied = _world_location_to_object_location(obj, mathutils.Vector(result.world_location))
    if applied is None:
        return
    obj.location[0] = applied.x
    obj.location[1] = applied.y
    obj.location[2] = applied.z


def _apply_live_rotation_quaternion(
    obj: bpy.types.Object,
    attribute_name: str,
    runtime_xyzw: Any,
) -> list[float]:
    # The math (shortest-path sign fix, baseline/anchor delta, re-anchor on
    # >ROTATION_REANCHOR_ANGLE_RAD jumps) lives in calibration.py; this wrapper
    # feeds it the object's current rotation and writes the result back.
    calibration_key = _rotation_calibration_key(obj, attribute_name)
    previous_calibration = _LIVE_ROTATION_CALIBRATIONS.get(calibration_key)
    result = apply_live_rotation(
        [float(part) for part in runtime_xyzw],
        previous_calibration,
        current_rotation_wxyz=_quat_to_wxyz_tuple(obj.rotation_quaternion),
    )
    _LIVE_ROTATION_CALIBRATIONS[calibration_key] = result.calibration
    if previous_calibration is None:
        LOGGER.debug(
            "Live rotation calibration anchored object=%s attr=%s anchor_wxyz=%s baseline_wxyz=%s",
            obj.name,
            attribute_name,
            result.calibration.anchor_wxyz,
            result.calibration.baseline_wxyz,
        )
    elif result.reanchored:
        LOGGER.debug(
            "Live rotation calibration re-anchored object=%s attr=%s",
            obj.name,
            attribute_name,
        )

    applied_wxyz = result.applied_wxyz
    obj.rotation_mode = "QUATERNION"
    obj.rotation_quaternion[0] = applied_wxyz[0]
    obj.rotation_quaternion[1] = applied_wxyz[1]
    obj.rotation_quaternion[2] = applied_wxyz[2]
    obj.rotation_quaternion[3] = applied_wxyz[3]
    return list(applied_wxyz)


def _all_target_attributes_for_object(target_object: bpy.types.Object) -> list[str]:
    attributes = [item[0] for item in _BASE_TARGET_ATTRIBUTE_ITEMS]
    for key in _custom_property_keys(target_object):
        attributes.append(f"custom:{key}")
    return attributes


def _is_supported_custom_property_value(value: Any) -> bool:
    if isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        return True

    sequence: list[Any] | None = None
    if isinstance(value, (list, tuple)):
        sequence = list(value)
    elif hasattr(value, "to_list"):
        try:
            sequence = list(value.to_list())
        except Exception:
            sequence = None

    if sequence is None:
        return False
    if not (1 <= len(sequence) <= 4):
        return False
    return all(isinstance(item, (bool, int, float)) for item in sequence)


def _normalize_target_attribute_for_object(
    target_object: bpy.types.Object,
    target_attribute: str,
) -> str:
    normalized = target_attribute.strip()
    if normalized in _SUPPORTED_BASE_TARGET_ATTRIBUTES:
        return normalized
    if normalized.startswith("custom:"):
        return normalized
    if normalized in target_object.keys():
        return f"custom:{normalized}"
    return normalized


def _validate_target_attribute_for_object(
    target_object: bpy.types.Object,
    target_attribute: str,
) -> str | None:
    if target_attribute in _SUPPORTED_BASE_TARGET_ATTRIBUTES:
        return None

    if not target_attribute.startswith("custom:"):
        return f"Unsupported target attribute '{target_attribute}'"

    key = target_attribute[len("custom:"):].strip()
    if not key:
        return "Custom target attribute key is empty"
    if key not in target_object.keys():
        return f"Custom property '{key}' does not exist on object '{target_object.name}'"

    value = target_object.get(key)
    if not _is_supported_custom_property_value(value):
        return (
            f"Custom property '{key}' on '{target_object.name}' has unsupported type "
            "(supported: bool/int/float or numeric vectors length 1-4)"
        )
    return None


class MotionStageMappingItem(PropertyGroup):
    # Persisted mapping INTENT: everything needed to rebuild SERVICE.mappings
    # after a .blend reload (remote registrations are runtime-only and are
    # recreated on runtime start, never persisted).
    mapping_id: StringProperty(name="Mapping ID")
    source_output: StringProperty(name="Source Output")
    source_device: StringProperty(name="Source Device")
    target_object_id: StringProperty(name="Target Object ID")
    target_object_name: StringProperty(name="Target Object")
    target_attribute: StringProperty(name="Target Attribute")
    component_mask: StringProperty(name="Component Mask")
    sync_error: StringProperty(
        name="Sync Error",
        description="Last error re-registering this mapping with the server (empty when healthy)",
    )


class MotionStageAddonState(PropertyGroup):
    sdk_path: StringProperty(
        name="MotionStage SDK Path",
        description=(
            "Optional path containing motionstage_sdk. "
            "If empty, add-on uses installed package or MOTIONSTAGE_SDK_PATH env var."
        ),
        default="",
        subtype="DIR_PATH",
    )
    server_name: StringProperty(name="Server Name", default="motionstage-blender")
    scene_name: StringProperty(name="Scene Name", default="motionstage_scene")
    endpoint: StringProperty(name="Endpoint", default="")
    status: StringProperty(name="Status", default="Disconnected")
    mode: EnumProperty(
        name="Mode",
        items=[
            (RunMode.STOPPED.value, "Stopped", "Server is idle"),
            (RunMode.LIVE.value, "Live", "Live ingest mode"),
            (RunMode.RECORDING.value, "Recording", "Recording mode"),
        ],
        default=RunMode.STOPPED.value,
    )

    run_name: StringProperty(name="Take Base", default="take")
    take_number: IntProperty(name="Take", default=1, min=1)
    auto_increment_take: BoolProperty(name="Auto Increment Take", default=True)

    recording_path_mode: EnumProperty(
        name="Recording Path",
        items=[
            ("AUTO", "Auto (Scene)", "Record under scene/blend recordings directory"),
            ("CUSTOM", "Custom", "Use explicit recording path"),
        ],
        default="AUTO",
    )
    recording_path: StringProperty(name="Custom Recording Path", default="", subtype="FILE_PATH")

    playback_fps: IntProperty(name="Playback FPS", default=24, min=1, max=240)
    playback_start_frame: IntProperty(name="Start Frame", default=1, min=0)
    apply_on_load: BoolProperty(name="Auto Apply On Load", default=True)

    position_routing: EnumProperty(
        name="Position Routing",
        description="How live device position drives the object during Live/Recording",
        items=[
            ("WORLD", "World", "Apply position in world axes (device forward maps to a fixed world axis)"),
            (
                "CAMERA_RELATIVE",
                "Camera-Relative",
                "Rotate position into the object's rest orientation so forward follows where it points",
            ),
        ],
        default="WORLD",
    )

    mapping_source_mode: EnumProperty(
        name="Source Mode",
        items=[
            ("ADVERTISED", "Advertised", "Choose from connected client attributes"),
            ("MANUAL", "Manual", "Type source output manually"),
        ],
        default="ADVERTISED",
    )
    mapping_source_client: EnumProperty(name="Client", items=_client_enum_items)
    mapping_source_output_advertised: EnumProperty(name="Advertised Attribute", items=_source_output_enum_items)
    mapping_source_output_manual: StringProperty(name="Manual Source", default="")

    mapping_target_object: StringProperty(name="Target Object", default="Camera")
    mapping_target_attribute_mode: EnumProperty(
        name="Target Attribute Mode",
        items=[
            ("SELECT", "Select", "Pick a known attribute from the selected object"),
            ("MANUAL", "Manual", "Enter a custom attribute manually"),
        ],
        default="SELECT",
    )
    mapping_target_attribute_enum: EnumProperty(
        name="Target Attribute",
        items=_target_attribute_enum_items,
    )
    mapping_target_attribute_manual: StringProperty(name="Manual Target Attribute", default="position")
    mapping_component_mask: StringProperty(
        name="Component Mask",
        description="Comma-separated indices, e.g. 0,1,2",
        default="",
    )

    mappings: CollectionProperty(type=MotionStageMappingItem)
    active_mapping_index: IntProperty(default=-1)

    # Video streaming
    video_source_object: EnumProperty(
        name="Source Camera",
        items=_video_source_camera_items,
    )


def _state(context: bpy.types.Context) -> MotionStageAddonState:
    return context.scene.motionstage_state


def _state_or_none(context: bpy.types.Context) -> MotionStageAddonState | None:
    scene = getattr(context, "scene", None)
    if scene is None:
        return None
    return getattr(scene, "motionstage_state", None)


def _sync_state(settings: MotionStageAddonState) -> None:
    snapshot = SERVICE.snapshot()
    settings.endpoint = snapshot.endpoint or ""
    settings.mode = snapshot.mode.value
    settings.status = "Connected" if snapshot.is_connected else "Disconnected"


def _sync_mappings(settings: MotionStageAddonState) -> None:
    settings.mappings.clear()
    for mapping in SERVICE.mappings.values():
        row = settings.mappings.add()
        row.mapping_id = mapping.mapping_id
        row.source_output = mapping.source_output
        row.source_device = mapping.source_device or ""
        row.target_object_id = mapping.target_object_id
        row.target_object_name = mapping.target_object_name
        row.target_attribute = mapping.target_attribute
        row.component_mask = ",".join(str(part) for part in mapping.component_mask)
        row.sync_error = SERVICE.mapping_sync_errors.get(mapping.mapping_id, "")

    if settings.mappings:
        settings.active_mapping_index = min(max(settings.active_mapping_index, 0), len(settings.mappings) - 1)
    else:
        settings.active_mapping_index = -1


def _persisted_mapping_rows(settings: MotionStageAddonState) -> list[dict[str, Any]]:
    """Persisted mapping intent as plain dicts (input to the bpy-free rebuild)."""
    return [
        {
            "mapping_id": row.mapping_id,
            "source_output": row.source_output,
            "source_device": row.source_device,
            "target_object_id": row.target_object_id,
            "target_object_name": row.target_object_name,
            "target_attribute": row.target_attribute,
            "component_mask": row.component_mask,
        }
        for row in settings.mappings
    ]


@bpy.app.handlers.persistent
def _load_post_rehydrate_mappings(*_args: Any) -> None:
    """Rebuild SERVICE.mappings from the .blend's persisted rows after file load.

    SERVICE is a module singleton that outlives file loads; without this, the
    freshly loaded file's mappings would be silently replaced by the previous
    file's in-memory state on the next _sync_mappings.

    When the runtime keeps running across File > Open, the previous file's
    remote registrations are removed from the still-running server first (so
    they don't leak), then the new file's mappings are rehydrated and taken
    live via the reregistration pass (failures land on the rows' sync_error).
    """
    try:
        settings = _state_or_none(bpy.context)
        if settings is None:
            return
        runtime_running = SERVICE.server is not None
        if runtime_running:
            SERVICE.unregister_all_remote_mappings()
        count = SERVICE.rehydrate_mappings(_persisted_mapping_rows(settings))
        if runtime_running:
            try:
                # The server still holds the previous file's scene; sync the
                # new file's scene so the reregistered mappings target objects
                # the server actually knows about.
                _sync_runtime_scene_from_dcc(bpy.context, settings)
            except Exception:
                LOGGER.exception("Scene resync after file load failed")
            _registered, failures = SERVICE.reregister_unbound_mappings()
            if failures:
                LOGGER.warning(
                    "Failed to re-register %d mapping(s) after file load: %s",
                    len(failures),
                    ", ".join(sorted(failures)),
                )
        _sync_mappings(settings)
        LOGGER.info("Rehydrated %d mapping(s) from loaded file", count)
    except Exception:
        LOGGER.exception("Mapping rehydration after file load failed")


@bpy.app.handlers.persistent
def _undo_post_resync_mappings(*_args: Any) -> None:
    """Re-sync SERVICE.mappings from the persisted rows after undo/redo.

    Registered on both undo_post and redo_post: undo AND redo rewind/replay
    the CollectionProperty but not the module-level SERVICE state; rebuild the
    in-memory mappings from the (now authoritative) persisted intent. When the
    runtime is running, resync_mappings_from_rows also re-registers restored
    mappings on the server (failures land on the rows' sync_error).
    """
    try:
        settings = _state_or_none(bpy.context)
        if settings is None:
            return
        if SERVICE.resync_mappings_from_rows(_persisted_mapping_rows(settings)):
            _sync_mappings(settings)
    except Exception:
        LOGGER.exception("Mapping resync after undo/redo failed")


def _state_payload(settings: MotionStageAddonState) -> dict[str, Any]:
    snapshot = SERVICE.snapshot()
    client_items = SERVICE.client_items()
    selected_client = _raw_enum_value(settings, "mapping_source_client", "__all__")
    selected_output = _raw_enum_value(settings, "mapping_source_output_advertised", "__none__")
    advertised_by_client: dict[str, list[str]] = {}
    for client_id, _name, _desc in client_items:
        advertised_by_client[client_id] = [
            output_id for output_id, _label, _description in SERVICE.source_output_items(client_id=client_id)
        ]

    return {
        "runtime": {
            "connected": snapshot.is_connected,
            "endpoint": snapshot.endpoint or "",
            "mode": snapshot.mode.value,
            "data_flow": snapshot.data_flow,
            "recording_state": snapshot.recording_state,
            "mapping_count": snapshot.mapping_count,
            "sample_count": snapshot.sample_count,
            "loaded_run_name": snapshot.loaded_run_name or "",
            "video_status": snapshot.video_status,
            "video_streaming": snapshot.video_streaming,
            "video_peer_count": snapshot.video_peer_count,
            "video_last_frame_age_ms": snapshot.video_last_frame_age_ms,
            "video_capture_warning": snapshot.video_capture_warning or "",
        },
        "sources": {
            "clients": [{"id": client_id, "name": name} for client_id, name, _desc in client_items],
            "all_attributes": [output_id for output_id, _label, _description in SERVICE.source_output_items()],
            "by_client": advertised_by_client,
            "catalog_revision": SERVICE.source_catalog_revision(),
        },
        "ui": {
            "source_mode": settings.mapping_source_mode,
            "selected_client": selected_client,
            "selected_attribute": selected_output,
            "target_object": settings.mapping_target_object,
            "target_attribute_mode": settings.mapping_target_attribute_mode,
            "target_attribute": _selected_target_attribute(settings),
            "active_mapping_index": settings.active_mapping_index,
        },
    }


def _log_state_if_changed(settings: MotionStageAddonState, reason: str) -> None:
    global _LAST_LOGGED_STATE_SIGNATURE
    payload = _state_payload(settings)
    signature = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    if signature == _LAST_LOGGED_STATE_SIGNATURE:
        return
    _LAST_LOGGED_STATE_SIGNATURE = signature
    LOGGER.info("State changed (%s): %s", reason, signature)


def _sanitize_token(value: str) -> str:
    normalized = re.sub(r"[^a-zA-Z0-9_-]+", "_", value.strip())
    return normalized.strip("_") or "scene"


def _current_take_name(settings: MotionStageAddonState) -> str:
    base = _sanitize_token(settings.run_name or "take")
    return f"{base}_{settings.take_number:03d}"


def _increment_take(settings: MotionStageAddonState) -> None:
    settings.take_number += 1


def _blend_base_directory() -> Path:
    if bpy.data.filepath:
        return Path(bpy.path.abspath("//"))
    return Path.home() / "MotionStage"


def _default_recording_path(context: bpy.types.Context, settings: MotionStageAddonState) -> str:
    scene_name = getattr(context.scene, "name", "scene") if getattr(context, "scene", None) else "scene"
    scene_token = _sanitize_token(scene_name)
    take_name = _current_take_name(settings)
    return str(_blend_base_directory() / "recordings" / scene_token / f"{take_name}.cmtrk")


def _resolve_recording_path(context: bpy.types.Context, settings: MotionStageAddonState) -> str:
    if settings.recording_path_mode == "CUSTOM" and settings.recording_path.strip():
        return bpy.path.abspath(settings.recording_path)
    return _default_recording_path(context, settings)


def _ensure_uuid_property(owner: Any, key: str) -> str:
    existing = str(owner.get(key, "")).strip() if hasattr(owner, "get") else ""
    if existing:
        try:
            UUID(existing)
            return existing
        except Exception:
            pass
    generated = str(uuid4())
    owner[key] = generated
    return generated


def _extract_attribute_value_and_type(value: Any) -> tuple[str, Any] | None:
    if isinstance(value, bool):
        return ("bool", bool(value))
    if isinstance(value, int):
        return ("int32", int(value))
    if isinstance(value, float):
        return ("float64", float(value))
    if isinstance(value, (list, tuple)):
        sequence = [float(part) for part in value]
    elif hasattr(value, "to_list"):
        try:
            sequence = [float(part) for part in value.to_list()]
        except Exception:
            return None
    else:
        return None

    if len(sequence) == 2:
        return ("vec2f", sequence)
    if len(sequence) == 3:
        return ("vec3f", sequence)
    if len(sequence) == 4:
        return ("vec4f", sequence)
    return None


def _build_object_attribute_specs(target_object: bpy.types.Object) -> list[dict[str, Any]]:
    attributes: list[dict[str, Any]] = []
    attributes.append({"name": "position", "type": "vec3f", "value": list(target_object.location)})

    original_rotation_mode = target_object.rotation_mode
    try:
        target_object.rotation_mode = "QUATERNION"
        attributes.append(
            {
                "name": "rotation_quaternion",
                "type": "quatf",
                "value": _quat_blender_wxyz_to_runtime_xyzw(target_object.rotation_quaternion),
            }
        )
        target_object.rotation_mode = "XYZ"
        attributes.append(
            {
                "name": "rotation_euler",
                "type": "vec3f",
                "value": list(target_object.rotation_euler),
            }
        )
    finally:
        target_object.rotation_mode = original_rotation_mode
    attributes.append({"name": "scale", "type": "vec3f", "value": list(target_object.scale)})

    # Camera data channels so focal length / aperture / focus distance are mappable.
    if target_object.type == "CAMERA" and target_object.data is not None:
        cam = target_object.data
        attributes.append({"name": "focal_length", "type": "float32", "value": float(cam.lens)})
        dof = getattr(cam, "dof", None)
        if dof is not None:
            attributes.append({"name": "aperture", "type": "float32", "value": float(dof.aperture_fstop)})
            attributes.append({"name": "focus_distance", "type": "float32", "value": float(dof.focus_distance)})

    for key in _custom_property_keys(target_object):
        parsed = _extract_attribute_value_and_type(target_object.get(key))
        if parsed is None:
            continue
        type_name, parsed_value = parsed
        attributes.append({"name": f"custom:{key}", "type": type_name, "value": parsed_value})
    return attributes


def _build_scene_spec(context: bpy.types.Context, settings: MotionStageAddonState) -> dict[str, Any]:
    scene = getattr(context, "scene", None)
    if scene is None:
        raise RuntimeError("No scene available")

    scene_id = _ensure_uuid_property(scene, _SCENE_ID_PROP)
    scene_name = settings.scene_name.strip() or scene.name
    objects: list[dict[str, Any]] = []
    for target_object in scene.objects:
        object_id = _ensure_uuid_property(target_object, _OBJECT_ID_PROP)
        objects.append(
            {
                "id": object_id,
                "name": target_object.name,
                "attributes": _build_object_attribute_specs(target_object),
            }
        )

    return {
        "id": scene_id,
        "name": scene_name,
        "objects": objects,
    }


def _selected_source_output(settings: MotionStageAddonState) -> str:
    if settings.mapping_source_mode == "ADVERTISED":
        available_outputs = _available_source_output_ids(settings)
        raw = str(settings.get("mapping_source_output_advertised", "")).strip()
        if raw.isdigit():
            idx = int(raw)
            value = available_outputs[idx] if 0 <= idx < len(available_outputs) else "__none__"
        else:
            value = raw or "__none__"
        if value in available_outputs:
            return value
        if available_outputs:
            return available_outputs[0]
        return ""
    return settings.mapping_source_output_manual.strip()


def _available_source_output_ids(settings: MotionStageAddonState) -> list[str]:
    selected_client = _raw_enum_value(settings, "mapping_source_client", "__all__")
    client_ids = {client_id for client_id, _name, _desc in SERVICE.client_items()}
    if selected_client not in {"", "__all__", "__none__"} and selected_client not in client_ids:
        selected_client = "__all__" if client_ids else "__none__"
    client_filter = None if selected_client in {"", "__all__", "__none__"} else selected_client
    outputs = SERVICE.source_output_items(client_id=client_filter)
    return [output_id for output_id, _name, _desc in outputs]


def _reconcile_source_selection(settings: MotionStageAddonState) -> bool:
    changed = False

    client_ids = {client_id for client_id, _name, _desc in SERVICE.client_items()}
    client_items = _client_enum_items(settings, bpy.context)
    client_item_ids = [item_id for item_id, _label, _desc in client_items]
    raw_client = str(settings.get("mapping_source_client", "")).strip()
    if raw_client.isdigit():
        idx = int(raw_client)
        resolved_client = (
            client_item_ids[idx] if 0 <= idx < len(client_item_ids) else ("__all__" if client_ids else "__none__")
        )
        settings.mapping_source_client = resolved_client
        changed = True

    current_client = _raw_enum_value(settings, "mapping_source_client", "__all__")
    valid_clients = {"__none__", "__all__", *client_ids}
    if current_client not in valid_clients:
        settings.mapping_source_client = "__all__" if client_ids else "__none__"
        changed = True

    output_ids = _available_source_output_ids(settings)
    fallback_output = output_ids[0] if output_ids else "__none__"
    raw_output = str(settings.get("mapping_source_output_advertised", "")).strip()
    if raw_output.isdigit():
        idx = int(raw_output)
        resolved_output = output_ids[idx] if 0 <= idx < len(output_ids) else fallback_output
        settings.mapping_source_output_advertised = resolved_output
        changed = True
    else:
        current_output = _raw_enum_value(settings, "mapping_source_output_advertised", "__none__")
        desired_output = current_output if current_output in output_ids else fallback_output
        if current_output != desired_output:
            settings.mapping_source_output_advertised = desired_output
            changed = True

    return changed


def _selected_source_device(settings: MotionStageAddonState) -> str | None:
    selected_client = _raw_enum_value(settings, "mapping_source_client", "__all__")
    client_ids = {client_id for client_id, _name, _desc in SERVICE.client_items()}
    if selected_client not in {"", "__all__", "__none__"} and selected_client not in client_ids:
        return None
    if selected_client in {"", "__all__", "__none__"}:
        return None
    return selected_client


def _infer_source_device_from_output(settings: MotionStageAddonState, source_output: str) -> str | None:
    normalized_output = source_output.strip()
    if not normalized_output or "." not in normalized_output:
        return None

    prefix = normalized_output.split(".", 1)[0].strip()
    if not prefix:
        return None

    client_map = {client_id: name for client_id, name, _desc in SERVICE.client_items()}
    if prefix in client_map:
        return prefix

    matching_ids = [client_id for client_id, name in client_map.items() if name == prefix]
    if len(matching_ids) == 1:
        return matching_ids[0]
    return None


def _selected_target_attribute(settings: MotionStageAddonState) -> str:
    if settings.mapping_target_attribute_mode == "MANUAL":
        return settings.mapping_target_attribute_manual.strip()
    value = settings.mapping_target_attribute_enum.strip()
    if value == "__none__":
        return ""
    return value


def _display_source_output(source_output: str) -> str:
    normalized = source_output.strip()
    if not normalized:
        return ""

    prefix, separator, tail = normalized.partition(".")
    if not separator:
        return normalized

    client_map = {client_id: name for client_id, name, _desc in SERVICE.client_items()}
    client_name = client_map.get(prefix)
    if client_name:
        return f"{client_name}.{tail}" if tail else client_name
    return normalized


def _find_object_by_uuid(object_id: str) -> bpy.types.Object | None:
    lookup = object_id.strip()
    if not lookup:
        return None
    for candidate in bpy.data.objects:
        value = str(candidate.get(_OBJECT_ID_PROP, "")).strip() if hasattr(candidate, "get") else ""
        if value == lookup:
            return candidate
    return None


def _resolve_scene_object(object_name: str, object_id: str | None = None) -> bpy.types.Object | None:
    if object_id:
        by_id = _find_object_by_uuid(object_id)
        if by_id is not None:
            return by_id

    obj = bpy.data.objects.get(object_name)
    if obj is not None:
        return obj

    lookup = object_name.strip().lower()
    if lookup:
        for candidate in bpy.data.objects:
            if candidate.name.lower() == lookup:
                return candidate

    # Backward/bridge compatibility: sometimes object ref can arrive as UUID text.
    if object_name:
        by_name_as_id = _find_object_by_uuid(object_name)
        if by_name_as_id is not None:
            return by_name_as_id
    return None


def _resolve_video_source_camera(
    scene: bpy.types.Scene,
    requested_name: str,
) -> bpy.types.Object | None:
    requested = requested_name.strip()
    if requested and requested not in {"__active__", "__none__"}:
        candidate = scene.objects.get(requested)
        if candidate is not None and candidate.type == "CAMERA":
            return candidate
    return scene.camera


def _effective_stream_dimensions(scene: bpy.types.Scene) -> tuple[int, int]:
    render = scene.render
    scale = max(1, int(render.resolution_percentage)) / 100.0
    width = max(2, int(round(render.resolution_x * scale)))
    height = max(2, int(round(render.resolution_y * scale)))
    # H.264 encoders typically require even dimensions.
    if width % 2 != 0:
        width -= 1
    if height % 2 != 0:
        height -= 1
    return max(2, width), max(2, height)


def _effective_stream_fps(scene: bpy.types.Scene) -> int:
    render = scene.render
    fps_base = render.fps_base if render.fps_base > 0 else 1.0
    fps = render.fps / fps_base
    return max(1, int(round(fps)))


def _log_pose_apply(
    obj: bpy.types.Object,
    attribute_name: str,
    incoming_value: Any,
) -> None:
    if attribute_name not in {"position", "rotation", "rotation_quaternion"}:
        return

    # Time-based INFO diagnostic (~1/sec)
    global _last_diag_log_time
    now = time.monotonic()
    if now - _last_diag_log_time >= 1.0:
        _last_diag_log_time = now
        if attribute_name == "position":
            LOGGER.info(
                "Motion diag object=%s attr=%s incoming_xyz=%s applied_xyz=(%.4f, %.4f, %.4f)",
                obj.name,
                attribute_name,
                tuple(float(v) for v in incoming_value[:3]),
                obj.location[0],
                obj.location[1],
                obj.location[2],
            )
        else:
            LOGGER.info(
                "Motion diag object=%s attr=%s incoming_xyzw=%s applied_wxyz=(%.6f, %.6f, %.6f, %.6f) applied_euler_xyz=(%.6f, %.6f, %.6f)",
                obj.name,
                attribute_name,
                tuple(float(v) for v in incoming_value[:4]),
                obj.rotation_quaternion[0],
                obj.rotation_quaternion[1],
                obj.rotation_quaternion[2],
                obj.rotation_quaternion[3],
                obj.rotation_euler[0],
                obj.rotation_euler[1],
                obj.rotation_euler[2],
            )

    if not LOGGER.isEnabledFor(logging.DEBUG):
        return

    key = (obj.name, attribute_name)
    next_count = _POSE_LOG_COUNTERS.get(key, 0) + 1
    _POSE_LOG_COUNTERS[key] = next_count
    if next_count % _POSE_LOG_SAMPLE_MOD != 0:
        return

    if attribute_name == "position":
        LOGGER.debug(
            "Live pose apply object=%s attr=%s incoming_xyz=%s applied_xyz=(%.4f, %.4f, %.4f)",
            obj.name,
            attribute_name,
            tuple(float(v) for v in incoming_value[:3]),
            obj.location[0],
            obj.location[1],
            obj.location[2],
        )
        return

    LOGGER.debug(
        "Live pose apply object=%s attr=%s incoming_xyzw=%s applied_wxyz=(%.6f, %.6f, %.6f, %.6f) applied_euler_xyz=(%.6f, %.6f, %.6f)",
        obj.name,
        attribute_name,
        tuple(float(v) for v in incoming_value[:4]),
        obj.rotation_quaternion[0],
        obj.rotation_quaternion[1],
        obj.rotation_quaternion[2],
        obj.rotation_quaternion[3],
        obj.rotation_euler[0],
        obj.rotation_euler[1],
        obj.rotation_euler[2],
    )


def _apply_sample_to_scene(
    object_name: str,
    attribute_name: str,
    value: Any,
    frame: int | None = None,
    object_id: str | None = None,
) -> bool:
    obj = _resolve_scene_object(object_name=object_name, object_id=object_id)
    if obj is None:
        LOGGER.debug(
            "Skipped sample apply: object not found (object_id=%s object_name=%s attribute=%s)",
            object_id or "",
            object_name,
            attribute_name,
        )
        return False

    if attribute_name == "position" and isinstance(value, (list, tuple)) and len(value) >= 3:
        if frame is None and _position_camera_relative_enabled():
            _apply_live_position_camera_relative(obj, attribute_name, value)
        else:
            obj.location[0] = float(value[0])
            obj.location[1] = float(value[1])
            obj.location[2] = float(value[2])
        _log_pose_apply(obj, attribute_name, value)
        if frame is not None:
            obj.keyframe_insert(data_path="location", frame=frame)
        return True
    elif attribute_name in {"rotation", "rotation_quaternion"} and isinstance(value, (list, tuple)) and len(value) >= 4:
        if frame is None:
            _apply_live_rotation_quaternion(obj, attribute_name, value)
        else:
            quat = _quat_runtime_xyzw_to_blender_wxyz(value)
            obj.rotation_mode = "QUATERNION"
            obj.rotation_quaternion[0] = quat[0]
            obj.rotation_quaternion[1] = quat[1]
            obj.rotation_quaternion[2] = quat[2]
            obj.rotation_quaternion[3] = quat[3]
        _log_pose_apply(obj, attribute_name, value)
        if frame is not None:
            obj.keyframe_insert(data_path="rotation_quaternion", frame=frame)
        return True
    elif attribute_name == "rotation_euler" and isinstance(value, (list, tuple)) and len(value) >= 3:
        obj.rotation_mode = "XYZ"
        obj.rotation_euler[0] = float(value[0])
        obj.rotation_euler[1] = float(value[1])
        obj.rotation_euler[2] = float(value[2])
        if frame is not None:
            obj.keyframe_insert(data_path="rotation_euler", frame=frame)
        return True
    elif attribute_name == "scale" and isinstance(value, (list, tuple)) and len(value) >= 3:
        obj.scale[0] = float(value[0])
        obj.scale[1] = float(value[1])
        obj.scale[2] = float(value[2])
        if frame is not None:
            obj.keyframe_insert(data_path="scale", frame=frame)
        return True
    elif attribute_name in {"hide_viewport", "hide_render"}:
        setattr(obj, attribute_name, bool(value))
        if frame is not None:
            obj.keyframe_insert(data_path=attribute_name, frame=frame)
        return True
    elif attribute_name in {"focal_length", "aperture", "focus_distance"} and obj.type == "CAMERA" and obj.data is not None:
        scalar = float(value[0] if isinstance(value, (list, tuple)) else value)
        cam = obj.data
        if attribute_name == "focal_length":
            cam.lens = scalar
            if frame is not None:
                cam.keyframe_insert(data_path="lens", frame=frame)
        else:
            dof = getattr(cam, "dof", None)
            if dof is None:
                return False
            data_path = "aperture_fstop" if attribute_name == "aperture" else "focus_distance"
            setattr(dof, data_path, scalar)
            if frame is not None:
                dof.keyframe_insert(data_path=data_path, frame=frame)
        return True
    elif attribute_name.startswith("custom:"):
        key = attribute_name[len("custom:"):].strip()
        if not key:
            return False
        obj[key] = value
        if frame is not None:
            obj.keyframe_insert(data_path=f'["{key}"]', frame=frame)
        return True

    LOGGER.debug(
        "Skipped sample apply: unsupported attribute/value (object=%s object_id=%s attribute=%s value_type=%s)",
        obj.name,
        object_id or "",
        attribute_name,
        type(value).__name__,
    )
    return False


def _apply_loaded_run_keyframes(settings: MotionStageAddonState) -> int:
    points = SERVICE.build_loaded_run_keyframes(
        fps=settings.playback_fps,
        start_frame=settings.playback_start_frame,
    )
    applied = 0
    for point in points:
        if _apply_sample_to_scene(
            object_name=point.object_name,
            attribute_name=point.attribute_name,
            value=point.value,
            frame=point.frame,
        ):
            applied += 1
    return applied


_last_host_selection: tuple[str, ...] = ()
_last_selection_push_time: float = 0.0


def _push_host_selection() -> None:
    """Push Blender's selected object names to the runtime so the UI can highlight
    what's selected in the DCC. Throttled and change-gated."""
    if SERVICE.server is None:
        return
    try:
        sel = tuple(o.name for o in bpy.context.selected_objects)
    except Exception:
        return
    global _last_host_selection
    if sel == _last_host_selection:
        return
    _last_host_selection = sel
    try:
        SERVICE.server.set_host_selection(list(sel))
    except Exception:
        LOGGER.exception("set_host_selection failed")


def _drain_host_requests() -> None:
    """Execute companion-UI-requested DCC actions on Blender's main thread.

    The companion UI is DCC-agnostic and cannot touch bpy; it enqueues a request
    in the runtime, and the addon (the DccAdapter) performs it here.
    """
    requests = SERVICE.drain_host_requests()
    if not requests:
        return
    context = bpy.context
    settings = _state_or_none(context)
    for req in requests:
        kind = req.get("kind")
        try:
            if kind == "resync_scene":
                if settings is not None:
                    scene_id = _sync_runtime_scene_from_dcc(context, settings)
                    LOGGER.info("Companion UI requested resync: scene_id=%s", scene_id)
            elif kind == "start_video":
                _host_start_video(context, settings, req)
            elif kind == "stop_video":
                if SERVICE.video_streaming:
                    _stop_video_streaming()
                    LOGGER.info("Companion UI requested video stop")
            elif kind == "bake_take":
                _bake_take_to_timeline(
                    context,
                    str(req.get("take_id", "")),
                    int(req.get("fps", 24)),
                    int(req.get("start_frame", 1)),
                )
            else:
                LOGGER.warning("Unknown host request kind: %s", kind)
        except Exception:
            LOGGER.exception("Host request failed: %s", kind)


def _host_start_video(context: bpy.types.Context, settings: Any, req: dict[str, Any]) -> None:
    if SERVICE.video_streaming:
        return
    scene = getattr(context, "scene", None)
    if scene is None:
        LOGGER.warning("Cannot start video: no active scene")
        return
    requested_source = (req.get("source") or "").strip() or "__active__"
    source_camera = _resolve_video_source_camera(scene, requested_source)
    if source_camera is None:
        LOGGER.warning("Cannot start video: no source camera available")
        return
    width = int(req.get("width") or 0) or _effective_stream_dimensions(scene)[0]
    height = int(req.get("height") or 0) or _effective_stream_dimensions(scene)[1]
    fps = int(req.get("fps") or 0) or _effective_stream_fps(scene)
    SERVICE.start_video_streaming(width, height, fps, source_object_name=source_camera.name)
    _start_video_draw_handler(context)
    LOGGER.info(
        "Companion UI started video from '%s': %dx%d @ %dfps",
        source_camera.name,
        width,
        height,
        fps,
    )


def _bake_take_to_timeline(
    context: bpy.types.Context,
    take_id: str,
    fps: int,
    start_frame: int,
) -> int:
    """Bake a recorded runtime take onto the Blender timeline as keyframes."""
    if SERVICE.server is None or not take_id:
        return 0
    sampling_mode = f"fixed:{fps}" if fps > 0 else "captured"
    cursor = SERVICE.server.open_take_bake_cursor(take_id, sampling_mode=sampling_mode)
    baked_frames = 0
    try:
        frame = SERVICE.server.read_take_bake_frame(cursor.cursor_id)
        while frame is not None:
            timeline_frame = start_frame + frame.frame_index
            for attr in frame.attributes:
                _apply_sample_to_scene(
                    object_name=attr.object_name or "",
                    attribute_name=attr.attribute_name,
                    value=attr.value,
                    frame=timeline_frame,
                    object_id=attr.object_id,
                )
            baked_frames += 1
            frame = SERVICE.server.read_take_bake_frame(cursor.cursor_id)
    finally:
        SERVICE.server.close_take_bake_cursor(cursor.cursor_id)
    _update_view_layer()
    LOGGER.info("Baked take %s: %d frames from frame %d", take_id, baked_frames, start_frame)
    return baked_frames


def _live_update_timer() -> float:
    global _LAST_SOURCE_CATALOG_REVISION, _LAST_LIVE_APPLY_MODE, _last_scene_state_log_time
    global _last_metrics_poll_time

    try:
        if SERVICE.server is None:
            return _TIMER_INTERVAL_IDLE_S

        # Bridge: execute any DCC-side actions the companion UI requested, on this
        # (main) thread. The runtime can only enqueue these; we own bpy.
        _drain_host_requests()

        now = time.monotonic()

        # Push DCC object selection for UI highlight (throttled, change-gated).
        global _last_selection_push_time
        if now - _last_selection_push_time >= 0.2:
            _last_selection_push_time = now
            _push_host_selection()
        if now - _last_scene_state_log_time >= 5.0:
            _last_scene_state_log_time = now
            snapshot = SERVICE.snapshot()
            LOGGER.info(
                "Scene state: mode=%s mappings=%d pending=%d",
                snapshot.mode.value,
                snapshot.mapping_count,
                len(SERVICE._pending_samples),
            )

        applied_sample_count = 0
        for sample in SERVICE.drain_pending_samples(limit=256):
            if _apply_sample_to_scene(
                object_name=sample.object_name,
                attribute_name=sample.attribute_name,
                value=sample.value,
                frame=None,
                object_id=sample.object_id,
            ):
                applied_sample_count += 1

        if applied_sample_count > 0:
            _update_view_layer()

        # Apply queued server events (scene snapshots + client/mapping/mode/
        # recording deltas) on this main thread — the SDK drain thread only
        # enqueues them. This replaces the old catalog/mode polling.
        event_result = SERVICE.apply_pending_server_events()
        catalog_changed = event_result.catalog_changed
        current_revision = SERVICE.source_catalog_revision()
        if current_revision != _LAST_SOURCE_CATALOG_REVISION:
            _LAST_SOURCE_CATALOG_REVISION = current_revision
            catalog_changed = True

        # Metrics have no events; poll them at a low rate. The successful poll
        # doubles as the connection-health heartbeat while events are quiet.
        settings = _state_or_none(bpy.context)
        runtime_changed = (
            event_result.mode_changed
            or event_result.mappings_changed
            or event_result.recording_changed
        )
        if now - _last_metrics_poll_time >= _METRICS_POLL_INTERVAL_S:
            _last_metrics_poll_time = now
            SERVICE.refresh_metrics_from_server()
        if SERVICE.mode != _LAST_LIVE_APPLY_MODE:
            _clear_live_rotation_calibrations(
                f"mode changed {_LAST_LIVE_APPLY_MODE.value if _LAST_LIVE_APPLY_MODE else '<none>'} -> {SERVICE.mode.value}"
            )
            _clear_live_position_calibrations("mode changed")
            _LAST_LIVE_APPLY_MODE = SERVICE.mode
        if settings is not None and (catalog_changed or runtime_changed):
            _sync_state(settings)
            _sync_mappings(settings)
            # Diagnostics: state-change log lives here (timer, change-gated),
            # never in panel draw code — building/serializing the payload on
            # every redraw is wasted work.
            _log_state_if_changed(settings, "timer_update")

        # Keep the 3D view redrawing while streaming so draw-handler capture
        # continues even when no other state is changing.
        if SERVICE.video_streaming or applied_sample_count > 0 or catalog_changed or runtime_changed:
            _tag_ui_for_redraw()

        # No-viewport blind spot: video capture only happens from a VIEW_3D
        # POST_PIXEL draw handler, which never fires with no VIEW_3D area on
        # screen. This timer keeps running regardless (it is not a draw
        # handler), so it is the only place that can notice and report the
        # blind spot instead of leaving video_status silently "configured"
        # forever. Only bother scanning areas while actually streaming.
        if SERVICE.video_streaming:
            SERVICE.note_view3d_area_presence(_any_view3d_area_visible())
    except Exception:
        LOGGER.exception("Live update timer cycle failed")

    return _live_timer_interval()


def _live_timer_interval() -> float:
    # Tick fast only when motion is actually flowing (Live/Recording). At rest,
    # drop to a low rate so the in-process server doesn't peg a core; while
    # streaming (any mode) keep redrawing at ~video fps for draw-handler capture.
    try:
        if SERVICE.mode in (RunMode.LIVE, RunMode.RECORDING):
            return _TIMER_INTERVAL_SECONDS
        if SERVICE.video_streaming:
            return _TIMER_INTERVAL_STREAMING_S
    except Exception:
        return _TIMER_INTERVAL_SECONDS
    return _TIMER_INTERVAL_IDLE_S


def _tag_ui_for_redraw() -> None:
    context = bpy.context
    window_manager = getattr(context, "window_manager", None)
    if window_manager is None:
        return
    for window in window_manager.windows:
        screen = window.screen
        if screen is None:
            continue
        for area in screen.areas:
            if area.type in {"VIEW_3D", "PROPERTIES"}:
                area.tag_redraw()


def _any_view3d_area_visible() -> bool:
    """Whether at least one VIEW_3D area exists in any open window right now.

    Used to feed the no-viewport video-capture blind-spot detector (see
    service.compute_video_capture_warning): the POST_PIXEL draw handler that
    performs capture never fires with no VIEW_3D area on screen, so this is
    checked from the always-running main timer instead.
    """
    context = bpy.context
    window_manager = getattr(context, "window_manager", None)
    if window_manager is None:
        return False
    for window in window_manager.windows:
        screen = window.screen
        if screen is None:
            continue
        for area in screen.areas:
            if area.type == "VIEW_3D":
                return True
    return False


def _update_view_layer() -> None:
    context = bpy.context
    view_layer = getattr(context, "view_layer", None)
    if view_layer is None:
        return
    try:
        view_layer.update()
    except Exception:
        LOGGER.debug("View-layer update failed during live apply", exc_info=True)


def _configure_python_logging() -> None:
    level_name = os.environ.get("MOTIONSTAGE_BLENDER_LOG_LEVEL", "INFO").strip().upper()
    level = getattr(logging, level_name, logging.INFO)

    root_logger = logging.getLogger()
    if not root_logger.handlers:
        logging.basicConfig(
            level=level,
            format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        )
    else:
        root_logger.setLevel(level)
    LOGGER.info("Python logging configured at level %s", logging.getLevelName(level))
    LOGGER.info(
        "Live update timer configured at %.1fHz",
        1.0 / _TIMER_INTERVAL_SECONDS if _TIMER_INTERVAL_SECONDS > 0 else 0.0,
    )


def _start_runtime(context: bpy.types.Context, settings: MotionStageAddonState) -> str:
    endpoint = SERVICE.start(
        server_name=settings.server_name,
        scene_name=settings.scene_name,
        sdk_path=settings.sdk_path or None,
    )
    _sync_runtime_scene_from_dcc(context, settings)
    # Mappings that survived a stop/reload carry intent but no live remote
    # registration; recreate them on the freshly started server. Failures are
    # recorded per-mapping (sync_error on the row) and never abort startup.
    registered, failures = SERVICE.reregister_unbound_mappings()
    if failures:
        LOGGER.warning(
            "Failed to re-register %d mapping(s) with server: %s",
            len(failures),
            ", ".join(sorted(failures)),
        )
    elif registered:
        LOGGER.info("Re-registered %d mapping(s) with server on start", registered)
    _sync_state(settings)
    _sync_mappings(settings)
    _log_state_if_changed(settings, "runtime_started")
    return endpoint


def _stop_runtime(settings: MotionStageAddonState) -> None:
    SERVICE.stop()
    _sync_state(settings)
    _sync_mappings(settings)
    _log_state_if_changed(settings, "runtime_stopped")


def _sync_runtime_scene_from_dcc(context: bpy.types.Context, settings: MotionStageAddonState) -> str:
    scene_spec = _build_scene_spec(context, settings)
    return SERVICE.sync_scene(scene_spec)


class MOTIONSTAGE_OT_toggle_runtime(Operator):
    bl_idname = "motionstage.toggle_runtime"
    bl_label = "Toggle Runtime"

    def execute(self, context: bpy.types.Context) -> set[str]:
        settings = _state(context)
        snapshot = SERVICE.snapshot()
        try:
            if snapshot.is_connected:
                _stop_runtime(settings)
                self.report({"INFO"}, "Runtime stopped")
            else:
                endpoint = _start_runtime(context, settings)
                self.report({"INFO"}, f"Runtime started at {endpoint}")
        except Exception as err:
            self.report({"ERROR"}, str(err))
            return {"CANCELLED"}
        return {"FINISHED"}


class MOTIONSTAGE_OT_connect(Operator):
    bl_idname = "motionstage.connect"
    bl_label = "Start Runtime"

    def execute(self, context: bpy.types.Context) -> set[str]:
        settings = _state(context)
        try:
            endpoint = _start_runtime(context, settings)
        except Exception as err:
            self.report({"ERROR"}, str(err))
            return {"CANCELLED"}
        self.report({"INFO"}, f"Runtime started at {endpoint}")
        return {"FINISHED"}


class MOTIONSTAGE_OT_disconnect(Operator):
    bl_idname = "motionstage.disconnect"
    bl_label = "Stop Runtime"

    def execute(self, context: bpy.types.Context) -> set[str]:
        settings = _state(context)
        try:
            _stop_runtime(settings)
        except Exception as err:
            self.report({"ERROR"}, str(err))
            return {"CANCELLED"}
        self.report({"INFO"}, "Runtime stopped")
        return {"FINISHED"}


class MOTIONSTAGE_OT_resync_scene(Operator):
    bl_idname = "motionstage.resync_scene"
    bl_label = "Resync Scene"

    def execute(self, context: bpy.types.Context) -> set[str]:
        settings = _state(context)
        if SERVICE.server is None:
            self.report({"ERROR"}, "Runtime is not connected")
            return {"CANCELLED"}
        try:
            scene_id = _sync_runtime_scene_from_dcc(context, settings)
        except Exception as err:
            self.report({"ERROR"}, str(err))
            return {"CANCELLED"}
        _sync_state(settings)
        self.report({"INFO"}, f"Scene synchronized ({scene_id})")
        return {"FINISHED"}


def _open_url_in_browser(url: str) -> bool:
    """Open a URL in the OS default browser, robustly, from inside Blender.

    Tries the platform opener as a detached subprocess first (most reliable on
    macOS/Linux when Blender was launched from a shell), then Blender's wm.url_open,
    then Python webbrowser.
    """
    import subprocess
    import sys

    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", url])
            return True
        if sys.platform.startswith("win"):
            os.startfile(url)  # type: ignore[attr-defined]
            return True
        subprocess.Popen(["xdg-open", url])
        return True
    except Exception:
        LOGGER.exception("platform opener failed; trying wm.url_open")
    try:
        bpy.ops.wm.url_open(url=url)
        return True
    except Exception:
        LOGGER.exception("wm.url_open failed; trying webbrowser")
    try:
        return bool(webbrowser.open(url, new=2))
    except Exception:
        LOGGER.exception("webbrowser.open failed")
        return False


class MOTIONSTAGE_OT_open_companion_ui(Operator):
    bl_idname = "motionstage.open_companion_ui"
    bl_label = "Open UI"
    bl_description = "Open the browser-served operator UI for this runtime"

    def execute(self, context: bpy.types.Context) -> set[str]:
        if SERVICE.server is None:
            self.report({"ERROR"}, "Runtime is not connected")
            return {"CANCELLED"}
        try:
            url = SERVICE.companion_ui_url()
        except Exception as err:
            self.report({"ERROR"}, f"Failed to start companion UI: {err}")
            return {"CANCELLED"}

        LOGGER.info("MotionStage UI url: %s", url)
        # Always stash the URL on the clipboard so it can be pasted if auto-launch
        # is blocked.
        try:
            context.window_manager.clipboard = url
        except Exception:
            pass

        # Launch the OS browser. Shelling out to the platform opener is the most
        # reliable path from inside Blender (webbrowser / wm.url_open both go through
        # Launch Services, which is unreliable when Blender is started from a shell).
        opened = _open_url_in_browser(url)
        if opened:
            self.report({"INFO"}, f"Opened {url}")
        else:
            self.report({"WARNING"}, f"Open manually (copied to clipboard): {url}")
        return {"FINISHED"}


class MOTIONSTAGE_OT_reset_scene_baseline(Operator):
    bl_idname = "motionstage.reset_scene_baseline"
    bl_label = "Reset Scene Baseline"

    def execute(self, context: bpy.types.Context) -> set[str]:
        settings = _state(context)
        if SERVICE.server is None:
            self.report({"ERROR"}, "Runtime is not connected")
            return {"CANCELLED"}
        try:
            changed_attributes = SERVICE.reset_scene_baseline()
        except Exception as err:
            self.report({"ERROR"}, str(err))
            return {"CANCELLED"}
        _sync_state(settings)
        _log_state_if_changed(settings, "reset_scene_baseline")
        self.report({"INFO"}, f"Scene reset to baseline ({changed_attributes} attributes)")
        return {"FINISHED"}


class MOTIONSTAGE_OT_commit_scene_baseline(Operator):
    bl_idname = "motionstage.commit_scene_baseline"
    bl_label = "Commit Scene Baseline"

    def execute(self, context: bpy.types.Context) -> set[str]:
        settings = _state(context)
        if SERVICE.server is None:
            self.report({"ERROR"}, "Runtime is not connected")
            return {"CANCELLED"}
        try:
            _sync_runtime_scene_from_dcc(context, settings)
            changed_attributes = SERVICE.commit_scene_baseline()
        except Exception as err:
            self.report({"ERROR"}, str(err))
            return {"CANCELLED"}
        _sync_state(settings)
        _log_state_if_changed(settings, "commit_scene_baseline")
        self.report({"INFO"}, f"Scene baseline committed ({changed_attributes} attributes)")
        return {"FINISHED"}


class MOTIONSTAGE_OT_commit_object_baseline(Operator):
    bl_idname = "motionstage.commit_object_baseline"
    bl_label = "Commit Object Baseline"

    def execute(self, context: bpy.types.Context) -> set[str]:
        settings = _state(context)
        if SERVICE.server is None:
            self.report({"ERROR"}, "Runtime is not connected")
            return {"CANCELLED"}

        object_name = settings.mapping_target_object.strip()
        if not object_name:
            self.report({"ERROR"}, "Select a target object")
            return {"CANCELLED"}

        target_object = _resolve_scene_object(object_name)
        if target_object is None:
            self.report({"ERROR"}, f"Target object '{object_name}' not found")
            return {"CANCELLED"}

        object_id = _ensure_uuid_property(target_object, _OBJECT_ID_PROP)
        settings.mapping_target_object = target_object.name
        try:
            _sync_runtime_scene_from_dcc(context, settings)
            changed_attributes = SERVICE.commit_object_baseline(object_id)
        except Exception as err:
            self.report({"ERROR"}, str(err))
            return {"CANCELLED"}
        _sync_state(settings)
        _log_state_if_changed(settings, "commit_object_baseline")
        self.report(
            {"INFO"},
            f"Object baseline committed for '{target_object.name}' ({changed_attributes} attributes)",
        )
        return {"FINISHED"}


class MOTIONSTAGE_OT_toggle_data_flow(Operator):
    """Flip the data-flow axis (idle <-> live). Dropping to idle stops an
    active recording (data flow is a precondition of recording)."""

    bl_idname = "motionstage.toggle_data_flow"
    bl_label = "Toggle Data Flow"

    def execute(self, context: bpy.types.Context) -> set[str]:
        settings = _state(context)
        snapshot = SERVICE.snapshot()
        try:
            if snapshot.data_flow == "live":
                SERVICE.set_data_flow(False)
                self.report({"INFO"}, "Data flow set to Idle")
            else:
                SERVICE.set_data_flow(True)
                self.report({"INFO"}, "Data flow set to Live")
        except Exception as err:
            self.report({"ERROR"}, str(err))
            return {"CANCELLED"}

        _sync_state(settings)
        return {"FINISHED"}


class MOTIONSTAGE_OT_set_live(Operator):
    bl_idname = "motionstage.set_live"
    bl_label = "Set Data Flow Live"

    def execute(self, context: bpy.types.Context) -> set[str]:
        settings = _state(context)
        try:
            SERVICE.set_data_flow(True)
        except Exception as err:
            self.report({"ERROR"}, str(err))
            return {"CANCELLED"}
        _sync_state(settings)
        return {"FINISHED"}


class MOTIONSTAGE_OT_set_stopped(Operator):
    bl_idname = "motionstage.set_stopped"
    bl_label = "Set Data Flow Idle"

    def execute(self, context: bpy.types.Context) -> set[str]:
        settings = _state(context)
        try:
            SERVICE.set_data_flow(False)
        except Exception as err:
            self.report({"ERROR"}, str(err))
            return {"CANCELLED"}
        _sync_state(settings)
        return {"FINISHED"}


class MOTIONSTAGE_OT_toggle_recording(Operator):
    """Flip the recording axis. Requires data flow to be live — the UI
    disables this control while idle instead of auto-enabling data flow."""

    bl_idname = "motionstage.toggle_recording"
    bl_label = "Toggle Recording"

    def execute(self, context: bpy.types.Context) -> set[str]:
        settings = _state(context)
        snapshot = SERVICE.snapshot()
        try:
            if snapshot.recording_state == "recording":
                recording_path = SERVICE.stop_recording()
                if settings.auto_increment_take:
                    _increment_take(settings)
                _sync_state(settings)
                self.report({"INFO"}, f"Recording stopped: {recording_path or 'unknown path'}")
                return {"FINISHED"}

            if snapshot.data_flow != "live":
                self.report({"ERROR"}, "Set Data Flow to Live before recording")
                return {"CANCELLED"}

            recording_path = _resolve_recording_path(context, settings)
            SERVICE.start_recording(recording_path)
            if settings.recording_path_mode == "CUSTOM":
                settings.recording_path = recording_path
            _sync_state(settings)
            self.report({"INFO"}, f"Recording started: {recording_path}")
            return {"FINISHED"}
        except Exception as err:
            self.report({"ERROR"}, str(err))
            return {"CANCELLED"}


class MOTIONSTAGE_OT_record_start(Operator):
    bl_idname = "motionstage.record_start"
    bl_label = "Start Recording"

    def execute(self, context: bpy.types.Context) -> set[str]:
        settings = _state(context)
        if SERVICE.snapshot().data_flow != "live":
            self.report({"ERROR"}, "Set Data Flow to Live before recording")
            return {"CANCELLED"}
        recording_path = _resolve_recording_path(context, settings)
        try:
            SERVICE.start_recording(recording_path)
        except Exception as err:
            self.report({"ERROR"}, str(err))
            return {"CANCELLED"}
        _sync_state(settings)
        self.report({"INFO"}, f"Recording started: {recording_path}")
        return {"FINISHED"}


class MOTIONSTAGE_OT_record_stop(Operator):
    bl_idname = "motionstage.record_stop"
    bl_label = "Stop Recording"

    def execute(self, context: bpy.types.Context) -> set[str]:
        settings = _state(context)
        try:
            recording_path = SERVICE.stop_recording()
        except Exception as err:
            self.report({"ERROR"}, str(err))
            return {"CANCELLED"}

        if settings.auto_increment_take:
            _increment_take(settings)

        _sync_state(settings)
        self.report({"INFO"}, f"Recording stopped: {recording_path or 'unknown path'}")
        return {"FINISHED"}


class MOTIONSTAGE_OT_mapping_add(Operator):
    bl_idname = "motionstage.mapping_add"
    bl_label = "Add Mapping"

    def execute(self, context: bpy.types.Context) -> set[str]:
        settings = _state(context)
        _reconcile_source_selection(settings)
        source_output = _selected_source_output(settings)
        source_device = _selected_source_device(settings) or _infer_source_device_from_output(
            settings,
            source_output,
        )
        target_object = settings.mapping_target_object.strip()
        scene = getattr(context, "scene", None)
        if scene is None:
            self.report({"ERROR"}, "No scene available")
            return {"CANCELLED"}
        object_ref = scene.objects.get(target_object) if target_object else None

        if not target_object:
            self.report({"ERROR"}, "Select a target object")
            return {"CANCELLED"}
        if object_ref is None:
            self.report({"ERROR"}, f"Target object '{target_object}' not found in scene")
            return {"CANCELLED"}
        target_object_id = _ensure_uuid_property(object_ref, _OBJECT_ID_PROP)

        raw_target_attribute = _selected_target_attribute(settings)
        target_attribute = _normalize_target_attribute_for_object(object_ref, raw_target_attribute)
        if not target_attribute:
            self.report({"ERROR"}, "Set a target attribute")
            return {"CANCELLED"}

        validation_error = _validate_target_attribute_for_object(object_ref, target_attribute)
        if validation_error:
            self.report({"ERROR"}, validation_error)
            return {"CANCELLED"}

        try:
            component_mask = parse_component_mask(settings.mapping_component_mask)
            SERVICE.add_mapping(
                source_output=source_output,
                source_device=source_device,
                target_object_id=target_object_id,
                target_object_name=object_ref.name,
                target_attribute=target_attribute,
                component_mask=component_mask,
            )
        except Exception as err:
            self.report({"ERROR"}, str(err))
            return {"CANCELLED"}

        _sync_mappings(settings)
        if source_output:
            self.report({"INFO"}, "Mapping added")
        else:
            self.report({"INFO"}, "Unassigned mapping added; assign a source later")
        return {"FINISHED"}


class MOTIONSTAGE_OT_mapping_add_all_scene_objects(Operator):
    bl_idname = "motionstage.mapping_add_all_scene_objects"
    bl_label = "Add All Scene Objects"

    def execute(self, context: bpy.types.Context) -> set[str]:
        settings = _state(context)
        _reconcile_source_selection(settings)
        scene = getattr(context, "scene", None)
        if scene is None:
            self.report({"ERROR"}, "No scene available")
            return {"CANCELLED"}

        source_output = _selected_source_output(settings)
        source_device = _selected_source_device(settings) or _infer_source_device_from_output(
            settings,
            source_output,
        )
        extra_manual_attribute = ""
        if settings.mapping_target_attribute_mode == "MANUAL":
            extra_manual_attribute = settings.mapping_target_attribute_manual.strip()

        try:
            component_mask = parse_component_mask(settings.mapping_component_mask)
        except Exception as err:
            self.report({"ERROR"}, str(err))
            return {"CANCELLED"}

        existing_targets = {
            (mapping.target_object_id, mapping.target_attribute)
            for mapping in SERVICE.mappings.values()
        }

        created = 0
        for obj in scene.objects:
            target_attributes = _all_target_attributes_for_object(obj)
            if extra_manual_attribute and extra_manual_attribute not in target_attributes:
                normalized_manual_attribute = _normalize_target_attribute_for_object(obj, extra_manual_attribute)
                target_attributes.append(normalized_manual_attribute)

            for target_attribute in target_attributes:
                validation_error = _validate_target_attribute_for_object(obj, target_attribute)
                if validation_error:
                    continue
                object_id = _ensure_uuid_property(obj, _OBJECT_ID_PROP)
                key = (object_id, target_attribute)
                if key in existing_targets:
                    continue
                try:
                    SERVICE.add_mapping(
                        source_output=source_output,
                        source_device=source_device,
                        target_object_id=object_id,
                        target_object_name=obj.name,
                        target_attribute=target_attribute,
                        component_mask=component_mask,
                    )
                except Exception as err:
                    self.report({"ERROR"}, f"Failed for {obj.name}.{target_attribute}: {err}")
                    return {"CANCELLED"}
                created += 1
                existing_targets.add(key)

        _sync_mappings(settings)
        self.report({"INFO"}, f"Added {created} mappings across scene objects/properties")
        return {"FINISHED"}


class MOTIONSTAGE_OT_add_default_mappings(Operator):
    bl_idname = "motionstage.add_default_mappings"
    bl_label = "Add Default Mappings"
    bl_description = (
        "Auto-create the standard MotionStage mappings (e.g. position + "
        "rotation) for the selected object(s) based on their type"
    )

    def execute(self, context: bpy.types.Context) -> set[str]:
        settings = _state(context)
        _reconcile_source_selection(settings)

        objects = list(context.selected_objects)
        active = context.active_object
        if not objects and active is not None:
            objects = [active]
        if not objects:
            self.report({"ERROR"}, "Select an object to map")
            return {"CANCELLED"}

        client_id = _selected_source_device(settings)

        total_created = 0
        total_skipped = 0
        total_unresolved = 0
        last_error: str | None = None
        for obj in objects:
            object_id = _ensure_uuid_property(obj, _OBJECT_ID_PROP)
            targets = [DefaultMappingTarget(object_id=object_id, object_name=obj.name)]
            try:
                result = SERVICE.create_default_mappings(
                    targets=targets,
                    object_type=obj.type,
                    client_id=client_id,
                )
            except Exception as err:
                self.report({"ERROR"}, str(err))
                return {"CANCELLED"}
            total_created += len(result.created)
            total_skipped += len(result.skipped_existing)
            total_unresolved += len(result.unresolved)
            if result.resolution_error:
                last_error = result.resolution_error

        _sync_mappings(settings)

        if total_created == 0 and last_error is not None:
            self.report({"WARNING"}, last_error)
            return {"CANCELLED"}

        message = f"Created {total_created} default mapping(s)"
        if total_skipped:
            message += f"; {total_skipped} already existed"
        if total_unresolved:
            message += f"; {total_unresolved} had no matching source"
        report_level = {"WARNING"} if total_unresolved else {"INFO"}
        self.report(report_level, message)
        return {"FINISHED"}


class MOTIONSTAGE_OT_mapping_assign_source(Operator):
    bl_idname = "motionstage.mapping_assign_source"
    bl_label = "Assign Source"

    def execute(self, context: bpy.types.Context) -> set[str]:
        settings = _state(context)
        _reconcile_source_selection(settings)
        index = settings.active_mapping_index
        if index < 0 or index >= len(settings.mappings):
            self.report({"ERROR"}, "No mapping selected")
            return {"CANCELLED"}

        source_output = _selected_source_output(settings)
        if not source_output:
            self.report({"ERROR"}, "Select an advertised source or enter a manual source")
            return {"CANCELLED"}

        source_device = _selected_source_device(settings) or _infer_source_device_from_output(
            settings,
            source_output,
        )
        mapping_id = settings.mappings[index].mapping_id
        try:
            SERVICE.set_mapping_source(mapping_id, source_output, source_device)
        except Exception as err:
            self.report({"ERROR"}, str(err))
            return {"CANCELLED"}

        _sync_mappings(settings)
        self.report({"INFO"}, f"Source assigned: {source_output}")
        return {"FINISHED"}


class MOTIONSTAGE_OT_mapping_clear_source(Operator):
    bl_idname = "motionstage.mapping_clear_source"
    bl_label = "Clear Source"

    def execute(self, context: bpy.types.Context) -> set[str]:
        settings = _state(context)
        index = settings.active_mapping_index
        if index < 0 or index >= len(settings.mappings):
            self.report({"ERROR"}, "No mapping selected")
            return {"CANCELLED"}

        mapping_id = settings.mappings[index].mapping_id
        try:
            SERVICE.set_mapping_source(mapping_id, "", None)
        except Exception as err:
            self.report({"ERROR"}, str(err))
            return {"CANCELLED"}

        _sync_mappings(settings)
        self.report({"INFO"}, "Source cleared for selected mapping")
        return {"FINISHED"}


class MOTIONSTAGE_OT_refresh_sources(Operator):
    bl_idname = "motionstage.refresh_sources"
    bl_label = "Refresh Clients"

    def execute(self, context: bpy.types.Context) -> set[str]:
        global _LAST_SOURCE_CATALOG_REVISION
        # Manual one-shot resync (recovery affordance); the catalog is
        # otherwise maintained by client events + scene snapshots.
        SERVICE.resync_sources_from_server()
        _LAST_SOURCE_CATALOG_REVISION = SERVICE.source_catalog_revision()
        settings = _state_or_none(context)
        if settings is not None:
            _reconcile_source_selection(settings)
            _log_state_if_changed(settings, "refresh_sources")
        _tag_ui_for_redraw()
        clients = len(SERVICE.client_items())
        attributes = len(SERVICE.source_output_items())
        self.report({"INFO"}, f"Refreshed source list ({clients} clients, {attributes} attributes)")
        return {"FINISHED"}


class MOTIONSTAGE_OT_mapping_remove(Operator):
    bl_idname = "motionstage.mapping_remove"
    bl_label = "Remove Mapping"

    def execute(self, context: bpy.types.Context) -> set[str]:
        settings = _state(context)
        index = settings.active_mapping_index
        if index < 0 or index >= len(settings.mappings):
            self.report({"ERROR"}, "No mapping selected")
            return {"CANCELLED"}

        mapping_id = settings.mappings[index].mapping_id
        try:
            SERVICE.remove_mapping(mapping_id)
        except Exception as err:
            self.report({"ERROR"}, str(err))
            return {"CANCELLED"}

        _sync_mappings(settings)
        self.report({"INFO"}, "Mapping removed")
        return {"FINISHED"}


class MOTIONSTAGE_OT_clear_samples(Operator):
    bl_idname = "motionstage.clear_samples"
    bl_label = "Clear Samples"

    def execute(self, _context: bpy.types.Context) -> set[str]:
        SERVICE.clear_samples()
        self.report({"INFO"}, "Captured samples cleared")
        return {"FINISHED"}


class MOTIONSTAGE_OT_save_run(Operator, ExportHelper):
    bl_idname = "motionstage.save_run"
    bl_label = "Save Run"

    filename_ext = ".msrun.json"
    filter_glob: StringProperty(default="*.msrun.json", options={"HIDDEN"})

    def invoke(self, context: bpy.types.Context, event: bpy.types.Event) -> set[str]:
        settings = _state(context)
        take_name = _current_take_name(settings)
        self.filepath = str(_blend_base_directory() / "runs" / f"{take_name}.msrun.json")
        return ExportHelper.invoke(self, context, event)

    def execute(self, context: bpy.types.Context) -> set[str]:
        settings = _state(context)
        snapshot = SERVICE.snapshot()
        take_name = _current_take_name(settings)
        metadata = {
            "endpoint": snapshot.endpoint,
            "mode": snapshot.mode.value,
            "recording_path": _resolve_recording_path(context, settings),
            "sample_count": len(SERVICE.samples),
        }

        try:
            run = SERVICE.save_run(path=self.filepath, name=take_name, metadata=metadata)
        except Exception as err:
            self.report({"ERROR"}, str(err))
            return {"CANCELLED"}

        if settings.auto_increment_take:
            _increment_take(settings)

        self.report({"INFO"}, f"Saved run '{run.name}' with {len(run.samples)} samples")
        return {"FINISHED"}


class MOTIONSTAGE_OT_load_run(Operator, ImportHelper):
    bl_idname = "motionstage.load_run"
    bl_label = "Load Run"

    filename_ext = ".msrun.json"
    filter_glob: StringProperty(default="*.msrun.json", options={"HIDDEN"})

    def execute(self, context: bpy.types.Context) -> set[str]:
        settings = _state(context)
        try:
            run = SERVICE.load_run(self.filepath)
        except Exception as err:
            self.report({"ERROR"}, str(err))
            return {"CANCELLED"}

        match = _TAKE_PATTERN.match(run.name)
        if match:
            settings.run_name = match.group("base")
            settings.take_number = max(1, int(match.group("take")))
        else:
            settings.run_name = run.name

        applied_keyframes = 0
        if settings.apply_on_load:
            applied_keyframes = _apply_loaded_run_keyframes(settings)

        _sync_mappings(settings)
        _sync_state(settings)
        if settings.apply_on_load:
            self.report({"INFO"}, f"Loaded '{run.name}' and applied {applied_keyframes} keyframes")
        else:
            self.report({"INFO"}, f"Loaded run '{run.name}' with {len(run.samples)} samples")
        return {"FINISHED"}


class MOTIONSTAGE_OT_apply_loaded_run(Operator):
    bl_idname = "motionstage.apply_loaded_run"
    bl_label = "Apply Loaded Run"

    def execute(self, context: bpy.types.Context) -> set[str]:
        settings = _state(context)
        applied_keyframes = _apply_loaded_run_keyframes(settings)
        if not applied_keyframes:
            self.report({"ERROR"}, "No loaded run samples to apply")
            return {"CANCELLED"}

        self.report({"INFO"}, f"Applied {applied_keyframes} keyframes")
        return {"FINISHED"}


class MOTIONSTAGE_OT_toggle_video_streaming(Operator):
    bl_idname = "motionstage.toggle_video_streaming"
    bl_label = "Toggle Video Streaming"

    def execute(self, context: bpy.types.Context) -> set[str]:
        settings = _state(context)
        if SERVICE.video_streaming:
            _stop_video_streaming()
            self.report({"INFO"}, "Video streaming stopped")
        else:
            scene = getattr(context, "scene", None)
            if scene is None:
                self.report({"ERROR"}, "No active scene")
                return {"CANCELLED"}

            requested_source = _raw_enum_value(settings, "video_source_object", "__active__")
            source_camera = _resolve_video_source_camera(scene, requested_source)
            if source_camera is None:
                self.report(
                    {"ERROR"},
                    "No source camera is available (select a camera or set an active scene camera)",
                )
                return {"CANCELLED"}

            width, height = _effective_stream_dimensions(scene)
            fps = _effective_stream_fps(scene)
            source_object_name = source_camera.name
            settings.video_source_object = (
                "__active__" if requested_source in {"", "__active__", "__none__"} else source_object_name
            )
            try:
                SERVICE.start_video_streaming(
                    width,
                    height,
                    fps,
                    source_object_name=source_object_name,
                )
                _start_video_draw_handler(context)
                self.report(
                    {"INFO"},
                    f"Video streaming from '{source_object_name}': {width}x{height} @ {fps}fps",
                )
            except Exception as err:
                self.report({"ERROR"}, f"Failed to start video streaming: {err}")
                return {"CANCELLED"}
        return {"FINISHED"}


# --- Video capture draw handler ---

_video_draw_handle = None
_video_frame_interval_ns: int = 0
_video_last_frame_ns: int = 0
_video_consecutive_failures: int = 0
_VIDEO_MAX_CONSECUTIVE_FAILURES = 10


def _deferred_stop_video_streaming() -> None:
    """Tear streaming down from a timer, never from inside the draw handler.

    Freeing GPU resources / removing the draw handler from within the draw
    callback itself is unsafe; defer it to the next main-loop tick.
    """
    try:
        _stop_video_streaming()
    except Exception:
        LOGGER.exception("Deferred video streaming teardown failed")
    return None


def _video_draw_callback() -> None:
    """Draw handler that captures and pushes video frames at the configured fps."""
    global _video_last_frame_ns, _video_consecutive_failures

    if not SERVICE.video_streaming:
        return

    now = time.time_ns()
    if _video_frame_interval_ns > 0 and (now - _video_last_frame_ns) < _video_frame_interval_ns:
        return
    _video_last_frame_ns = now

    # An exception must never escape a POST_PIXEL draw handler — it corrupts
    # Blender's draw state. Capture/encode/push errors are contained here, and
    # streaming self-disables (via a deferred timer) after repeated failures
    # rather than spamming a broken viewport forever.
    try:
        SERVICE.push_captured_frame(bpy.context)
    except Exception:
        _video_consecutive_failures += 1
        LOGGER.exception(
            "Video frame capture/push failed (%d/%d consecutive)",
            _video_consecutive_failures,
            _VIDEO_MAX_CONSECUTIVE_FAILURES,
        )
        if _video_consecutive_failures >= _VIDEO_MAX_CONSECUTIVE_FAILURES and not bpy.app.timers.is_registered(
            _deferred_stop_video_streaming
        ):
            LOGGER.error(
                "Disabling video streaming after %d consecutive capture failures",
                _video_consecutive_failures,
            )
            bpy.app.timers.register(_deferred_stop_video_streaming)
        return

    _video_consecutive_failures = 0


def _start_video_draw_handler(context: bpy.types.Context) -> None:
    global _video_draw_handle, _video_frame_interval_ns, _video_last_frame_ns
    global _video_consecutive_failures

    if _video_draw_handle is not None:
        return

    fps = SERVICE._video_fps or 24
    _video_frame_interval_ns = int(1_000_000_000 / fps)
    _video_last_frame_ns = 0
    _video_consecutive_failures = 0

    _video_draw_handle = bpy.types.SpaceView3D.draw_handler_add(
        _video_draw_callback, (), "WINDOW", "POST_PIXEL"
    )
    LOGGER.info("Video draw handler registered")


def _stop_video_streaming() -> None:
    global _video_draw_handle

    # Remove the draw handler FIRST so no further redraw can fire capture, then
    # free GPU resources. Both run on the main thread, so this ordering makes
    # the no-use-after-free guarantee self-evident.
    if _video_draw_handle is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_video_draw_handle, "WINDOW")
        _video_draw_handle = None
        LOGGER.info("Video draw handler removed")
    SERVICE.stop_video_streaming()


class MOTIONSTAGE_PT_panel(Panel):
    bl_label = "MotionStage"
    bl_idname = "MOTIONSTAGE_PT_panel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "MotionStage"

    @classmethod
    def poll(cls, context: bpy.types.Context) -> bool:
        return _state_or_none(context) is not None

    def draw(self, context: bpy.types.Context) -> None:
        settings = _state_or_none(context)
        if settings is None:
            self.layout.label(text="MotionStage state is unavailable", icon="ERROR")
            return
        try:
            _draw_main_header(self.layout, context, settings, SERVICE.snapshot())
        except Exception as err:
            self.layout.label(text=f"Panel error: {err}", icon="ERROR")


class MOTIONSTAGE_PT_scene_panel(Panel):
    bl_label = "MotionStage"
    bl_idname = "MOTIONSTAGE_PT_scene_panel"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "scene"

    @classmethod
    def poll(cls, context: bpy.types.Context) -> bool:
        return _state_or_none(context) is not None

    def draw(self, context: bpy.types.Context) -> None:
        settings = _state_or_none(context)
        if settings is None:
            self.layout.label(text="MotionStage state is unavailable", icon="ERROR")
            return
        try:
            _draw_main_header(self.layout, context, settings, SERVICE.snapshot())
        except Exception as err:
            self.layout.label(text=f"Panel error: {err}", icon="ERROR")


def _draw_main_header(
    layout: bpy.types.UILayout,
    context: bpy.types.Context,
    settings: MotionStageAddonState,
    snapshot: ServiceSnapshot,
) -> None:
    """Launcher panel. The operator surface (mode, mappings, baseline, recording,
    takes, settings) now lives in the server-served Companion UI; the addon is the
    DccAdapter (scene sync + apply + capture) plus this runtime launcher.

    Draw code must stay cheap — it runs on every redraw. State-change logging
    happens in the live-update timer, never here."""
    col = layout.column(align=True)
    col.scale_y = 1.3
    col.operator(
        "motionstage.toggle_runtime",
        text="Stop Runtime" if snapshot.is_connected else "Start Runtime",
        icon="CANCEL" if snapshot.is_connected else "PLAY",
        depress=snapshot.is_connected,
    )

    ui_row = layout.row(align=True)
    ui_row.scale_y = 1.3
    ui_row.enabled = snapshot.is_connected
    ui_row.operator("motionstage.open_companion_ui", text="Open Companion UI", icon="WINDOW")

    box = layout.box()
    grid = box.column(align=True)
    status_icon = "LINKED" if snapshot.is_connected else "UNLINKED"
    grid.label(
        text=f"Runtime: {'Running' if snapshot.is_connected else 'Stopped'}",
        icon=status_icon,
    )
    if snapshot.is_connected:
        grid.label(text=f"Endpoint: {snapshot.endpoint or 'n/a'}")
        grid.label(text=f"Data Flow: {snapshot.data_flow} · Recording: {snapshot.recording_state}")
        if snapshot.recording_state == "playback":
            grid.label(text=snapshot.recording_status or "Playback", icon="PLAY")
        grid.label(text=f"Clients: {len(SERVICE.client_items())}")
        grid.label(text=f"Mappings: {snapshot.mapping_count}")

    _draw_refresh_health_warning(layout, snapshot)
    _draw_video_capture_warning(layout, snapshot)

    note = layout.column(align=True)
    note.scale_y = 0.85
    note.label(text="Controls moved to the Companion UI:", icon="INFO")
    note.label(text="mode · recording · mappings · baseline · takes")


def _draw_refresh_health_warning(
    layout: bpy.types.UILayout,
    snapshot: ServiceSnapshot,
) -> None:
    """Warning row when no server activity (events or metrics polls) lands."""
    warning = refresh_health_warning(
        is_connected=snapshot.is_connected,
        last_event_time=snapshot.last_event_time,
        last_metrics_refresh=snapshot.last_metrics_refresh,
        last_metrics_error=snapshot.last_metrics_error,
        now_monotonic=time.monotonic(),
        connected_since=snapshot.connected_since,
        pump_alive=snapshot.pump_alive,
    )
    if warning is None:
        return
    warn_row = layout.row()
    warn_row.alert = True
    warn_row.label(text=warning, icon="ERROR")


def _draw_video_capture_warning(
    layout: bpy.types.UILayout,
    snapshot: ServiceSnapshot,
) -> None:
    """Warning row for the no-VIEW_3D-viewport video-capture blind spot.

    Drawn from ``_draw_main_header``, which is shared by BOTH
    ``MOTIONSTAGE_PT_panel`` (the VIEW_3D N-panel) and
    ``MOTIONSTAGE_PT_scene_panel`` (the Properties-editor Scene panel) — the
    two panel classes actually registered in ``_CLASSES`` (the per-section
    sub-panels below, including the Video Streaming one that used to carry
    this same warning, are defined but never registered; see the comment
    above ``_CLASSES``). The scenario this warning reports is exactly "zero
    VIEW_3D areas are visible anywhere", so a copy that only lived in a
    VIEW_3D-space panel could never be seen by the user it is meant to
    inform. The Properties editor has no such requirement, so surfacing it
    here as well keeps it visible regardless of viewport state.
    """
    if not snapshot.video_capture_warning:
        return
    warn_row = layout.row()
    warn_row.alert = True
    warn_row.label(text=snapshot.video_capture_warning, icon="ERROR")


def _draw_status(
    layout: bpy.types.UILayout,
    _context: bpy.types.Context,
    _settings: MotionStageAddonState,
    snapshot: ServiceSnapshot,
) -> None:
    col = layout.column(align=True)
    status_icon = "LINKED" if snapshot.is_connected else "UNLINKED"
    col.label(text=f"Status: {'Connected' if snapshot.is_connected else 'Disconnected'}", icon=status_icon)
    _draw_refresh_health_warning(col, snapshot)
    col.label(text=f"Endpoint: {snapshot.endpoint or 'n/a'}")
    col.label(text=f"Data Flow: {snapshot.data_flow} · Recording: {snapshot.recording_state}")
    col.separator()
    col.label(text=f"Mappings: {snapshot.mapping_count}")
    col.label(text=f"Samples: {snapshot.sample_count}")
    col.label(text=f"Loaded Run: {snapshot.loaded_run_name or 'none'}")
    col.label(text=f"Clients: {len(SERVICE.client_items())}")
    col.label(text=f"Attributes: {len(SERVICE.source_output_items())}")
    col.separator()
    ui_row = col.row(align=True)
    ui_row.enabled = snapshot.is_connected
    ui_row.operator("motionstage.open_companion_ui", icon="WORLD")


def _draw_mode_and_recording(
    layout: bpy.types.UILayout,
    context: bpy.types.Context,
    settings: MotionStageAddonState,
    snapshot: ServiceSnapshot,
) -> None:
    """Two-axis mode controls: a Data Flow toggle (idle <-> live) and a Record
    toggle that requires live data flow (disabled — not auto-enabled — while
    idle), plus a read-only Playback indicator."""
    layout.enabled = snapshot.is_connected
    take_name = _current_take_name(settings)
    data_flow_live = snapshot.data_flow == "live"
    is_recording = snapshot.recording_state == "recording"
    is_playback = snapshot.recording_state == "playback"

    flow_row = layout.row(align=True)
    flow_row.alert = data_flow_live
    flow_row.operator(
        "motionstage.toggle_data_flow",
        text="Data Flow: Live" if data_flow_live else "Data Flow: Idle",
        icon="PAUSE" if data_flow_live else "PLAY",
        depress=data_flow_live,
    )

    layout.prop(settings, "recording_path_mode")
    if settings.recording_path_mode == "CUSTOM":
        layout.prop(settings, "recording_path")
    else:
        layout.label(text=f"Auto Path: {_default_recording_path(context, settings)}")

    layout.separator()
    layout.prop(settings, "run_name")
    take_row = layout.row(align=True)
    take_row.prop(settings, "take_number")
    take_row.prop(settings, "auto_increment_take")
    layout.label(text=f"Take: {take_name}")

    record_row = layout.row(align=True)
    # Recording requires live data flow; disable rather than auto-enable.
    record_row.enabled = data_flow_live and not is_playback
    record_row.alert = is_recording
    record_row.operator(
        "motionstage.toggle_recording",
        text="Stop Recording" if is_recording else f"Record ({take_name})",
        icon="SNAP_FACE" if is_recording else "REC",
        depress=is_recording,
    )
    if not data_flow_live:
        layout.label(text="Set Data Flow to Live to enable recording", icon="INFO")

    if is_playback:
        playback_row = layout.row()
        playback_row.label(text=snapshot.recording_status or "Playback", icon="PLAY")

    layout.label(
        text=f"Data Flow: {snapshot.data_flow} · Recording: {snapshot.recording_state}"
    )


def _draw_mappings(
    layout: bpy.types.UILayout,
    context: bpy.types.Context,
    settings: MotionStageAddonState,
    _snapshot: ServiceSnapshot,
) -> None:
    scene = getattr(context, "scene", None)

    layout.prop(settings, "mapping_source_mode")
    layout.operator("motionstage.refresh_sources", icon="FILE_REFRESH")

    if settings.mapping_source_mode == "ADVERTISED":
        layout.prop(settings, "mapping_source_client")
        layout.prop(settings, "mapping_source_output_advertised")
        if not _available_source_output_ids(settings):
            layout.label(text="No attributes advertised; switch to Manual", icon="INFO")
    else:
        layout.prop(settings, "mapping_source_output_manual")

    if scene is not None:
        layout.prop_search(settings, "mapping_target_object", scene, "objects", text="Target Object")
    else:
        layout.prop(settings, "mapping_target_object")
    layout.prop(settings, "mapping_target_attribute_mode")
    if settings.mapping_target_attribute_mode == "SELECT":
        layout.prop(settings, "mapping_target_attribute_enum")
    else:
        layout.prop(settings, "mapping_target_attribute_manual")
    layout.prop(settings, "mapping_component_mask")

    layout.prop(settings, "position_routing")

    default_row = layout.row(align=True)
    default_row.enabled = _snapshot.is_connected
    default_row.operator(
        "motionstage.add_default_mappings",
        text="Add Default Mappings (Selected)",
        icon="PRESET",
    )

    action_row = layout.row(align=True)
    action_row.operator("motionstage.mapping_add", icon="ADD")
    action_row.operator("motionstage.mapping_add_all_scene_objects", icon="DUPLICATE")
    action_row.operator("motionstage.mapping_remove", icon="REMOVE")

    source_action_row = layout.row(align=True)
    source_action_row.operator("motionstage.mapping_assign_source", icon="LINKED")
    source_action_row.operator("motionstage.mapping_clear_source", icon="UNLINKED")

    # The mapping UIList (MOTIONSTAGE_UL_mappings) was removed with the
    # unregistered legacy panels; the mapping list now lives in the Companion UI.
    for mapping in settings.mappings:
        source_label = _display_source_output(mapping.source_output) or "(unassigned)"
        target_label = mapping.target_object_name or mapping.target_object_id
        layout.label(text=f"{source_label} → {target_label}.{mapping.target_attribute}")


def _draw_baseline(
    layout: bpy.types.UILayout,
    context: bpy.types.Context,
    settings: MotionStageAddonState,
    snapshot: ServiceSnapshot,
) -> None:
    layout.enabled = snapshot.is_connected
    scene = getattr(context, "scene", None)

    baseline_actions = layout.row(align=True)
    baseline_actions.operator("motionstage.reset_scene_baseline", icon="LOOP_BACK")
    baseline_actions.operator("motionstage.commit_scene_baseline", icon="CHECKMARK")

    if scene is not None:
        layout.prop_search(settings, "mapping_target_object", scene, "objects", text="Baseline Object")
    else:
        layout.prop(settings, "mapping_target_object", text="Baseline Object")
    layout.operator("motionstage.commit_object_baseline", icon="OBJECT_DATA")

    if not snapshot.is_connected:
        layout.label(text="Connect runtime to use baseline actions", icon="INFO")


def _draw_runs(
    layout: bpy.types.UILayout,
    _context: bpy.types.Context,
    settings: MotionStageAddonState,
    _snapshot: ServiceSnapshot,
) -> None:
    run_actions = layout.row(align=True)
    run_actions.operator("motionstage.save_run", icon="FILE_TICK")
    run_actions.operator("motionstage.load_run", icon="FILE_FOLDER")

    layout.prop(settings, "apply_on_load")

    playback = layout.column(align=True)
    playback.prop(settings, "playback_fps")
    playback.prop(settings, "playback_start_frame")

    layout.operator("motionstage.apply_loaded_run", icon="ANIM")
    layout.operator("motionstage.clear_samples", icon="TRASH")


def _draw_settings(
    layout: bpy.types.UILayout,
    _context: bpy.types.Context,
    settings: MotionStageAddonState,
    _snapshot: ServiceSnapshot,
) -> None:
    layout.prop(settings, "sdk_path")
    layout.prop(settings, "server_name")
    layout.prop(settings, "scene_name")


def _draw_video(
    layout: bpy.types.UILayout,
    context: bpy.types.Context,
    settings: MotionStageAddonState,
    snapshot: ServiceSnapshot,
) -> None:
    layout.enabled = snapshot.is_connected

    row = layout.row(align=True)
    row.alert = snapshot.video_streaming
    row.operator(
        "motionstage.toggle_video_streaming",
        text="Stop Stream" if snapshot.video_streaming else "Start Stream",
        icon="CANCEL" if snapshot.video_streaming else "CAMERA_DATA",
    )

    col = layout.column(align=True)
    col.enabled = not snapshot.video_streaming
    col.prop(settings, "video_source_object", text="Source Camera")
    if context.scene is not None:
        selected_source = _raw_enum_value(settings, "video_source_object", "__active__")
        resolved_source = _resolve_video_source_camera(context.scene, selected_source)
        source_name = resolved_source.name if resolved_source is not None else "None"
        col.label(text=f"Active Source: {source_name}")
        width, height = _effective_stream_dimensions(context.scene)
        fps = _effective_stream_fps(context.scene)
        col.label(text=f"Render Stream: {width}x{height} @ {fps}fps")

    if snapshot.video_status == "streaming":
        layout.label(text="Status: Streaming", icon="LINKED")
    elif snapshot.video_status == "configured":
        layout.label(text="Status: Configured", icon="INFO")
    else:
        layout.label(text="Status: Unavailable", icon="UNLINKED")

    if snapshot.video_streaming:
        layout.label(text=f"Viewers: {snapshot.video_peer_count}", icon="LINKED")
        if snapshot.video_last_frame_age_ms is not None:
            layout.label(text=f"Last Frame: {snapshot.video_last_frame_age_ms} ms ago")

    if snapshot.video_capture_warning:
        warning_box = layout.box()
        warning_col = warning_box.column(align=True)
        warning_col.label(text="No video frames are being captured:", icon="ERROR")
        warning_col.label(text=snapshot.video_capture_warning)


# ---------------------------------------------------------------------------
# Sub-panel factory
# ---------------------------------------------------------------------------

def _make_subpanel(
    idname: str,
    label: str,
    parent_id: str,
    space_type: str,
    region_type: str,
    draw_fn,
    *,
    default_closed: bool = False,
    bl_context: str = "",
    bl_category: str = "",
):
    options = {"DEFAULT_CLOSED"} if default_closed else set()

    attrs: dict[str, Any] = {
        "bl_label": label,
        "bl_idname": idname,
        "bl_space_type": space_type,
        "bl_region_type": region_type,
        "bl_parent_id": parent_id,
        "bl_options": options,
    }
    if bl_context:
        attrs["bl_context"] = bl_context
    if bl_category:
        attrs["bl_category"] = bl_category

    def poll(cls, context):
        return _state_or_none(context) is not None

    def draw(self, context):
        settings = _state_or_none(context)
        if settings is None:
            self.layout.label(text="MotionStage state is unavailable", icon="ERROR")
            return
        try:
            draw_fn(self.layout, context, settings, SERVICE.snapshot())
        except Exception as err:
            self.layout.label(text=f"Panel error: {err}", icon="ERROR")

    attrs["poll"] = classmethod(poll)
    attrs["draw"] = draw

    return type(idname, (Panel,), attrs)


# ---------------------------------------------------------------------------
# Sub-panel definitions (VIEW_3D)
# ---------------------------------------------------------------------------

MOTIONSTAGE_PT_status = _make_subpanel(
    "MOTIONSTAGE_PT_status", "Status",
    "MOTIONSTAGE_PT_panel", "VIEW_3D", "UI", _draw_status,
    bl_category="MotionStage",
)
MOTIONSTAGE_PT_mode = _make_subpanel(
    "MOTIONSTAGE_PT_mode", "Mode & Recording",
    "MOTIONSTAGE_PT_panel", "VIEW_3D", "UI", _draw_mode_and_recording,
    bl_category="MotionStage",
)
MOTIONSTAGE_PT_mappings = _make_subpanel(
    "MOTIONSTAGE_PT_mappings", "Mappings",
    "MOTIONSTAGE_PT_panel", "VIEW_3D", "UI", _draw_mappings,
    bl_category="MotionStage",
)
MOTIONSTAGE_PT_baseline = _make_subpanel(
    "MOTIONSTAGE_PT_baseline", "Baseline",
    "MOTIONSTAGE_PT_panel", "VIEW_3D", "UI", _draw_baseline,
    default_closed=True, bl_category="MotionStage",
)
MOTIONSTAGE_PT_runs = _make_subpanel(
    "MOTIONSTAGE_PT_runs", "Runs",
    "MOTIONSTAGE_PT_panel", "VIEW_3D", "UI", _draw_runs,
    default_closed=True, bl_category="MotionStage",
)
MOTIONSTAGE_PT_settings = _make_subpanel(
    "MOTIONSTAGE_PT_settings", "Settings",
    "MOTIONSTAGE_PT_panel", "VIEW_3D", "UI", _draw_settings,
    default_closed=True, bl_category="MotionStage",
)
MOTIONSTAGE_PT_video = _make_subpanel(
    "MOTIONSTAGE_PT_video", "Video Streaming",
    "MOTIONSTAGE_PT_panel", "VIEW_3D", "UI", _draw_video,
    default_closed=True, bl_category="MotionStage",
)


def _draw_details(
    layout: bpy.types.UILayout,
    _context: bpy.types.Context,
    _settings: MotionStageAddonState,
    _snapshot: ServiceSnapshot,
) -> None:
    col = layout.column(align=True)
    col.label(text=f"Build: {_ADDON_HASH}")


MOTIONSTAGE_PT_details = _make_subpanel(
    "MOTIONSTAGE_PT_details", "Details",
    "MOTIONSTAGE_PT_panel", "VIEW_3D", "UI", _draw_details,
    default_closed=True, bl_category="MotionStage",
)

# ---------------------------------------------------------------------------
# Sub-panel definitions (Properties > Scene)
# ---------------------------------------------------------------------------

MOTIONSTAGE_PT_status_scene = _make_subpanel(
    "MOTIONSTAGE_PT_status_scene", "Status",
    "MOTIONSTAGE_PT_scene_panel", "PROPERTIES", "WINDOW", _draw_status,
    bl_context="scene",
)
MOTIONSTAGE_PT_mode_scene = _make_subpanel(
    "MOTIONSTAGE_PT_mode_scene", "Mode & Recording",
    "MOTIONSTAGE_PT_scene_panel", "PROPERTIES", "WINDOW", _draw_mode_and_recording,
    bl_context="scene",
)
MOTIONSTAGE_PT_mappings_scene = _make_subpanel(
    "MOTIONSTAGE_PT_mappings_scene", "Mappings",
    "MOTIONSTAGE_PT_scene_panel", "PROPERTIES", "WINDOW", _draw_mappings,
    bl_context="scene",
)
MOTIONSTAGE_PT_baseline_scene = _make_subpanel(
    "MOTIONSTAGE_PT_baseline_scene", "Baseline",
    "MOTIONSTAGE_PT_scene_panel", "PROPERTIES", "WINDOW", _draw_baseline,
    default_closed=True, bl_context="scene",
)
MOTIONSTAGE_PT_runs_scene = _make_subpanel(
    "MOTIONSTAGE_PT_runs_scene", "Runs",
    "MOTIONSTAGE_PT_scene_panel", "PROPERTIES", "WINDOW", _draw_runs,
    default_closed=True, bl_context="scene",
)
MOTIONSTAGE_PT_settings_scene = _make_subpanel(
    "MOTIONSTAGE_PT_settings_scene", "Settings",
    "MOTIONSTAGE_PT_scene_panel", "PROPERTIES", "WINDOW", _draw_settings,
    default_closed=True, bl_context="scene",
)
MOTIONSTAGE_PT_video_scene = _make_subpanel(
    "MOTIONSTAGE_PT_video_scene", "Video Streaming",
    "MOTIONSTAGE_PT_scene_panel", "PROPERTIES", "WINDOW", _draw_video,
    default_closed=True, bl_context="scene",
)
MOTIONSTAGE_PT_details_scene = _make_subpanel(
    "MOTIONSTAGE_PT_details_scene", "Details",
    "MOTIONSTAGE_PT_scene_panel", "PROPERTIES", "WINDOW", _draw_details,
    default_closed=True, bl_context="scene",
)


# The companion UI (served from the runtime) is now the operator surface. The addon
# registers only the runtime launcher + the property types + the DccAdapter glue.
# The mode/mapping/baseline/recording/runs/video operators and their sub-panels are
# intentionally no longer registered — their classes remain defined as a fallback but
# are not exposed in Blender's UI. Nothing calls them via bpy.ops.
_CLASSES = [
    MotionStageMappingItem,  # CollectionProperty item type used by MotionStageAddonState
    MotionStageAddonState,
    MOTIONSTAGE_OT_toggle_runtime,
    MOTIONSTAGE_OT_resync_scene,  # manual fallback; resync is also bridged from the UI
    MOTIONSTAGE_OT_open_companion_ui,
    MOTIONSTAGE_PT_panel,
    MOTIONSTAGE_PT_scene_panel,
]


def register() -> None:
    global _LAST_SOURCE_CATALOG_REVISION
    _configure_python_logging()
    for cls in _CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Scene.motionstage_state = PointerProperty(type=MotionStageAddonState)
    _LAST_SOURCE_CATALOG_REVISION = SERVICE.source_catalog_revision()

    if _load_post_rehydrate_mappings not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_load_post_rehydrate_mappings)
    if _undo_post_resync_mappings not in bpy.app.handlers.undo_post:
        bpy.app.handlers.undo_post.append(_undo_post_resync_mappings)
    # Redo replays the CollectionProperty just like undo rewinds it; without
    # this, redo desyncs SERVICE.mappings from the persisted rows.
    if _undo_post_resync_mappings not in bpy.app.handlers.redo_post:
        bpy.app.handlers.redo_post.append(_undo_post_resync_mappings)

    if not bpy.app.timers.is_registered(_live_update_timer):
        bpy.app.timers.register(_live_update_timer, persistent=True)


def unregister() -> None:
    _stop_video_streaming()

    if bpy.app.timers.is_registered(_live_update_timer):
        bpy.app.timers.unregister(_live_update_timer)

    if _load_post_rehydrate_mappings in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_load_post_rehydrate_mappings)
    if _undo_post_resync_mappings in bpy.app.handlers.undo_post:
        bpy.app.handlers.undo_post.remove(_undo_post_resync_mappings)
    if _undo_post_resync_mappings in bpy.app.handlers.redo_post:
        bpy.app.handlers.redo_post.remove(_undo_post_resync_mappings)

    if hasattr(bpy.types.Scene, "motionstage_state"):
        del bpy.types.Scene.motionstage_state

    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)

    SERVICE.stop()
