"""Stable mode identifiers shared by requests, caches and stored results."""

from ..settings import DEFAULT_PRECISE, FRAME_RATES, PRECISE

NON_PRECISE = "non-precise"
CATALOG_MODES = (DEFAULT_PRECISE, NON_PRECISE)
TIMING_MODES = (NON_PRECISE, PRECISE, *FRAME_RATES)


def frame_margin_ms(mode: str) -> float:
    """One update plus one millisecond for event timestamp flooring."""
    return 0.0 if mode in (NON_PRECISE, PRECISE) else 1000.0 / FRAME_RATES[mode] + 1.0
