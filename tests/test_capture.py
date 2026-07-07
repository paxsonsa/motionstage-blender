from __future__ import annotations

import pytest

from motionstage_blender.capture import (
    flip_rows_rgba,
    rgba_to_bgra,
)


# ---------------------------------------------------------------------------
# flip_rows_rgba: vertical row flip as a pure, hand-computed function
# ---------------------------------------------------------------------------

def _pixel(r: int, g: int, b: int, a: int = 255) -> bytes:
    return bytes([r, g, b, a])


def test_flip_rows_rgba_hand_computed_2x2():
    # OpenGL read_color returns rows bottom-to-top: row0=bottom, row1=top.
    bottom_left = _pixel(1, 2, 3)
    bottom_right = _pixel(4, 5, 6)
    top_left = _pixel(7, 8, 9)
    top_right = _pixel(10, 11, 12)

    raw = bottom_left + bottom_right + top_left + top_right
    flipped = flip_rows_rgba(raw, width=2, height=2)

    # Top-to-bottom output: the former top row comes first.
    assert flipped == top_left + top_right + bottom_left + bottom_right


def test_flip_rows_rgba_hand_computed_single_row_is_unchanged():
    row = _pixel(9, 9, 9) + _pixel(8, 8, 8)
    assert flip_rows_rgba(row, width=2, height=1) == row


def test_flip_rows_rgba_returns_a_fresh_bytes_object():
    bottom = _pixel(1, 1, 1)
    top = _pixel(2, 2, 2)
    raw = bottom + top

    result = flip_rows_rgba(raw, width=1, height=2)

    assert result == top + bottom
    assert isinstance(result, bytes)


def test_flip_rows_rgba_rejects_mismatched_input_size():
    with pytest.raises(ValueError):
        flip_rows_rgba(b"\x00" * 10, width=2, height=2)


def test_flip_rows_rgba_accepts_memoryview_input():
    bottom = _pixel(1, 1, 1)
    top = _pixel(2, 2, 2)
    raw = bytearray(bottom + top)
    flipped = flip_rows_rgba(memoryview(raw), width=1, height=2)
    assert flipped == top + bottom


# ---------------------------------------------------------------------------
# rgba_to_bgra: explicit, documented pixel-format override
# ---------------------------------------------------------------------------

def test_rgba_to_bgra_swaps_red_and_blue_channels():
    data = _pixel(10, 20, 30) + _pixel(40, 50, 60)
    swapped = rgba_to_bgra(data)
    assert swapped == _pixel(30, 20, 10) + _pixel(60, 50, 40)


def test_rgba_to_bgra_rejects_non_multiple_of_four_length():
    with pytest.raises(ValueError):
        rgba_to_bgra(b"\x00\x01\x02")
