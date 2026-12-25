import re
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Optional

from terminal_capabilities import CAPABILITY_RESPONSE_WINDOW, MAX_CAPABILITY_QUERIES_PER_OUTPUT

from .shell_integration import ShellCommandTracker


@dataclass(frozen=True)
class BackendPolicyContext:
    client_ip: str
    browser_authorized: bool = False
    settings_snapshot: Optional[dict] = None
    refresh_serial_ports: bool = False


@dataclass(frozen=True)
class BackendAction:
    action_type: str
    terminal_id: str
    metadata: dict
    expires_at: float
    message: Optional[str] = None
    question: Optional[str] = None


@dataclass(frozen=True)
class BackendSettingSchema:
    setting_key: str
    value_type: str
    risk_level: str
    required_capability: str
    label: Optional[str] = None
    default_value: Any = None
    restart_required: bool = False
    secret: bool = False
    redact_in_audit: bool = False
    readonly_when_remote: bool = False
    mutable: bool = False
    storage_owner: str = 'core'
    storage_scope: str = 'runtime'
    apply_scope: str = 'next_connection'
    allowed_values: Optional[tuple] = None
    min_value: Any = None
    max_value: Any = None

    def to_dict(self, plugin_connection_type=None):
        payload = {
            'setting_key': self.setting_key,
            'value_type': self.value_type,
            'risk_level': self.risk_level,
            'required_capability': self.required_capability,
            'restart_required': bool(self.restart_required),
            'secret': bool(self.secret),
            'redact_in_audit': bool(self.redact_in_audit),
            'readonly_when_remote': bool(self.readonly_when_remote),
            'mutable': bool(self.mutable),
            'storage_owner': self.storage_owner,
            'storage_scope': self.storage_scope,
            'apply_scope': self.apply_scope,
        }
        if plugin_connection_type:
            payload['connection_type'] = plugin_connection_type
        if self.label is not None:
            payload['label'] = self.label
        if self.default_value is not None and not self.secret:
            payload['default_value'] = self.default_value
        if self.allowed_values is not None:
            payload['allowed_values'] = list(self.allowed_values)
        if self.min_value is not None:
            payload['min_value'] = self.min_value
        if self.max_value is not None:
            payload['max_value'] = self.max_value
        return payload


@dataclass(frozen=True)
class BackendStartFieldSchema:
    name: str
    value_type: str
    input_type: str
    label: Optional[str] = None
    default_value: Any = None
    required: bool = False
    secret: bool = False
    options: Optional[tuple] = None
    min_value: Any = None
    max_value: Any = None
    max_length: Optional[int] = None
    max_bytes: Optional[int] = None

    def to_dict(self):
        payload = {
            'name': self.name,
            'value_type': self.value_type,
            'input_type': self.input_type,
            'required': bool(self.required),
            'secret': bool(self.secret),
        }
        if self.label is not None:
            payload['label'] = self.label
        if self.default_value is not None and not self.secret:
            payload['default_value'] = self.default_value
        if self.options is not None:
            payload['options'] = [dict(item) for item in self.options]
        if self.min_value is not None:
            payload['min_value'] = self.min_value
        if self.max_value is not None:
            payload['max_value'] = self.max_value
        if self.max_length is not None:
            payload['max_length'] = self.max_length
        if self.max_bytes is not None:
            payload['max_bytes'] = self.max_bytes
        return payload


class BackendActionStore:
    def __init__(self, time_func=None):
        self._actions_by_sid = {}
        self._time_func = time_func or time.time
        self._lock = threading.RLock()

    def clear(self):
        with self._lock:
            self._actions_by_sid.clear()

    def discard(self, sid):
        with self._lock:
            self._actions_by_sid.pop(sid, None)

    def pop(self, sid, default=None):
        with self._lock:
            return self._actions_by_sid.pop(sid, default)

    def set(self, sid, action_id, action):
        with self._lock:
            self._actions_by_sid[sid] = {
                'action_id': action_id,
                'action': action,
            }

    def get(self, sid, action_id=None, compare_digest=None, consume=False):
        with self._lock:
            result = self._get(sid, action_id, compare_digest)
            if consume and action_id is not None and compare_digest is not None and result[0] is not None:
                self._actions_by_sid.pop(sid, None)
            return result

    def _get(self, sid, action_id, compare_digest):
        if action_id is None or compare_digest is None:
            return self._actions_by_sid.get(sid)
        pending = self._actions_by_sid.get(sid)
        if not pending:
            return None, 'backend_action_no_pending_action'
        action = pending.get('action')
        if not isinstance(action, BackendAction):
            self._actions_by_sid.pop(sid, None)
            return None, 'backend_action_no_pending_action'
        if self._time_func() > action.expires_at:
            self._actions_by_sid.pop(sid, None)
            return None, 'backend_action_expired'
        if not isinstance(action_id, str) or not action_id.isascii() or not compare_digest(action_id, pending.get('action_id', '')):
            return None, 'backend_action_no_pending_action'
        return action, None


@dataclass(frozen=True)
class TerminalBridgeRuntime:
    emit_socket: Any
    build_metadata: Any
    append_transcript: Any
    unregister_bridge: Any
    sleep: Any
    max_replay_events: int
    max_replay_bytes: int
    close_process: Optional[Any] = None
    update_headless_mirror: Optional[Any] = None


class TerminalBridge:
    connection_type = None
    terminal_kind = None
    terminal_label = None
    # Set by the operator's connection profile. Notes are guidance; the limit is enforced by Core.
    agent_notes = ''
    agent_mode_limit = None
    # Output kept for Agent reads. Browser replay always uses the runtime limits.
    history_scale = 1
    _default_runtime = None

    @classmethod
    def set_default_runtime(cls, runtime):
        cls._default_runtime = runtime

    def __init__(self, owner_session, terminal_id, runtime=None):
        self.runtime = runtime or self._default_runtime
        if self.runtime is None:
            raise RuntimeError('TerminalBridge runtime is not configured.')
        self.owner_session = owner_session
        self.terminal_id = terminal_id
        self.attached_sids = set()
        self.sid = None
        self.closing = False
        self.cols = 80
        self.rows = 24
        self.output_seq = 0
        self.capability_epoch = secrets.token_urlsafe(12)
        self.capability_responses = {}
        self.last_output_at = None
        self.shell_commands = ShellCommandTracker()
        self.replay_buffer = deque()
        self.replay_buffer_bytes = 0
        self.input_lock = threading.RLock()
        self.output_condition = threading.Condition(threading.RLock())

    def metadata(self, cols=None, rows=None):
        cols = self.cols if cols is None else cols
        rows = self.rows if rows is None else rows
        metadata = self.runtime.build_metadata(
            self.connection_type,
            self.terminal_id,
            self.terminal_kind,
            self.terminal_label,
            cols,
            rows,
        )
        metadata['files_available'] = bool(self.files_available())
        if self.agent_mode_limit:
            metadata['agent_mode_limit'] = self.agent_mode_limit
        return metadata

    def files_available(self):
        return False

    def session_metadata(self, now=None):
        now = time.time() if now is None else now
        terminal_quiet_ms = None
        if self.last_output_at is not None:
            terminal_quiet_ms = max(0, int((now - self.last_output_at) * 1000))
        return {
            'session_token': self.owner_session,
            'terminal_id': self.terminal_id,
            'connection_type': self.connection_type,
            'terminal_kind': self.terminal_kind,
            'terminal_label': self.terminal_label,
            'cols': self.cols,
            'rows': self.rows,
            'output_seq': self.output_seq,
            'last_output_at': self.last_output_at,
            'terminal_quiet_ms': terminal_quiet_ms,
            'shell_command': self.shell_commands.public_state(),
        }

    def update_terminal_size(self, cols, rows):
        self.cols = cols
        self.rows = rows

    def attach(self, sid):
        self.sid = sid
        self.attached_sids.add(sid)

    def detach(self, sid):
        self.attached_sids.discard(sid)
        if self.sid == sid:
            self.sid = next(iter(self.attached_sids), None)

    def emit_output(self, payload):
        payload = dict(payload)
        payload.setdefault('connection_type', self.connection_type)
        payload.setdefault('terminal_id', self.terminal_id)
        if payload.get('message_type') == 'terminal':
            with self.output_condition:
                self.output_seq += 1
                self.last_output_at = time.time()
                payload.setdefault('output_seq', self.output_seq)
                payload['capability_epoch'] = self.capability_epoch
                self._remember_terminal_payload(payload)
                if isinstance(payload.get('data'), str):
                    self.shell_commands.feed(payload['data'], self.output_seq)
                self.runtime.append_transcript(
                    self.owner_session,
                    self.terminal_id,
                    payload.get('data'),
                )
                if self.runtime.update_headless_mirror:
                    self.runtime.update_headless_mirror(
                        self.owner_session,
                        self.terminal_id,
                        payload,
                        self.cols,
                        self.rows,
                    )
                self.output_condition.notify_all()
        for sid in list(self.attached_sids):
            self.runtime.emit_socket('ssh_output', payload, room=sid)

    def _remember_terminal_payload(self, payload):
        data = payload.get('data')
        if not isinstance(data, str) or not data:
            return
        payload_size = len(data.encode('utf-8', errors='ignore'))
        self.replay_buffer.append(dict(payload))
        self.replay_buffer_bytes += payload_size
        while (
            len(self.replay_buffer) > self.runtime.max_replay_events * self.history_scale
            or self.replay_buffer_bytes > self.runtime.max_replay_bytes * self.history_scale
        ):
            removed = self.replay_buffer.popleft()
            removed_data = removed.get('data', '')
            self.replay_buffer_bytes -= len(removed_data.encode('utf-8', errors='ignore'))

    def replay_to(self, sid):
        payloads = []
        remaining = self.runtime.max_replay_bytes
        for payload in list(self.replay_buffer)[:-self.runtime.max_replay_events - 1:-1]:
            remaining -= len(payload['data'].encode('utf-8', errors='ignore'))
            if remaining < 0:
                break
            payloads.append(payload)
        for payload in reversed(payloads):
            self.runtime.emit_socket('ssh_output', dict(payload, replay=True), room=sid)

    def write_capability_response(self, epoch, output_seq, query_index, response, *, query_identity=None):
        with self.input_lock:
            earliest = max(1, self.output_seq - CAPABILITY_RESPONSE_WINDOW + 1)
            if (epoch != self.capability_epoch or type(output_seq) is not int
                    or not earliest <= output_seq <= self.output_seq
                    or type(query_index) is not int
                    or not 0 <= query_index < MAX_CAPABILITY_QUERIES_PER_OUTPUT
                    or self.closing):
                return
            self.capability_responses = {seq: indices for seq, indices in self.capability_responses.items()
                                         if seq >= earliest}
            indices = self.capability_responses.setdefault(output_seq, set())
            # Include the reply identity: a viewer may have joined after a split query's prefix.
            key = (query_identity if query_identity is not None else response, query_index)
            if key in indices or len(indices) >= MAX_CAPABILITY_QUERIES_PER_OUTPUT:
                return
            indices.add(key)
            self.write(response)

    def read_loop(self):
        raise NotImplementedError

    def write(self, data):
        raise NotImplementedError

    def resize(self, cols, rows):
        raise NotImplementedError

    def close(self):
        raise NotImplementedError


class TerminalBackendPlugin:
    connection_type = None
    label = None

    def build_policy_option(self, context=None, browser_authorized=False):
        return {
            'connection_type': self.connection_type,
            'label': self.label,
            'allowed': True,
        }

    def get_start_form_schema(self, context=None):
        return []

    def get_settings_schema(self):
        return []

    def validate_setting_update(self, setting_key, value, current_value=None):
        return None, {
            'error_code': 'settings_unknown_key',
            'message': 'Setting key is not supported by this backend.',
        }

    def validate_start_payload(self, data, terminal_id, client_ip, browser_authorized=False, context=None):
        raise NotImplementedError

    def create_bridge(self, session_token, terminal_id, payload):
        raise NotImplementedError

    def connect_bridge(self, bridge, payload, cols, rows):
        raise NotImplementedError

    def prepare_connection_failure(self, sid, bridge, payload, result):
        message = 'Connection failed.'
        error_code = None
        if isinstance(result, dict):
            message = result.get('message', message)
            error_code = result.get('error_code')
        elif result:
            message = str(result)
        return {
            'message': message,
            'error_code': error_code,
            'action_type': None,
            'action_message': None,
            'action_question': None,
            'action_id': None,
        }

    def build_connection_failure(self, sid, bridge, payload, result):
        return self.prepare_connection_failure(sid, bridge, payload, result)

    def execute_backend_action(self, action):
        return {
            'status': 'failed',
            'message': 'Backend action is not supported.',
            'error_code': 'backend_action_unsupported',
        }


class TerminalBackendRegistry:
    _START_FIELD_NAME_PATTERN = re.compile(r'^[a-z][a-z0-9_]*$')
    _START_FIELD_VALUE_TYPES = {'boolean', 'integer', 'number', 'string', 'enum'}
    _START_FIELD_INPUT_TYPES = {'checkbox', 'number', 'password', 'select', 'text'}
    _START_FIELD_ALLOWED_KEYS = {
        'name',
        'label',
        'value_type',
        'input_type',
        'default_value',
        'required',
        'secret',
        'options',
        'min_value',
        'max_value',
        'max_length',
        'max_bytes',
    }
    _START_FIELD_OPTION_ALLOWED_KEYS = {'value', 'label'}

    def __init__(
        self,
        plugins,
        normalize_connection_type,
        default_preference=(),
        known_settings_capabilities=(),
        risk_capability_rules=None,
        mutable_setting_keys=(),
    ):
        self._plugins = {}
        self._default_preference = tuple(default_preference)
        self._known_settings_capabilities = set(known_settings_capabilities)
        self._risk_capability_rules = dict(risk_capability_rules or {})
        self._mutable_setting_keys = set(mutable_setting_keys)
        for plugin in plugins:
            connection_type = getattr(plugin, 'connection_type', None)
            label = getattr(plugin, 'label', None)
            if not isinstance(connection_type, str) or normalize_connection_type(connection_type) != connection_type:
                raise ValueError(f'Invalid terminal backend connection type: {connection_type!r}')
            if connection_type in self._plugins:
                raise ValueError(f'Duplicate terminal backend connection type: {connection_type}')
            if not isinstance(label, str) or not label:
                raise ValueError(f'Invalid terminal backend label for {connection_type}')
            self._plugins[connection_type] = plugin

        for connection_type in self._default_preference:
            if connection_type not in self._plugins:
                raise ValueError(f'Default terminal backend is not registered: {connection_type}')

    def get(self, connection_type):
        return self._plugins.get(connection_type)

    def build_policy_options(self, context=None, browser_authorized=False):
        if context is None:
            context = BackendPolicyContext(
                client_ip='unknown',
                browser_authorized=browser_authorized,
            )
        options = []
        for plugin in self._plugins.values():
            option = plugin.build_policy_option(context=context)
            if not isinstance(option, dict):
                raise ValueError(f'Terminal backend {plugin.connection_type} returned invalid policy option.')
            if option.get('connection_type') != plugin.connection_type:
                raise ValueError(f'Terminal backend {plugin.connection_type} returned mismatched policy option.')
            if not isinstance(option.get('allowed'), bool):
                raise ValueError(f'Terminal backend {plugin.connection_type} returned non-bool allowed flag.')
            raw_start_fields = plugin.get_start_form_schema(context=context)
            if not isinstance(raw_start_fields, list):
                raise ValueError(f'Terminal backend {plugin.connection_type} returned invalid start form schema.')
            start_fields = []
            seen_field_names = set()
            for item in raw_start_fields:
                payload = self._normalize_start_field_schema_item(plugin, item)
                field_name = payload['name']
                if field_name in seen_field_names:
                    raise ValueError(f'Terminal backend {plugin.connection_type} returned duplicate start field.')
                seen_field_names.add(field_name)
                start_fields.append(payload)
            option['start_fields'] = start_fields
            options.append(option)
        return options

    def _normalize_start_field_schema_item(self, plugin, item):
        if isinstance(item, BackendStartFieldSchema):
            payload = item.to_dict()
        elif isinstance(item, dict):
            payload = dict(item)
        else:
            raise ValueError(f'Terminal backend {plugin.connection_type} returned invalid start field schema.')

        unknown_keys = set(payload) - self._START_FIELD_ALLOWED_KEYS
        if unknown_keys:
            raise ValueError(f'Terminal backend {plugin.connection_type} returned unknown start field metadata.')

        field_name = payload.get('name')
        if not isinstance(field_name, str) or not self._START_FIELD_NAME_PATTERN.fullmatch(field_name):
            raise ValueError(f'Terminal backend {plugin.connection_type} returned invalid start field name.')
        value_type = payload.get('value_type')
        if value_type not in self._START_FIELD_VALUE_TYPES:
            raise ValueError(f'Terminal backend {plugin.connection_type} returned invalid start field value type.')
        input_type = payload.get('input_type')
        if input_type not in self._START_FIELD_INPUT_TYPES:
            raise ValueError(f'Terminal backend {plugin.connection_type} returned invalid start field input type.')
        if input_type == 'password' and value_type != 'string':
            raise ValueError(f'Terminal backend {plugin.connection_type} returned invalid password field type.')
        if input_type == 'checkbox' and value_type != 'boolean':
            raise ValueError(f'Terminal backend {plugin.connection_type} returned invalid checkbox field type.')
        if input_type == 'number' and value_type not in {'integer', 'number'}:
            raise ValueError(f'Terminal backend {plugin.connection_type} returned invalid number field type.')

        label = payload.get('label')
        if label is not None and (not isinstance(label, str) or not label):
            raise ValueError(f'Terminal backend {plugin.connection_type} returned invalid start field label.')
        for flag in ('required', 'secret'):
            if flag in payload and not isinstance(payload[flag], bool):
                raise ValueError(f'Terminal backend {plugin.connection_type} returned invalid start field flag.')
            payload[flag] = bool(payload.get(flag))

        if payload['secret']:
            payload.pop('default_value', None)
        elif 'default_value' in payload:
            self._validate_start_field_value(plugin, value_type, payload['default_value'], 'default value')

        options = payload.get('options')
        if input_type == 'select' or value_type == 'enum':
            if not isinstance(options, list) or not options:
                raise ValueError(f'Terminal backend {plugin.connection_type} returned invalid start field options.')
            payload['options'] = self._normalize_start_field_options(plugin, value_type, options)
            if 'default_value' in payload and payload['default_value'] not in [
                option['value'] for option in payload['options']
            ]:
                raise ValueError(f'Terminal backend {plugin.connection_type} returned invalid start field default value.')
        elif options is not None:
            raise ValueError(f'Terminal backend {plugin.connection_type} returned invalid start field options.')

        for key in ('min_value', 'max_value'):
            if key in payload:
                self._validate_start_field_value(plugin, value_type, payload[key], key)
        for key in ('max_length', 'max_bytes'):
            value = payload.get(key)
            if value is not None and (not isinstance(value, int) or value <= 0):
                raise ValueError(f'Terminal backend {plugin.connection_type} returned invalid start field limit.')
        return payload

    def _normalize_start_field_options(self, plugin, value_type, options):
        normalized = []
        seen_values = set()
        for option in options:
            if not isinstance(option, dict):
                raise ValueError(f'Terminal backend {plugin.connection_type} returned invalid start field option.')
            unknown_keys = set(option) - self._START_FIELD_OPTION_ALLOWED_KEYS
            if unknown_keys:
                raise ValueError(f'Terminal backend {plugin.connection_type} returned unknown start field option metadata.')
            if 'value' not in option:
                raise ValueError(f'Terminal backend {plugin.connection_type} returned invalid start field option.')
            value = option['value']
            self._validate_start_field_value(plugin, value_type, value, 'option value')
            if value in seen_values:
                raise ValueError(f'Terminal backend {plugin.connection_type} returned duplicate start field option.')
            seen_values.add(value)
            payload = {'value': value}
            label = option.get('label')
            if label is not None:
                if not isinstance(label, str) or not label:
                    raise ValueError(f'Terminal backend {plugin.connection_type} returned invalid start field option label.')
                payload['label'] = label
            normalized.append(payload)
        return normalized

    def _validate_start_field_value(self, plugin, value_type, value, label):
        if value_type == 'boolean':
            valid = isinstance(value, bool)
        elif value_type == 'integer':
            valid = isinstance(value, int) and not isinstance(value, bool)
        elif value_type == 'number':
            valid = isinstance(value, (int, float)) and not isinstance(value, bool)
        elif value_type in {'string', 'enum'}:
            valid = isinstance(value, str)
        else:
            valid = False
        if not valid:
            raise ValueError(f'Terminal backend {plugin.connection_type} returned invalid start field {label}.')

    def build_settings_schema(self):
        schema = []
        seen_keys = set()
        for plugin in self._plugins.values():
            for item in plugin.get_settings_schema():
                payload = self._normalize_settings_schema_item(plugin, item)
                setting_key = payload['setting_key']
                if setting_key in seen_keys:
                    raise ValueError(f'Duplicate backend setting key: {setting_key}')
                seen_keys.add(setting_key)
                schema.append(payload)
        return schema

    def _normalize_settings_schema_item(self, plugin, item):
        if isinstance(item, BackendSettingSchema):
            payload = item.to_dict(plugin_connection_type=plugin.connection_type)
        elif isinstance(item, dict):
            payload = dict(item)
            payload.setdefault('connection_type', plugin.connection_type)
        else:
            raise ValueError(f'Terminal backend {plugin.connection_type} returned invalid settings schema.')

        setting_key = payload.get('setting_key')
        if not isinstance(setting_key, str) or not setting_key.startswith(f'{plugin.connection_type}.'):
            raise ValueError(f'Terminal backend {plugin.connection_type} returned invalid setting key.')
        if payload.get('connection_type') != plugin.connection_type:
            raise ValueError(f'Terminal backend {plugin.connection_type} returned mismatched settings schema.')
        if payload.get('value_type') not in {'boolean', 'integer', 'number', 'string', 'enum'}:
            raise ValueError(f'Terminal backend {plugin.connection_type} returned invalid setting value type.')
        if payload.get('risk_level') not in {'low', 'medium', 'high'}:
            raise ValueError(f'Terminal backend {plugin.connection_type} returned invalid setting risk level.')
        required_capability = payload.get('required_capability')
        if not isinstance(required_capability, str) or not required_capability:
            raise ValueError(f'Terminal backend {plugin.connection_type} returned invalid setting capability.')
        if self._known_settings_capabilities and required_capability not in self._known_settings_capabilities:
            raise ValueError(f'Terminal backend {plugin.connection_type} returned unknown setting capability.')
        allowed_capabilities = self._risk_capability_rules.get(payload.get('risk_level'))
        if allowed_capabilities and required_capability not in allowed_capabilities:
            raise ValueError(f'Terminal backend {plugin.connection_type} returned mismatched setting risk/capability.')

        for flag in (
            'restart_required',
            'secret',
            'redact_in_audit',
            'readonly_when_remote',
            'mutable',
        ):
            payload[flag] = bool(payload.get(flag))
        if payload['mutable'] and setting_key not in self._mutable_setting_keys:
            raise ValueError(f'Terminal backend {plugin.connection_type} returned unauthorized mutable setting.')
        if payload['secret']:
            payload.pop('default_value', None)
        if payload.get('storage_owner') not in {'core', 'plugin_external'}:
            raise ValueError(f'Terminal backend {plugin.connection_type} returned invalid storage owner.')
        if payload.get('storage_scope') not in {'runtime', 'persistent', 'external'}:
            raise ValueError(f'Terminal backend {plugin.connection_type} returned invalid storage scope.')
        if payload.get('apply_scope') not in {'live', 'next_connection', 'restart'}:
            raise ValueError(f'Terminal backend {plugin.connection_type} returned invalid apply scope.')
        allowed_values = payload.get('allowed_values')
        if allowed_values is not None and not isinstance(allowed_values, list):
            raise ValueError(f'Terminal backend {plugin.connection_type} returned invalid allowed values.')
        return payload

    def get_default_connection(self, allowed_connections):
        for connection_type in self._default_preference:
            if allowed_connections.get(connection_type):
                return connection_type
        for connection_type, allowed in allowed_connections.items():
            if allowed:
                return connection_type
        if self._default_preference:
            return self._default_preference[0]
        return next(iter(self._plugins), None)
