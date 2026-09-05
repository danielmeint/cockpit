"""Shared output formatting helpers."""

from __future__ import annotations

from cockpit.models import Session

_UNITS = (("G", 1024**3), ("M", 1024**2), ("K", 1024))


def format_size(b: int) -> str:
    for suffix, scale in _UNITS:
        if b >= scale:
            value = b / scale
            return f"{value:.0f}{suffix}" if suffix == "K" else f"{value:.1f}{suffix}"
    return f"{b}B"


def format_date(session: Session) -> str:
    ts = session.updated_at or session.created_at
    return ts[:16].replace("T", " ") if ts else "?"


def format_turns(session: Session) -> str:
    return f"[{session.turn_count}↻]"
