import math

import pytest

from motionstage_blender.calibration import (
    IDENTITY_QUAT_WXYZ,
    POSITION_REANCHOR_DISTANCE_M,
    ROTATION_REANCHOR_ANGLE_RAD,
    apply_live_position_camera_relative,
    apply_live_rotation,
    device_delta_to_local,
    quat_angle,
    quat_conjugate,
    quat_multiply,
    quat_normalize,
    quat_rotate_vector,
    quat_wxyz_to_xyzw,
    quat_xyzw_to_wxyz,
)


def _axis_angle_wxyz(axis, angle_rad):
    """Unit quaternion (w, x, y, z) for a rotation of angle_rad about a unit axis."""
    half = angle_rad / 2.0
    sin_half = math.sin(half)
    return (
        math.cos(half),
        axis[0] * sin_half,
        axis[1] * sin_half,
        axis[2] * sin_half,
    )


def _wxyz_as_xyzw(wxyz):
    return [wxyz[1], wxyz[2], wxyz[3], wxyz[0]]


def _assert_close(actual, expected, tol=1e-9):
    assert len(actual) == len(expected)
    for a, e in zip(actual, expected):
        assert a == pytest.approx(e, abs=tol)


# --- quaternion helpers -------------------------------------------------------


def test_quat_conversion_roundtrip():
    assert quat_xyzw_to_wxyz([1.0, 2.0, 3.0, 4.0]) == (4.0, 1.0, 2.0, 3.0)
    assert quat_wxyz_to_xyzw([4.0, 1.0, 2.0, 3.0]) == (1.0, 2.0, 3.0, 4.0)
    assert quat_wxyz_to_xyzw(quat_xyzw_to_wxyz([0.1, 0.2, 0.3, 0.4])) == (0.1, 0.2, 0.3, 0.4)


def test_quat_normalize_produces_unit_quaternion():
    normalized = quat_normalize((2.0, 0.0, 0.0, 0.0))
    assert normalized == (1.0, 0.0, 0.0, 0.0)

    normalized = quat_normalize((1.0, 2.0, 3.0, 4.0))
    norm = math.sqrt(sum(component**2 for component in normalized))
    assert norm == pytest.approx(1.0)
    # Direction preserved: components stay proportional to the input.
    scale = math.sqrt(1.0 + 4.0 + 9.0 + 16.0)
    _assert_close(normalized, (1.0 / scale, 2.0 / scale, 3.0 / scale, 4.0 / scale))


def test_quat_normalize_degenerate_zero_returns_identity():
    assert quat_normalize((0.0, 0.0, 0.0, 0.0)) == IDENTITY_QUAT_WXYZ


def test_quat_multiply_hand_computed():
    # Rx(90deg) * Rz(90deg): (s, s, 0, 0) * (s, 0, 0, s) with s = sqrt(2)/2.
    # Expanding the Hamilton product by hand gives (0.5, 0.5, -0.5, 0.5).
    rx90 = _axis_angle_wxyz((1.0, 0.0, 0.0), math.pi / 2)
    rz90 = _axis_angle_wxyz((0.0, 0.0, 1.0), math.pi / 2)
    _assert_close(quat_multiply(rx90, rz90), (0.5, 0.5, -0.5, 0.5))


def test_quat_multiply_identity_and_conjugate_inverse():
    quat = quat_normalize((0.9, 0.1, -0.3, 0.2))
    _assert_close(quat_multiply(IDENTITY_QUAT_WXYZ, quat), quat)
    _assert_close(quat_multiply(quat, quat_conjugate(quat)), IDENTITY_QUAT_WXYZ)


def test_quat_rotate_vector_z90():
    rz90 = _axis_angle_wxyz((0.0, 0.0, 1.0), math.pi / 2)
    _assert_close(quat_rotate_vector(rz90, (1.0, 0.0, 0.0)), (0.0, 1.0, 0.0))
    _assert_close(quat_rotate_vector(rz90, (0.0, 1.0, 0.0)), (-1.0, 0.0, 0.0))
    _assert_close(quat_rotate_vector(rz90, (0.0, 0.0, 1.0)), (0.0, 0.0, 1.0))


def test_quat_angle_matches_mathutils_double_cover():
    assert quat_angle(IDENTITY_QUAT_WXYZ) == pytest.approx(0.0)
    assert quat_angle(_axis_angle_wxyz((0.0, 0.0, 1.0), 1.5)) == pytest.approx(1.5)
    # mathutils.Quaternion.angle is 2*acos(w): a negative-w representation of
    # a small rotation reports an angle above pi (2*pi - small).
    small = _axis_angle_wxyz((0.0, 0.0, 1.0), 0.5)
    negated = tuple(-component for component in small)
    assert quat_angle(negated) == pytest.approx(2.0 * math.pi - 0.5)


# --- device -> local re-express (Rx(-90): (x, y, z) -> (x, z, -y)) ------------


def test_device_delta_to_local_axis_mapping():
    # Rx(-90deg) matrix is [[1,0,0],[0,0,1],[0,-1,0]], i.e. (x, y, z) -> (x, z, -y).
    # Device +X (right) stays local +X (right).
    assert device_delta_to_local((1.0, 0.0, 0.0)) == (1.0, 0.0, 0.0)
    # Device +Y (forward) maps to local -Z (Blender camera forward).
    assert device_delta_to_local((0.0, 1.0, 0.0)) == (0.0, 0.0, -1.0)
    # Device +Z (up) maps to local +Y (Blender camera up).
    assert device_delta_to_local((0.0, 0.0, 1.0)) == (0.0, 1.0, 0.0)


def test_device_delta_to_local_general_vector():
    assert device_delta_to_local((0.1, 0.2, 0.3)) == (0.1, 0.3, -0.2)


# --- live rotation ------------------------------------------------------------


def test_rotation_first_sample_anchors_and_holds_baseline():
    current = _axis_angle_wxyz((1.0, 0.0, 0.0), 0.4)
    incoming = _axis_angle_wxyz((0.0, 0.0, 1.0), 0.2)
    result = apply_live_rotation(_wxyz_as_xyzw(incoming), None, current)

    assert result.reanchored is False
    # Anchor sample: delta is identity, so the object keeps its current rotation.
    _assert_close(result.applied_wxyz, quat_normalize(current))
    _assert_close(result.calibration.anchor_wxyz, incoming)
    _assert_close(result.calibration.previous_incoming_wxyz, incoming)


def test_rotation_delta_composes_on_baseline():
    baseline = _axis_angle_wxyz((1.0, 0.0, 0.0), 0.4)
    anchor = _axis_angle_wxyz((0.0, 0.0, 1.0), 0.2)
    result = apply_live_rotation(_wxyz_as_xyzw(anchor), None, baseline)

    incoming = _axis_angle_wxyz((0.0, 0.0, 1.0), 0.9)
    result = apply_live_rotation(_wxyz_as_xyzw(incoming), result.calibration, baseline)

    # Device rotated Rz(0.7) past the anchor; applied = baseline * Rz(0.7).
    expected = quat_multiply(baseline, _axis_angle_wxyz((0.0, 0.0, 1.0), 0.7))
    assert result.reanchored is False
    _assert_close(result.applied_wxyz, quat_normalize(expected))


def test_rotation_shortest_path_sign_flip_is_transparent():
    baseline = IDENTITY_QUAT_WXYZ
    anchor = _axis_angle_wxyz((0.0, 0.0, 1.0), 0.1)
    incoming = _axis_angle_wxyz((0.0, 0.0, 1.0), 0.3)
    negated_incoming = tuple(-component for component in incoming)

    plain = apply_live_rotation(_wxyz_as_xyzw(anchor), None, baseline)
    plain = apply_live_rotation(_wxyz_as_xyzw(incoming), plain.calibration, baseline)

    flipped = apply_live_rotation(_wxyz_as_xyzw(anchor), None, baseline)
    flipped = apply_live_rotation(_wxyz_as_xyzw(negated_incoming), flipped.calibration, baseline)

    # q and -q are the same rotation: the sign fix must make both identical.
    _assert_close(flipped.applied_wxyz, plain.applied_wxyz)
    # The stored previous incoming is sign-fixed onto the previous hemisphere.
    _assert_close(flipped.calibration.previous_incoming_wxyz, incoming)


def test_rotation_below_threshold_does_not_reanchor():
    baseline = IDENTITY_QUAT_WXYZ
    result = apply_live_rotation(_wxyz_as_xyzw(IDENTITY_QUAT_WXYZ), None, baseline)
    incoming = _axis_angle_wxyz((0.0, 0.0, 1.0), 2.0)
    result = apply_live_rotation(_wxyz_as_xyzw(incoming), result.calibration, baseline)

    assert result.reanchored is False
    _assert_close(result.applied_wxyz, incoming)


def test_rotation_jump_above_threshold_reanchors():
    baseline = IDENTITY_QUAT_WXYZ
    result = apply_live_rotation(_wxyz_as_xyzw(IDENTITY_QUAT_WXYZ), None, baseline)

    # Device re-zeroed: a single-step jump of 2.5 rad (> 2.2) about Z.
    jump = _axis_angle_wxyz((0.0, 0.0, 1.0), 2.5)
    current_rotation = _axis_angle_wxyz((0.0, 1.0, 0.0), 0.8)
    result = apply_live_rotation(_wxyz_as_xyzw(jump), result.calibration, current_rotation)

    assert result.reanchored is True
    # Re-anchor keeps the object where it is (baseline = current rotation).
    _assert_close(result.applied_wxyz, quat_normalize(current_rotation))
    _assert_close(result.calibration.anchor_wxyz, jump)

    # Subsequent small motion applies relative to the new anchor/baseline.
    incoming = quat_multiply(jump, _axis_angle_wxyz((0.0, 0.0, 1.0), 0.1))
    result = apply_live_rotation(_wxyz_as_xyzw(incoming), result.calibration, current_rotation)
    expected = quat_multiply(current_rotation, _axis_angle_wxyz((0.0, 0.0, 1.0), 0.1))
    assert result.reanchored is False
    _assert_close(result.applied_wxyz, quat_normalize(expected))


def test_rotation_reanchor_threshold_constant():
    assert ROTATION_REANCHOR_ANGLE_RAD == pytest.approx(2.2)


# --- live position (camera-relative, world space) ------------------------------


def test_position_first_sample_anchors_and_holds_location():
    result = apply_live_position_camera_relative(
        (0.5, -0.2, 1.0),
        None,
        current_world_location=(1.0, 2.0, 3.0),
        current_world_rotation_wxyz=IDENTITY_QUAT_WXYZ,
    )
    assert result.reanchored is False
    _assert_close(result.world_location, (1.0, 2.0, 3.0))
    assert result.calibration.anchor_position == (0.5, -0.2, 1.0)
    assert result.calibration.baseline_world_location == (1.0, 2.0, 3.0)


def test_position_delta_composes_identity_orientation():
    result = apply_live_position_camera_relative(
        (0.0, 0.0, 0.0),
        None,
        current_world_location=(1.0, 2.0, 3.0),
        current_world_rotation_wxyz=IDENTITY_QUAT_WXYZ,
    )
    result = apply_live_position_camera_relative(
        (0.1, 0.2, 0.3),
        result.calibration,
        current_world_location=(1.0, 2.0, 3.0),
        current_world_rotation_wxyz=IDENTITY_QUAT_WXYZ,
    )
    # Device delta (0.1, 0.2, 0.3) re-expressed locally is (0.1, 0.3, -0.2);
    # identity orientation leaves it unchanged in world space.
    assert result.reanchored is False
    _assert_close(result.world_location, (1.1, 2.3, 2.8))


def test_position_delta_rotated_by_baseline_orientation():
    rz90 = _axis_angle_wxyz((0.0, 0.0, 1.0), math.pi / 2)
    result = apply_live_position_camera_relative(
        (0.0, 0.0, 0.0),
        None,
        current_world_location=(1.0, 2.0, 3.0),
        current_world_rotation_wxyz=rz90,
    )
    result = apply_live_position_camera_relative(
        (0.1, 0.2, 0.3),
        result.calibration,
        current_world_location=(1.0, 2.0, 3.0),
        current_world_rotation_wxyz=rz90,
    )
    # Local delta (0.1, 0.3, -0.2) rotated by Rz(90): (x, y, z) -> (-y, x, z),
    # i.e. (-0.3, 0.1, -0.2), added to the world baseline (1, 2, 3).
    _assert_close(result.world_location, (0.7, 2.1, 2.8))


def test_position_below_threshold_applies_delta():
    result = apply_live_position_camera_relative(
        (0.0, 0.0, 0.0),
        None,
        current_world_location=(0.0, 0.0, 0.0),
        current_world_rotation_wxyz=IDENTITY_QUAT_WXYZ,
    )
    result = apply_live_position_camera_relative(
        (0.74, 0.0, 0.0),
        result.calibration,
        current_world_location=(0.0, 0.0, 0.0),
        current_world_rotation_wxyz=IDENTITY_QUAT_WXYZ,
    )
    assert result.reanchored is False
    _assert_close(result.world_location, (0.74, 0.0, 0.0))


def test_position_walking_far_in_small_steps_never_reanchors():
    # A performer walking the device 2 m forward in 5 cm steps builds up a
    # cumulative displacement far beyond the 0.75 m threshold, but every
    # single step is tiny: the calibration must follow the walk, not re-anchor.
    result = apply_live_position_camera_relative(
        (0.0, 0.0, 0.0),
        None,
        current_world_location=(0.0, 0.0, 0.0),
        current_world_rotation_wxyz=IDENTITY_QUAT_WXYZ,
    )
    steps = 40
    for index in range(1, steps + 1):
        x = index * 0.05
        result = apply_live_position_camera_relative(
            (x, 0.0, 0.0),
            result.calibration,
            current_world_location=result.world_location,
            current_world_rotation_wxyz=IDENTITY_QUAT_WXYZ,
        )
        assert result.reanchored is False

    # Full 2 m displacement applied (device +X maps straight to local/world +X).
    _assert_close(result.world_location, (2.0, 0.0, 0.0))
    assert result.calibration.anchor_position == (0.0, 0.0, 0.0)
    assert result.calibration.previous_incoming_position == (2.0, 0.0, 0.0)


def test_position_stall_mid_walk_does_not_rebase_baseline():
    # One-frame stall (repeated sample) mid-walk must neither re-anchor nor
    # rebase; the following samples keep composing against the original anchor.
    result = apply_live_position_camera_relative(
        (0.0, 0.0, 0.0),
        None,
        current_world_location=(0.0, 0.0, 0.0),
        current_world_rotation_wxyz=IDENTITY_QUAT_WXYZ,
    )
    for x in (0.3, 0.6, 0.6, 0.9):  # stall at 0.6, then continue
        result = apply_live_position_camera_relative(
            (x, 0.0, 0.0),
            result.calibration,
            current_world_location=result.world_location,
            current_world_rotation_wxyz=IDENTITY_QUAT_WXYZ,
        )
        assert result.reanchored is False
    _assert_close(result.world_location, (0.9, 0.0, 0.0))


def test_position_jump_above_threshold_reanchors():
    result = apply_live_position_camera_relative(
        (0.0, 0.0, 0.0),
        None,
        current_world_location=(0.0, 0.0, 0.0),
        current_world_rotation_wxyz=IDENTITY_QUAT_WXYZ,
    )
    # Device re-zeroed: a 1 m single-step jump (> 0.75 m default threshold).
    # The object had drifted to (5, 6, 7) in world space by then.
    result = apply_live_position_camera_relative(
        (1.0, 0.0, 0.0),
        result.calibration,
        current_world_location=(5.0, 6.0, 7.0),
        current_world_rotation_wxyz=IDENTITY_QUAT_WXYZ,
    )
    assert result.reanchored is True
    # Re-anchor keeps the object where it is instead of snapping.
    _assert_close(result.world_location, (5.0, 6.0, 7.0))
    assert result.calibration.anchor_position == (1.0, 0.0, 0.0)
    assert result.calibration.baseline_world_location == (5.0, 6.0, 7.0)

    # Subsequent small motion applies relative to the new anchor/baseline.
    result = apply_live_position_camera_relative(
        (1.1, 0.0, 0.0),
        result.calibration,
        current_world_location=(5.0, 6.0, 7.0),
        current_world_rotation_wxyz=IDENTITY_QUAT_WXYZ,
    )
    assert result.reanchored is False
    _assert_close(result.world_location, (5.1, 6.0, 7.0))


def test_position_single_step_jump_after_long_walk_reanchors():
    # After walking far from the calibration anchor, a device re-zero shows up
    # as one large single-step jump relative to the PREVIOUS incoming sample
    # (not the anchor) and must still be caught.
    result = apply_live_position_camera_relative(
        (0.0, 0.0, 0.0),
        None,
        current_world_location=(0.0, 0.0, 0.0),
        current_world_rotation_wxyz=IDENTITY_QUAT_WXYZ,
    )
    for x in (0.5, 1.0, 1.5, 2.0):
        result = apply_live_position_camera_relative(
            (x, 0.0, 0.0),
            result.calibration,
            current_world_location=result.world_location,
            current_world_rotation_wxyz=IDENTITY_QUAT_WXYZ,
        )
        assert result.reanchored is False

    # Device re-zeroed back to ~origin: single step of 2 m (> 0.75 m). Note the
    # cumulative displacement from the anchor is 0 here — the old cumulative
    # check would have MISSED this re-zero.
    result = apply_live_position_camera_relative(
        (0.0, 0.0, 0.0),
        result.calibration,
        current_world_location=result.world_location,
        current_world_rotation_wxyz=IDENTITY_QUAT_WXYZ,
    )
    assert result.reanchored is True
    # Re-anchor keeps the object where it is instead of snapping back.
    _assert_close(result.world_location, (2.0, 0.0, 0.0))
    assert result.calibration.anchor_position == (0.0, 0.0, 0.0)


def test_position_custom_reanchor_distance():
    result = apply_live_position_camera_relative(
        (0.0, 0.0, 0.0),
        None,
        current_world_location=(0.0, 0.0, 0.0),
        current_world_rotation_wxyz=IDENTITY_QUAT_WXYZ,
    )
    result = apply_live_position_camera_relative(
        (0.3, 0.0, 0.0),
        result.calibration,
        current_world_location=(0.0, 0.0, 0.0),
        current_world_rotation_wxyz=IDENTITY_QUAT_WXYZ,
        reanchor_distance=0.2,
    )
    assert result.reanchored is True


def test_position_reanchor_threshold_constant():
    assert POSITION_REANCHOR_DISTANCE_M == pytest.approx(0.75)
