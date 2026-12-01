"""Station selection and layout; importing this module never creates files.

The legacy installation is the mix profile. Other profiles use
stations/<station>/config.json and stations/<station>/sessions/. The root
config's music_dir is shared by all profiles.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import os

STATIONS = ("world", "gaming", "mix")
DEFAULT_STATION = "mix"
_selected: ContextVar[str | None] = ContextVar("radio_station", default=None)


def station_name(station: str | None = None) -> str:
    if station is None:
        station = _selected.get()
    if station is None:
        station = os.environ.get("RADIO_STATION", DEFAULT_STATION)
    if station not in STATIONS:
        raise ValueError("RADIO_STATION / --station: choose world, gaming or mix")
    return station


@contextmanager
def use_station(station: str | None = None):
    """Select a profile for the current call chain (including asyncio tasks)."""
    name = station_name(station)
    token = _selected.set(name)
    try:
        yield name
    finally:
        _selected.reset(token)


def runtime_dir(base: Path, station: str | None = None) -> Path:
    name = station_name(station)
    return base if name == DEFAULT_STATION else base / "stations" / name
