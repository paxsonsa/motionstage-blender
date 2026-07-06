"""Pure live-calibration math for MotionStage live pose streaming.

This module is deliberately bpy/mathutils-free so the math can be unit-tested
outside Blender. Quaternions are ``(w, x, y, z)`` tuples, vectors are
``(x, y, z)`` tuples. The bpy-side wrappers in addon.py read state from
Blender objects, call into this module, and write the results back.

Conventions:

- Rotation calibration mirrors the anchor/baseline scheme applied live: the
  first incoming sample becomes the *anchor*, the object's rotation at that
  moment becomes the *baseline*, and every later sample applies the device
  delta (anchor^-1 * incoming) on top of the baseline. Incoming quaternions
  are sign-fixed against the previous incoming sample (q and -q are the same
  rotation) so interpolation/deltas stay on the shortest path, and the
  calibration re-anchors when the device origin is re-zeroed mid-stream
  (detected as a > ``ROTATION_REANCHOR_ANGLE_RAD`` jump).
- Position calibration works entirely in WORLD space: the baseline location
  is the object's world translation at anchor time, and the returned location
  is a world-space target. Converting that world target back to the object's
  (possibly parented) local ``location`` is the bpy wrapper's job.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Sequence


QuaternionWXYZ = tuple[float, float, float, float]
Vector3 = tuple[float, float, float]

IDENTITY_QUAT_WXYZ: QuaternionWXYZ = (1.0, 0.0, 0.0, 0.0)

# Re-anchor when the device rotation jumps more than this in one step
# (upstream origin re-zeroed mid-stream); avoids rotational snaps.
ROTATION_REANCHOR_ANGLE_RAD = 2.2

# Re-anchor when the device position jumps more than this (meters) in one
# step (incoming vs the PREVIOUS incoming sample, mirroring the rotation
# path); a performer walking far from the anchor in small steps never
# triggers it, only a genuine single-step re-zero jump does.
POSITION_REANCHOR_DISTANCE_M = 0.75


@dataclass
class RotationCalibration:
    baseline_wxyz: QuaternionWXYZ
    anchor_wxyz: QuaternionWXYZ
    previous_incoming_wxyz: QuaternionWXYZ


@dataclass
class PositionCalibration:
    baseline_world_location: Vector3
    baseline_quat_wxyz: QuaternionWXYZ
    anchor_position: Vector3
    previous_incoming_position: Vector3


@dataclass(frozen=True)
class RotationResult:
    applied_wxyz: QuaternionWXYZ
    calibration: RotationCalibration
    reanchored: bool


@dataclass(frozen=True)
class PositionResult:
    world_location: Vector3
    calibration: PositionCalibration
    reanchored: bool


def quat_xyzw_to_wxyz(value: Sequence[float]) -> QuaternionWXYZ:
    """MotionStage runtime order [x, y, z, w] -> Blender order (w, x, y, z)."""
    x, y, z, w = (float(part) for part in tuple(value)[:4])
    return (w, x, y, z)


def quat_wxyz_to_xyzw(value: Sequence[float]) -> tuple[float, float, float, float]:
    """Blender order [w, x, y, z] -> MotionStage runtime order (x, y, z, w)."""
    w, x, y, z = (float(part) for part in tuple(value)[:4])
    return (x, y, z, w)


def quat_dot(lhs: QuaternionWXYZ, rhs: QuaternionWXYZ) -> float:
    return lhs[0] * rhs[0] + lhs[1] * rhs[1] + lhs[2] * rhs[2] + lhs[3] * rhs[3]


def quat_normalize(value: QuaternionWXYZ) -> QuaternionWXYZ:
    norm = math.sqrt(quat_dot(value, value))
    if norm <= 1e-12:
        return IDENTITY_QUAT_WXYZ
    return (value[0] / norm, value[1] / norm, value[2] / norm, value[3] / norm)


def quat_conjugate(value: QuaternionWXYZ) -> QuaternionWXYZ:
    return (value[0], -value[1], -value[2], -value[3])


def quat_multiply(lhs: QuaternionWXYZ, rhs: QuaternionWXYZ) -> QuaternionWXYZ:
    lw, lx, ly, lz = lhs
    rw, rx, ry, rz = rhs
    return (
        lw * rw - lx * rx - ly * ry - lz * rz,
        lw * rx + lx * rw + ly * rz - lz * ry,
        lw * ry - lx * rz + ly * rw + lz * rx,
        lw * rz + lx * ry - ly * rx + lz * rw,
    )


def quat_rotate_vector(quat: QuaternionWXYZ, vector: Vector3) -> Vector3:
    """Rotate ``vector`` by the (normalized) quaternion: q * (0, v) * q^-1."""
    unit = quat_normalize(quat)
    pure = (0.0, vector[0], vector[1], vector[2])
    rotated = quat_multiply(quat_multiply(unit, pure), quat_conjugate(unit))
    return (rotated[1], rotated[2], rotated[3])


def quat_angle(value: QuaternionWXYZ) -> float:
    """Rotation angle in radians, matching mathutils.Quaternion.angle.

    Computed as 2*acos(w) on the normalized quaternion, so the range is
    [0, 2*pi]; a negative w yields an angle above pi.
    """
    w = quat_normalize(value)[0]
    return 2.0 * math.acos(max(-1.0, min(1.0, w)))


def device_delta_to_local(delta: Vector3) -> Vector3:
    """Re-express a device displacement in Blender-camera local axes.

    Device axes after the iOS conversion are X=right, Y=forward, Z=up; a
    Blender camera's local axes are X=right, Y=up, -Z=forward. The change of
    basis is a fixed Rx(-90deg): (x, y, z) -> (x, z, -y). Empirically
    confirmed live: without it, forward/back swapped with up/down.
    """
    return (delta[0], delta[2], -delta[1])


def apply_live_rotation(
    incoming_xyzw: Sequence[float],
    calibration: RotationCalibration | None,
    current_rotation_wxyz: QuaternionWXYZ,
    reanchor_angle_rad: float = ROTATION_REANCHOR_ANGLE_RAD,
) -> RotationResult:
    """One live-rotation step: baseline * (anchor^-1 * incoming).

    ``current_rotation_wxyz`` is the object's rotation right now; it becomes
    the baseline when anchoring (first sample) or re-anchoring (jump above
    ``reanchor_angle_rad``, i.e. the device origin was re-zeroed mid-stream).
    """
    incoming_wxyz = quat_xyzw_to_wxyz(incoming_xyzw)
    if calibration is not None and quat_dot(calibration.previous_incoming_wxyz, incoming_wxyz) < 0:
        # q and -q are equivalent; preserve shortest-path continuity.
        incoming_wxyz = (
            -incoming_wxyz[0],
            -incoming_wxyz[1],
            -incoming_wxyz[2],
            -incoming_wxyz[3],
        )

    if calibration is None:
        calibration = RotationCalibration(
            baseline_wxyz=quat_normalize(current_rotation_wxyz),
            anchor_wxyz=incoming_wxyz,
            previous_incoming_wxyz=incoming_wxyz,
        )

    baseline_wxyz = quat_normalize(calibration.baseline_wxyz)
    anchor_wxyz = quat_normalize(calibration.anchor_wxyz)
    incoming_unit = quat_normalize(incoming_wxyz)
    delta = quat_multiply(quat_conjugate(anchor_wxyz), incoming_unit)

    reanchored = False
    if abs(quat_angle(delta)) > reanchor_angle_rad:
        # Re-anchor when upstream origin is re-zeroed mid-stream to avoid rotational snaps.
        baseline_wxyz = quat_normalize(current_rotation_wxyz)
        calibration = RotationCalibration(
            baseline_wxyz=baseline_wxyz,
            anchor_wxyz=incoming_wxyz,
            previous_incoming_wxyz=incoming_wxyz,
        )
        delta = IDENTITY_QUAT_WXYZ
        reanchored = True

    applied_wxyz = quat_normalize(quat_multiply(baseline_wxyz, delta))
    calibration.previous_incoming_wxyz = incoming_wxyz
    return RotationResult(
        applied_wxyz=applied_wxyz,
        calibration=calibration,
        reanchored=reanchored,
    )


def apply_live_position_camera_relative(
    incoming_device_xyz: Sequence[float],
    calibration: PositionCalibration | None,
    current_world_location: Vector3,
    current_world_rotation_wxyz: QuaternionWXYZ,
    reanchor_distance: float = POSITION_REANCHOR_DISTANCE_M,
) -> PositionResult:
    """One camera-relative live-position step, entirely in world space.

    The device displacement since the anchor is re-expressed into the
    object's local axes (see ``device_delta_to_local``), rotated into world
    by the baseline world orientation, and added to the baseline world
    location. ``current_world_location`` / ``current_world_rotation_wxyz``
    describe the object right now and become the baseline when anchoring
    (first sample) or re-anchoring (a SINGLE-STEP jump — incoming vs the
    previous incoming sample — above ``reanchor_distance``, i.e. the device
    position was re-zeroed). Cumulative displacement from the anchor is
    deliberately not checked: a performer legitimately walking the device far
    from where it was calibrated must never trigger a re-anchor.
    """
    incoming = (
        float(incoming_device_xyz[0]),
        float(incoming_device_xyz[1]),
        float(incoming_device_xyz[2]),
    )
    if calibration is None:
        calibration = PositionCalibration(
            baseline_world_location=tuple(float(part) for part in current_world_location),
            baseline_quat_wxyz=quat_normalize(current_world_rotation_wxyz),
            anchor_position=incoming,
            previous_incoming_position=incoming,
        )

    step = (
        incoming[0] - calibration.previous_incoming_position[0],
        incoming[1] - calibration.previous_incoming_position[1],
        incoming[2] - calibration.previous_incoming_position[2],
    )

    reanchored = False
    if math.sqrt(step[0] ** 2 + step[1] ** 2 + step[2] ** 2) > reanchor_distance:
        # Mirror the rotation path: a single-step translation jump this large
        # means the device re-zeroed mid-stream; re-anchor instead of snapping.
        calibration = PositionCalibration(
            baseline_world_location=tuple(float(part) for part in current_world_location),
            baseline_quat_wxyz=quat_normalize(current_world_rotation_wxyz),
            anchor_position=incoming,
            previous_incoming_position=incoming,
        )
        reanchored = True

    delta = (
        incoming[0] - calibration.anchor_position[0],
        incoming[1] - calibration.anchor_position[1],
        incoming[2] - calibration.anchor_position[2],
    )
    calibration.previous_incoming_position = incoming

    local_delta = device_delta_to_local(delta)
    world_delta = quat_rotate_vector(calibration.baseline_quat_wxyz, local_delta)
    world_location = (
        calibration.baseline_world_location[0] + world_delta[0],
        calibration.baseline_world_location[1] + world_delta[1],
        calibration.baseline_world_location[2] + world_delta[2],
    )
    return PositionResult(
        world_location=world_location,
        calibration=calibration,
        reanchored=reanchored,
    )
