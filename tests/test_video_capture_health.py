from __future__ import annotations

from pathlib import Path
import time

from test_service import _service

from motionstage_blender.service import (
    DEFAULT_VIDEO_PIXEL_FORMAT,
    VIDEO_NO_VIEWPORT_GRACE_S,
    compute_video_capture_warning,
    resolve_video_pixel_format,
)


class _FakeViewportCapture:
    """Stand-in for capture.ViewportCapture: no gpu import, so it works in
    this bpy-free test environment while mirroring the bits start_video_
    streaming()/stop_video_streaming() actually touch."""

    def __init__(self) -> None:
        self.freed = False

    def free(self) -> None:
        self.freed = True


def _begin_streaming_without_gpu(service, width: int = 640, height: int = 360, fps: int = 30) -> None:
    """Mirror MotionStageService.start_video_streaming()'s state changes
    without constructing a real ViewportCapture (which requires bpy's `gpu`
    module, unavailable in this test environment)."""
    service._video_width = width  # noqa: SLF001 - deliberate test setup
    service._video_height = height  # noqa: SLF001
    service._video_fps = fps  # noqa: SLF001
    service._video_pixel_format = resolve_video_pixel_format({})  # noqa: SLF001
    service._video_capture = _FakeViewportCapture()  # noqa: SLF001
    service._video_streaming = True  # noqa: SLF001
    service._last_video_push_ns = None  # noqa: SLF001
    service._last_video_frame_monotonic = None  # noqa: SLF001
    service._video_streaming_started_monotonic = time.monotonic()  # noqa: SLF001
    service._video_has_view3d_area = True  # noqa: SLF001


# ---------------------------------------------------------------------------
# resolve_video_pixel_format: correct-by-default pixel format
# ---------------------------------------------------------------------------

def test_pixel_format_defaults_to_rgba_when_unset():
    assert resolve_video_pixel_format({}) == "rgba"
    assert DEFAULT_VIDEO_PIXEL_FORMAT == "rgba"


def test_pixel_format_honors_documented_bgra_override():
    assert resolve_video_pixel_format({"MOTIONSTAGE_VIDEO_PIXEL_FORMAT": "bgra"}) == "bgra"


def test_pixel_format_override_is_case_insensitive_and_trims_whitespace():
    assert resolve_video_pixel_format({"MOTIONSTAGE_VIDEO_PIXEL_FORMAT": " BGRA "}) == "bgra"


def test_pixel_format_falls_back_to_default_on_invalid_value():
    assert resolve_video_pixel_format({"MOTIONSTAGE_VIDEO_PIXEL_FORMAT": "yuv420"}) == "rgba"


def test_pixel_format_falls_back_to_default_on_blank_value():
    assert resolve_video_pixel_format({"MOTIONSTAGE_VIDEO_PIXEL_FORMAT": "   "}) == "rgba"


# ---------------------------------------------------------------------------
# compute_video_capture_warning: no-viewport blind-spot state transitions
#
# Staleness-based: the reference point is always "time since the last
# successful frame push", falling back to "time since streaming started" when
# no frame has ever been pushed. This means the warning can fire even after
# frames were flowing fine, if they later stop (mid-stream viewport close),
# and it clears the instant a fresh frame lands -- it is not a one-shot latch
# that permanently disarms after the first frame ever captured.
# ---------------------------------------------------------------------------

def test_no_warning_when_not_streaming():
    assert (
        compute_video_capture_warning(
            streaming=False,
            has_view3d_area=False,
            last_frame_monotonic=None,
            streaming_started_monotonic=0.0,
            now_monotonic=100.0,
        )
        is None
    )


def test_no_warning_when_view3d_area_is_visible():
    assert (
        compute_video_capture_warning(
            streaming=True,
            has_view3d_area=True,
            last_frame_monotonic=None,
            streaming_started_monotonic=0.0,
            now_monotonic=100.0,
        )
        is None
    )


def test_no_warning_when_last_frame_is_recent():
    # A frame landed just before `now`: well within grace, even with no
    # VIEW_3D area currently reported.
    assert (
        compute_video_capture_warning(
            streaming=True,
            has_view3d_area=False,
            last_frame_monotonic=99.5,
            streaming_started_monotonic=0.0,
            now_monotonic=100.0,
        )
        is None
    )


def test_no_warning_before_grace_period_elapses():
    started = 100.0
    still_within_grace = started + VIDEO_NO_VIEWPORT_GRACE_S - 0.1
    assert (
        compute_video_capture_warning(
            streaming=True,
            has_view3d_area=False,
            last_frame_monotonic=None,
            streaming_started_monotonic=started,
            now_monotonic=still_within_grace,
        )
        is None
    )


def test_no_warning_when_streaming_start_time_is_unknown():
    # Defensive: without a start timestamp (and no frame ever pushed) there is
    # nothing to measure grace against, so this must not fire spuriously.
    assert (
        compute_video_capture_warning(
            streaming=True,
            has_view3d_area=False,
            last_frame_monotonic=None,
            streaming_started_monotonic=None,
            now_monotonic=100.0,
        )
        is None
    )


def test_warning_fires_after_grace_period_with_no_viewport_and_no_frames():
    started = 100.0
    past_grace = started + VIDEO_NO_VIEWPORT_GRACE_S + 0.1
    warning = compute_video_capture_warning(
        streaming=True,
        has_view3d_area=False,
        last_frame_monotonic=None,
        streaming_started_monotonic=started,
        now_monotonic=past_grace,
    )
    assert warning is not None
    assert "VIEW_3D" in warning


def test_warning_uses_custom_grace_period():
    started = 0.0
    warning = compute_video_capture_warning(
        streaming=True,
        has_view3d_area=False,
        last_frame_monotonic=None,
        streaming_started_monotonic=started,
        now_monotonic=1.0,
        grace_s=0.5,
    )
    assert warning is not None


def test_warning_fires_when_last_frame_goes_stale_mid_stream():
    # Frames WERE flowing (a frame landed shortly after streaming started),
    # but nothing has landed since; once that staleness exceeds the grace
    # period the warning must fire even though frame_captured would have been
    # (permanently) True under the old one-shot-latch design.
    started = 0.0
    last_frame = 1.0
    now = last_frame + VIDEO_NO_VIEWPORT_GRACE_S + 0.1
    warning = compute_video_capture_warning(
        streaming=True,
        has_view3d_area=False,
        last_frame_monotonic=last_frame,
        streaming_started_monotonic=started,
        now_monotonic=now,
    )
    assert warning is not None
    assert "VIEW_3D" in warning


def test_no_warning_while_last_frame_is_within_grace_regardless_of_streaming_start():
    # Streaming started a long time ago, but a frame just landed: healthy.
    started = 0.0
    last_frame = 500.0
    now = last_frame + 0.1
    assert (
        compute_video_capture_warning(
            streaming=True,
            has_view3d_area=False,
            last_frame_monotonic=last_frame,
            streaming_started_monotonic=started,
            now_monotonic=now,
        )
        is None
    )


# ---------------------------------------------------------------------------
# Service-level wiring: note_view3d_area_presence + start/stop lifecycle
# ---------------------------------------------------------------------------

def test_service_video_capture_warning_reflects_no_viewport_after_grace(tmp_path: Path):
    service = _service(tmp_path)

    _begin_streaming_without_gpu(service)
    assert service.video_capture_warning() is None  # freshly started: within grace

    # Backdate the start time to simulate the grace period having elapsed
    # with no VIEW_3D area ever reported and no frame ever captured.
    service._video_streaming_started_monotonic -= VIDEO_NO_VIEWPORT_GRACE_S + 1.0  # noqa: SLF001
    service.note_view3d_area_presence(False)
    assert service.video_capture_warning() is not None

    # Once a viewport is reported present again, the warning clears.
    service.note_view3d_area_presence(True)
    assert service.video_capture_warning() is None


def test_service_video_capture_warning_clears_once_a_frame_is_pushed(tmp_path: Path):
    service = _service(tmp_path)
    _begin_streaming_without_gpu(service)
    service._video_streaming_started_monotonic -= VIDEO_NO_VIEWPORT_GRACE_S + 1.0  # noqa: SLF001
    service.note_view3d_area_presence(False)
    assert service.video_capture_warning() is not None

    service._last_video_frame_monotonic = time.monotonic()  # noqa: SLF001 - simulate a successful push
    assert service.video_capture_warning() is None


def test_service_video_capture_warning_fires_after_mid_stream_stall(tmp_path: Path):
    """A viewport that closes AFTER frames were already flowing must still
    warn once the stream has been stale for the grace period -- this is the
    scenario the old ever-captured latch missed entirely."""
    service = _service(tmp_path)
    _begin_streaming_without_gpu(service)

    # Frames were flowing fine with a viewport open.
    service.note_view3d_area_presence(True)
    service._last_video_frame_monotonic = time.monotonic()  # noqa: SLF001
    assert service.video_capture_warning() is None

    # The viewport closes mid-stream and no further frames land; once the
    # last frame is older than the grace period, the warning must fire.
    service.note_view3d_area_presence(False)
    service._last_video_frame_monotonic -= VIDEO_NO_VIEWPORT_GRACE_S + 1.0  # noqa: SLF001
    assert service.video_capture_warning() is not None


def test_service_video_capture_warning_clears_when_frames_resume_after_stall(tmp_path: Path):
    service = _service(tmp_path)
    _begin_streaming_without_gpu(service)
    service.note_view3d_area_presence(True)
    service._last_video_frame_monotonic = time.monotonic()  # noqa: SLF001
    service.note_view3d_area_presence(False)
    service._last_video_frame_monotonic -= VIDEO_NO_VIEWPORT_GRACE_S + 1.0  # noqa: SLF001
    assert service.video_capture_warning() is not None

    # A viewport reopens and frames resume: the warning clears again.
    service.note_view3d_area_presence(True)
    service._last_video_frame_monotonic = time.monotonic()  # noqa: SLF001
    assert service.video_capture_warning() is None


def test_service_stop_video_streaming_resets_no_viewport_state(tmp_path: Path):
    service = _service(tmp_path)
    _begin_streaming_without_gpu(service)
    service._video_streaming_started_monotonic -= VIDEO_NO_VIEWPORT_GRACE_S + 1.0  # noqa: SLF001
    service.note_view3d_area_presence(False)
    assert service.video_capture_warning() is not None

    service.stop_video_streaming()
    assert service.video_capture_warning() is None
    assert service._video_streaming_started_monotonic is None  # noqa: SLF001
    assert service._last_video_frame_monotonic is None  # noqa: SLF001
