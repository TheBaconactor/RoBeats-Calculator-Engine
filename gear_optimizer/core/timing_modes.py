"""The engine's timing models: Non-Precise scores every hit at its chart time, Precise at the best legal offset."""

NON_PRECISE = "non-precise"
PRECISE = "precise"
TIMING_MODES = (NON_PRECISE, PRECISE)

# One update at 60 FPS plus one millisecond for timestamp flooring.
FRAME_MARGIN_MS = 1000.0 / 60.0 + 1.0


def frame_margin_ms(mode: str) -> float:
    return FRAME_MARGIN_MS if mode == PRECISE else 0.0
