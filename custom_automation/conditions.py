"""Condition evaluator for automation rules."""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, Optional

from .models import Condition
from .sun import get_sunset_minutes, parse_hhmm_minutes, resolve_sunset_minute

logger = logging.getLogger(__name__)


class ConditionEvaluator:
    """Evaluates whether conditions are met given the current state."""

    def __init__(self, hue_state_manager=None, device_manager=None):
        self._hue_state_manager = hue_state_manager
        self._device_manager = device_manager

    def evaluate(self, condition: Condition, event_data: Optional[Dict] = None) -> bool:
        """Evaluate a single condition.

        Args:
            condition: The condition to evaluate
            event_data: Context data from the triggering event

        Returns:
            True if condition is met, False otherwise
        """
        try:
            evaluator = getattr(self, f'_eval_{condition.type}', None)
            if evaluator:
                return evaluator(condition, event_data)
            logger.warning(f"Unknown condition type: {condition.type}")
            return False
        except Exception as e:
            logger.error(f"Error evaluating condition '{condition.type}': {e}")
            return False

    def evaluate_all(self, conditions, event_data=None) -> bool:
        """Evaluate a list of conditions (implicit AND).

        Args:
            conditions: List of Condition objects
            event_data: Context data from the triggering event

        Returns:
            True if ALL conditions are met
        """
        return self.evaluate_root(conditions, 'and', event_data)

    def evaluate_root(self, conditions, mode: str = 'and', event_data=None) -> bool:
        """Evaluate a root-level condition list under a combine mode.

        Empty list always means "matches" (no gate) for and/or;
        empty NOT fails (nothing to invert).
        """
        mode = (mode or 'and').lower()
        if not conditions:
            return mode != 'not'
        if mode == 'not':
            if not conditions:
                return False
            return not self.evaluate(conditions[0], event_data)
        if mode == 'or':
            for cond in conditions:
                if self.evaluate(cond, event_data):
                    return True
            return False
        for cond in conditions:
            if not self.evaluate(cond, event_data):
                return False
        return True

    def _eval_light_is_on(self, condition: Condition, event_data=None) -> bool:
        target = self._resolve_target_id(condition, event_data)
        if not target:
            return False
        light_state = self._get_light_state(target)
        if not light_state:
            return False
        is_on = light_state.get('on', False)
        return is_on == True

    def _eval_light_is_off(self, condition: Condition, event_data=None) -> bool:
        target = self._resolve_target_id(condition, event_data)
        if not target:
            return False
        light_state = self._get_light_state(target)
        if not light_state:
            return True  # Unknown light is treated as off
        is_on = light_state.get('on', False)
        return is_on == False

    def _eval_room_is_on(self, condition: Condition, event_data=None) -> bool:
        target = self._resolve_target_id(condition, event_data)
        if not target:
            return False
        room_state = self._get_room_state(target)
        if not room_state:
            return False
        return room_state.get('is_on', False) == True

    def _eval_room_is_off(self, condition: Condition, event_data=None) -> bool:
        target = self._resolve_target_id(condition, event_data)
        if not target:
            return False
        room_state = self._get_room_state(target)
        if not room_state:
            return True
        return room_state.get('is_on', False) == False

    def _brightness_value(self, condition: Condition, event_data=None) -> Optional[float]:
        """Current brightness for a condition, preferring the triggering event payload."""
        target = self._resolve_target_id(condition, event_data)
        if not target:
            return None
        cat = getattr(condition, 'target_type', None) or 'light'

        # Prefer brightness from the event that just fired (often newer than a
        # partial state-manager snapshot mid-SSE).
        if event_data:
            ed_light = event_data.get('light_id') or event_data.get('target_id')
            new_state = event_data.get('new_state') or {}
            if cat not in ('room', 'zone') and ed_light == target and 'brightness' in new_state:
                try:
                    return float(new_state.get('brightness'))
                except (TypeError, ValueError):
                    pass
            ed_room = event_data.get('room_id') or event_data.get('target_id')
            room_state = event_data.get('room_state') or event_data.get('zone_state') or {}
            if cat in ('room', 'zone') and ed_room == target:
                for key in ('avg_brightness', 'brightness'):
                    if key in room_state:
                        try:
                            return float(room_state.get(key))
                        except (TypeError, ValueError):
                            break

        if cat in ('room', 'zone'):
            state = self._get_room_state(target)
            if not state:
                return None
            raw = state.get('avg_brightness', state.get('brightness'))
        else:
            light_state = self._get_light_state(target)
            if not light_state:
                return None
            raw = light_state.get('brightness')
        if raw is None:
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    def _eval_brightness_above(self, condition: Condition, event_data=None) -> bool:
        brightness = self._brightness_value(condition, event_data)
        if brightness is None:
            return False
        threshold = float(condition.value or 0)
        op = condition.operator or '>='
        if op == '>=':
            return brightness >= threshold
        elif op == '<=':
            return brightness <= threshold
        elif op == '<':
            return brightness < threshold
        elif op == '==':
            return abs(brightness - threshold) < 0.5
        return brightness > threshold

    def _eval_brightness_below(self, condition: Condition, event_data=None) -> bool:
        brightness = self._brightness_value(condition, event_data)
        if brightness is None:
            return False
        threshold = float(condition.value or 100)
        op = condition.operator or '<'
        if op == '<=':
            return brightness <= threshold
        elif op == '>=':
            return brightness >= threshold
        elif op == '>':
            return brightness > threshold
        elif op == '==':
            return abs(brightness - threshold) < 0.5
        return brightness < threshold

    def _eval_door_is_open(self, condition: Condition, event_data=None) -> bool:
        target = self._resolve_target_id(condition, event_data)
        if not target:
            return False
        if self._device_manager:
            sensor = self._device_manager.get_door_sensor_by_mac(target)
            if sensor:
                return sensor.get('state') == 'open'
        return False

    def _eval_door_is_closed(self, condition: Condition, event_data=None) -> bool:
        target = self._resolve_target_id(condition, event_data)
        if not target:
            return False
        if self._device_manager:
            sensor = self._device_manager.get_door_sensor_by_mac(target)
            if sensor:
                return sensor.get('state') == 'closed'
        return True  # Unknown sensor treated as closed

    def _eval_time_range(self, condition: Condition, event_data=None) -> bool:
        start_type = str(getattr(condition, 'start_type', None) or 'fixed').strip().lower()
        end_type = str(getattr(condition, 'end_type', None) or 'fixed').strip().lower()

        sunset_minutes: Optional[int] = None
        if start_type == 'sunset' or end_type == 'sunset':
            sunset_minutes = get_sunset_minutes(self._hue_state_manager)
            if sunset_minutes is None:
                return False

        if start_type == 'sunset':
            try:
                start_offset = int(getattr(condition, 'start_offset_minutes', 0) or 0)
            except (TypeError, ValueError):
                start_offset = 0
            start_min = resolve_sunset_minute(sunset_minutes, start_offset)
        else:
            start_min = parse_hhmm_minutes(condition.start or "00:00")
            if start_min is None:
                return False

        if end_type == 'sunset':
            try:
                end_offset = int(getattr(condition, 'end_offset_minutes', 0) or 0)
            except (TypeError, ValueError):
                end_offset = 0
            end_min = resolve_sunset_minute(sunset_minutes, end_offset)
        else:
            end_min = parse_hhmm_minutes(condition.end or "23:59")
            if end_min is None:
                return False

        now = datetime.now()
        now_min = now.hour * 60 + now.minute
        if start_min <= end_min:
            return start_min <= now_min <= end_min
        # Wraps around midnight (e.g., Sunset to 02:00, or 22:00 to 06:00)
        return now_min >= start_min or now_min <= end_min

    def _eval_after_sunset(self, condition: Condition, event_data=None) -> bool:
        sunset_minutes = get_sunset_minutes(self._hue_state_manager)
        if sunset_minutes is None:
            return False
        try:
            offset = int(condition.value or 0)
        except (TypeError, ValueError):
            offset = 0
        now = datetime.now()
        now_minutes = now.hour * 60 + now.minute
        return now_minutes >= (sunset_minutes + offset)

    def _eval_before_sunset(self, condition: Condition, event_data=None) -> bool:
        sunset_minutes = get_sunset_minutes(self._hue_state_manager)
        if sunset_minutes is None:
            return False
        try:
            offset = int(condition.value or 0)
        except (TypeError, ValueError):
            offset = 0
        now = datetime.now()
        now_minutes = now.hour * 60 + now.minute
        return now_minutes < (sunset_minutes + offset)

    def _eval_day_of_week(self, condition: Condition, event_data=None) -> bool:
        days = condition.value
        if not days:
            return True
        if isinstance(days, str):
            days = [d.strip() for d in days.split(',')]
        day_names = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday']
        today = day_names[datetime.now().weekday()]
        return today in [d.lower() for d in days]

    def _eval_scene_active(self, condition: Condition, event_data=None) -> bool:
        target = self._resolve_target_id(condition, event_data)
        if not target:
            return False
        scene_id = condition.scene_id
        if not scene_id:
            return False
        if self._hue_state_manager:
            state = self._get_room_state(target)
            if state:
                current_scene = state.get('current_scene_id')
                if current_scene == scene_id:
                    return True
        return False

    def _eval_and(self, condition: Condition, event_data=None) -> bool:
        for sub in condition.conditions:
            if not self.evaluate(sub, event_data):
                return False
        return True

    def _eval_or(self, condition: Condition, event_data=None) -> bool:
        for sub in condition.conditions:
            if self.evaluate(sub, event_data):
                return True
        return False

    def _eval_not(self, condition: Condition, event_data=None) -> bool:
        children = condition.conditions or []
        if not children:
            return False
        return not self.evaluate(children[0], event_data)

    def _resolve_target_id(self, condition: Condition, event_data=None) -> Optional[str]:
        if condition.target_id:
            return condition.target_id
        if event_data:
            return event_data.get('target_id') or event_data.get('light_id') or event_data.get('room_id')
        return None

    def _get_light_state(self, light_id: str) -> Optional[Dict]:
        if self._hue_state_manager:
            return self._hue_state_manager.get_light_state(light_id)
        return None

    def _get_room_state(self, room_id: str) -> Optional[Dict]:
        if self._hue_state_manager:
            state = self._hue_state_manager.get_room_state(room_id)
            if state:
                return state
            return self._hue_state_manager.get_zone_state(room_id)
        return None
