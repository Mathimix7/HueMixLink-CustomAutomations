"""Hue Bridge sunset helpers for Custom Automations."""
from __future__ import annotations

from typing import Any, Dict, Optional

MIN_SUNSET_OFFSET_MINUTES = -180
MAX_SUNSET_OFFSET_MINUTES = 180


def _empty_sun_status(reason: Optional[str] = None) -> Dict[str, Any]:
    return {
        'configured': False,
        'available': False,
        'sunset_time': None,
        'sunset_minutes': None,
        'day_type': None,
        'reason': reason,
    }


def get_sun_status(
    hue_state_manager=None,
    force_refresh: bool = False,
    max_age_seconds: int = 15,
) -> Dict[str, Any]:
    """Fetch Hue Bridge geolocation / sunset availability and today's sunset time."""
    if hue_state_manager is None:
        try:
            from services.hue_state_manager import hue_state_manager as hsm
            hue_state_manager = hsm
        except Exception:
            return _empty_sun_status('Hue Bridge state manager is not available')

    if not hasattr(hue_state_manager, 'get_sunset_info'):
        return _empty_sun_status('HueMix-Link core update required for sunset support')

    hue_controller = None
    try:
        from services.hue_service import hue_service
        hue_controller = hue_service.get_controller()
    except Exception:
        hue_controller = None

    state = hue_state_manager.get_sunset_info(
        hue_controller=hue_controller,
        force_refresh=force_refresh,
        max_age_seconds=max_age_seconds,
    )

    configured = bool(state.get('is_configured'))
    available = bool(state.get('available'))
    day_type = state.get('day_type')
    sunset_time = state.get('sunset_time')
    sunset_minutes = state.get('sunset_minutes')

    reason = None
    if not hue_controller and not configured:
        reason = 'Hue Bridge is not connected'
    elif not configured:
        reason = 'Home Location is not configured on your Hue Bridge (set it in the Philips Hue app)'
    elif not available:
        if day_type in ('polar_day', 'polar_night'):
            reason = f"No sunset today ({day_type.replace('_', ' ')})"
        else:
            reason = 'Sunset time is currently unavailable from Hue Bridge'

    return {
        'configured': configured,
        'available': available,
        'sunset_time': sunset_time,
        'sunset_minutes': sunset_minutes,
        'day_type': day_type,
        'reason': reason,
    }


def get_sunset_minutes(hue_state_manager=None) -> Optional[int]:
    """Return today's sunset time in minutes since midnight, or None if unavailable."""
    status = get_sun_status(hue_state_manager=hue_state_manager, max_age_seconds=300)
    if status.get('available') and isinstance(status.get('sunset_minutes'), int):
        return status['sunset_minutes']
    return None


def parse_sunset_offset(raw_value: Any, field_label: str = 'offset_minutes') -> int:
    """Validate and parse a signed sunset offset in minutes (-180..+180)."""
    if raw_value is None or raw_value == '':
        return 0
    if isinstance(raw_value, bool):
        raise ValueError(
            f'{field_label} must be an integer between {MIN_SUNSET_OFFSET_MINUTES} and {MAX_SUNSET_OFFSET_MINUTES}'
        )
    try:
        offset = int(raw_value)
    except (TypeError, ValueError):
        raise ValueError(
            f'{field_label} must be an integer between {MIN_SUNSET_OFFSET_MINUTES} and {MAX_SUNSET_OFFSET_MINUTES}'
        )
    if offset < MIN_SUNSET_OFFSET_MINUTES or offset > MAX_SUNSET_OFFSET_MINUTES:
        raise ValueError(
            f'{field_label} must be between {MIN_SUNSET_OFFSET_MINUTES} and {MAX_SUNSET_OFFSET_MINUTES}'
        )
    return offset


def resolve_sunset_minute(sunset_minutes: int, offset_minutes: int) -> int:
    """Resolve sunset trigger clock minute (wrapped modulo 1440)."""
    return (int(sunset_minutes) + int(offset_minutes)) % 1440


def parse_hhmm_minutes(raw_time: Any) -> Optional[int]:
    """Parse an 'HH:MM' 24-hour clock string into minutes since midnight (0..1439)."""
    if not isinstance(raw_time, str):
        return None
    parts = raw_time.strip().split(':')
    if len(parts) != 2 or len(parts[0]) != 2 or len(parts[1]) != 2:
        return None
    if not (parts[0].isdigit() and parts[1].isdigit()):
        return None
    hour = int(parts[0])
    minute = int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour * 60 + minute
