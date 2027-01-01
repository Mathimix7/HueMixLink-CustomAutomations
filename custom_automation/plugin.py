"""Custom Automations plugin for HueMix-Link.

Provides user-defined event-driven automations with trigger -> condition -> action rules.
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional

from flask import Blueprint, jsonify, render_template, request

from .models import AutomationRule, Branch, Trigger
from .storage import AutomationStorage
from .conditions import ConditionEvaluator
from .actions import ActionExecutor
from .engine import AutomationEngine
from .triggers import EventTriggerManager
from .sun import get_sun_status, parse_hhmm_minutes, parse_sunset_offset

logger = logging.getLogger(__name__)


@dataclass
class CustomAutomationPlugin:
    """Custom automations plugin."""

    options: dict[str, Any] = field(default_factory=dict)
    context: Any = None
    manifest: Any = None

    def __post_init__(self) -> None:
        self.blueprint = Blueprint(
            'custom_automation',
            __name__,
            url_prefix='/plugins/automations',
            template_folder='templates',
            static_folder='static',
        )
        # Pages
        self.blueprint.add_url_rule('/', 'index', self.index)
        # API
        self.blueprint.add_url_rule('/api/rules', 'api_list_rules', self.api_list_rules)
        self.blueprint.add_url_rule('/api/rules/<rule_id>', 'api_get_rule', self.api_get_rule)
        self.blueprint.add_url_rule('/api/rules', 'api_create_rule', self.api_create_rule, methods=['POST'])
        self.blueprint.add_url_rule('/api/rules/<rule_id>', 'api_update_rule', self.api_update_rule, methods=['PUT'])
        self.blueprint.add_url_rule('/api/rules/<rule_id>', 'api_delete_rule', self.api_delete_rule, methods=['DELETE'])
        self.blueprint.add_url_rule('/api/rules/<rule_id>/toggle', 'api_toggle_rule', self.api_toggle_rule, methods=['POST'])
        self.blueprint.add_url_rule('/api/rules/<rule_id>/test', 'api_test_rule', self.api_test_rule, methods=['POST'])
        self.blueprint.add_url_rule('/api/available_targets', 'api_available_targets', self.api_available_targets)

        # Core components (initialized in register/start)
        self._storage: Optional[AutomationStorage] = None
        self._evaluator: Optional[ConditionEvaluator] = None
        self._executor: Optional[ActionExecutor] = None
        self._engine: Optional[AutomationEngine] = None
        self._triggers: Optional[EventTriggerManager] = None
        self._hooked_engine = None
        self._orig_engine_motion = None
        self._orig_engine_door = None
        self._hooked_network_server = None
        self._orig_set_motion_handler = None
        self._orig_set_door_handler = None

    def register(self, app, context=None):
        self.context = context or self.context
        app.register_blueprint(self.blueprint)

    def start(self, context=None):
        self.context = context or self.context
        self._init_components()
        self._normalize_storage()
        self._intercept_automation_events()
        if self._triggers:
            self._triggers.start()
            self._schedule_startup_trigger()
        self._log('Custom automations plugin started.')

    def _normalize_storage(self) -> None:
        """One-time migrate any v1 rules on disk to schema v2."""
        if not self._storage:
            return
        try:
            n = self._storage.normalize_legacy_rules()
            if n:
                self._log(f'Migrated {n} legacy rule(s) to schema v2.')
        except Exception as e:
            self._log(f'Legacy rule normalize failed: {e}')

    def stop(self, context=None):
        self._restore_automation_events()
        if self._triggers:
            self._triggers.stop()
        self._log('Custom automations plugin stopped.')

    def _schedule_startup_trigger(self) -> None:
        """Fire the startup trigger after a short delay so Hue state can load."""
        import threading

        def _fire():
            try:
                self._triggers.feed_startup()
                self._log('Startup trigger fired.')
            except Exception as e:
                self._log(f'Error firing startup trigger: {e}')

        threading.Timer(3.0, _fire).start()

    def _init_components(self) -> None:
        """Initialize storage, evaluator, executor, engine, triggers."""
        self._storage = AutomationStorage()

        hue_state_manager = None
        hue_controller = None
        network_server = None
        device_manager = None

        try:
            from services.hue_state_manager import hue_state_manager as hsm
            hue_state_manager = hsm
        except Exception:
            pass

        try:
            from network.device_manager import device_manager as dm
            device_manager = dm
        except Exception:
            pass

        if self.context:
            try:
                network_server = self.context.require('network_server')
            except Exception:
                pass

        try:
            from services.hue_service import hue_service
            hue_controller = hue_service.get_controller()
        except Exception:
            pass

        self._evaluator = ConditionEvaluator(
            hue_state_manager=hue_state_manager,
            device_manager=device_manager,
        )
        self._executor = ActionExecutor(
            hue_controller=hue_controller,
            hue_state_manager=hue_state_manager,
            network_server=network_server,
        )
        self._engine = AutomationEngine(
            storage=self._storage,
            evaluator=self._evaluator,
            executor=self._executor,
            hue_state_manager=hue_state_manager,
        )
        self._triggers = EventTriggerManager(
            engine=self._engine,
            hue_state_manager=hue_state_manager,
            network_server=network_server,
        )

    def _make_motion_wrapper(self, orig_handler):
        if orig_handler is None or getattr(orig_handler, '_custom_automation_wrapped', False):
            return orig_handler

        def wrapped_motion(mac, action, light_level=None, battery_mv=None, *args, **kwargs):
            orig_handler(mac, action, light_level, battery_mv, *args, **kwargs)
            if self._triggers:
                try:
                    self._triggers.feed_motion_event(mac, action, light_level, battery_mv)
                except Exception as e:
                    self._log(f'Error feeding motion event to custom automations: {e}')

        wrapped_motion._custom_automation_wrapped = True
        wrapped_motion._custom_automation_orig = orig_handler
        return wrapped_motion

    def _make_door_wrapper(self, orig_handler):
        if orig_handler is None or getattr(orig_handler, '_custom_automation_wrapped', False):
            return orig_handler

        def wrapped_door(mac, action, light_level=None, battery_mv=None, *args, **kwargs):
            orig_handler(mac, action, light_level, battery_mv, *args, **kwargs)
            if self._triggers:
                try:
                    self._triggers.feed_door_event(mac, action, light_level, battery_mv)
                except Exception as e:
                    self._log(f'Error feeding door event to custom automations: {e}')

        wrapped_door._custom_automation_wrapped = True
        wrapped_door._custom_automation_orig = orig_handler
        return wrapped_door

    def _intercept_automation_events(self) -> None:
        """Hook into the existing automation engine and network server for motion/door events."""
        if not self.context:
            return

        network_server = None
        try:
            network_server = self.context.require('network_server')
        except Exception:
            pass

        try:
            automation_service = self.context.require('automation_service')
            engine = automation_service.get_engine()
            if engine:
                # Wrap the existing handlers to also feed our triggers
                orig_motion = engine.handle_motion_event
                orig_door = engine.handle_door_event

                wrapped_motion = self._make_motion_wrapper(orig_motion)
                wrapped_door = self._make_door_wrapper(orig_door)

                engine.handle_motion_event = wrapped_motion
                engine.handle_door_event = wrapped_door
                self._hooked_engine = engine
                self._orig_engine_motion = getattr(wrapped_motion, '_custom_automation_orig', orig_motion)
                self._orig_engine_door = getattr(wrapped_door, '_custom_automation_orig', orig_door)

                # Re-register on network_server because it holds a direct reference
                # to the handler registered before plugins loaded.
                if network_server:
                    if hasattr(network_server, 'set_motion_event_handler'):
                        network_server.set_motion_event_handler(wrapped_motion)
                    if hasattr(network_server, 'set_door_event_handler'):
                        network_server.set_door_event_handler(wrapped_door)

                self._log('Intercepted automation engine event handlers')
        except Exception as e:
            self._log(f'Could not intercept automation engine: {e}')

        # Also wrap network_server's handler setters so future engine reinitializations
        # (e.g. delayed bridge connect or bridge config changes) stay intercepted.
        if network_server:
            try:
                self._hooked_network_server = network_server
                if hasattr(network_server, 'set_motion_event_handler'):
                    orig_set_motion = network_server.set_motion_event_handler
                    self._orig_set_motion_handler = orig_set_motion

                    def wrapped_set_motion(handler):
                        return orig_set_motion(self._make_motion_wrapper(handler))

                    network_server.set_motion_event_handler = wrapped_set_motion

                if hasattr(network_server, 'set_door_event_handler'):
                    orig_set_door = network_server.set_door_event_handler
                    self._orig_set_door_handler = orig_set_door

                    def wrapped_set_door(handler):
                        return orig_set_door(self._make_door_wrapper(handler))

                    network_server.set_door_event_handler = wrapped_set_door
            except Exception as e:
                self._log(f'Could not wrap network server handler setters: {e}')

        # Also subscribe to plugin events
        try:
            self.context.subscribe('motion_event', self._on_plugin_motion_event)
            self.context.subscribe('door_event', self._on_plugin_door_event)
        except Exception:
            pass

    def _restore_automation_events(self) -> None:
        """Restore original motion/door handlers when the plugin stops."""
        if self._hooked_network_server:
            ns = self._hooked_network_server
            if self._orig_set_motion_handler:
                ns.set_motion_event_handler = self._orig_set_motion_handler
            if self._orig_set_door_handler:
                ns.set_door_event_handler = self._orig_set_door_handler

            current_motion = getattr(ns, '_motion_event_handler', None)
            if getattr(current_motion, '_custom_automation_wrapped', False):
                ns.set_motion_event_handler(getattr(current_motion, '_custom_automation_orig', None))

            current_door = getattr(ns, '_door_event_handler', None)
            if getattr(current_door, '_custom_automation_wrapped', False):
                ns.set_door_event_handler(getattr(current_door, '_custom_automation_orig', None))

            self._hooked_network_server = None
            self._orig_set_motion_handler = None
            self._orig_set_door_handler = None

        if self._hooked_engine:
            if self._orig_engine_motion is not None:
                self._hooked_engine.handle_motion_event = self._orig_engine_motion
            if self._orig_engine_door is not None:
                self._hooked_engine.handle_door_event = self._orig_engine_door
            self._hooked_engine = None
            self._orig_engine_motion = None
            self._orig_engine_door = None

    def _on_plugin_motion_event(self, event_name, payload, host=None):
        if self._triggers and payload:
            self._triggers.feed_motion_event(
                payload.get('sensor_mac', ''),
                payload.get('action', 0),
                payload.get('light_level'),
                payload.get('battery_mv'),
            )

    def _on_plugin_door_event(self, event_name, payload, host=None):
        if self._triggers and payload:
            self._triggers.feed_door_event(
                payload.get('sensor_mac', ''),
                payload.get('action', 0),
                payload.get('light_level'),
                payload.get('battery_mv'),
            )

    # ===== Web UI =====

    def index(self):
        return render_template('automations.html')

    # ===== REST API =====

    def api_list_rules(self):
        rules = sorted(
            self._storage.list_rules(),
            key=lambda r: str(getattr(r, 'name', '') or '').casefold(),
        )
        return jsonify({'rules': [r.to_dict() for r in rules]})

    def api_get_rule(self, rule_id):
        rule = self._storage.get_rule(rule_id)
        if not rule:
            return jsonify({'error': 'Rule not found'}), 404
        return jsonify(rule.to_dict())

    def api_create_rule(self):
        data = request.get_json(silent=True) or {}
        if not data.get('name'):
            return jsonify({'error': 'Name is required'}), 400

        error = self._validate_v2_payload(data)
        if error:
            return jsonify({'error': error}), 400

        rule = AutomationRule.from_dict({
            'id': uuid.uuid4().hex,
            'name': data['name'],
            'enabled': data.get('enabled', True),
            'schema_version': 2,
            'triggers': data.get('triggers') or [],
            'branches': data.get('branches') or [],
            'cooldown_seconds': data.get('cooldown_seconds', 0),
        })
        self._storage.save_rule(rule)
        self._log(f"Created rule: {rule.name} ({rule.id})")
        return jsonify(rule.to_dict()), 201

    def api_update_rule(self, rule_id):
        existing = self._storage.get_rule(rule_id)
        if not existing:
            return jsonify({'error': 'Rule not found'}), 404

        data = request.get_json(silent=True) or {}
        if 'name' in data:
            existing.name = data['name']
        if 'enabled' in data:
            existing.enabled = data['enabled']
        if 'cooldown_seconds' in data:
            try:
                cd = float(data.get('cooldown_seconds') or 0)
            except (TypeError, ValueError):
                return jsonify({'error': 'cooldown_seconds must be a number'}), 400
            if cd < 0:
                return jsonify({'error': 'cooldown_seconds must be >= 0'}), 400
            existing.cooldown_seconds = cd

        # v2-only: when triggers/branches present, replace both together
        if 'triggers' in data or 'branches' in data:
            error = self._validate_v2_payload(data, require_both=True)
            if error:
                return jsonify({'error': error}), 400
            existing.triggers = [Trigger.from_dict(t) for t in (data.get('triggers') or [])]
            existing.branches = [Branch.from_dict(b) for b in (data.get('branches') or [])]
            if existing.branches and existing.branches[0].kind != 'if':
                existing.branches[0].kind = 'if'
            if not existing.branches:
                existing.branches = [Branch(kind='if')]

        self._storage.save_rule(existing)
        self._log(f"Updated rule: {existing.name} ({existing.id})")
        return jsonify(existing.to_dict())

    def _validate_v2_payload(self, data: Dict[str, Any], require_both: bool = False) -> Optional[str]:
        """Validate v2 create/update body. Returns error string or None."""
        if 'trigger' in data or ('conditions' in data and 'branches' not in data) or \
           ('actions' in data and 'branches' not in data and 'triggers' not in data):
            # Explicit v1 keys without v2 keys
            if 'triggers' not in data and 'branches' not in data:
                return 'Legacy payload not accepted; send triggers[] and branches[] (schema v2)'

        triggers = data.get('triggers')
        branches = data.get('branches')
        if require_both:
            if triggers is None or branches is None:
                return 'Both triggers[] and branches[] are required'
        else:
            if triggers is None:
                triggers = []
            if branches is None:
                branches = []

        if not isinstance(triggers, list) or not triggers:
            return 'triggers must be a non-empty array'
        sun_status_cache = None

        def _require_sun_configured(kind_label: str) -> Optional[str]:
            nonlocal sun_status_cache
            if sun_status_cache is None:
                sun_status_cache = get_sun_status(max_age_seconds=15)
            if not sun_status_cache.get('configured'):
                return (
                    f'{kind_label} requires Home Location to be configured on your Hue Bridge '
                    f'(set it in the Philips Hue app)'
                )
            return None

        for i, t in enumerate(triggers):
            if not isinstance(t, dict) or not t.get('type'):
                return f'triggers[{i}] requires a type'
            if t.get('type') == 'sunset':
                sun_err = _require_sun_configured('Sunset trigger')
                if sun_err:
                    return sun_err
                t_cfg = t.get('config') if isinstance(t.get('config'), dict) else {}
                raw_offset = t_cfg.get('offset_minutes', t.get('offset_minutes', 0))
                try:
                    parse_sunset_offset(raw_offset, f'triggers[{i}].offset_minutes')
                except ValueError as exc:
                    return str(exc)

        def _validate_conditions(cond_list: Any, path_prefix: str) -> Optional[str]:
            if cond_list is None:
                return None
            if not isinstance(cond_list, list):
                return f'{path_prefix} must be an array'
            for c_idx, cond in enumerate(cond_list):
                if not isinstance(cond, dict):
                    return f'{path_prefix}[{c_idx}] must be an object'
                ctype = str(cond.get('type', '') or '')
                if ctype in ('after_sunset', 'before_sunset'):
                    sun_err = _require_sun_configured('Sunset condition')
                    if sun_err:
                        return sun_err
                    try:
                        parse_sunset_offset(cond.get('value', 0), f'{path_prefix}[{c_idx}].value')
                    except ValueError as exc:
                        return str(exc)
                elif ctype == 'time_range':
                    for side in ('start', 'end'):
                        raw_type = cond.get(f'{side}_type')
                        side_type = 'fixed' if raw_type in (None, '') else str(raw_type).strip().lower()
                        if side_type not in ('fixed', 'sunset'):
                            return f'{path_prefix}[{c_idx}].{side}_type must be "fixed" or "sunset"'
                        if side_type == 'sunset':
                            sun_err = _require_sun_configured('Sunset time range')
                            if sun_err:
                                return sun_err
                            try:
                                parse_sunset_offset(
                                    cond.get(f'{side}_offset_minutes', 0),
                                    f'{path_prefix}[{c_idx}].{side}_offset_minutes',
                                )
                            except ValueError as exc:
                                return str(exc)
                        else:
                            raw_t = cond.get(side)
                            if raw_t not in (None, '') and parse_hhmm_minutes(raw_t) is None:
                                return f'{path_prefix}[{c_idx}].{side} must be in HH:MM format'
                if cond.get('conditions'):
                    nested_err = _validate_conditions(cond.get('conditions'), f'{path_prefix}[{c_idx}].conditions')
                    if nested_err:
                        return nested_err
            return None

        if not isinstance(branches, list) or not branches:
            return 'branches must be a non-empty array'
        for i, b in enumerate(branches):
            if not isinstance(b, dict):
                return f'branches[{i}] must be an object'
            kind = str(b.get('kind', '') or '')
            if kind not in ('if', 'else_if', 'else'):
                return f'branches[{i}].kind must be if, else_if, or else'
            mode = str(b.get('condition_mode', 'and') or 'and')
            if mode not in ('and', 'or', 'not'):
                return f'branches[{i}].condition_mode must be and, or, or not'
            cond_err = _validate_conditions(b.get('conditions'), f'branches[{i}].conditions')
            if cond_err:
                return cond_err
            actions = b.get('actions')
            if not isinstance(actions, list) or not actions:
                return f'branches[{i}] must include at least one action'
            for j, a in enumerate(actions):
                if not isinstance(a, dict):
                    return f'branches[{i}].actions[{j}] must be an object'
                err = self._validate_action(a, i, j)
                if err:
                    return err
            if kind == 'else' and i != len(branches) - 1:
                return 'else branch must be last'
            if i == 0 and kind != 'if':
                return 'first branch must be kind "if"'
            if kind == 'else' and i != 0 and branches[i - 1].get('kind') == 'else':
                return 'only one else branch is allowed'
        return None

    def _validate_action(self, a: Dict[str, Any], branch_idx: int, action_idx: int) -> Optional[str]:
        """Validate one action object. Returns error string or None."""
        atype = str(a.get('type', '') or '')
        path = f'branches[{branch_idx}].actions[{action_idx}]'

        if atype == 'alert':
            aa = a.get('alert_action')
            if aa is not None and aa not in ('breathe',):
                return f'{path}.alert_action must be "breathe"'
        elif atype == 'signaling':
            signal = a.get('signal')
            if signal is None:
                signal = 'no_signal'
            if signal not in ('no_signal', 'on_off', 'on_off_color', 'alternating'):
                return f'{path}.signal must be no_signal, on_off, on_off_color, or alternating'
            # Bridge requires duration on every signal, even no_signal
            duration = a.get('duration')
            if duration is None:
                return f'{path}.duration is required for signaling'
            if not isinstance(duration, (int, float)) or isinstance(duration, bool):
                return f'{path}.duration must be a number (ms)'
            if duration < 1000 or duration > 65534000:
                return f'{path}.duration must be between 1000 and 65534000 ms'
            # Colors: exact count per signal (0 / 0 / 1 / 2) — the bridge
            # rejects any other combination with "invalid attribute value".
            needed = {'no_signal': 0, 'on_off': 0, 'on_off_color': 1, 'alternating': 2}[signal]
            colors = a.get('colors') or []
            if not isinstance(colors, list):
                return f'{path}.colors must be an array'
            if len(colors) != needed:
                if needed == 0:
                    return f'{path}.colors are not allowed for signal "{signal}"'
                return f'{path}.colors must contain exactly {needed} color(s) for signal "{signal}"'
            for c in colors:
                if not isinstance(c, dict):
                    return f'{path}.colors entries must be objects'
                pt = c.get('xy') if isinstance(c.get('xy'), dict) else c
                for axis in ('x', 'y'):
                    v = pt.get(axis)
                    if not isinstance(v, (int, float)) or isinstance(v, bool) or not (0 <= v <= 1):
                        return f'{path}.colors[].{axis} must be a number between 0 and 1'
        return None

    def api_delete_rule(self, rule_id):
        if self._storage.delete_rule(rule_id):
            self._log(f"Deleted rule: {rule_id}")
            return jsonify({'success': True})
        return jsonify({'error': 'Rule not found'}), 404

    def api_toggle_rule(self, rule_id):
        rule = self._storage.get_rule(rule_id)
        if not rule:
            return jsonify({'error': 'Rule not found'}), 404
        rule.enabled = not rule.enabled
        self._storage.save_rule(rule)
        self._log(f"Rule '{rule.name}' {'enabled' if rule.enabled else 'disabled'}")
        return jsonify(rule.to_dict())

    def api_test_rule(self, rule_id):
        rule = self._storage.get_rule(rule_id)
        if not rule:
            return jsonify({'error': 'Rule not found'}), 404

        # Evaluate conditions the same way the live engine does
        branch = None
        if self._engine:
            branch = self._engine._select_branch(rule, {})
        elif self._evaluator:
            for b in rule.branches:
                if b.kind == 'else':
                    branch = b
                    break
                if self._evaluator.evaluate_root(
                    b.conditions, getattr(b, 'condition_mode', 'and'), {}
                ):
                    branch = b
                    break

        if branch is None:
            return jsonify({
                'success': True,
                'matched': False,
                'branch': None,
                'branch_id': None,
                'message': 'No conditions matched.',
                'rule': rule.to_dict(),
            })

        has_delay = any(getattr(a, 'type', '') == 'delay' for a in branch.actions)
        if has_delay:
            import threading
            actions = list(branch.actions)
            threading.Thread(
                target=lambda: self._executor.execute_all(actions, {}),
                daemon=True,
            ).start()
            success = True
            message = 'Run successfully.'
        else:
            success = self._executor.execute_all(branch.actions, {})
            message = 'Run successfully.' if success else 'Run failed.'

        return jsonify({
            'success': success,
            'matched': True,
            'branch': branch.kind,
            'branch_id': branch.id,
            'message': message,
            'rule': rule.to_dict(),
        })

    def api_available_targets(self):
        """Return available lights, rooms, zones, motion sensors, door sensors."""
        targets = {
            'lights': [],
            'rooms': [],
            'zones': [],
            'motion_sensors': [],
            'door_sensors': [],
            'scenes': [],
        }

        try:
            from services.hue_state_manager import hue_state_manager as hsm
            light_to_room = {}
            for rid, state in hsm.get_all_rooms().items():
                targets['rooms'].append({
                    'id': rid,
                    'name': state.get('name', rid[:8]),
                })
                for lid in state.get('lights', []):
                    light_to_room[lid] = rid
            light_to_zone = {}
            for zid, state in hsm.get_all_zones().items():
                targets['zones'].append({
                    'id': zid,
                    'name': state.get('name', zid[:8]),
                })
                for lid in state.get('lights', []):
                    light_to_zone[lid] = zid
            for lid, state in hsm.get_all_lights().items():
                targets['lights'].append({
                    'id': lid,
                    'name': state.get('name', lid[:8]),
                    'room_id': light_to_room.get(lid) or light_to_zone.get(lid) or '',
                })
            for sid, state in hsm.get_all_scenes().items():
                targets['scenes'].append({
                    'id': sid,
                    'name': state.get('name', sid[:8]),
                    'room_id': state.get('room_id'),
                })
        except Exception:
            pass

        try:
            from network.device_manager import device_manager as dm
            for sensor in dm.get_all_motion_sensors():
                targets['motion_sensors'].append({
                    'mac': sensor.get('mac_address'),
                    'name': sensor.get('name', sensor.get('mac_address', '')[-8:]),
                })
            for sensor in dm.get_all_door_sensors():
                targets['door_sensors'].append({
                    'mac': sensor.get('mac_address'),
                    'name': sensor.get('name', sensor.get('mac_address', '')[-8:]),
                    'state': sensor.get('state', 'unknown'),
                })
        except Exception:
            pass

        for key in ('rooms', 'zones', 'lights', 'scenes', 'motion_sensors', 'door_sensors'):
            targets[key].sort(key=lambda item: str(item.get('name') or '').casefold())

        targets['sun_status'] = get_sun_status(max_age_seconds=15)

        return jsonify(targets)

    def _log(self, message: str) -> None:
        log = getattr(self.context, 'logger', None) if self.context is not None else None
        if log is None:
            log = logging.getLogger('plugins.custom_automation')
        try:
            log.info(message)
        except Exception:
            pass


def create_plugin(options=None, context=None, manifest=None, host=None, **_kwargs):
    return CustomAutomationPlugin(options=options or {}, context=context or host, manifest=manifest)
