from __future__ import annotations

from rich.text import Text

GRID = 8

HEARTBEAT: list[tuple[int, int]] = [
    (4, 0),
    (4, 1),
    (3, 2),
    (2, 3),
    (3, 4),
    (4, 5),
    (5, 6),
    (4, 7),
]
_WAVE_INDEX = {cell: i for i, cell in enumerate(HEARTBEAT)}

_DIM_BG = "#163550"
_WAVE_BASE = "#0E7BC9"
_GLOW = ["#0E7BC9", "#4A9ED6", "#85C4E4", "#98E2FD"]


def _lerp(a: str, b: str, t: float) -> str:
    av = [int(a[i : i + 2], 16) for i in (1, 3, 5)]
    bv = [int(b[i : i + 2], 16) for i in (1, 3, 5)]
    return "#{:02x}{:02x}{:02x}".format(
        *(round(x + (y - x) * t) for x, y in zip(av, bv, strict=True))
    )


def wave_color(index: int, frame: int, period: int = 24) -> str:
    """Color of waveform cell ``index`` at ``frame``, as a glow sweeps them once per ``period``."""
    pos = (frame % period) / period * (len(HEARTBEAT) + 4) - 2
    dist = pos - index
    if 0 <= dist < 3:
        t = 1.0 - dist / 3
    elif -1 < dist < 0:
        t = 1.0 + dist
    else:
        t = 0.0
    if t <= 0:
        return _WAVE_BASE
    return _lerp(_WAVE_BASE, _GLOW[-1], t)


def render_logo(frame: int = 0) -> Text:
    """Eight rows with square cells and a single traveling highlight."""
    out = Text()
    for row in range(GRID):
        for col in range(GRID):
            idx = _WAVE_INDEX.get((row, col))
            color = _DIM_BG if idx is None else wave_color(idx, frame)
            out.append("▆▆", style=color)
            if col < GRID - 1:
                out.append(" ")
        if row < GRID - 1:
            out.append("\n")
    return out
