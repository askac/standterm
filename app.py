import os
import sys
import subprocess
import base64
import logging
import secrets
import socket
import time
import argparse
import shutil
import re
import ipaddress
import json
import hmac
import hashlib
import threading
import shlex
import struct
import urllib.parse
import atexit
import tempfile
from collections import deque
from pathlib import Path, PurePosixPath
from functools import partial
from agent_tunnel import AgentTunnel, tunnel_ingress
from ssh_tunnels import UserTunnel, parse_tunnel_spec, USER_TUNNEL_MAX_ACTIVE, USER_TUNNEL_MAX_RECORDS
from core_version import CORE_VERSION
from scripts.image_preview import MAX_REQUEST_BYTES as IMAGE_PREVIEW_MAX_REQUEST_BYTES, validate_preview
from terminal_capabilities import build_capability_response
from flask import Flask, Response, render_template, request, abort, make_response, redirect, send_file, jsonify, stream_with_context
from flask_socketio import SocketIO, ConnectionRefusedError
from external_agent_dispatch import ExternalAgentCommandDispatcher
from external_agent_handlers import (
    ExternalAgentBasicCommandHandlers,
    ExternalAgentLifecycleCommandHandlers,
    ExternalAgentMirrorScreenRenderHandler,
    ExternalAgentReadCommandRouter,
    ExternalAgentRenderCommandHandler,
    ExternalAgentScreenCommandHandler,
    ExternalAgentSendActionExecutor,
    ExternalAgentSendResponseBuilder,
    ExternalAgentTailCommandHandler,
    ExternalAgentWaitCommandHandler,
)
from external_agent_protocol import (
    EXTERNAL_AGENT_CAPABILITIES,
    EXTERNAL_AGENT_PROTOCOL_VERSION,
    EXTERNAL_AGENT_SEQUENCE_OPS,
    EXTERNAL_AGENT_SEND_INPUT_KINDS,
    apply_external_agent_screen_options,
    external_agent_flag_enabled,
    parse_external_agent_screen_options as parse_external_agent_screen_options_payload,
    parse_external_agent_screen_quiet_ms as parse_external_agent_screen_quiet_ms_payload,
    parse_external_agent_sequence_steps as parse_external_agent_sequence_steps_payload,
    parse_external_agent_send_capture_settle_ms as parse_external_agent_send_capture_settle_ms_payload,
    parse_external_agent_send_capture_wait_ms as parse_external_agent_send_capture_wait_ms_payload,
    parse_external_agent_send_input as parse_external_agent_send_input_payload,
    parse_external_agent_tail_wait_ms as parse_external_agent_tail_wait_ms_payload,
    parse_external_agent_wait_condition,
    should_external_agent_capture_send,
    should_external_agent_strip_ansi,
    should_external_agent_submit_after,
)
from terminal_backends import (
    BackendAction,
    BackendActionStore,
    BackendPolicyContext,
    BackendSettingSchema,
    BackendStartFieldSchema,
    LocalFileTransferError,
    LocalShellBackendPlugin,
    LocalShellBridge,
    SFTPTransferError,
    SSHBackendPlugin,
    SSHBridge,
    TelnetBackendPlugin,
    TelnetBridge,
    TerminalBackendPlugin,
    TerminalBackendRegistry,
    TerminalBridge,
    TerminalBridgeRuntime,
    UARTBackendPlugin,
    UARTBridge,
)
from runtime_logging import log_message
from terminal_backends.ssh import SSH_BROWSER_KEY_ID_PATTERN, SSH_BROWSER_KEY_ID_MAX_LENGTH, SSH_LOGIN_MAX_PASSWORD_BYTES
from session_recovery import (
    SessionRecoveryCredentialStore,
    SessionRecoveryError,
    SessionRecoveryService,
)

paramiko = None
serial_module = None
serial_list_ports_module = None

APP_NAME = 'StandTerm'
ENV_PREFIX = 'STANDTERM'

def get_prefixed_env(name, default=''):
    return os.getenv(f'{ENV_PREFIX}_{name}', default)

def is_prefixed_env_enabled(name):
    return get_prefixed_env(name).strip().lower() in {'1', 'true', 'yes', 'on'}

def get_prefixed_env_name(name):
    return f'{ENV_PREFIX}_{name}'

ASYNC_MODE = get_prefixed_env('ASYNC_MODE').strip().lower()
if not ASYNC_MODE:
    ASYNC_MODE = 'threading'

if ASYNC_MODE == 'eventlet':
    try:
        import eventlet
        eventlet.monkey_patch()
    except Exception as exc:
        log_message(f"[!] Eventlet unavailable ({exc}); falling back to threading.", file=sys.stderr)
        ASYNC_MODE = 'threading'

app = Flask(__name__, static_url_path='/static', static_folder='static')
app.config['SECRET_KEY'] = secrets.token_hex(16)
ACCESS_TOKEN = secrets.token_urlsafe(16)
LAUNCHER_SHUTDOWN_TOKEN = secrets.token_urlsafe(32)
LAUNCHER_INSTANCE_ID = secrets.token_urlsafe(12)
BROWSER_AUTH_GRANT_TOKEN = None
BROWSER_AUTH_GRANT_EXPIRES_AT = 0
BROWSER_AUTH_GRANT_TTL_SECONDS = 120
BROWSER_AUTH_GRANT_USED = False
BROWSER_AUTH_GRANT_LOCK = threading.Lock()
SERVER_STARTED_AT = time.time()
logging.getLogger('werkzeug').setLevel(logging.ERROR)

# Default to threading for consistent cross-platform behavior.
socketio = SocketIO(app, async_mode=ASYNC_MODE, logger=False, engineio_logger=False)
access_window_process = None
access_window_process_lock = threading.Lock()
windows_proxy_bypass_state = None
windows_proxy_bypass_lock = threading.Lock()

# SSH Configuration
SSH_HOST = '127.0.0.1'
SSH_PORT = 22
SSH_USER = os.getenv('USER', 'aska')
DEFAULT_BIND_HOST = get_prefixed_env('HOST').strip()
try:
    DEFAULT_PORT = int(get_prefixed_env('PORT', '5000'))
except ValueError:
    raise SystemExit('STANDTERM_PORT must be an integer from 1 to 65535.') from None
AGENT_EXTERNAL_DEV_TOKEN_ENABLED = is_prefixed_env_enabled('AGENT_DEV_TOKEN')

def parse_optional_seconds_env(name, default=None):
    raw_value = get_prefixed_env(name).strip().lower()
    env_name = get_prefixed_env_name(name)
    if not raw_value:
        return default
    if raw_value in {'0', 'none', 'session', 'disconnect', 'off'}:
        return None
    try:
        seconds = int(raw_value)
    except ValueError:
        log_message(f"[!] Ignoring invalid {env_name}={raw_value!r}; expected seconds or 'session'.", file=sys.stderr)
        return default
    if seconds < 0:
        log_message(f"[!] Ignoring invalid {env_name}={raw_value!r}; expected a non-negative value.", file=sys.stderr)
        return default
    return seconds

def parse_positive_int_env(name, default):
    raw_value = get_prefixed_env(name).strip()
    env_name = get_prefixed_env_name(name)
    if not raw_value:
        return default
    try:
        value = int(raw_value)
    except ValueError:
        log_message(f"[!] Ignoring invalid {env_name}={raw_value!r}; expected a positive integer.", file=sys.stderr)
        return default
    if value <= 0:
        log_message(f"[!] Ignoring invalid {env_name}={raw_value!r}; expected a positive integer.", file=sys.stderr)
        return default
    return value

SSH_TERM = 'xterm-256color'
MAX_SSH_INPUT_BYTES = 65536
MAX_PASSWORD_BYTES = SSH_LOGIN_MAX_PASSWORD_BYTES
MAX_HOST_LENGTH = 255
MAX_USERNAME_LENGTH = 128
SESSION_COOKIE_NAME = 'standterm_session'
SESSION_COOKIE_MAX_AGE = 12 * 60 * 60
SESSION_RENEW_INTERVAL_SECONDS = 5 * 60
SESSION_CLEANUP_INTERVAL_SECONDS = 60
LOCALHOST_KEY_SETUP_TTL_SECONDS = 120
SSH_BROWSER_SIGN_TIMEOUT_SECONDS = 15
SSH_BROWSER_SIGN_FAILURE_MESSAGE_MAX_LENGTH = 160
SSH_BROWSER_SIGN_REQUEST_EVENT = 'ssh_browser_sign_request'
SSH_BROWSER_SIGN_RESPONSE_EVENT = 'ssh_browser_sign_response'
SFTP_BROWSE_REQUEST_EVENT = 'sftp_browse_request'
SFTP_BROWSE_RESULT_EVENT = 'sftp_browse_result'
SFTP_UPLOAD_TICKET_REQUEST_EVENT = 'sftp_upload_ticket_request'
SFTP_UPLOAD_TICKET_RESULT_EVENT = 'sftp_upload_ticket_result'
SFTP_DOWNLOAD_TICKET_REQUEST_EVENT = 'sftp_download_ticket_request'
SFTP_DOWNLOAD_TICKET_RESULT_EVENT = 'sftp_download_ticket_result'
SFTP_FILE_ACTION_REQUEST_EVENT = 'sftp_file_action_request'
SFTP_FILE_ACTION_RESULT_EVENT = 'sftp_file_action_result'
FILES_COPY_REQUEST_EVENT = 'files_copy_request'
FILES_COPY_CANCEL_REQUEST_EVENT = 'files_copy_cancel_request'
FILES_COPY_RESULT_EVENT = 'files_copy_result'
SFTP_UPLOAD_TICKET_TTL_SECONDS = 60
SFTP_DOWNLOAD_TICKET_TTL_SECONDS = 60
SFTP_MAX_UPLOAD_BYTES = parse_positive_int_env('SFTP_MAX_UPLOAD_BYTES', 512 * 1024 * 1024)
MIN_TERMINAL_COLS = 2
MAX_TERMINAL_COLS = 500
MIN_TERMINAL_ROWS = 2
MAX_TERMINAL_ROWS = 500
CONNECTION_TYPE_SSH = 'ssh'
CONNECTION_TYPE_LOCAL_SHELL = 'local_shell'
CONNECTION_TYPE_UART = 'uart'
LOCAL_SHELL_KIND_BASH = 'bash'
LOCAL_SHELL_KIND_CMD = 'cmd'
LOCAL_SHELL_KIND_POWERSHELL = 'powershell'
WSL_LOCAL_SHELL_KINDS = (
    LOCAL_SHELL_KIND_BASH,
    LOCAL_SHELL_KIND_CMD,
    LOCAL_SHELL_KIND_POWERSHELL,
)
CONNECTION_TYPES = (
    CONNECTION_TYPE_SSH,
    CONNECTION_TYPE_LOCAL_SHELL,
    CONNECTION_TYPE_UART,
    'telnet',
)
RESERVED_BACKEND_PAYLOAD_KEYS = {
    'connection_type',
    'terminal_id',
    'owner_session',
    'session_token',
    'agent_notes',
    'agent_mode_limit',
    'agent_history',
}
ALLOWED_CONNECTION_ACTION_TYPES = {
    'offer_localhost_key_setup',
    'confirm_ssh_host_key',
    'forget_ssh_host_key',
}
TERMINAL_ID_MAIN = 'main'
MAX_TERMINAL_ID_LENGTH = 64
MAX_TERMINALS_PER_CLIENT = 12
MAX_TERMINAL_REPLAY_EVENTS = 1000
MAX_TERMINAL_REPLAY_BYTES = 200000
# Multiples of the replay limits that a browser may keep for Agent reads.
AGENT_HISTORY_SCALES = {'standard': 1, 'large': 5, 'maximum': 20}
AGENT_MODE_DISABLED = 'disabled'
AGENT_MODE_OBSERVE = 'observe'
AGENT_MODE_APPROVAL_PENDING = 'approval_pending'
AGENT_MODE_DIRECT_ACTIVE = 'direct_active'
AGENT_MODE_PAUSED = 'paused'
AGENT_CLIENT_MODE_MAP = {
    'disabled': AGENT_MODE_DISABLED,
    'observe': AGENT_MODE_OBSERVE,
    'approval': AGENT_MODE_APPROVAL_PENDING,
    'approval_pending': AGENT_MODE_APPROVAL_PENDING,
    'direct': AGENT_MODE_DIRECT_ACTIVE,
    'direct_active': AGENT_MODE_DIRECT_ACTIVE,
}
# Permissions a connection profile may set as its limit, from least to most access.
AGENT_MODE_LIMITS = (AGENT_MODE_OBSERVE, AGENT_MODE_APPROVAL_PENDING, AGENT_MODE_DIRECT_ACTIVE)
AGENT_ACTION_TERMINAL_INPUT = 'terminal_input'
AGENT_ACTION_FILE_COPY = 'file_copy'
AGENT_STATUS_PENDING_APPROVAL = 'pending_approval'
AGENT_STATUS_DIRECT_PENDING = 'direct_pending'
AGENT_STATUS_APPROVED = 'approved'
AGENT_STATUS_RUNNING = 'running'
AGENT_STATUS_COMMITTING = 'committing'
AGENT_STATUS_COMPLETED = 'completed'
AGENT_STATUS_FAILED = 'failed'
AGENT_STATUS_REJECTED = 'rejected'
AGENT_STATUS_WRITABLE = {
    AGENT_STATUS_APPROVED,
    AGENT_STATUS_DIRECT_PENDING,
}
AGENT_STATUS_OPEN = {
    AGENT_STATUS_PENDING_APPROVAL,
    AGENT_STATUS_DIRECT_PENDING,
    AGENT_STATUS_APPROVED,
    AGENT_STATUS_RUNNING,
}
AGENT_STATUS_RETAINED = AGENT_STATUS_OPEN | {AGENT_STATUS_COMMITTING}
AGENT_FILE_COPY_EVENT_BROWSER_APPROVE = 'browser_approve'
AGENT_FILE_COPY_EVENT_BROWSER_REJECT = 'browser_reject'
AGENT_FILE_COPY_EVENT_START = 'start'
AGENT_FILE_COPY_EVENT_CANCEL = 'cancel'
AGENT_FILE_COPY_EVENT_EXECUTION_FAILED = 'execution_failed'
AGENT_FILE_COPY_EVENT_BEGIN_COMMIT = 'begin_commit'
AGENT_FILE_COPY_EVENT_PUBLISH_CONFIRMED = 'publish_confirmed'
AGENT_FILE_COPY_EVENT_PUBLISH_FAILED = 'publish_failed'
AGENT_FILE_COPY_EVENT_PUBLISH_UNKNOWN = 'publish_unknown'
AGENT_FILE_COPY_TRANSITIONS = {
    AGENT_STATUS_PENDING_APPROVAL: {
        AGENT_FILE_COPY_EVENT_BROWSER_APPROVE: AGENT_STATUS_APPROVED,
        AGENT_FILE_COPY_EVENT_BROWSER_REJECT: AGENT_STATUS_REJECTED,
        AGENT_FILE_COPY_EVENT_CANCEL: AGENT_STATUS_FAILED,
    },
    AGENT_STATUS_APPROVED: {
        AGENT_FILE_COPY_EVENT_START: AGENT_STATUS_RUNNING,
        AGENT_FILE_COPY_EVENT_CANCEL: AGENT_STATUS_FAILED,
        AGENT_FILE_COPY_EVENT_EXECUTION_FAILED: AGENT_STATUS_FAILED,
    },
    AGENT_STATUS_RUNNING: {
        AGENT_FILE_COPY_EVENT_CANCEL: AGENT_STATUS_FAILED,
        AGENT_FILE_COPY_EVENT_EXECUTION_FAILED: AGENT_STATUS_FAILED,
        AGENT_FILE_COPY_EVENT_BEGIN_COMMIT: AGENT_STATUS_COMMITTING,
    },
    AGENT_STATUS_COMMITTING: {
        AGENT_FILE_COPY_EVENT_PUBLISH_CONFIRMED: AGENT_STATUS_COMPLETED,
        AGENT_FILE_COPY_EVENT_PUBLISH_FAILED: AGENT_STATUS_FAILED,
        AGENT_FILE_COPY_EVENT_PUBLISH_UNKNOWN: AGENT_STATUS_FAILED,
    },
}
AGENT_FILE_COPY_AUDITED_EVENTS = {
    AGENT_FILE_COPY_EVENT_BROWSER_APPROVE,
    AGENT_FILE_COPY_EVENT_BROWSER_REJECT,
    AGENT_FILE_COPY_EVENT_CANCEL,
    AGENT_FILE_COPY_EVENT_EXECUTION_FAILED,
    AGENT_FILE_COPY_EVENT_PUBLISH_CONFIRMED,
    AGENT_FILE_COPY_EVENT_PUBLISH_FAILED,
    AGENT_FILE_COPY_EVENT_PUBLISH_UNKNOWN,
}
AGENT_EVENT_ATTACH = 'agent_attach'
AGENT_EVENT_DETACH = 'agent_detach'
AGENT_EVENT_MODE_SET = 'agent_mode_set'
AGENT_EVENT_PAUSE = 'agent_pause'
AGENT_EVENT_RESUME = 'agent_resume'
AGENT_EVENT_SUGGESTION_REQUEST = 'agent_suggestion_request'
AGENT_EVENT_PROVIDER_RUN_REQUEST = 'agent_provider_run_request'
AGENT_EVENT_ACTION_APPROVE = 'agent_action_approve'
AGENT_EVENT_ACTION_REJECT = 'agent_action_reject'
AGENT_EVENT_ACTION_CANCEL = 'agent_action_cancel'
AGENT_EVENT_VIEWPORT_SNAPSHOT = 'agent_viewport_snapshot'
AGENT_EVENT_VIEWPORT_RENDER_REQUEST = 'agent_viewport_render_request'
AGENT_EVENT_VIEWPORT_RENDER_RESULT = 'agent_viewport_render_result'
AGENT_EVENT_STATE = 'agent_state'
AGENT_EVENT_ACTION_REQUEST = 'agent_action_request'
AGENT_EVENT_ACTION_RESULT = 'agent_action_result'
AGENT_EVENT_VIEWPORT_SNAPSHOT_RESULT = 'agent_viewport_snapshot_result'
AGENT_EVENT_PRIVACY_SET = 'agent_privacy_set'
AGENT_EVENT_EXTERNAL_TOKEN_STATE = 'agent_external_token_state'
OPERATOR_OBSERVATION_EVENT_START = 'operator_observation_start'
OPERATOR_OBSERVATION_EVENT_STOP = 'operator_observation_stop'
OPERATOR_OBSERVATION_EVENT_MARK = 'operator_observation_mark'
OPERATOR_OBSERVATION_EVENT_STATE_REQUEST = 'operator_observation_state_request'
OPERATOR_OBSERVATION_EVENT_STATE = 'operator_observation_state'
SETTINGS_EVENT_SNAPSHOT_REQUEST = 'settings_snapshot_request'
SETTINGS_EVENT_SNAPSHOT = 'settings_snapshot'
SETTINGS_EVENT_UPDATE_REQUEST = 'settings_update_request'
SETTINGS_EVENT_UPDATE_RESULT = 'settings_update_result'
SETTINGS_EVENT_ADMIN_GRANT_REQUEST = 'settings_admin_grant_request'
SETTINGS_EVENT_ADMIN_GRANT_REVOKE = 'settings_admin_grant_revoke'
SETTINGS_EVENT_ADMIN_GRANT_RESULT = 'settings_admin_grant'
SETTINGS_VERSION = 1
SETTINGS_ADMIN_GRANT_TTL_SECONDS = 120
SETTINGS_AUDIT_EVENTS = 500
SETTING_DEFAULT_CONNECTION_TYPE = 'default_connection_type'
SETTING_SSH_DEFAULT_HOST = 'ssh.default_host'
SETTING_SSH_DEFAULT_PORT = 'ssh.default_port'
SETTING_SSH_DEFAULT_USER = 'ssh.default_user'
SETTING_LOCAL_SHELL_DEFAULT_KIND = 'local_shell.default_kind'
SETTING_UART_DEFAULT_BAUD_RATE = 'uart.default_baud_rate'
CAPABILITY_SETTINGS_VIEW = 'settings_view'
CAPABILITY_SETTINGS_UPDATE_LOW_RISK = 'settings_update_low_risk'
CAPABILITY_SETTINGS_UPDATE_HIGH_RISK = 'settings_update_high_risk'
CAPABILITY_SETTINGS_AUTH_MANAGE = 'settings_auth_manage'
SETTINGS_KNOWN_UPDATE_CAPABILITIES = (
    CAPABILITY_SETTINGS_UPDATE_LOW_RISK,
    CAPABILITY_SETTINGS_UPDATE_HIGH_RISK,
)
SETTINGS_RISK_CAPABILITY_RULES = {
    'low': {CAPABILITY_SETTINGS_UPDATE_LOW_RISK},
    'medium': {CAPABILITY_SETTINGS_UPDATE_HIGH_RISK},
    'high': {CAPABILITY_SETTINGS_UPDATE_HIGH_RISK},
}
SETTINGS_AUDIT_GRANT_CREATED = 'settings_grant_created'
SETTINGS_AUDIT_GRANT_DENIED = 'settings_grant_denied'
SETTINGS_AUDIT_GRANT_USED = 'settings_grant_used'
SETTINGS_AUDIT_GRANT_EXPIRED = 'settings_grant_expired'
SETTINGS_AUDIT_GRANT_REVOKED = 'settings_grant_revoked'
SETTINGS_AUDIT_UPDATE_SUCCEEDED = 'settings_update_succeeded'
SETTINGS_AUDIT_UPDATE_DENIED = 'settings_update_denied'
SETTINGS_AUDIT_UPDATE_FAILED = 'settings_update_failed'
AGENT_ERROR_NOT_ATTACHED = 'agent_not_attached'
AGENT_ERROR_PAUSED = 'agent_paused'
AGENT_ERROR_STALE_EPOCH = 'agent_stale_epoch'
AGENT_ERROR_ACTION_NOT_FOUND = 'agent_action_not_found'
AGENT_ERROR_STALE_ACTION = 'agent_stale_action'
AGENT_ERROR_ACTION_NOT_WRITABLE = 'agent_action_not_writable'
AGENT_ERROR_TERMINAL_MISMATCH = 'agent_terminal_mismatch'
AGENT_ERROR_TERMINAL_NOT_FOUND = 'terminal_not_found'
AGENT_ERROR_ACTION_INVALID_DATA = 'agent_action_invalid_data'
AGENT_ERROR_ACTION_TOO_LARGE = 'agent_action_too_large'
AGENT_ERROR_INVALID_MODE = 'agent_invalid_mode'
AGENT_ERROR_MODE_LIMITED = 'agent_mode_limited'
AGENT_ERROR_ACTION_NOT_ALLOWED = 'agent_action_not_allowed'
AGENT_ERROR_MODE_NOT_WRITABLE = 'agent_mode_not_writable'
AGENT_ERROR_ACTION_NOT_PENDING = 'agent_action_not_pending'
AGENT_ERROR_SNAPSHOT_INVALID = 'agent_snapshot_invalid'
AGENT_ERROR_SNAPSHOT_TOO_LARGE = 'agent_snapshot_too_large'
AGENT_ERROR_SNAPSHOT_STALE = 'agent_snapshot_stale'
AGENT_ERROR_RENDER_INVALID = 'agent_render_invalid'
AGENT_ERROR_RENDER_TOO_LARGE = 'agent_render_too_large'
AGENT_ERROR_RENDER_TIMEOUT = 'agent_render_timeout'
AGENT_ERROR_RENDER_STALE = 'agent_render_stale'
AGENT_ERROR_RENDER_NOT_VISIBLE = 'agent_render_not_visible'
AGENT_ERROR_PRIVACY_BLOCKED = 'agent_privacy_blocked'
AGENT_ERROR_STALE_MODE_VERSION = 'agent_stale_mode_version'
AGENT_ERROR_STALE_PROPOSAL = 'agent_stale_proposal'
AGENT_ERROR_PROVIDER_UNAVAILABLE = 'agent_provider_unavailable'
AGENT_ERROR_PROVIDER_FAILED = 'agent_provider_failed'
AGENT_ERROR_PROVIDER_TIMEOUT = 'agent_provider_timeout'
AGENT_ERROR_PROVIDER_INVALID_PROPOSAL = 'agent_provider_invalid_proposal'
AGENT_ERROR_EXTERNAL_AGENT_UNAUTHORIZED = 'agent_external_unauthorized'
AGENT_ERROR_EXTERNAL_AGENT_EXPIRED = 'agent_external_expired'
AGENT_ERROR_EXTERNAL_AGENT_REVOKED = 'agent_external_revoked'
AGENT_ERROR_EXTERNAL_AGENT_DISCONNECTED = 'agent_external_disconnected'
AGENT_ERROR_EXTERNAL_AGENT_ORIGIN_BLOCKED = 'agent_external_origin_blocked'
AGENT_ERROR_EXTERNAL_AGENT_DISABLED = 'agent_external_disabled'
AGENT_ERROR_HUMAN_INPUT_ACTIVE = 'agent_human_input_active'
AGENT_ERROR_FILE_COPY_BUSY = 'file_copy_busy'
AGENT_ERROR_FILE_COPY_CANCELLED = 'file_copy_cancelled_by_operator'
AGENT_ERROR_FILE_COPY_PUBLISH_OUTCOME_UNKNOWN = 'file_copy_publish_outcome_unknown'
AGENT_REASON_DETACHED = 'agent_detached'
AGENT_REASON_DISABLED = 'agent_disabled'
AGENT_REASON_MODE_CHANGED = 'agent_mode_changed'
AGENT_REASON_DISCONNECTED = 'agent_disconnected'
AGENT_REASON_TERMINAL_CLOSED = 'terminal_closed'
AGENT_REASON_INVALIDATED = 'agent_invalidated'
AGENT_RUN_STATUS_REQUESTED = 'requested'
AGENT_RUN_STATUS_RUNNING = 'running'
AGENT_RUN_STATUS_COMPLETED = 'completed'
AGENT_RUN_STATUS_FAILED = 'failed'
AGENT_RUN_STATUS_TIMEOUT = 'timeout'
AGENT_RUN_STATUS_CANCELLED = 'cancelled'
AGENT_MAX_INPUT_BYTES = 4096
AGENT_NOTES_MAX_CHARS = 2000
AGENT_INPUT_CHUNK_BYTES = 256
AGENT_AUDIT_EVENTS = 200
AGENT_AUDIT_TTL_SECONDS = 12 * 60 * 60
AGENT_PREVIEW_CHARS = 160
AGENT_ACTION_MAX_RECORDS = 256
AGENT_FILE_COPY_MAX_BACKGROUND_WORKERS = 4
AGENT_FILE_COPY_PROGRESS_EMIT_BYTES = 1024 * 1024
AGENT_FILE_COPY_PROGRESS_EMIT_SECONDS = 1.0
FILES_COPY_JOB_TTL_SECONDS = 10 * 60
FILES_COPY_JOB_MAX_RECORDS = 128
FILES_COPY_EVENT_BEGIN_COMMIT = 'begin_commit'
FILES_COPY_EVENT_CANCEL = 'cancel'
FILES_COPY_EVENT_COMPLETE = 'complete'
FILES_COPY_EVENT_FAIL = 'fail'
FILES_COPY_TRANSITIONS = {
    'running': {
        FILES_COPY_EVENT_BEGIN_COMMIT: 'committing',
        FILES_COPY_EVENT_CANCEL: 'cancelled',
        FILES_COPY_EVENT_FAIL: 'failed',
    },
    'committing': {
        FILES_COPY_EVENT_COMPLETE: 'completed',
        FILES_COPY_EVENT_FAIL: 'failed',
    },
}
AGENT_TRANSCRIPT_TTL_SECONDS = 30 * 60
AGENT_TRANSCRIPT_MAX_EVENTS = 400
AGENT_TRANSCRIPT_MAX_BYTES = 120000
AGENT_TRANSCRIPT_MAX_EVENT_BYTES = 4096
AGENT_USER_INPUT_METADATA_TTL_SECONDS = 30 * 60
AGENT_USER_INPUT_METADATA_MAX_EVENTS = 400
AGENT_USER_INPUT_PREVIEW_CHARS = 80
AGENT_PRIVACY_NORMAL = 'normal'
AGENT_PRIVACY_PRIVATE_INPUT = 'private_input'
AGENT_PRIVACY_PASTE_REVIEW = 'paste_review'
AGENT_PRIVACY_PAUSED = 'paused'
AGENT_PRIVACY_STATES = {
    AGENT_PRIVACY_NORMAL,
    AGENT_PRIVACY_PRIVATE_INPUT,
    AGENT_PRIVACY_PASTE_REVIEW,
    AGENT_PRIVACY_PAUSED,
}
AGENT_CONTEXT_BLOCKING_PRIVACY_STATES = {
    AGENT_PRIVACY_PRIVATE_INPUT,
    AGENT_PRIVACY_PASTE_REVIEW,
    AGENT_PRIVACY_PAUSED,
}
AGENT_VIEWPORT_SNAPSHOT_TTL_SECONDS = 5 * 60
AGENT_VIEWPORT_SNAPSHOT_MAX_BYTES = 120000
AGENT_VIEWPORT_SNAPSHOT_MAX_LINE_BYTES = 4096
AGENT_VIEWPORT_RENDER_REQUEST_TTL_SECONDS = 10
AGENT_VIEWPORT_RENDER_WAIT_MS = 3000
AGENT_VIEWPORT_RENDER_MAX_WAIT_MS = 10000
AGENT_VIEWPORT_RENDER_MAX_IMAGE_BYTES = 1024 * 1024
AGENT_VIEWPORT_RENDER_MAX_PIXELS = 4096 * 4096
AGENT_EXTERNAL_ATTACH_TOKEN_IDLE_TIMEOUT_SECONDS = parse_optional_seconds_env(
    'AGENT_EXTERNAL_IDLE_TIMEOUT_SECONDS',
    default=5 * 60,
)
AGENT_EXTERNAL_ATTACH_TOKEN_IDLE_TIMEOUT_MULTIPLIERS = {1, 3}
AGENT_EXTERNAL_RECOMMENDED_KEEPALIVE_MAX_MS = 60000
AGENT_EXTERNAL_TAIL_MAX_EVENTS = 200
AGENT_EXTERNAL_TAIL_MAX_WAIT_MS = 30000
AGENT_EXTERNAL_SCREEN_MAX_QUIET_MS = 5000
AGENT_HUMAN_INPUT_LEASE_SECONDS = 2.0
AGENT_AUDIT_VIEWER_ATTACH = 'viewer_attach'
AGENT_AUDIT_VIEWER_DETACH = 'viewer_detach'
AGENT_AUDIT_MODE_SET = 'mode_set'
AGENT_AUDIT_PAUSE = 'pause'
AGENT_AUDIT_RESUME = 'resume'
AGENT_AUDIT_PRIVACY_SET = 'privacy_set'
AGENT_AUDIT_PROVIDER_RUN_REQUEST = 'provider_run_request'
AGENT_AUDIT_PROVIDER_RUN_START = 'provider_run_start'
AGENT_AUDIT_PROVIDER_RUN_COMPLETE = 'provider_run_complete'
AGENT_AUDIT_PROVIDER_RUN_ERROR = 'provider_run_error'
AGENT_AUDIT_EXTERNAL_AGENT_TOKEN_CREATED = 'external_agent_token_created'
AGENT_AUDIT_EXTERNAL_AGENT_ATTACHED = 'external_agent_attached'
AGENT_AUDIT_EXTERNAL_AGENT_REVOKED = 'external_agent_revoked'
AGENT_AUDIT_EXTERNAL_AGENT_SCREEN = 'external_agent_screen'
AGENT_AUDIT_EXTERNAL_AGENT_RENDER = 'external_agent_render'
AGENT_AUDIT_EXTERNAL_AGENT_TAIL = 'external_agent_tail'
AGENT_AUDIT_EXTERNAL_AGENT_WAIT = 'external_agent_wait'
AGENT_AUDIT_EXTERNAL_AGENT_SEQUENCE = 'external_agent_sequence'
AGENT_AUDIT_EXTERNAL_AGENT_SEND = 'external_agent_send'
AGENT_AUDIT_EXTERNAL_AGENT_FILE_COPY = 'external_agent_file_copy'
AGENT_AUDIT_CONTEXT_BUILT = 'context_built'
AGENT_AUDIT_PROPOSAL_CREATED = 'proposal_created'
AGENT_AUDIT_ACTION_APPROVE = 'action_approve'
AGENT_AUDIT_ACTION_REJECT = 'action_reject'
AGENT_AUDIT_ACTION_CANCEL = 'action_cancel'
AGENT_AUDIT_ACTION_RESULT = 'action_result'
AGENT_AUDIT_DIRECT_WRITE = 'direct_write'
AGENT_AUDIT_TERMINAL_CLEANUP = 'terminal_cleanup'
AGENT_AUDIT_ERROR = 'error'
AGENT_EXTERNAL_SEND_CAPTURE_DEFAULT_WAIT_MS = 3000
AGENT_EXTERNAL_SEND_CAPTURE_DEFAULT_SETTLE_MS = 150
AGENT_EXTERNAL_SEND_CAPTURE_MAX_SETTLE_MS = 5000
AGENT_EXTERNAL_SEQUENCE_MAX_STEPS = 16
AGENT_RENDER_MODE_AUTO = 'auto'
AGENT_RENDER_MODE_VISIBLE_XTERM_PNG = 'visible_xterm_png'
AGENT_RENDER_MODE_MIRROR_SCREEN = 'mirror_screen'
AGENT_RENDER_DEFAULT_MODE = AGENT_RENDER_MODE_AUTO
AGENT_RENDER_EFFECTIVE_AUTO_MODE = AGENT_RENDER_MODE_MIRROR_SCREEN
AGENT_RENDER_MODES = {
    AGENT_RENDER_MODE_AUTO,
    AGENT_RENDER_MODE_VISIBLE_XTERM_PNG,
    AGENT_RENDER_MODE_MIRROR_SCREEN,
}
ANSI_OSC_PATTERN = re.compile(r'\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)')
ANSI_CSI_PATTERN = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')
ANSI_ESCAPE_PATTERN = re.compile(r'\x1b[@-Z\\-_]')
AGENT_TRANSCRIPT_CONTROL_PATTERN = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
AGENT_HEADLESS_SCREEN_SOURCE = 'server_headless_terminal_grid'
MAX_UART_PORT_LENGTH = 128
DEFAULT_UART_BAUD_RATE = 115200
MIN_UART_BAUD_RATE = 300
MAX_UART_BAUD_RATE = 4000000
UART_BAUD_RATES = [9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600]
SERIAL_PORT_CACHE_TTL_SECONDS = 10
WINDOWS_COM_PATTERN = re.compile(r'^COM([1-9][0-9]*)$', re.IGNORECASE)
BROWSER_PAIRING_TYPE = 'browser_authorization'
BROWSER_PAIRING_VERSION = 1
BROWSER_PAIRING_TTL_SECONDS = 10 * 60
MAX_BROWSER_PUBLIC_KEY_BYTES = 4096
MAX_BROWSER_SIGNATURE_BYTES = 256
MAX_BROWSER_ID_LENGTH = 128
TERMINAL_ID_PATTERN = re.compile(r'^[A-Za-z0-9_.:-]+$')
BROWSER_ID_PATTERN = re.compile(r'^[a-f0-9]{64}$')
LOCAL_PUBLIC_KEY_TYPES = {
    'ssh-ed25519',
    'ssh-rsa',
    'ssh-dss',
    'ecdsa-sha2-nistp256',
    'ecdsa-sha2-nistp384',
    'ecdsa-sha2-nistp521',
    'sk-ssh-ed25519@openssh.com',
    'sk-ecdsa-sha2-nistp256@openssh.com',
}

def normalize_connection_type(value):
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower().replace('-', '_')
    if normalized in CONNECTION_TYPES:
        return normalized
    return None

def connection_type_cli_value(value):
    normalized = normalize_connection_type(value)
    if not normalized:
        raise argparse.ArgumentTypeError('expected ssh, local-shell, uart, or telnet')
    return normalized

def parse_cli_args(argv):
    parser = argparse.ArgumentParser(description=f'{APP_NAME} server')
    parser.add_argument(
        '--default-connection',
        type=connection_type_cli_value,
        default=CONNECTION_TYPE_LOCAL_SHELL,
        metavar='ssh|local-shell|uart',
        help='Default connection mode shown in the UI.',
    )
    parser.add_argument(
        '--force-connection',
        type=connection_type_cli_value,
        default=None,
        metavar='ssh|local-shell|uart',
        help='Force one connection mode in both the UI and backend.',
    )
    parser.add_argument(
        '--force',
        '-f',
        action='store_true',
        help='Accepted for run script compatibility; dependency checks are handled by the launcher.',
    )
    parser.add_argument(
        '--debug-input',
        '-d',
        action='store_true',
        help='Log terminal input bytes for debugging key sequences.',
    )
    parser.add_argument(
        '--https',
        action='store_true',
        help=f'Serve {APP_NAME} over HTTPS using a local generated certificate.',
    )
    parser.add_argument(
        '--certfile',
        default=None,
        help='TLS certificate file for HTTPS.',
    )
    parser.add_argument(
        '--keyfile',
        default=None,
        help='TLS private key file for HTTPS.',
    )
    return parser.parse_args(argv)

CLI_ARGS = parse_cli_args(sys.argv[1:])
DEFAULT_CONNECTION_TYPE = CLI_ARGS.default_connection
FORCE_CONNECTION_TYPE = CLI_ARGS.force_connection
DEBUG_INPUT = CLI_ARGS.debug_input or get_prefixed_env('DEBUG_INPUT') == '1'
DEBUG_POLICY = get_prefixed_env('DEBUG_POLICY') == '1'
HTTPS_REQUESTED = CLI_ARGS.https or get_prefixed_env('HTTPS') == '1' or bool(CLI_ARGS.certfile or CLI_ARGS.keyfile)
HTTPS_ENABLED = HTTPS_REQUESTED
HTTPS_AUTO_DISABLED = get_prefixed_env('DISABLE_AUTO_HTTPS') == '1'
APP_DIR = Path(__file__).resolve().parent

def resolve_external_agent_runtime_root(platform_name=None, env=None, home=None,
                                        temp_dir=None, uid=None):
    platform_name = sys.platform if platform_name is None else platform_name
    env = os.environ if env is None else env
    configured = str(env.get(get_prefixed_env_name('AGENT_RUNTIME_DIR'), '') or '').strip()
    if configured:
        return Path(configured).expanduser()

    if platform_name.startswith('win'):
        local_app_data = str(env.get('LOCALAPPDATA', '') or '').strip()
        base_dir = Path(local_app_data).expanduser() if local_app_data else Path(
            tempfile.gettempdir() if temp_dir is None else temp_dir
        )
        return base_dir / APP_NAME / 'runtime'

    if platform_name.startswith('linux'):
        xdg_runtime_dir = str(env.get('XDG_RUNTIME_DIR', '') or '').strip()
        if xdg_runtime_dir:
            return Path(xdg_runtime_dir).expanduser() / 'standterm'
        if uid is None:
            uid = os.getuid() if hasattr(os, 'getuid') else 'user'
        base_dir = Path(tempfile.gettempdir() if temp_dir is None else temp_dir)
        return base_dir / f'standterm-{uid}'

    if platform_name == 'darwin':
        home_dir = Path.home() if home is None else Path(home)
        return home_dir / 'Library' / 'Caches' / APP_NAME / 'runtime'

    base_dir = Path(tempfile.gettempdir() if temp_dir is None else temp_dir)
    return base_dir / APP_NAME / 'runtime'

EXTERNAL_AGENT_RUNTIME_ROOT = resolve_external_agent_runtime_root()
EXTERNAL_AGENT_INSTANCE_DIR = EXTERNAL_AGENT_RUNTIME_ROOT / LAUNCHER_INSTANCE_ID
EXTERNAL_AGENT_HANDOFF_PATH = EXTERNAL_AGENT_INSTANCE_DIR / 'standterm_external_agent_handoff.json'
EXTERNAL_AGENT_INFO_PATH = EXTERNAL_AGENT_INSTANCE_DIR / 'standterm_agentinfo.json'
AUTHORIZED_DIR = APP_DIR / 'authorized'
AUTHORIZED_BROWSERS_PATH = AUTHORIZED_DIR / 'browsers.json'
AUTHORIZED_BROWSERS_LOCK = threading.Lock()
SESSION_RECOVERY_CREDENTIALS_PATH = Path(
    get_prefixed_env('SESSION_RECOVERY_STORE').strip()
    or AUTHORIZED_DIR / 'session_recovery_credentials.json'
).expanduser()
session_recovery_service = SessionRecoveryService(
    SessionRecoveryCredentialStore(SESSION_RECOVERY_CREDENTIALS_PATH)
)

def resolve_external_agent_current_info_path(runtime_root=None, env=None):
    env = os.environ if env is None else env
    disabled = str(env.get(get_prefixed_env_name('DISABLE_AGENTINFO_CURRENT'), '') or '') \
        .strip().lower() in {'1', 'true', 'yes', 'on'}
    if disabled:
        return None
    configured = str(env.get(get_prefixed_env_name('AGENTINFO_CURRENT_PATH'), '') or '').strip()
    if configured:
        return Path(configured).expanduser()
    runtime_root = EXTERNAL_AGENT_RUNTIME_ROOT if runtime_root is None else Path(runtime_root)
    return runtime_root / 'current_agentinfo.json'

EXTERNAL_AGENT_CURRENT_INFO_PATH = resolve_external_agent_current_info_path()

def ensure_authorized_dir():
    try:
        AUTHORIZED_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(AUTHORIZED_DIR, 0o700)
        return True
    except OSError as exc:
        log_message(f"[!] Failed to create browser authorization directory {AUTHORIZED_DIR}: {exc}", file=sys.stderr)
        return False

def resolve_operator_observation_dir():
    configured = get_prefixed_env('OPERATOR_OBSERVATION_DIR').strip()
    if configured:
        return Path(configured).expanduser()
    return None

OPERATOR_OBSERVATION_DIR = resolve_operator_observation_dir()

def is_wsl_runtime_hint():
    if not sys.platform.startswith('linux'):
        return False
    if os.getenv('WSL_DISTRO_NAME'):
        return True
    try:
        with open('/proc/version', 'r', encoding='utf-8') as version_file:
            return 'microsoft' in version_file.read().lower()
    except OSError:
        return False

def get_default_certs_dir():
    configured_dir = get_prefixed_env('CERTS_DIR').strip()
    if configured_dir:
        return Path(configured_dir).expanduser()
    if is_wsl_runtime_hint() and str(APP_DIR).startswith('/mnt/'):
        app_hash = hashlib.sha256(str(APP_DIR).encode('utf-8')).hexdigest()[:12]
        return Path.home() / '.standterm' / 'certs' / app_hash
    return APP_DIR / 'certs'

CERTS_DIR = get_default_certs_dir()
LOCAL_CA_CERT_PATH = CERTS_DIR / 'standterm-local-ca.crt'
LOCAL_CA_KEY_PATH = CERTS_DIR / 'standterm-local-ca.key'
LOCAL_SERVER_CERT_PATH = CERTS_DIR / 'standterm-server.crt'
LOCAL_SERVER_KEY_PATH = CERTS_DIR / 'standterm-server.key'
BROWSER_PAIRING_SECRET = secrets.token_bytes(32)
serial_port_cache = {
    'expires_at': 0,
    'ports': [],
}
wsl_ip_cache = None
WINDOWS_SERIAL_HELPER = r'''
import json
import sys
import threading

try:
    import serial
except Exception as exc:
    sys.stderr.write(json.dumps({"event": "error", "message": f"pyserial is not available in Windows Python: {exc}"}) + "\n")
    sys.stderr.flush()
    raise SystemExit(1)

port = sys.argv[1]
baud_rate = int(sys.argv[2])

try:
    serial_port = serial.Serial(port=port, baudrate=baud_rate, timeout=0.05, write_timeout=1)
except Exception as exc:
    sys.stderr.write(json.dumps({"event": "error", "message": f"Failed to open {port}: {exc}"}) + "\n")
    sys.stderr.flush()
    raise SystemExit(2)

sys.stderr.write(json.dumps({"event": "ready"}) + "\n")
sys.stderr.flush()

def copy_stdin_to_serial():
    while True:
        data = sys.stdin.buffer.read(4096)
        if not data:
            break
        serial_port.write(data)
        serial_port.flush()

threading.Thread(target=copy_stdin_to_serial, daemon=True).start()

try:
    while True:
        data = serial_port.read(4096)
        if data:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
except KeyboardInterrupt:
    pass
finally:
    serial_port.close()
'''

def get_runtime_settings_version():
    with runtime_settings_lock:
        return runtime_settings_version

def get_runtime_default_connection_type():
    with runtime_settings_lock:
        return runtime_settings.get(SETTING_DEFAULT_CONNECTION_TYPE) or DEFAULT_CONNECTION_TYPE

def get_runtime_ssh_default_host():
    with runtime_settings_lock:
        value = runtime_settings.get(SETTING_SSH_DEFAULT_HOST, SSH_HOST)
    return value if isinstance(value, str) and value else SSH_HOST

def get_runtime_ssh_default_port():
    with runtime_settings_lock:
        try:
            return int(runtime_settings.get(SETTING_SSH_DEFAULT_PORT, SSH_PORT))
        except (TypeError, ValueError):
            return SSH_PORT

def get_runtime_ssh_default_user():
    with runtime_settings_lock:
        value = runtime_settings.get(SETTING_SSH_DEFAULT_USER, SSH_USER)
    return value if isinstance(value, str) and value else SSH_USER

def get_runtime_uart_default_baud_rate():
    with runtime_settings_lock:
        try:
            return int(runtime_settings.get(SETTING_UART_DEFAULT_BAUD_RATE, DEFAULT_UART_BAUD_RATE))
        except (TypeError, ValueError):
            return DEFAULT_UART_BAUD_RATE

def get_runtime_local_shell_default_kind():
    with runtime_settings_lock:
        value = runtime_settings.get(SETTING_LOCAL_SHELL_DEFAULT_KIND, LOCAL_SHELL_KIND_BASH)
    if is_wsl() and value in WSL_LOCAL_SHELL_KINDS:
        return value
    return LOCAL_SHELL_KIND_BASH

def build_effective_runtime_settings():
    return {
        SETTING_DEFAULT_CONNECTION_TYPE: get_runtime_default_connection_type(),
        SETTING_SSH_DEFAULT_HOST: get_runtime_ssh_default_host(),
        SETTING_SSH_DEFAULT_PORT: get_runtime_ssh_default_port(),
        SETTING_SSH_DEFAULT_USER: get_runtime_ssh_default_user(),
        SETTING_LOCAL_SHELL_DEFAULT_KIND: get_runtime_local_shell_default_kind(),
        SETTING_UART_DEFAULT_BAUD_RATE: get_runtime_uart_default_baud_rate(),
    }

def reset_runtime_settings_for_test():
    global runtime_settings_version
    with runtime_settings_lock:
        runtime_settings.clear()
        runtime_settings[SETTING_DEFAULT_CONNECTION_TYPE] = DEFAULT_CONNECTION_TYPE
        runtime_settings[SETTING_SSH_DEFAULT_HOST] = SSH_HOST
        runtime_settings[SETTING_SSH_DEFAULT_PORT] = SSH_PORT
        runtime_settings[SETTING_SSH_DEFAULT_USER] = SSH_USER
        runtime_settings[SETTING_LOCAL_SHELL_DEFAULT_KIND] = LOCAL_SHELL_KIND_BASH
        runtime_settings[SETTING_UART_DEFAULT_BAUD_RATE] = DEFAULT_UART_BAUD_RATE
        runtime_settings_version = SETTINGS_VERSION

def build_settings_precedence():
    return {
        SETTING_DEFAULT_CONNECTION_TYPE: [
            'force_connection',
            'runtime',
            'cli_default',
            'safe_fallback',
        ],
        SETTING_UART_DEFAULT_BAUD_RATE: [
            'runtime',
            'cli_default',
        ],
        SETTING_SSH_DEFAULT_HOST: [
            'runtime',
            'cli_default',
        ],
        SETTING_SSH_DEFAULT_PORT: [
            'runtime',
            'cli_default',
        ],
        SETTING_SSH_DEFAULT_USER: [
            'runtime',
            'cli_default',
        ],
        SETTING_LOCAL_SHELL_DEFAULT_KIND: [
            'runtime',
            'safe_fallback',
        ],
        'security_policy': [
            'environment_overrides',
            'browser_authorization',
            'client_ip',
        ],
    }

def build_core_settings_schema():
    return [
        BackendSettingSchema(
            setting_key=SETTING_DEFAULT_CONNECTION_TYPE,
            label='Default connection',
            value_type='enum',
            risk_level='low',
            required_capability=CAPABILITY_SETTINGS_UPDATE_LOW_RISK,
        default_value=DEFAULT_CONNECTION_TYPE,
        allowed_values=tuple(CONNECTION_TYPES),
        restart_required=False,
        readonly_when_remote=True,
        mutable=not bool(FORCE_CONNECTION_TYPE),
        apply_scope='next_connection',
    ).to_dict()
    ]

def build_settings_schema_payload():
    return {
        'core': build_core_settings_schema(),
        'plugins': TERMINAL_BACKEND_REGISTRY.build_settings_schema(),
    }

def build_settings_schema_digest(schema_payload):
    encoded = json.dumps(
        schema_payload,
        sort_keys=True,
        separators=(',', ':'),
    ).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()

def build_settings_schema_by_key(schema_payload=None):
    schema_payload = schema_payload or build_settings_schema_payload()
    by_key = {}
    for item in schema_payload.get('core', []) + schema_payload.get('plugins', []):
        setting_key = item.get('setting_key') if isinstance(item, dict) else None
        if isinstance(setting_key, str):
            by_key[setting_key] = item
    return by_key

def build_settings_actor(session_token=None, sid=None, client_ip=None):
    identity = socket_browser_identities.get(sid) if sid else None
    browser_id = identity.get('browser_id') if isinstance(identity, dict) else None
    return {
        'session_token_present': bool(session_token),
        'sid_present': bool(sid),
        'client_ip': client_ip,
        'browser_id': browser_id,
    }

def record_settings_audit_event(event_type, session_token=None, sid=None, client_ip=None, **fields):
    audit_fields = build_settings_actor(
        session_token=session_token,
        sid=sid,
        client_ip=client_ip,
    )
    audit_fields.update(fields)
    return settings_audit_store.append(event_type, **audit_fields)

def redact_setting_value(setting_key, value):
    schema = build_settings_schema_by_key().get(setting_key)
    if isinstance(schema, dict) and (schema.get('secret') or schema.get('redact_in_audit')):
        return '<redacted>'
    return value

def get_browser_authorization_diagnostics(sid, browser_authorized=False):
    identity = socket_browser_identities.get(sid) if sid else None
    browser_id = identity.get('browser_id') if isinstance(identity, dict) else None
    public_key = identity.get('public_key') if isinstance(identity, dict) else None
    authorized_entry = get_authorized_browser(browser_id) if browser_id else None
    return {
        'available': True,
        'authorized': bool(browser_authorized),
        'browser_id': browser_id,
        'browser_id_short': browser_id[:12] if browser_id else None,
        'authorized_at': authorized_entry.get('authorized_at') if isinstance(authorized_entry, dict) else None,
        'pairing_ttl_seconds': BROWSER_PAIRING_TTL_SECONDS,
        'authorized_browser_ttl_seconds': None,
        'public_key_registered': bool(public_key),
        'revocation_supported': True,
    }

def prune_settings_admin_grants(now=None):
    now = time.time() if now is None else now
    expired = []
    with settings_admin_grants_lock:
        for grant_id, grant in list(settings_admin_grants.items()):
            if now > grant.get('expires_at', 0):
                expired.append((grant_id, grant))
                settings_admin_grants.pop(grant_id, None)
                if socket_settings_admin_grant_ids.get(grant.get('sid')) == grant_id:
                    socket_settings_admin_grant_ids.pop(grant.get('sid'), None)
    for grant_id, grant in expired:
        record_settings_audit_event(
            SETTINGS_AUDIT_GRANT_EXPIRED,
            session_token=grant.get('session_token'),
            sid=grant.get('sid'),
            client_ip=grant.get('client_ip'),
            grant_id=grant_id,
            capabilities=list(grant.get('capabilities') or []),
        )

def create_settings_admin_grant(session_token, sid, client_ip, capabilities=None):
    identity = socket_browser_identities.get(sid) or {}
    now = time.time()
    grant_id = secrets.token_urlsafe(24)
    grant = {
        'grant_id': grant_id,
        'session_token': session_token,
        'sid': sid,
        'client_ip': client_ip,
        'browser_id': identity.get('browser_id'),
        'public_key': identity.get('public_key'),
        'capabilities': tuple(capabilities or (CAPABILITY_SETTINGS_UPDATE_LOW_RISK,)),
        'created_at': now,
        'expires_at': now + SETTINGS_ADMIN_GRANT_TTL_SECONDS,
    }
    with settings_admin_grants_lock:
        settings_admin_grants[grant_id] = grant
        socket_settings_admin_grant_ids[sid] = grant_id
    record_settings_audit_event(
        SETTINGS_AUDIT_GRANT_CREATED,
        session_token=session_token,
        sid=sid,
        client_ip=client_ip,
        grant_id=grant_id,
        capabilities=list(grant['capabilities']),
        expires_at=grant['expires_at'],
    )
    return dict(grant)

def get_valid_settings_admin_grant(sid, session_token, client_ip, capability, grant_id=None):
    prune_settings_admin_grants()
    if not grant_id:
        grant_id = socket_settings_admin_grant_ids.get(sid)
    if not isinstance(grant_id, str) or not grant_id:
        return None, 'settings_admin_grant_required'
    with settings_admin_grants_lock:
        grant = settings_admin_grants.get(grant_id)
        if grant:
            grant = dict(grant)
    if not grant:
        return None, 'settings_admin_grant_not_found'
    if grant.get('session_token') != session_token or grant.get('sid') != sid:
        return None, 'settings_admin_grant_scope_mismatch'
    if grant.get('client_ip') != client_ip:
        return None, 'settings_admin_grant_client_mismatch'
    identity = socket_browser_identities.get(sid) or {}
    if grant.get('browser_id') != identity.get('browser_id') or grant.get('public_key') != identity.get('public_key'):
        return None, 'settings_admin_grant_identity_mismatch'
    if capability not in grant.get('capabilities', ()):
        return None, 'settings_admin_grant_capability_mismatch'
    return grant, None

def revoke_settings_admin_grant(sid, session_token, client_ip, grant_id=None):
    if not grant_id:
        grant_id = socket_settings_admin_grant_ids.get(sid)
    revoked = None
    with settings_admin_grants_lock:
        if isinstance(grant_id, str):
            grant = settings_admin_grants.get(grant_id)
            if grant and grant.get('session_token') == session_token and grant.get('sid') == sid:
                revoked = settings_admin_grants.pop(grant_id, None)
        if socket_settings_admin_grant_ids.get(sid) == grant_id:
            socket_settings_admin_grant_ids.pop(sid, None)
    if revoked:
        record_settings_audit_event(
            SETTINGS_AUDIT_GRANT_REVOKED,
            session_token=session_token,
            sid=sid,
            client_ip=client_ip,
            grant_id=grant_id,
            capabilities=list(revoked.get('capabilities') or []),
        )
    return revoked

def build_scoped_settings_admin_grant_state(sid, session_token, client_ip):
    grant, error_code = get_valid_settings_admin_grant(
        sid,
        session_token,
        client_ip,
        CAPABILITY_SETTINGS_UPDATE_LOW_RISK,
    )
    if not grant:
        return {
            'active': False,
            'error_code': error_code,
            'ttl_seconds': SETTINGS_ADMIN_GRANT_TTL_SECONDS,
        }
    return {
        'active': True,
        'grant_id': grant.get('grant_id'),
        'capabilities': list(grant.get('capabilities') or []),
        'created_at': grant.get('created_at'),
        'expires_at': grant.get('expires_at'),
        'ttl_seconds': SETTINGS_ADMIN_GRANT_TTL_SECONDS,
    }

def validate_runtime_setting_update(setting_key, value):
    if setting_key == SETTING_DEFAULT_CONNECTION_TYPE:
        if FORCE_CONNECTION_TYPE:
            return None, {
                'error_code': 'settings_locked_by_force_connection',
                'message': 'Default connection is controlled by force_connection.',
            }
        normalized = normalize_connection_type(value)
        if not normalized:
            return None, {
                'error_code': 'settings_invalid_value',
                'message': 'Default connection must be ssh, local_shell, uart, or telnet.',
            }
        if TERMINAL_BACKEND_REGISTRY.get(normalized) is None:
            return None, {
                'error_code': 'settings_invalid_value',
                'message': 'Default connection backend is not registered.',
            }
        return normalized, None

    schema = build_settings_schema_by_key().get(setting_key)
    if not schema:
        return None, {
            'error_code': 'settings_unknown_key',
            'message': 'Setting key is not supported.',
        }
    if not schema.get('mutable'):
        return None, {
            'error_code': 'settings_not_mutable',
            'message': 'Setting key is not mutable at runtime.',
        }
    if schema.get('required_capability') != CAPABILITY_SETTINGS_UPDATE_LOW_RISK:
        return None, {
            'error_code': 'settings_capability_not_supported',
            'message': 'Setting key does not use the low-risk update path.',
        }
    connection_type = schema.get('connection_type')
    plugin = TERMINAL_BACKEND_REGISTRY.get(connection_type) if connection_type else None
    if not plugin:
        return None, {
            'error_code': 'settings_unknown_key',
            'message': 'Setting key is not supported.',
        }
    with runtime_settings_lock:
        current_value = runtime_settings.get(setting_key, schema.get('default_value'))
    return plugin.validate_setting_update(setting_key, value, current_value=current_value)

def apply_runtime_setting_update(setting_key, value, expected_version):
    global runtime_settings_version
    normalized, error = validate_runtime_setting_update(setting_key, value)
    if error:
        return None, error
    with runtime_settings_lock:
        current_version = runtime_settings_version
        if expected_version != current_version:
            return None, {
                'error_code': 'settings_version_conflict',
                'message': 'Settings version does not match current server state.',
                'current_version': current_version,
            }
        old_value = runtime_settings.get(setting_key)
        runtime_settings[setting_key] = normalized
        runtime_settings_version += 1
        return {
            'setting_key': setting_key,
            'old_value': old_value,
            'new_value': normalized,
            'settings_version': runtime_settings_version,
        }, None

def build_terminal_policy(browser_authorized=False, client_ip=None, refresh_serial_ports=False):
    authorized_dir_ready = ensure_authorized_dir()
    context = BackendPolicyContext(
        client_ip=client_ip if client_ip is not None else get_request_client_ip(),
        browser_authorized=bool(browser_authorized),
        settings_snapshot=build_effective_runtime_settings(),
        refresh_serial_ports=bool(refresh_serial_ports),
    )
    connection_options = TERMINAL_BACKEND_REGISTRY.build_policy_options(context=context)
    allowed_connections = {
        option['connection_type']: bool(option.get('allowed'))
        for option in connection_options
    }
    browser_authorization_required_for = [
        option['connection_type']
        for option in connection_options
        if option.get('authorization_available')
    ]
    default_connection = get_runtime_default_connection_type()
    if not allowed_connections.get(default_connection):
        default_connection = TERMINAL_BACKEND_REGISTRY.get_default_connection(allowed_connections)
    force_connection = FORCE_CONNECTION_TYPE
    if force_connection and not allowed_connections.get(force_connection):
        force_connection = None

    return {
        'default_connection': default_connection,
        'force_connection': force_connection,
        'https_enabled': HTTPS_ENABLED,
        'ca_download_url': '/download_ca' if HTTPS_ENABLED and not (CLI_ARGS.certfile and CLI_ARGS.keyfile) else None,
        'authorized_dir': str(AUTHORIZED_DIR),
        'authorized_dir_ready': authorized_dir_ready,
        'localhost_access_url': None,
        'browser_authorization': {
            'available': bool(browser_authorization_required_for),
            'authorized': bool(browser_authorized),
            'required_for': browser_authorization_required_for,
        },
        'connection_options': connection_options,
    }

def build_settings_capability_state(client_ip, browser_authorized=False, sid=None, session_token=None):
    scoped_grant, _grant_error = get_valid_settings_admin_grant(
        sid,
        session_token,
        client_ip,
        CAPABILITY_SETTINGS_UPDATE_LOW_RISK,
    ) if sid and session_token else (None, None)
    return {
        CAPABILITY_SETTINGS_VIEW: {
            'allowed': is_settings_view_allowed_for_client(
                client_ip,
                browser_authorized=browser_authorized,
            ),
            'risk_level': 'read_only',
        },
        CAPABILITY_SETTINGS_UPDATE_LOW_RISK: {
            'allowed': is_settings_update_low_risk_allowed_for_client(
                client_ip,
                browser_authorized=browser_authorized,
                settings_admin_grant=scoped_grant,
            ),
            'risk_level': 'low',
        },
        CAPABILITY_SETTINGS_UPDATE_HIGH_RISK: {
            'allowed': is_settings_update_high_risk_allowed_for_client(
                client_ip,
                browser_authorized=browser_authorized,
            ),
            'risk_level': 'high',
        },
        CAPABILITY_SETTINGS_AUTH_MANAGE: {
            'allowed': is_settings_auth_manage_allowed_for_client(
                client_ip,
                browser_authorized=browser_authorized,
            ),
            'risk_level': 'admin',
        },
    }

def build_readonly_settings_snapshot(client_ip, browser_authorized=False, sid=None, session_token=None):
    policy = build_terminal_policy(
        browser_authorized=browser_authorized,
        client_ip=client_ip,
    )
    capabilities = build_settings_capability_state(
        client_ip,
        browser_authorized=browser_authorized,
        sid=sid,
        session_token=session_token,
    )
    connection_types = []
    for option in policy.get('connection_options', []):
        connection_types.append({
            'connection_type': option.get('connection_type'),
            'label': option.get('label'),
            'allowed': bool(option.get('allowed')),
            'authorization_available': bool(option.get('authorization_available')),
        })
    settings_schema = build_settings_schema_payload()
    schema_digest = build_settings_schema_digest(settings_schema)
    schema_by_key = build_settings_schema_by_key(settings_schema)
    mutable_settings = {
        SETTING_DEFAULT_CONNECTION_TYPE: {
            'value': get_runtime_default_connection_type(),
            'risk_level': 'low',
            'required_capability': CAPABILITY_SETTINGS_UPDATE_LOW_RISK,
            'allowed_values': list(CONNECTION_TYPES),
            'locked': bool(FORCE_CONNECTION_TYPE),
            'locked_by': 'force_connection' if FORCE_CONNECTION_TYPE else None,
            'storage_owner': 'core',
            'apply_scope': 'next_connection',
        },
    }
    effective_runtime_settings = build_effective_runtime_settings()
    for setting_key in (
        SETTING_SSH_DEFAULT_HOST,
        SETTING_SSH_DEFAULT_PORT,
        SETTING_SSH_DEFAULT_USER,
    ):
        schema = schema_by_key.get(setting_key)
        if isinstance(schema, dict) and schema.get('mutable'):
            mutable_settings[setting_key] = {
                'value': effective_runtime_settings.get(setting_key),
                'risk_level': schema.get('risk_level'),
                'required_capability': schema.get('required_capability'),
                'allowed_values': list(schema.get('allowed_values') or []),
                'locked': False,
                'locked_by': None,
                'storage_owner': schema.get('storage_owner'),
                'apply_scope': schema.get('apply_scope'),
            }
    uart_default_schema = schema_by_key.get(SETTING_UART_DEFAULT_BAUD_RATE)
    if isinstance(uart_default_schema, dict) and uart_default_schema.get('mutable'):
        mutable_settings[SETTING_UART_DEFAULT_BAUD_RATE] = {
            'value': get_runtime_uart_default_baud_rate(),
            'risk_level': uart_default_schema.get('risk_level'),
            'required_capability': uart_default_schema.get('required_capability'),
            'allowed_values': list(uart_default_schema.get('allowed_values') or []),
            'locked': False,
            'locked_by': None,
            'storage_owner': uart_default_schema.get('storage_owner'),
            'apply_scope': uart_default_schema.get('apply_scope'),
        }
    local_shell_default_schema = schema_by_key.get(SETTING_LOCAL_SHELL_DEFAULT_KIND)
    if isinstance(local_shell_default_schema, dict) and local_shell_default_schema.get('mutable'):
        mutable_settings[SETTING_LOCAL_SHELL_DEFAULT_KIND] = {
            'value': get_runtime_local_shell_default_kind(),
            'risk_level': local_shell_default_schema.get('risk_level'),
            'required_capability': local_shell_default_schema.get('required_capability'),
            'allowed_values': list(local_shell_default_schema.get('allowed_values') or []),
            'locked': False,
            'locked_by': None,
            'storage_owner': local_shell_default_schema.get('storage_owner'),
            'apply_scope': local_shell_default_schema.get('apply_scope'),
        }
    return {
        'status': 'ok',
        'settings_version': get_runtime_settings_version(),
        'schema_version': SETTINGS_VERSION,
        'settings_schema_version': SETTINGS_VERSION,
        'settings_schema_digest': schema_digest,
        'settings_versions': {
            'runtime': get_runtime_settings_version(),
            'schema': SETTINGS_VERSION,
            'schema_digest': schema_digest,
        },
        'read_only': not bool(capabilities[CAPABILITY_SETTINGS_UPDATE_LOW_RISK]['allowed']),
        'capabilities': capabilities,
        'effective_settings': {
            'default_connection_type': policy.get('default_connection'),
            'force_connection_type': policy.get('force_connection'),
            'cli_default_connection_type': DEFAULT_CONNECTION_TYPE,
            SETTING_SSH_DEFAULT_HOST: get_runtime_ssh_default_host(),
            SETTING_SSH_DEFAULT_PORT: get_runtime_ssh_default_port(),
            SETTING_SSH_DEFAULT_USER: get_runtime_ssh_default_user(),
            SETTING_LOCAL_SHELL_DEFAULT_KIND: get_runtime_local_shell_default_kind(),
            SETTING_UART_DEFAULT_BAUD_RATE: get_runtime_uart_default_baud_rate(),
            'https_enabled': bool(policy.get('https_enabled')),
            'runtime_name': get_runtime_name(),
            'connection_types': connection_types,
            'browser_authorization': {
                'available': bool(policy.get('browser_authorization', {}).get('available')),
                'authorized': bool(browser_authorized),
                'required_for': list(policy.get('browser_authorization', {}).get('required_for') or []),
                'diagnostics': get_browser_authorization_diagnostics(
                    sid,
                    browser_authorized=browser_authorized,
                ),
            },
        },
        'mutable_settings': mutable_settings,
        'settings_schema': settings_schema,
        'scoped_settings_admin_grant': build_scoped_settings_admin_grant_state(
            sid,
            session_token,
            client_ip,
        ) if sid and session_token else {
            'active': False,
            'ttl_seconds': SETTINGS_ADMIN_GRANT_TTL_SECONDS,
        },
        'settings_precedence': build_settings_precedence(),
    }

def build_terminal_metadata(connection_type, terminal_id, terminal_kind, terminal_label, cols, rows):
    return {
        'connection_type': connection_type,
        'terminal_id': terminal_id,
        'terminal_kind': terminal_kind,
        'terminal_label': terminal_label,
        'term': SSH_TERM,
        'cols': cols,
        'rows': rows,
    }

def get_request_client_ip():
    return request.remote_addr or request.environ.get('REMOTE_ADDR') or 'unknown'

def get_paramiko():
    global paramiko
    if paramiko is None:
        import paramiko as paramiko_module
        paramiko = paramiko_module
    return paramiko

def get_serial_modules():
    global serial_module, serial_list_ports_module
    if serial_module is None:
        import serial as imported_serial
        import serial.tools.list_ports as imported_list_ports
        serial_module = imported_serial
        serial_list_ports_module = imported_list_ports
    return serial_module, serial_list_ports_module

def iter_windows_python_candidates():
    candidates = []
    repo_windows_helper_venv = APP_DIR / 'tools' / '.venv_win' / 'Scripts' / 'python.exe'
    repo_windows_venv = APP_DIR / 'tools' / '.venv' / 'Scripts' / 'python.exe'
    candidates.append(str(repo_windows_helper_venv))
    candidates.append(str(repo_windows_venv))
    for executable_name in ('python.exe', 'py.exe'):
        found = shutil.which(executable_name)
        if found:
            candidates.append(found)

    seen = set()
    for candidate in candidates:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        yield candidate

def find_windows_python_with_pyserial():
    last_error = None
    for candidate in iter_windows_python_candidates():
        try:
            result = subprocess.run(
                [candidate, '-c', 'import serial'],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except Exception as exc:
            last_error = str(exc)
            continue
        if result.returncode == 0:
            return candidate, None
        stderr = (result.stderr or result.stdout or '').strip()
        last_error = f'{candidate} cannot import pyserial: {stderr or "unknown error"}'
    return None, last_error or 'No Windows Python executable was found for WSL COM access.'

def close_process(process):
    if not process:
        return
    try:
        process.terminate()
        process.wait(timeout=2)
    except Exception:
        try:
            process.kill()
        except Exception:
            pass

def load_or_create_private_key(key_path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    if key_path.is_file():
        return serialization.load_pem_private_key(key_path.read_bytes(), password=None)

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_path.write_bytes(key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ))
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass
    return key

def chmod_private_key(path):
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass

def ensure_local_https_certificates(bind_host, access_host):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    import datetime

    CERTS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(CERTS_DIR, 0o700)
    except OSError:
        pass
    now = datetime.datetime.now(datetime.timezone.utc)

    if LOCAL_CA_CERT_PATH.is_file() and LOCAL_CA_KEY_PATH.is_file():
        ca_key = serialization.load_pem_private_key(LOCAL_CA_KEY_PATH.read_bytes(), password=None)
        ca_cert = x509.load_pem_x509_certificate(LOCAL_CA_CERT_PATH.read_bytes())
    else:
        ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        ca_name = x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, f'{APP_NAME} Local Development CA'),
        ])
        ca_cert = (
            x509.CertificateBuilder()
            .subject_name(ca_name)
            .issuer_name(ca_name)
            .public_key(ca_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(
                digital_signature=True,
                key_cert_sign=True,
                crl_sign=True,
                key_encipherment=False,
                content_commitment=False,
                data_encipherment=False,
                key_agreement=False,
                encipher_only=False,
                decipher_only=False,
            ), critical=True)
            .sign(ca_key, hashes.SHA256())
        )
        LOCAL_CA_KEY_PATH.write_bytes(ca_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        ))
        LOCAL_CA_CERT_PATH.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
        chmod_private_key(LOCAL_CA_KEY_PATH)

    server_key = load_or_create_private_key(LOCAL_SERVER_KEY_PATH)
    dns_names = {'localhost'}
    ip_addresses = {'127.0.0.1', '::1'}
    for host in (bind_host, access_host, get_wsl_ip() if is_wsl() else None):
        if not host or host in {'0.0.0.0', '::'}:
            continue
        try:
            ipaddress.ip_address(host)
            ip_addresses.add(host)
        except ValueError:
            dns_names.add(host)

    san_entries = [x509.DNSName(name) for name in sorted(dns_names)]
    san_entries.extend(x509.IPAddress(ipaddress.ip_address(address)) for address in sorted(ip_addresses))
    subject = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, f'{APP_NAME} Local Server'),
    ])
    server_cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(ca_cert.subject)
        .public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=825))
        .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    LOCAL_SERVER_CERT_PATH.write_bytes(server_cert.public_bytes(serialization.Encoding.PEM))
    chmod_private_key(LOCAL_CA_KEY_PATH)
    chmod_private_key(LOCAL_SERVER_KEY_PATH)
    return str(LOCAL_SERVER_CERT_PATH), str(LOCAL_SERVER_KEY_PATH)

def _format_serial_label(port_info):
    device = getattr(port_info, 'device', '') or ''
    description = getattr(port_info, 'description', '') or ''
    label = device

    path_name = Path(device).name
    if sys.platform.startswith('linux') and path_name.startswith('ttyS'):
        suffix = path_name[4:]
        if suffix.isdigit():
            label = f'COM{int(suffix) + 1} ({device})'

    if description and description.lower() not in {'n/a', device.lower()}:
        label = f'{label} - {description}'
    return label

def is_windows_com_device(device):
    return isinstance(device, str) and bool(WINDOWS_COM_PATTERN.fullmatch(device.strip()))

def detect_windows_serial_ports_for_wsl():
    if not is_wsl():
        return []

    try:
        result = subprocess.run(
            [
                'powershell.exe',
                '-NoProfile',
                '-Command',
                '[System.IO.Ports.SerialPort]::GetPortNames() | Sort-Object',
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception:
        return []

    if result.returncode != 0:
        return []

    ports = []
    seen_devices = set()
    for line in result.stdout.splitlines():
        device = line.strip()
        if not is_windows_com_device(device):
            continue
        normalized = device.upper()
        if normalized in seen_devices or len(normalized) > MAX_UART_PORT_LENGTH:
            continue
        seen_devices.add(normalized)
        ports.append({
            'device': normalized,
            'label': f'{normalized} (Windows)',
            'description': 'Windows serial port',
            'hwid': '',
            'backend': 'windows',
        })
    return ports

def detect_local_serial_ports(skip_linux_ttys=False, source_label=None, backend=None):
    try:
        _, list_ports_module = get_serial_modules()
    except Exception:
        return []

    ports = []
    seen_devices = set()
    for port_info in sorted(list_ports_module.comports(), key=lambda item: (item.device or '').lower()):
        device = getattr(port_info, 'device', '') or ''
        if not device or device in seen_devices:
            continue
        path_name = Path(device).name
        if skip_linux_ttys and sys.platform.startswith('linux') and path_name.startswith('ttyS'):
            suffix = path_name[4:]
            if suffix.isdigit():
                continue
        if len(device) > MAX_UART_PORT_LENGTH or has_control_chars(device):
            continue
        seen_devices.add(device)
        label = _format_serial_label(port_info)
        if source_label:
            label = f'{label} ({source_label})'
        port = {
            'device': device,
            'label': label,
            'description': getattr(port_info, 'description', '') or '',
            'hwid': getattr(port_info, 'hwid', '') or '',
        }
        if backend:
            port['backend'] = backend
        ports.append(port)
    return ports

def scan_serial_ports():
    if is_wsl():
        ports = []
        seen_devices = set()
        for port in (
            detect_windows_serial_ports_for_wsl()
            + detect_local_serial_ports(skip_linux_ttys=True, source_label='WSL', backend='wsl')
        ):
            device = port.get('device')
            if not device or device in seen_devices:
                continue
            seen_devices.add(device)
            ports.append(port)
        return ports

    return detect_local_serial_ports()

def _get_manual_serial_backend():
    return 'wsl' if is_wsl() else 'manual'

def _get_manual_serial_description():
    return 'Manual WSL serial device' if is_wsl() else 'Manual serial device'

def _get_manual_serial_label(selected_device):
    return f'{selected_device} (WSL)' if is_wsl() else selected_device

def detect_serial_ports(force_refresh=False):
    now = time.time()
    if not force_refresh and serial_port_cache['expires_at'] > now:
        return [dict(port) for port in serial_port_cache['ports']]

    ports = scan_serial_ports()
    serial_port_cache['ports'] = [dict(port) for port in ports]
    serial_port_cache['expires_at'] = now + SERIAL_PORT_CACHE_TTL_SECONDS
    return ports

def get_manual_serial_port(device):
    if not isinstance(device, str):
        return None
    selected_device = device.strip()
    if not selected_device or len(selected_device) > MAX_UART_PORT_LENGTH:
        return None
    if has_control_chars(selected_device):
        return None

    if is_windows_com_device(selected_device):
        normalized = selected_device.upper()
        return {
            'device': normalized,
            'label': normalized,
            'description': 'Manual Windows serial port',
            'hwid': '',
            'backend': 'windows',
        }

    if selected_device.startswith('/dev/'):
        return {
            'device': selected_device,
            'label': _get_manual_serial_label(selected_device),
            'description': _get_manual_serial_description(),
            'hwid': '',
            'backend': _get_manual_serial_backend(),
        }

    return None

def decode_base64_bytes(value, max_bytes):
    if not isinstance(value, str):
        return None
    try:
        decoded = base64.b64decode(value.encode('ascii'), validate=True)
    except Exception:
        return None
    if not decoded or len(decoded) > max_bytes:
        return None
    return decoded

def build_browser_id(public_key_b64):
    public_key_bytes = decode_base64_bytes(public_key_b64, MAX_BROWSER_PUBLIC_KEY_BYTES)
    if not public_key_bytes:
        return None
    return hashlib.sha256(public_key_bytes).hexdigest()

def validate_browser_identity(browser_id, public_key_b64):
    if not isinstance(browser_id, str) or not BROWSER_ID_PATTERN.fullmatch(browser_id):
        return False
    expected_browser_id = build_browser_id(public_key_b64)
    return expected_browser_id == browser_id

def load_authorized_browsers():
    try:
        data = json.loads(AUTHORIZED_BROWSERS_PATH.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return {'browsers': []}
    if not isinstance(data, dict) or not isinstance(data.get('browsers'), list):
        return {'browsers': []}
    return data

def save_authorized_browsers(data):
    if not ensure_authorized_dir():
        raise OSError(f'Browser authorization directory is unavailable: {AUTHORIZED_DIR}')
    write_json_file_atomic(AUTHORIZED_BROWSERS_PATH, data)

def get_authorized_browser(browser_id):
    for entry in load_authorized_browsers().get('browsers', []):
        if isinstance(entry, dict) and entry.get('browser_id') == browser_id:
            return entry
    return None

def is_browser_authorized(browser_id, public_key_b64):
    entry = get_authorized_browser(browser_id)
    return bool(entry and entry.get('public_key') == public_key_b64)

def authorize_browser(browser_id, public_key_b64):
    with AUTHORIZED_BROWSERS_LOCK:
        data = load_authorized_browsers()
        browsers = [
            entry for entry in data.get('browsers', [])
            if isinstance(entry, dict) and entry.get('browser_id') != browser_id
        ]
        browsers.append({
            'browser_id': browser_id,
            'public_key': public_key_b64,
            'authorized_at': int(time.time()),
        })
        data['browsers'] = sorted(browsers, key=lambda entry: entry.get('browser_id', ''))
        save_authorized_browsers(data)

def revoke_authorized_browser(browser_id):
    if not isinstance(browser_id, str) or not browser_id:
        return False
    with AUTHORIZED_BROWSERS_LOCK:
        data = load_authorized_browsers()
        browsers = [
            entry for entry in data.get('browsers', [])
            if not (isinstance(entry, dict) and entry.get('browser_id') == browser_id)
        ]
        if len(browsers) == len(data.get('browsers', [])):
            return False
        data['browsers'] = browsers
        save_authorized_browsers(data)
        return True

def canonical_pairing_payload(pairing):
    payload = {
        'type': pairing['type'],
        'version': pairing['version'],
        'pairing_id': pairing['pairing_id'],
        'browser_id': pairing['browser_id'],
        'public_key': pairing['public_key'],
        'server_nonce': pairing['server_nonce'],
        'expires_at': pairing['expires_at'],
    }
    return json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('utf-8')

def sign_pairing_payload(pairing):
    return hmac.new(BROWSER_PAIRING_SECRET, canonical_pairing_payload(pairing), hashlib.sha256).hexdigest()

def build_pairing_file(browser_id, public_key_b64):
    pairing = {
        'type': BROWSER_PAIRING_TYPE,
        'version': BROWSER_PAIRING_VERSION,
        'pairing_id': secrets.token_urlsafe(16),
        'browser_id': browser_id,
        'public_key': public_key_b64,
        'server_nonce': secrets.token_urlsafe(32),
        'expires_at': int(time.time() + BROWSER_PAIRING_TTL_SECONDS),
    }
    pairing['signature'] = sign_pairing_payload(pairing)
    return pairing

def write_browser_pairing_file(pairing):
    if not ensure_authorized_dir():
        raise OSError(f'Browser authorization directory is unavailable: {AUTHORIZED_DIR}')
    filename = f"browser-authorize_{pairing['pairing_id']}.json"
    pairing_path = AUTHORIZED_DIR / filename
    pairing_path.write_text(json.dumps(pairing, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    return pairing_path

def validate_pairing_file(data, browser_id, public_key_b64):
    if not isinstance(data, dict):
        return False
    expected = {
        'type': BROWSER_PAIRING_TYPE,
        'version': BROWSER_PAIRING_VERSION,
        'browser_id': browser_id,
        'public_key': public_key_b64,
    }
    for key, value in expected.items():
        if data.get(key) != value:
            return False
    if not isinstance(data.get('pairing_id'), str) or not isinstance(data.get('server_nonce'), str):
        return False
    try:
        expires_at = int(data.get('expires_at'))
    except (TypeError, ValueError):
        return False
    if time.time() > expires_at:
        return False
    signature = data.get('signature')
    if not isinstance(signature, str):
        return False
    return hmac.compare_digest(signature, sign_pairing_payload(data))

def accept_browser_pairing_file(browser_id, public_key_b64):
    if not AUTHORIZED_DIR.is_dir():
        return False
    pairing_paths = sorted(AUTHORIZED_DIR.glob('browser-authorize_*.json'))
    for pairing_path in pairing_paths:
        try:
            data = json.loads(pairing_path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError):
            continue
        if validate_pairing_file(data, browser_id, public_key_b64):
            authorize_browser(browser_id, public_key_b64)
            return True
    return False

def verify_browser_signature(public_key_b64, nonce, signature_b64):
    public_key_bytes = decode_base64_bytes(public_key_b64, MAX_BROWSER_PUBLIC_KEY_BYTES)
    signature = decode_base64_bytes(signature_b64, MAX_BROWSER_SIGNATURE_BYTES)
    if not public_key_bytes or not signature or not isinstance(nonce, str):
        return False

    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec, utils
        public_key = serialization.load_der_public_key(public_key_bytes)
        if len(signature) == 64:
            r = int.from_bytes(signature[:32], 'big')
            s = int.from_bytes(signature[32:], 'big')
            signature = utils.encode_dss_signature(r, s)
        public_key.verify(signature, nonce.encode('utf-8'), ec.ECDSA(hashes.SHA256()))
        return True
    except Exception:
        return False

def get_shell_kind(shell_path):
    shell_name = Path(shell_path).name.lower()
    if shell_name in {'bash', 'zsh', 'sh', 'fish', 'dash', 'ksh'}:
        return shell_name
    return 'shell'

def get_shell_label(shell_kind):
    labels = {
        'bash': 'bash',
        'zsh': 'zsh',
        'sh': 'sh',
        'fish': 'fish',
        'dash': 'dash',
        'ksh': 'ksh',
        'powershell': 'PowerShell',
        'pwsh': 'PowerShell',
        'cmd': 'cmd',
        'shell': 'Shell',
    }
    return labels.get(shell_kind, 'Shell')

def get_windows_shell_path():
    for shell_name in ('pwsh.exe', 'powershell.exe', 'cmd.exe'):
        shell_path = shutil.which(shell_name)
        if shell_path:
            return shell_path
    return 'cmd.exe'

def get_windows_shell_kind(shell_path):
    shell_name = Path(shell_path).name.lower()
    if shell_name == 'pwsh.exe':
        return 'pwsh'
    if shell_name == 'powershell.exe':
        return 'powershell'
    if shell_name == 'cmd.exe':
        return 'cmd'
    return 'shell'

def get_wsl_local_shell_options():
    return [
        {
            'kind': LOCAL_SHELL_KIND_BASH,
            'label': 'bash',
            'default': True,
        },
        {
            'kind': LOCAL_SHELL_KIND_CMD,
            'label': 'cmd.exe',
            'default': False,
        },
        {
            'kind': LOCAL_SHELL_KIND_POWERSHELL,
            'label': 'PowerShell',
            'default': False,
        },
    ]

def get_wsl_local_shell_config(shell_kind):
    requested_kind = shell_kind.strip().lower() if isinstance(shell_kind, str) else ''
    if not requested_kind:
        requested_kind = LOCAL_SHELL_KIND_BASH
    if requested_kind not in WSL_LOCAL_SHELL_KINDS:
        return None, {
            'message': 'Local Shell kind must be bash, cmd, or powershell on WSL.',
            'error_code': 'local_shell_invalid_kind',
        }

    shell_paths = {
        LOCAL_SHELL_KIND_BASH: shutil.which('bash') or '/bin/bash',
        LOCAL_SHELL_KIND_CMD: shutil.which('cmd.exe') or 'cmd.exe',
        LOCAL_SHELL_KIND_POWERSHELL: shutil.which('powershell.exe') or 'powershell.exe',
    }
    labels = {
        LOCAL_SHELL_KIND_BASH: 'bash',
        LOCAL_SHELL_KIND_CMD: 'cmd.exe',
        LOCAL_SHELL_KIND_POWERSHELL: 'PowerShell',
    }
    return {
        'shell_kind': requested_kind,
        'terminal_kind': requested_kind,
        'terminal_label': labels[requested_kind],
        'shell_command': [shell_paths[requested_kind]],
        'shell_display': shell_paths[requested_kind],
    }, None

def get_default_local_shell_config():
    if is_wsl():
        return get_wsl_local_shell_config(LOCAL_SHELL_KIND_BASH)
    if sys.platform.startswith('win'):
        shell = get_windows_shell_path()
        terminal_kind = get_windows_shell_kind(shell)
        return {
            'shell_kind': terminal_kind,
            'terminal_kind': terminal_kind,
            'terminal_label': get_shell_label(terminal_kind),
            'shell_command': shell,
            'shell_display': shell,
        }, None

    shell = os.environ.get('SHELL') or '/bin/sh'
    terminal_kind = get_shell_kind(shell)
    shell_command = [shell]
    if sys.platform == 'darwin' and app.config.get('DESKTOP_LOGIN_SHELL') and terminal_kind != 'shell':
        shell_command.append('-l')
    return {
        'shell_kind': terminal_kind,
        'terminal_kind': terminal_kind,
        'terminal_label': get_shell_label(terminal_kind),
        'shell_command': shell_command,
        'shell_display': shell,
    }, None

def get_local_shell_config(shell_kind=None):
    if is_wsl():
        return get_wsl_local_shell_config(shell_kind)
    if isinstance(shell_kind, str) and shell_kind.strip():
        return None, {
            'message': 'Local Shell selection is only available on WSL.',
            'error_code': 'local_shell_kind_not_supported',
        }
    return get_default_local_shell_config()

def append_terminal_transcript(session_token, terminal_id, data):
    agent_transcript_store.append_terminal_output(session_token, terminal_id, data)

def update_headless_terminal_mirror(session_token, terminal_id, payload, cols, rows):
    agent_headless_terminal_mirror_store.update_output(
        session_token,
        terminal_id,
        payload,
        cols,
        rows,
    )

TERMINAL_BRIDGE_RUNTIME = TerminalBridgeRuntime(
    emit_socket=socketio.emit,
    build_metadata=build_terminal_metadata,
    append_transcript=append_terminal_transcript,
    unregister_bridge=lambda owner_session, terminal_id, bridge: unregister_terminal_bridge(
        owner_session,
        terminal_id,
        bridge,
    ),
    sleep=socketio.sleep,
    close_process=close_process,
    max_replay_events=MAX_TERMINAL_REPLAY_EVENTS,
    max_replay_bytes=MAX_TERMINAL_REPLAY_BYTES,
    update_headless_mirror=update_headless_terminal_mirror,
)
TerminalBridge.set_default_runtime(TERMINAL_BRIDGE_RUNTIME)

pending_backend_actions = BackendActionStore(time_func=time.time)
pending_localhost_key_setups = pending_backend_actions


def normalize_browser_ssh_sign_failure_message(value):
    if not isinstance(value, str):
        return None
    normalized = ' '.join(
        ''.join(character if character.isprintable() else ' ' for character in value).split()
    )
    if not normalized:
        return None
    return normalized[:SSH_BROWSER_SIGN_FAILURE_MESSAGE_MAX_LENGTH]


class BrowserSSHSignRequestStore:
    def __init__(
        self,
        timeout_seconds=SSH_BROWSER_SIGN_TIMEOUT_SECONDS,
        wall_time_func=None,
        monotonic_func=None,
    ):
        self._requests = {}
        self._lock = threading.RLock()
        self._timeout_seconds = timeout_seconds
        self._wall_time_func = wall_time_func or time.time
        self._monotonic_func = monotonic_func or time.monotonic

    def create(self, session_token, terminal_id, sid, browser_id, browser_key, challenge, algorithm):
        if not isinstance(challenge, bytes) or not challenge or len(challenge) > 4096:
            return None, 'ssh_browser_key_invalid_challenge'
        wall_now = self._wall_time_func()
        monotonic_now = self._monotonic_func()
        with self._lock:
            self._trim(monotonic_now)
            if any(entry.get('sid') == sid for entry in self._requests.values()):
                return None, 'ssh_browser_key_sign_busy'
            request_id = 'sshs_' + secrets.token_urlsafe(18)
            challenge_hash = hashlib.sha256(challenge).hexdigest()
            payload = {
                'request_id': request_id,
                'terminal_id': terminal_id,
                **{field: browser_key[field] for field in ('profile_id', 'credential_id') if field in browser_key},
                'key_id': browser_key['key_id'],
                'public_key_fingerprint': browser_key['fingerprint'],
                'algorithm': algorithm,
                'challenge': base64.b64encode(challenge).decode('ascii'),
                'challenge_sha256': challenge_hash,
                'timeout_seconds': self._timeout_seconds,
                'expires_at': wall_now + self._timeout_seconds,
            }
            for field in ('attempt_id', 'node_id'):
                if browser_key.get(field):
                    payload[field] = browser_key[field]
            self._requests[request_id] = {
                'request': payload,
                'session_token': session_token,
                'terminal_id': terminal_id,
                'sid': sid,
                'browser_id': browser_id,
                'deadline': monotonic_now + self._timeout_seconds,
                'event': threading.Event(),
                'signature': None,
                'error_code': None,
                'error_message': None,
            }
            return dict(payload), None

    def resolve(self, session_token, sid, data):
        if not isinstance(data, dict):
            return 'ssh_browser_key_sign_invalid'
        request_id = data.get('request_id')
        if not isinstance(request_id, str):
            return 'ssh_browser_key_sign_invalid'
        with self._lock:
            self._trim(self._monotonic_func())
            entry = self._requests.get(request_id)
            if not entry:
                return 'ssh_browser_key_sign_stale'
            expected = entry['request']
            if entry.get('session_token') != session_token or entry.get('sid') != sid:
                return 'ssh_browser_key_sign_stale'
            owner_field = 'credential_id' if 'credential_id' in expected else 'profile_id'
            other_owner = 'profile_id' if owner_field == 'credential_id' else 'credential_id'
            if data.get(other_owner) is not None:
                return 'ssh_browser_key_sign_stale'
            for field_name in ('terminal_id', owner_field, 'key_id', 'challenge_sha256'):
                actual_value = data.get(field_name)
                expected_value = expected.get(field_name)
                if (
                    not isinstance(actual_value, str)
                    or not isinstance(expected_value, str)
                    or not secrets.compare_digest(actual_value, expected_value)
                ):
                    return 'ssh_browser_key_sign_stale'
            for field in ('attempt_id', 'node_id'):
                if expected.get(field) and data.get(field) != expected[field]:
                    return 'ssh_browser_key_sign_stale'
            if entry['event'].is_set():
                return 'ssh_browser_key_sign_stale'
            if data.get('status') == 'failed':
                entry['error_code'] = 'ssh_browser_key_sign_failed'
                entry['error_message'] = normalize_browser_ssh_sign_failure_message(
                    data.get('message')
                )
                entry['event'].set()
                return entry['error_code']
            if data.get('status') != 'ok':
                return 'ssh_browser_key_sign_invalid'
            signature_text = data.get('signature')
            if not isinstance(signature_text, str):
                return 'ssh_browser_key_sign_invalid'
            try:
                signature = base64.b64decode(signature_text.encode('ascii'), validate=True)
            except Exception:
                return 'ssh_browser_key_sign_invalid'
            if len(signature) != 64:
                return 'ssh_browser_key_sign_invalid'
            entry['signature'] = signature
            entry['event'].set()
            return None

    def wait(self, request_payload):
        request_id = request_payload.get('request_id') if isinstance(request_payload, dict) else None
        with self._lock:
            entry = self._requests.get(request_id)
        if not entry:
            return None, 'ssh_browser_key_sign_stale', None
        wait_seconds = max(0, entry['deadline'] - self._monotonic_func())
        if not entry['event'].wait(wait_seconds):
            with self._lock:
                self._requests.pop(request_id, None)
            return None, 'ssh_browser_key_sign_timeout', None
        with self._lock:
            self._requests.pop(request_id, None)
        if entry.get('error_code'):
            return None, entry['error_code'], entry.get('error_message')
        if not isinstance(entry.get('signature'), bytes):
            return None, 'ssh_browser_key_sign_stale', None
        return entry['signature'], None, None

    def discard(self, session_token, terminal_id=None, sid=None):
        with self._lock:
            for request_id, entry in list(self._requests.items()):
                if (
                    entry.get('session_token') == session_token
                    and (terminal_id is None or entry.get('terminal_id') == terminal_id)
                    and (sid is None or entry.get('sid') == sid)
                ):
                    entry['error_code'] = 'ssh_browser_key_sign_stale'
                    entry['event'].set()
                    self._requests.pop(request_id, None)

    def clear(self):
        with self._lock:
            for entry in self._requests.values():
                entry['error_code'] = 'ssh_browser_key_sign_stale'
                entry['event'].set()
            self._requests.clear()

    def _trim(self, now):
        for request_id, entry in list(self._requests.items()):
            if entry.get('deadline', 0) <= now:
                entry['error_code'] = 'ssh_browser_key_sign_timeout'
                entry['event'].set()
                self._requests.pop(request_id, None)


browser_ssh_sign_request_store = BrowserSSHSignRequestStore()


class SFTPUploadTicketStore:
    def __init__(self, time_func=None):
        self._records = {}
        self._lock = threading.Lock()
        self._time_func = time_func or time.time

    def clear(self):
        with self._lock:
            self._records.clear()

    def _discard_expired_locked(self):
        now = self._time_func()
        for token, record in list(self._records.items()):
            if now > record['expires_at']:
                self._records.pop(token, None)

    def create(self, session_token, terminal_id, sid, bridge, upload, expected_size):
        token = secrets.token_urlsafe(32)
        upload_id = 'sftpu_' + secrets.token_urlsafe(12)
        record = {
            'session_token': session_token,
            'terminal_id': terminal_id,
            'sid': sid,
            'bridge': bridge,
            'upload': dict(upload),
            'expected_size': expected_size,
            'upload_id': upload_id,
            'expires_at': self._time_func() + SFTP_UPLOAD_TICKET_TTL_SECONDS,
        }
        with self._lock:
            self._discard_expired_locked()
            self._records[token] = record
        return token, dict(record)

    def consume(self, token, session_token):
        if not isinstance(token, str) or not isinstance(session_token, str):
            return None, 'sftp_upload_ticket_invalid'
        with self._lock:
            record = self._records.get(token)
            if not record or not secrets.compare_digest(record['session_token'], session_token):
                return None, 'sftp_upload_ticket_invalid'
            self._records.pop(token, None)
        if self._time_func() > record['expires_at']:
            return None, 'sftp_upload_ticket_expired'
        return record, None

    def discard(self, session_token, terminal_id=None, sid=None):
        with self._lock:
            for token, record in list(self._records.items()):
                if record['session_token'] != session_token:
                    continue
                if terminal_id is not None and record['terminal_id'] != terminal_id:
                    continue
                if sid is not None and record['sid'] != sid:
                    continue
                self._records.pop(token, None)


sftp_upload_ticket_store = SFTPUploadTicketStore()


class SFTPDownloadTicketStore:
    def __init__(self, time_func=None):
        self._records = {}
        self._lock = threading.Lock()
        self._time_func = time_func or time.time

    def clear(self):
        with self._lock:
            self._records.clear()

    def _discard_expired_locked(self):
        now = self._time_func()
        for token, record in list(self._records.items()):
            if now > record['expires_at']:
                self._records.pop(token, None)

    def create(self, session_token, terminal_id, sid, bridge, file_snapshot):
        token = secrets.token_urlsafe(32)
        download_id = 'sftpd_' + secrets.token_urlsafe(6)
        record = {
            'session_token': session_token,
            'terminal_id': terminal_id,
            'sid': sid,
            'bridge': bridge,
            'file': dict(file_snapshot),
            'download_id': download_id,
            'expires_at': self._time_func() + SFTP_DOWNLOAD_TICKET_TTL_SECONDS,
        }
        with self._lock:
            self._discard_expired_locked()
            self._records[token] = record
        return token, dict(record)

    def consume(self, token, session_token):
        if not isinstance(token, str) or not isinstance(session_token, str):
            return None, 'sftp_download_ticket_invalid'
        with self._lock:
            record = self._records.get(token)
            if not record or not secrets.compare_digest(record['session_token'], session_token):
                return None, 'sftp_download_ticket_invalid'
            self._records.pop(token, None)
        if self._time_func() > record['expires_at']:
            return None, 'sftp_download_ticket_expired'
        return record, None

    def discard(self, session_token, terminal_id=None, sid=None):
        with self._lock:
            for token, record in list(self._records.items()):
                if record['session_token'] != session_token:
                    continue
                if terminal_id is not None and record['terminal_id'] != terminal_id:
                    continue
                if sid is not None and record['sid'] != sid:
                    continue
                self._records.pop(token, None)


sftp_download_ticket_store = SFTPDownloadTicketStore()
agent_file_copy_lock = threading.Lock()
agent_file_copy_worker_slots = threading.BoundedSemaphore(AGENT_FILE_COPY_MAX_BACKGROUND_WORKERS)
files_copy_jobs_lock = threading.RLock()
files_copy_jobs = {}
files_copy_requests = {}


class AgentFileCopyStream:
    def __init__(self, chunks, expected_size=None):
        self._chunks = iter(chunks)
        self._buffer = bytearray()
        self._closed = False
        self._expected_size = expected_size
        self._bytes_read = 0
        self._finished = False

    def _finish_chunks(self):
        if self._finished:
            return
        self._finished = True
        try:
            next(self._chunks)
        except StopIteration:
            return
        raise SFTPTransferError(
            'file_copy_source_size_changed',
            'The source file exceeded the approved size during transfer.',
        )

    def read(self, size=-1):
        if self._closed or size == 0:
            return b''
        if size is None or size < 0:
            for chunk in self._chunks:
                self._buffer.extend(chunk)
            data = bytes(self._buffer)
            self._buffer.clear()
            return data
        while len(self._buffer) < size:
            try:
                chunk = next(self._chunks)
            except StopIteration:
                break
            self._buffer.extend(chunk)
        data = bytes(self._buffer[:size])
        del self._buffer[:size]
        self._bytes_read += len(data)
        if self._expected_size is not None and self._bytes_read >= self._expected_size:
            self._finish_chunks()
        return data

    def close(self):
        if self._closed:
            return
        self._closed = True
        close_chunks = getattr(self._chunks, 'close', None)
        if close_chunks:
            close_chunks()
        self._buffer.clear()


def request_browser_ssh_signature(bridge, signer_sid, browser_key, challenge, algorithm):
    session_token = bridge.owner_session
    identity = socket_browser_identities.get(signer_sid) or {}
    browser_id = identity.get('browser_id')
    client_ip = socket_client_ips.get(signer_sid, 'unknown')
    signer_allowed = is_local_client_ip(client_ip) or (
        HTTPS_ENABLED and socket_browser_authorized.get(signer_sid, False)
    )
    if (
        socket_session_tokens.get(signer_sid) != session_token
        or not isinstance(browser_id, str)
        or not signer_allowed
        or bridge._connection_cancelled.is_set()
    ):
        raise RuntimeError('Browser SSH signer is unavailable.')
    request_payload, error_code = browser_ssh_sign_request_store.create(
        session_token,
        bridge.terminal_id,
        signer_sid,
        browser_id,
        browser_key,
        challenge,
        algorithm,
    )
    if error_code:
        raise RuntimeError('Browser SSH signer is busy or unavailable.')
    socketio.emit(SSH_BROWSER_SIGN_REQUEST_EVENT, request_payload, room=signer_sid)
    signature, error_code, error_message = browser_ssh_sign_request_store.wait(request_payload)
    current_identity = socket_browser_identities.get(signer_sid) or {}
    current_client_ip = socket_client_ips.get(signer_sid, 'unknown')
    signer_still_allowed = is_local_client_ip(current_client_ip) or (
        HTTPS_ENABLED and socket_browser_authorized.get(signer_sid, False)
    )
    if (
        error_code
        or socket_session_tokens.get(signer_sid) != session_token
        or current_identity.get('browser_id') != browser_id
        or not signer_still_allowed
        or bridge._connection_cancelled.is_set()
    ):
        if error_message:
            raise RuntimeError(f'Browser SSH signing did not complete: {error_message}')
        if error_code == 'ssh_browser_key_sign_timeout':
            raise RuntimeError('Browser SSH signing timed out.')
        raise RuntimeError('Browser SSH signing did not complete.')
    return signature


TERMINAL_BACKEND_REGISTRY = TerminalBackendRegistry([
    SSHBackendPlugin(
        bridge_cls=SSHBridge,
        default_host=SSH_HOST,
        default_port=SSH_PORT,
        default_user=SSH_USER,
        max_host_length=MAX_HOST_LENGTH,
        max_username_length=MAX_USERNAME_LENGTH,
        max_password_bytes=MAX_PASSWORD_BYTES,
        has_control_chars=lambda value: has_control_chars(value),
        is_allowed_for_client=lambda client_ip, browser_authorized=False: is_ssh_allowed_for_client(
            client_ip,
            browser_authorized=browser_authorized,
        ),
        is_browser_key_allowed=lambda client_ip, browser_authorized=False: (
            is_local_client_ip(client_ip) or (HTTPS_ENABLED and browser_authorized)
        ),
        allowed_action_types=ALLOWED_CONNECTION_ACTION_TYPES,
        backend_action_store=pending_backend_actions,
        bridge_kwargs={
            'get_paramiko': get_paramiko,
            'ssh_term': SSH_TERM,
            'local_public_key_types': LOCAL_PUBLIC_KEY_TYPES,
            'request_browser_signature': request_browser_ssh_signature,
        },
        low_risk_settings_capability=CAPABILITY_SETTINGS_UPDATE_LOW_RISK,
        high_risk_settings_capability=CAPABILITY_SETTINGS_UPDATE_HIGH_RISK,
        key_setup_ttl_seconds=LOCALHOST_KEY_SETUP_TTL_SECONDS,
        token_urlsafe=secrets.token_urlsafe,
        time_func=time.time,
    ),
    TelnetBackendPlugin(
        is_allowed_for_client=lambda client_ip, browser_authorized=False: (
            is_local_client_ip(client_ip) or browser_authorized
        ),
    ),
    LocalShellBackendPlugin(
        bridge_cls=LocalShellBridge,
        is_allowed_for_client=lambda client_ip, browser_authorized=False: is_local_shell_allowed_for_client(
            client_ip,
            browser_authorized=browser_authorized,
        ),
        get_local_shell_config=get_local_shell_config,
        bridge_kwargs={
            'ssh_term': SSH_TERM,
            'get_default_local_shell_config': get_default_local_shell_config,
        },
        is_wsl=lambda: is_wsl(),
        get_wsl_local_shell_options=get_wsl_local_shell_options,
        default_shell_kind=LOCAL_SHELL_KIND_BASH,
        low_risk_settings_capability=CAPABILITY_SETTINGS_UPDATE_LOW_RISK,
        high_risk_settings_capability=CAPABILITY_SETTINGS_UPDATE_HIGH_RISK,
    ),
    UARTBackendPlugin(
        bridge_cls=UARTBridge,
        is_allowed_for_client=lambda client_ip, browser_authorized=False: is_uart_allowed_for_client(
            client_ip,
            browser_authorized=browser_authorized,
        ),
        detect_serial_ports=detect_serial_ports,
        get_detected_serial_port=lambda device: get_detected_serial_port(device),
        default_baud_rate=DEFAULT_UART_BAUD_RATE,
        min_baud_rate=MIN_UART_BAUD_RATE,
        max_baud_rate=MAX_UART_BAUD_RATE,
        baud_rates=UART_BAUD_RATES,
        bridge_kwargs={
            'is_wsl': lambda: is_wsl(),
            'is_windows_com_device': is_windows_com_device,
            'get_serial_modules': get_serial_modules,
            'find_windows_python_with_pyserial': find_windows_python_with_pyserial,
            'windows_serial_helper': WINDOWS_SERIAL_HELPER,
            'time_func': time.time,
        },
        low_risk_settings_capability=CAPABILITY_SETTINGS_UPDATE_LOW_RISK,
        high_risk_settings_capability=CAPABILITY_SETTINGS_UPDATE_HIGH_RISK,
    ),
],
    normalize_connection_type,
    default_preference=(
        CONNECTION_TYPE_LOCAL_SHELL,
        CONNECTION_TYPE_SSH,
    ),
    known_settings_capabilities=SETTINGS_KNOWN_UPDATE_CAPABILITIES,
    risk_capability_rules=SETTINGS_RISK_CAPABILITY_RULES,
    mutable_setting_keys=(
        SETTING_SSH_DEFAULT_HOST,
        SETTING_SSH_DEFAULT_PORT,
        SETTING_SSH_DEFAULT_USER,
        SETTING_LOCAL_SHELL_DEFAULT_KIND,
        SETTING_UART_DEFAULT_BAUD_RATE,
    ),
)

bridges = {}
pending_terminal_starts = {}
pending_terminal_bridges = {}
pending_terminal_start_context = {}
# Deadlines are epoch seconds; None is reserved for a private Desktop login
# whose lifetime is the owned backend process, not a browser idle timeout.
active_sessions = {}
socket_session_tokens = {}


class TerminalInputOrder:
    """Write the terminal input of one browser connection in the order it was sent.

    Every Socket.IO event runs in its own thread, so adjacent keystrokes can
    otherwise reach the terminal swapped. Whichever thread arrives first writes
    everything that is due; the others only leave their input here.
    """

    # The transport is ordered, so after this long a missing input will never come.
    MAX_GAP_SECONDS = 2.0

    def __init__(self):
        self._lock = threading.Lock()
        self._queues = {}

    def submit(self, sid, terminal_id, sequence, data, write):
        key = (sid, terminal_id)
        with self._lock:
            queue = self._queues.setdefault(
                key, {'next': 1, 'pending': {}, 'writing': False, 'progress_at': time.monotonic()})
            pending = queue['pending']
            if sequence < queue['next']:
                return
            if not pending:
                queue['progress_at'] = time.monotonic()
            pending[sequence] = data
            if queue['next'] not in pending and time.monotonic() - queue['progress_at'] > self.MAX_GAP_SECONDS:
                queue['next'] = min(pending)
            if queue['writing']:
                return
            queue['writing'] = True
        while True:
            with self._lock:
                if queue['next'] not in pending:
                    queue['writing'] = False
                    return
                data = pending.pop(queue['next'])
                queue['next'] += 1
                queue['progress_at'] = time.monotonic()
            try:
                write(data)
            except Exception as exc:
                log_message(f'[!] Terminal input failed: {exc}')

    def discard(self, sid):
        with self._lock:
            for key in [key for key in self._queues if key[0] == sid]:
                del self._queues[key]


terminal_input_order = TerminalInputOrder()
socket_client_ips = {}
socket_browser_identities = {}
socket_browser_authorized = {}
image_preview_viewers = {}
image_preview_lock = threading.Lock()
socket_browser_auth_challenges = {}
agent_states = {}
agent_session_ids = {}
agent_viewer_ids = {}
agent_lock = threading.RLock()
external_agent_lock = threading.RLock()
terminal_start_lock = threading.RLock()
session_cleanup_task_started = False

class AgentAuditStore:
    def __init__(self):
        self._entries = {}

    def append(self, session_token, terminal_id, event_type, **fields):
        if not session_token or not terminal_id or not isinstance(event_type, str):
            return None
        key = (session_token, terminal_id)
        now = time.time()
        entry = {
            'event_type': event_type,
            'recorded_at': now,
            'session_id': get_agent_session_id(session_token),
            'terminal_id': terminal_id,
        }
        for field, value in fields.items():
            if value is not None:
                entry[field] = value
        bucket = self._entries.setdefault(key, deque(maxlen=AGENT_AUDIT_EVENTS))
        bucket.append(entry)
        self._trim_bucket(key, now)
        return dict(entry)

    def get_recent(self, session_token, terminal_id):
        key = (session_token, terminal_id)
        bucket = self._entries.get(key)
        if not bucket:
            return []
        self._trim_bucket(key, time.time())
        return [dict(entry) for entry in bucket]

    def discard(self, session_token, terminal_id=None):
        if terminal_id is not None:
            self._entries.pop((session_token, terminal_id), None)
            return
        for key in [
            key for key in self._entries
            if key[0] == session_token
        ]:
            self._entries.pop(key, None)

    def clear(self):
        self._entries.clear()

    def _trim_bucket(self, key, now):
        bucket = self._entries.get(key)
        if not bucket:
            return
        expires_before = now - AGENT_AUDIT_TTL_SECONDS
        while bucket and bucket[0].get('recorded_at', 0) < expires_before:
            bucket.popleft()
        if not bucket:
            self._entries.pop(key, None)

agent_audit_store = AgentAuditStore()

class SettingsAuditStore:
    def __init__(self):
        self._entries = deque(maxlen=SETTINGS_AUDIT_EVENTS)
        self._lock = threading.RLock()

    def append(self, event_type, **fields):
        if not isinstance(event_type, str) or not event_type:
            return None
        entry = {
            'event_type': event_type,
            'recorded_at': time.time(),
        }
        for field, value in fields.items():
            if value is not None:
                entry[field] = value
        with self._lock:
            self._entries.append(entry)
        return dict(entry)

    def get_recent(self):
        with self._lock:
            return [dict(entry) for entry in self._entries]

    def clear(self):
        with self._lock:
            self._entries.clear()


settings_audit_store = SettingsAuditStore()
runtime_settings_lock = threading.RLock()
runtime_settings = {
    SETTING_DEFAULT_CONNECTION_TYPE: DEFAULT_CONNECTION_TYPE,
    SETTING_SSH_DEFAULT_HOST: SSH_HOST,
    SETTING_SSH_DEFAULT_PORT: SSH_PORT,
    SETTING_SSH_DEFAULT_USER: SSH_USER,
    SETTING_LOCAL_SHELL_DEFAULT_KIND: LOCAL_SHELL_KIND_BASH,
    SETTING_UART_DEFAULT_BAUD_RATE: DEFAULT_UART_BAUD_RATE,
}
runtime_settings_version = SETTINGS_VERSION
settings_admin_grants_lock = threading.RLock()
settings_admin_grants = {}
socket_settings_admin_grant_ids = {}

class AgentTranscriptStore:
    def __init__(self):
        self._entries = {}

    def append_terminal_output(self, session_token, terminal_id, data):
        if not session_token or not terminal_id or not isinstance(data, str):
            return
        sanitized = sanitize_agent_transcript_text(data)
        if not sanitized:
            return
        encoded = sanitized.encode('utf-8', errors='ignore')
        key = (session_token, terminal_id)
        now = time.time()
        bucket = self._entries.setdefault(key, {'events': deque(), 'bytes': 0})
        start = 0
        while start < len(encoded):
            end = min(start + AGENT_TRANSCRIPT_MAX_EVENT_BYTES, len(encoded))
            # Keep each event bounded without truncating a batch or a UTF-8 character.
            while end < len(encoded) and encoded[end] & 0xc0 == 0x80:
                end -= 1
            chunk = encoded[start:end]
            bucket['events'].append({
                'captured_at': now,
                'data': chunk.decode('utf-8'),
                'byte_length': len(chunk),
                'untrusted': True,
            })
            bucket['bytes'] += len(chunk)
            self._trim_bucket(bucket, now)
            start = end

    def get_recent(self, session_token, terminal_id):
        key = (session_token, terminal_id)
        bucket = self._entries.get(key)
        if not bucket:
            return []
        self._trim_bucket(bucket, time.time())
        return [dict(event) for event in bucket['events']]

    def discard(self, session_token, terminal_id=None):
        if terminal_id is not None:
            self._entries.pop((session_token, terminal_id), None)
            return
        for key in [
            key for key in self._entries
            if key[0] == session_token
        ]:
            self._entries.pop(key, None)

    def clear(self):
        self._entries.clear()

    def _trim_bucket(self, bucket, now):
        expires_before = now - AGENT_TRANSCRIPT_TTL_SECONDS
        events = bucket['events']
        while events and (
            len(events) > AGENT_TRANSCRIPT_MAX_EVENTS
            or bucket['bytes'] > AGENT_TRANSCRIPT_MAX_BYTES
            or events[0]['captured_at'] < expires_before
        ):
            removed = events.popleft()
            bucket['bytes'] -= removed['byte_length']

def strip_terminal_display_text(value):
    value = ANSI_OSC_PATTERN.sub('', value)
    value = ANSI_CSI_PATTERN.sub('', value)
    value = ANSI_ESCAPE_PATTERN.sub('', value)
    value = value.replace('\r\n', '\n').replace('\r', '\n')
    value = AGENT_TRANSCRIPT_CONTROL_PATTERN.sub('', value)
    return value

def sanitize_agent_transcript_text(value):
    return strip_terminal_display_text(value)

agent_transcript_store = AgentTranscriptStore()

class AgentUserInputMetadataStore:
    def __init__(self):
        self._entries = {}

    def append_input(self, session_token, terminal_id, data, privacy_state=AGENT_PRIVACY_NORMAL):
        if not session_token or not terminal_id or not isinstance(data, str):
            return
        metadata = summarize_agent_user_input_metadata(terminal_id, data, privacy_state)
        key = (session_token, terminal_id)
        now = time.time()
        metadata['timestamp'] = now
        bucket = self._entries.setdefault(key, deque())
        bucket.append(metadata)
        self._trim_bucket(bucket, now)

    def get_recent(self, session_token, terminal_id):
        key = (session_token, terminal_id)
        bucket = self._entries.get(key)
        if not bucket:
            return []
        self._trim_bucket(bucket, time.time())
        return [dict(event) for event in bucket]

    def discard(self, session_token, terminal_id=None):
        if terminal_id is not None:
            self._entries.pop((session_token, terminal_id), None)
            return
        for key in [
            key for key in self._entries
            if key[0] == session_token
        ]:
            self._entries.pop(key, None)

    def clear(self):
        self._entries.clear()

    def _trim_bucket(self, bucket, now):
        expires_before = now - AGENT_USER_INPUT_METADATA_TTL_SECONDS
        while bucket and (
            len(bucket) > AGENT_USER_INPUT_METADATA_MAX_EVENTS
            or bucket[0]['timestamp'] < expires_before
        ):
            bucket.popleft()

def summarize_agent_user_input_metadata(terminal_id, value, privacy_state=AGENT_PRIVACY_NORMAL):
    encoded = value.encode('utf-8', errors='ignore')
    contains_control_chars = has_agent_control_chars(value)
    if privacy_state not in AGENT_PRIVACY_STATES:
        privacy_state = AGENT_PRIVACY_NORMAL
    metadata = {
        'terminal_id': terminal_id,
        'byte_length': len(encoded),
        'line_count': value.count('\n') + (1 if value and not value.endswith('\n') else 0),
        'contains_control_chars': contains_control_chars,
        'privacy_state': privacy_state,
    }
    if privacy_state != AGENT_PRIVACY_NORMAL:
        metadata['redacted'] = True
    elif value and not contains_control_chars:
        preview = escape_agent_preview(value)
        if len(preview) > AGENT_USER_INPUT_PREVIEW_CHARS:
            preview = preview[:AGENT_USER_INPUT_PREVIEW_CHARS] + '...'
        metadata['escaped_preview'] = preview
    return metadata

agent_user_input_metadata_store = AgentUserInputMetadataStore()

operator_observation_lock = threading.Lock()
operator_observations = {}

def operator_observation_key(session_token, terminal_id):
    return (session_token, terminal_id)

def operator_observation_path(observation_id, started_at=None):
    if not OPERATOR_OBSERVATION_DIR:
        return None
    day = time.strftime('%Y%m%d', time.localtime(started_at or time.time()))
    return OPERATOR_OBSERVATION_DIR / day / f'{observation_id}.jsonl'

def public_operator_observation_state(session_token, terminal_id):
    record = operator_observations.get(operator_observation_key(session_token, terminal_id))
    if not record:
        return {
            'terminal_id': terminal_id,
            'active': False,
            'enabled': OPERATOR_OBSERVATION_DIR is not None,
        }
    return {
        'terminal_id': terminal_id,
        'active': True,
        'enabled': OPERATOR_OBSERVATION_DIR is not None,
        'observation_id': record.get('observation_id'),
        'started_at': record.get('started_at'),
        'started_by_viewer_id': record.get('started_by_viewer_id'),
        'event_count': record.get('event_count', 0),
    }

def emit_operator_observation_state(session_token, terminal_id):
    payload = public_operator_observation_state(session_token, terminal_id)
    for sid in get_session_sids(session_token):
        socketio.emit(OPERATOR_OBSERVATION_EVENT_STATE, payload, room=sid)

def write_operator_observation_event(record, payload):
    path = record.get('path')
    if not path:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a', encoding='utf-8') as handle:
        handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + '\n')

def record_operator_observation_event(session_token, terminal_id, kind, metadata=None, sid=None):
    with operator_observation_lock:
        record = operator_observations.get(operator_observation_key(session_token, terminal_id))
        if not record:
            return None
        record['event_count'] += 1
        payload = {
            'event_type': 'operator_observation_event',
            'observation_id': record['observation_id'],
            'terminal_id': terminal_id,
            'seq': record['event_count'],
            'timestamp': time.time(),
            'kind': kind,
            'viewer_id': get_agent_viewer_id(sid) if sid else None,
            'metadata': metadata or {},
        }
        write_operator_observation_event(record, payload)
        return payload

def stop_operator_observation(session_token, terminal_id, reason, sid=None):
    with operator_observation_lock:
        record = operator_observations.pop(operator_observation_key(session_token, terminal_id), None)
        if record:
            write_operator_observation_event(record, {
                'event_type': 'operator_observation_stop',
                'observation_id': record['observation_id'],
                'terminal_id': terminal_id,
                'timestamp': time.time(),
                'viewer_id': get_agent_viewer_id(sid) if sid else None,
                'metadata': {
                    'event_count': record.get('event_count', 0),
                    'reason': reason,
                },
            })
    return record

def summarize_operator_input_metadata(value, privacy_state=AGENT_PRIVACY_NORMAL):
    encoded = value.encode('utf-8', errors='ignore')
    return {
        'byte_length': len(encoded),
        'line_count': value.count('\n') + (1 if value and not value.endswith('\n') else 0),
        'contains_control_chars': has_agent_control_chars(value),
        'privacy_state': privacy_state if privacy_state in AGENT_PRIVACY_STATES else AGENT_PRIVACY_NORMAL,
        'raw_preview_recorded': False,
    }

class AgentViewportSnapshotStore:
    def __init__(self):
        self._entries = {}

    def put(self, session_token, terminal_id, sid, snapshot):
        if not session_token or not terminal_id or not sid:
            return None, AGENT_ERROR_SNAPSHOT_INVALID
        key = (session_token, terminal_id, sid)
        now = time.time()
        existing = self._entries.get(key)
        snapshot_seq = snapshot.get('snapshot_seq')
        if existing and isinstance(snapshot_seq, int) and snapshot_seq <= existing.get('snapshot_seq', -1):
            stale = dict(snapshot)
            stale['status'] = 'stale'
            stale['stored_at'] = now
            return stale, AGENT_ERROR_SNAPSHOT_STALE
        stored = dict(snapshot)
        stored['stored_at'] = now
        stored['status'] = 'accepted'
        stored['untrusted'] = True
        self._entries[key] = stored
        self._trim(now)
        return dict(stored), None

    def get_latest(self, session_token, terminal_id, sid):
        key = (session_token, terminal_id, sid)
        snapshot = self._entries.get(key)
        if not snapshot:
            return None
        if snapshot.get('stored_at', 0) < time.time() - AGENT_VIEWPORT_SNAPSHOT_TTL_SECONDS:
            self._entries.pop(key, None)
            return None
        return dict(snapshot)

    def discard(self, session_token, terminal_id=None, sid=None):
        for key in [
            key for key in self._entries
            if key[0] == session_token
            and (terminal_id is None or key[1] == terminal_id)
            and (sid is None or key[2] == sid)
        ]:
            self._entries.pop(key, None)

    def clear(self):
        self._entries.clear()

    def _trim(self, now):
        expires_before = now - AGENT_VIEWPORT_SNAPSHOT_TTL_SECONDS
        for key in [
            key for key, snapshot in self._entries.items()
            if snapshot.get('stored_at', 0) < expires_before
        ]:
            self._entries.pop(key, None)

def validate_agent_viewport_snapshot_payload(data):
    if not isinstance(data, dict):
        return None, AGENT_ERROR_SNAPSHOT_INVALID
    terminal_id = validate_terminal_id_payload(data)
    if not terminal_id:
        return None, AGENT_ERROR_SNAPSHOT_INVALID
    try:
        cols = int(data.get('cols'))
        rows = int(data.get('rows'))
        viewport_y = int(data.get('viewport_y'))
        base_y = int(data.get('base_y'))
        snapshot_seq = int(data.get('snapshot_seq'))
        output_seq = int(data.get('output_seq', 0))
    except (TypeError, ValueError):
        return None, AGENT_ERROR_SNAPSHOT_INVALID
    if not (MIN_TERMINAL_COLS <= cols <= MAX_TERMINAL_COLS):
        return None, AGENT_ERROR_SNAPSHOT_INVALID
    if not (MIN_TERMINAL_ROWS <= rows <= MAX_TERMINAL_ROWS):
        return None, AGENT_ERROR_SNAPSHOT_INVALID
    if viewport_y < 0 or base_y < 0 or snapshot_seq < 1 or output_seq < 0:
        return None, AGENT_ERROR_SNAPSHOT_INVALID
    lines = data.get('lines')
    if not isinstance(lines, list) or len(lines) != rows:
        return None, AGENT_ERROR_SNAPSHOT_INVALID
    total_bytes = 0
    normalized_lines = []
    for line in lines:
        if not isinstance(line, str):
            return None, AGENT_ERROR_SNAPSHOT_INVALID
        line_bytes = len(line.encode('utf-8', errors='ignore'))
        if line_bytes > AGENT_VIEWPORT_SNAPSHOT_MAX_LINE_BYTES:
            return None, AGENT_ERROR_SNAPSHOT_TOO_LARGE
        total_bytes += line_bytes
        if total_bytes > AGENT_VIEWPORT_SNAPSHOT_MAX_BYTES:
            return None, AGENT_ERROR_SNAPSHOT_TOO_LARGE
        normalized_lines.append(line)
    return {
        'terminal_id': terminal_id,
        'cols': cols,
        'rows': rows,
        'viewport_y': viewport_y,
        'base_y': base_y,
        'snapshot_seq': snapshot_seq,
        'output_seq': output_seq,
        'captured_at': data.get('captured_at') if isinstance(data.get('captured_at'), str) else None,
        'line_count': len(normalized_lines),
        'byte_length': total_bytes,
        'lines': normalized_lines,
    }, None

agent_viewport_snapshot_store = AgentViewportSnapshotStore()

class HeadlessTerminalGrid:
    def __init__(self, cols, rows):
        self.cols = self._clamp_cols(cols)
        self.rows = self._clamp_rows(rows)
        self.lines = [self._blank_line() for _ in range(self.rows)]
        self.cursor_x = 0
        self.cursor_y = 0
        self.saved_cursor = (0, 0)
        self.output_seq = 0
        self.screen_seq = 0
        self.updated_at = None

    def resize(self, cols, rows):
        cols = self._clamp_cols(cols)
        rows = self._clamp_rows(rows)
        if cols == self.cols and rows == self.rows:
            return
        resized = []
        for line in self.lines[:rows]:
            resized.append((line + [' '] * cols)[:cols])
        while len(resized) < rows:
            resized.append([' '] * cols)
        self.cols = cols
        self.rows = rows
        self.lines = resized
        self.cursor_x = min(self.cursor_x, self.cols - 1)
        self.cursor_y = min(self.cursor_y, self.rows - 1)

    def feed(self, data, output_seq=None):
        if not isinstance(data, str):
            return
        if isinstance(output_seq, int) and output_seq > self.output_seq:
            self.output_seq = output_seq
        self.updated_at = time.time()
        self.screen_seq += 1
        index = 0
        while index < len(data):
            char = data[index]
            if char == '\x1b':
                index = self._consume_escape(data, index)
                continue
            if char == '\r':
                self.cursor_x = 0
            elif char == '\n':
                self._linefeed()
            elif char == '\b':
                self.cursor_x = max(0, self.cursor_x - 1)
            elif char == '\t':
                spaces = 8 - (self.cursor_x % 8)
                for _space in range(spaces):
                    self._put_char(' ')
            elif ord(char) >= 32:
                self._put_char(char)
            index += 1

    def snapshot(self, terminal_id, bridge_output_seq=None):
        output_seq = bridge_output_seq if isinstance(bridge_output_seq, int) else self.output_seq
        lines = [''.join(line).rstrip(' ') for line in self.lines]
        byte_length = sum(len(line.encode('utf-8', errors='ignore')) for line in lines)
        return {
            'source': AGENT_HEADLESS_SCREEN_SOURCE,
            'provisional': True,
            'terminal_id': terminal_id,
            'cols': self.cols,
            'rows': self.rows,
            'viewport_y': 0,
            'base_y': 0,
            'output_seq': output_seq,
            'screen_seq': self.screen_seq,
            'updated_at': self.updated_at,
            'line_count': len(lines),
            'byte_length': byte_length,
            'cursor_x': self.cursor_x,
            'cursor_y': self.cursor_y,
            'lines': lines,
        }

    def _blank_line(self):
        return [' '] * self.cols

    def _put_char(self, char):
        if self.cursor_x >= self.cols:
            self.cursor_x = 0
            self._linefeed()
        self.lines[self.cursor_y][self.cursor_x] = char
        self.cursor_x += 1

    def _linefeed(self):
        self.cursor_y += 1
        if self.cursor_y < self.rows:
            return
        self.lines.pop(0)
        self.lines.append(self._blank_line())
        self.cursor_y = self.rows - 1

    def _consume_escape(self, data, index):
        if index + 1 >= len(data):
            return len(data)
        prefix = data[index + 1]
        if prefix == ']':
            return self._consume_osc(data, index + 2)
        if prefix == '[':
            # The text-only mirror ignores SGR. Skip complete color sequences
            # before scanning and converting every parameter in Python.
            sequence = ANSI_CSI_PATTERN.match(data, index)
            if sequence and data[sequence.end() - 1] == 'm':
                return sequence.end()
            return self._consume_csi(data, index + 2)
        if prefix == '7':
            self.saved_cursor = (self.cursor_x, self.cursor_y)
        elif prefix == '8':
            self.cursor_x, self.cursor_y = self.saved_cursor
        elif prefix in {'D', 'E'}:
            self._linefeed()
            if prefix == 'E':
                self.cursor_x = 0
        elif prefix == 'M':
            self._reverse_index()
        elif prefix == 'c':
            self._clear_screen()
            self.cursor_x = 0
            self.cursor_y = 0
        return index + 2

    def _consume_osc(self, data, index):
        while index < len(data):
            if data[index] == '\x07':
                return index + 1
            if data[index] == '\x1b' and index + 1 < len(data) and data[index + 1] == '\\':
                return index + 2
            index += 1
        return len(data)

    def _consume_csi(self, data, index):
        start = index
        while index < len(data):
            char = data[index]
            if '@' <= char <= '~':
                self._handle_csi(data[start:index], char)
                return index + 1
            index += 1
        return len(data)

    def _handle_csi(self, params, final):
        numbers = self._csi_numbers(params)
        count = numbers[0] if numbers else 1
        if final in {'A', 'B', 'C', 'D'}:
            count = max(1, count)
            if final == 'A':
                self.cursor_y = max(0, self.cursor_y - count)
            elif final == 'B':
                self.cursor_y = min(self.rows - 1, self.cursor_y + count)
            elif final == 'C':
                self.cursor_x = min(self.cols - 1, self.cursor_x + count)
            else:
                self.cursor_x = max(0, self.cursor_x - count)
        elif final in {'H', 'f'}:
            row = numbers[0] if len(numbers) >= 1 else 1
            col = numbers[1] if len(numbers) >= 2 else 1
            self.cursor_y = min(self.rows - 1, max(0, row - 1))
            self.cursor_x = min(self.cols - 1, max(0, col - 1))
        elif final == 'G':
            self.cursor_x = min(self.cols - 1, max(0, count - 1))
        elif final == 'd':
            self.cursor_y = min(self.rows - 1, max(0, count - 1))
        elif final == 'J':
            self._clear_display(count if numbers else 0)
        elif final == 'K':
            self._clear_line(count if numbers else 0)
        elif final == 'S':
            self._scroll_up(max(1, count))
        elif final == 'T':
            self._scroll_down(max(1, count))
        elif final in {'h', 'l'}:
            self._handle_mode_set_reset(final, numbers)
        elif final == 's':
            self.saved_cursor = (self.cursor_x, self.cursor_y)
        elif final == 'u':
            self.cursor_x, self.cursor_y = self.saved_cursor

    def _csi_numbers(self, params):
        params = params.strip()
        while params and params[0] in '?>!':
            params = params[1:]
        if not params:
            return []
        values = []
        for part in params.split(';'):
            if part == '':
                values.append(1)
                continue
            match = re.match(r'^\d+', part)
            values.append(int(match.group(0)) if match else 1)
        return values

    def _clear_display(self, mode):
        if mode in {2, 3}:
            self._clear_screen()
        elif mode == 1:
            for row in range(0, self.cursor_y):
                self.lines[row] = self._blank_line()
            self.lines[self.cursor_y][:self.cursor_x + 1] = [' '] * (self.cursor_x + 1)
        else:
            self.lines[self.cursor_y][self.cursor_x:] = [' '] * (self.cols - self.cursor_x)
            for row in range(self.cursor_y + 1, self.rows):
                self.lines[row] = self._blank_line()

    def _clear_line(self, mode):
        if mode == 2:
            self.lines[self.cursor_y] = self._blank_line()
        elif mode == 1:
            self.lines[self.cursor_y][:self.cursor_x + 1] = [' '] * (self.cursor_x + 1)
        else:
            self.lines[self.cursor_y][self.cursor_x:] = [' '] * (self.cols - self.cursor_x)

    def _clear_screen(self):
        self.lines = [self._blank_line() for _ in range(self.rows)]

    def _handle_mode_set_reset(self, final, numbers):
        if not any(number in {1047, 1049} for number in numbers):
            return
        if final == 'h':
            self.saved_cursor = (self.cursor_x, self.cursor_y)
        self._clear_screen()
        self.cursor_x = 0
        self.cursor_y = 0

    def _scroll_up(self, count):
        for _index in range(min(count, self.rows)):
            self.lines.pop(0)
            self.lines.append(self._blank_line())

    def _scroll_down(self, count):
        for _index in range(min(count, self.rows)):
            self.lines.pop()
            self.lines.insert(0, self._blank_line())

    def _reverse_index(self):
        if self.cursor_y > 0:
            self.cursor_y -= 1
            return
        self.lines.pop()
        self.lines.insert(0, self._blank_line())

    @staticmethod
    def _clamp_cols(cols):
        try:
            cols = int(cols)
        except (TypeError, ValueError):
            cols = 80
        return max(MIN_TERMINAL_COLS, min(MAX_TERMINAL_COLS, cols))

    @staticmethod
    def _clamp_rows(rows):
        try:
            rows = int(rows)
        except (TypeError, ValueError):
            rows = 24
        return max(MIN_TERMINAL_ROWS, min(MAX_TERMINAL_ROWS, rows))

class AgentHeadlessTerminalMirrorStore:
    def __init__(self):
        self._entries = {}
        self._lock = threading.RLock()

    def update_output(self, session_token, terminal_id, payload, cols, rows):
        if not session_token or not terminal_id or not isinstance(payload, dict):
            return
        if payload.get('message_type') != 'terminal':
            return
        data = payload.get('data')
        if not isinstance(data, str) or data == '':
            return
        key = (session_token, terminal_id)
        with self._lock:
            grid = self._entries.get(key)
            if not grid:
                grid = HeadlessTerminalGrid(cols, rows)
                self._entries[key] = grid
            else:
                grid.resize(cols, rows)
            grid.feed(data, output_seq=payload.get('output_seq'))

    def get_screen(self, session_token, terminal_id, cols, rows, output_seq=None):
        if not session_token or not terminal_id:
            return None
        key = (session_token, terminal_id)
        with self._lock:
            grid = self._entries.get(key)
            if not grid:
                grid = HeadlessTerminalGrid(cols, rows)
                return grid.snapshot(terminal_id, bridge_output_seq=output_seq)
            grid.resize(cols, rows)
            return grid.snapshot(terminal_id, bridge_output_seq=output_seq)

    def discard(self, session_token, terminal_id=None):
        with self._lock:
            for key in [
                key for key in self._entries
                if key[0] == session_token
                and (terminal_id is None or key[1] == terminal_id)
            ]:
                self._entries.pop(key, None)

    def clear(self):
        with self._lock:
            self._entries.clear()

agent_headless_terminal_mirror_store = AgentHeadlessTerminalMirrorStore()

def parse_agent_viewport_render_wait_ms(value):
    try:
        wait_ms = int(value if value is not None else AGENT_VIEWPORT_RENDER_WAIT_MS)
    except (TypeError, ValueError):
        wait_ms = AGENT_VIEWPORT_RENDER_WAIT_MS
    return max(0, min(wait_ms, AGENT_VIEWPORT_RENDER_MAX_WAIT_MS))

def parse_agent_render_mode(value):
    if value is None:
        return AGENT_RENDER_DEFAULT_MODE
    if not isinstance(value, str):
        return None
    render_mode = value.strip().lower().replace('-', '_')
    if render_mode in AGENT_RENDER_MODES:
        return render_mode
    return None

def resolve_agent_render_mode(render_mode):
    if render_mode == AGENT_RENDER_MODE_AUTO:
        return AGENT_RENDER_EFFECTIVE_AUTO_MODE
    return render_mode

def validate_agent_viewport_render_result_payload(data, expected_request):
    if not isinstance(data, dict) or not isinstance(expected_request, dict):
        return None, AGENT_ERROR_RENDER_INVALID
    if data.get('request_id') != expected_request.get('request_id'):
        return None, AGENT_ERROR_RENDER_STALE
    terminal_id = validate_terminal_id_payload(data)
    if not terminal_id or terminal_id != expected_request.get('terminal_id'):
        return None, AGENT_ERROR_RENDER_INVALID
    render_type = data.get('render_type')
    mime_type = data.get('mime_type')
    if render_type != 'xterm_viewport' or mime_type != 'image/png':
        return None, AGENT_ERROR_RENDER_INVALID
    render_mode = parse_agent_render_mode(data.get('render_mode'))
    expected_render_mode = expected_request.get('render_mode')
    if render_mode is None:
        return None, AGENT_ERROR_RENDER_INVALID
    if render_mode == AGENT_RENDER_MODE_AUTO:
        render_mode = resolve_agent_render_mode(render_mode)
    if expected_render_mode and render_mode != expected_render_mode:
        return None, AGENT_ERROR_RENDER_INVALID
    try:
        cols = int(data.get('cols'))
        rows = int(data.get('rows'))
        pixel_width = int(data.get('pixel_width'))
        pixel_height = int(data.get('pixel_height'))
        output_seq = int(data.get('output_seq', 0))
    except (TypeError, ValueError):
        return None, AGENT_ERROR_RENDER_INVALID
    if not (MIN_TERMINAL_COLS <= cols <= MAX_TERMINAL_COLS):
        return None, AGENT_ERROR_RENDER_INVALID
    if not (MIN_TERMINAL_ROWS <= rows <= MAX_TERMINAL_ROWS):
        return None, AGENT_ERROR_RENDER_INVALID
    if pixel_width <= 0 or pixel_height <= 0:
        return None, AGENT_ERROR_RENDER_INVALID
    if pixel_width <= 1 or pixel_height <= 1:
        return None, AGENT_ERROR_RENDER_NOT_VISIBLE
    if pixel_width * pixel_height > AGENT_VIEWPORT_RENDER_MAX_PIXELS:
        return None, AGENT_ERROR_RENDER_TOO_LARGE
    if output_seq < 0:
        return None, AGENT_ERROR_RENDER_INVALID
    image_base64 = data.get('image_base64')
    if not isinstance(image_base64, str) or not image_base64:
        return None, AGENT_ERROR_RENDER_INVALID
    try:
        image_bytes = base64.b64decode(image_base64.encode('ascii'), validate=True)
    except Exception:
        return None, AGENT_ERROR_RENDER_INVALID
    if not image_bytes.startswith(b'\x89PNG\r\n\x1a\n'):
        return None, AGENT_ERROR_RENDER_INVALID
    if len(image_bytes) < 24 or image_bytes[12:16] != b'IHDR':
        return None, AGENT_ERROR_RENDER_INVALID
    actual_pixel_width, actual_pixel_height = struct.unpack('>II', image_bytes[16:24])
    if actual_pixel_width <= 1 or actual_pixel_height <= 1:
        return None, AGENT_ERROR_RENDER_NOT_VISIBLE
    if actual_pixel_width != pixel_width or actual_pixel_height != pixel_height:
        return None, AGENT_ERROR_RENDER_INVALID
    if len(image_bytes) > AGENT_VIEWPORT_RENDER_MAX_IMAGE_BYTES:
        return None, AGENT_ERROR_RENDER_TOO_LARGE
    source = data.get('source')
    if source not in {None, 'visible_xterm_dom', 'terminal_mirror_canvas'}:
        return None, AGENT_ERROR_RENDER_INVALID
    return {
        'request_id': expected_request.get('request_id'),
        'terminal_id': terminal_id,
        'render_type': render_type,
        'render_mode': render_mode,
        'mime_type': mime_type,
        'image_base64': image_base64,
        'image_byte_length': len(image_bytes),
        'cols': cols,
        'rows': rows,
        'pixel_width': pixel_width,
        'pixel_height': pixel_height,
        'output_seq': output_seq,
        'captured_at': data.get('captured_at') if isinstance(data.get('captured_at'), str) else None,
        'source': source,
    }, None

class AgentViewportRenderRequestStore:
    def __init__(self):
        self._requests = {}
        self._lock = threading.RLock()

    def create(self, session_token, terminal_id, sid, state, bridge, render_mode=None):
        request_id = 'agrv_' + secrets.token_urlsafe(12)
        now = time.time()
        render_mode = render_mode or AGENT_RENDER_MODE_VISIBLE_XTERM_PNG
        request_payload = {
            'request_id': request_id,
            'terminal_id': terminal_id,
            'render_type': 'xterm_viewport',
            'render_mode': render_mode,
            'mime_type': 'image/png',
            'session_id': state.session_id,
            'viewer_id': state.viewer_id,
            'agent_binding_id': state.agent_binding_id,
            'mode_version': state.mode_version,
            'privacy_version': state.privacy_version,
            'cols': bridge.cols,
            'rows': bridge.rows,
            'output_seq': bridge.output_seq,
            'created_at': now,
        }
        entry = {
            'request': request_payload,
            'session_token': session_token,
            'terminal_id': terminal_id,
            'sid': sid,
            'created_at': now,
            'expires_at': now + AGENT_VIEWPORT_RENDER_REQUEST_TTL_SECONDS,
            'event': threading.Event(),
            'result': None,
            'error_code': None,
        }
        with self._lock:
            self._trim(now)
            self._requests[request_id] = entry
        return dict(request_payload)

    def resolve(self, session_token, terminal_id, sid, data):
        if not isinstance(data, dict):
            return None, AGENT_ERROR_RENDER_INVALID
        request_id = data.get('request_id')
        if not isinstance(request_id, str):
            return None, AGENT_ERROR_RENDER_INVALID
        with self._lock:
            self._trim(time.time())
            entry = self._requests.get(request_id)
            if not entry:
                return None, AGENT_ERROR_RENDER_STALE
            if (
                entry.get('session_token') != session_token
                or entry.get('terminal_id') != terminal_id
                or entry.get('sid') != sid
            ):
                return None, AGENT_ERROR_RENDER_STALE
            client_error = data.get('error_code')
            if data.get('status') == AGENT_STATUS_FAILED and isinstance(client_error, str):
                if client_error not in {
                    AGENT_ERROR_RENDER_INVALID,
                    AGENT_ERROR_RENDER_TOO_LARGE,
                    AGENT_ERROR_RENDER_TIMEOUT,
                    AGENT_ERROR_RENDER_STALE,
                    AGENT_ERROR_RENDER_NOT_VISIBLE,
                    AGENT_ERROR_PRIVACY_BLOCKED,
                    AGENT_ERROR_PAUSED,
                    AGENT_ERROR_TERMINAL_NOT_FOUND,
                    AGENT_ERROR_NOT_ATTACHED,
                }:
                    client_error = AGENT_ERROR_RENDER_INVALID
                entry['result'] = None
                entry['error_code'] = client_error
                entry['event'].set()
                return None, client_error
            result, error_code = validate_agent_viewport_render_result_payload(
                data,
                entry.get('request'),
            )
            entry['result'] = result
            entry['error_code'] = error_code
            entry['event'].set()
            return result, error_code

    def fail(self, session_token, terminal_id, sid, request_id, error_code):
        if not isinstance(request_id, str):
            return AGENT_ERROR_RENDER_INVALID
        with self._lock:
            self._trim(time.time())
            entry = self._requests.get(request_id)
            if not entry:
                return AGENT_ERROR_RENDER_STALE
            if (
                entry.get('session_token') != session_token
                or entry.get('terminal_id') != terminal_id
                or entry.get('sid') != sid
            ):
                return AGENT_ERROR_RENDER_STALE
            entry['result'] = None
            entry['error_code'] = error_code
            entry['event'].set()
            return error_code

    def wait(self, request_id, wait_ms):
        with self._lock:
            entry = self._requests.get(request_id)
        if not entry:
            return None, AGENT_ERROR_RENDER_STALE
        if not entry['event'].wait(wait_ms / 1000.0):
            with self._lock:
                self._requests.pop(request_id, None)
            return None, AGENT_ERROR_RENDER_TIMEOUT
        with self._lock:
            entry = self._requests.pop(request_id, entry)
        if entry.get('error_code'):
            return None, entry.get('error_code')
        return dict(entry.get('result') or {}), None

    def discard(self, session_token, terminal_id=None, sid=None):
        with self._lock:
            for request_id, entry in list(self._requests.items()):
                if entry.get('session_token') == session_token \
                        and (terminal_id is None or entry.get('terminal_id') == terminal_id) \
                        and (sid is None or entry.get('sid') == sid):
                    entry['error_code'] = AGENT_ERROR_RENDER_STALE
                    entry['event'].set()
                    self._requests.pop(request_id, None)

    def clear(self):
        with self._lock:
            for entry in self._requests.values():
                entry['error_code'] = AGENT_ERROR_RENDER_STALE
                entry['event'].set()
            self._requests.clear()

    def _trim(self, now):
        for request_id, entry in list(self._requests.items()):
            if entry.get('expires_at', 0) < now:
                entry['error_code'] = AGENT_ERROR_RENDER_TIMEOUT
                entry['event'].set()
                self._requests.pop(request_id, None)

agent_viewport_render_request_store = AgentViewportRenderRequestStore()

def hash_external_agent_token(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()

class ExternalAgentAttachStore:
    def __init__(self):
        self._tokens = {}

    def create(self, state, idle_timeout_seconds=AGENT_EXTERNAL_ATTACH_TOKEN_IDLE_TIMEOUT_SECONDS,
               carrier_id=None):
        if not state:
            return None
        token = 'agt_' + secrets.token_urlsafe(24)
        now = time.time()
        expires_at = None if idle_timeout_seconds is None else now + idle_timeout_seconds
        token_hash = hash_external_agent_token(token)
        self._tokens[token_hash] = {
            'token_hash': token_hash,
            'session_token': state.session_token,
            'terminal_id': state.terminal_id,
            'sid': state.sid,
            'session_id': state.session_id,
            'viewer_id': state.viewer_id,
            'agent_binding_id': state.agent_binding_id,
            'created_at': now,
            'last_used_at': now,
            'idle_timeout_seconds': idle_timeout_seconds,
            'expires_at': expires_at,
            'revoked': False,
            'attached': False,
            'external_agent_id': 'exa_' + secrets.token_urlsafe(12),
            'carrier_id': carrier_id,
        }
        return token, dict(self._tokens[token_hash])

    def validate(self, token, terminal_id=None, renew=True):
        if not isinstance(token, str) or not token.startswith('agt_'):
            return None, AGENT_ERROR_EXTERNAL_AGENT_UNAUTHORIZED
        token_hash = hash_external_agent_token(token)
        return self.validate_hash(token_hash, terminal_id=terminal_id, renew=renew)

    def validate_hash(self, token_hash, terminal_id=None, renew=False):
        record = self._tokens.get(token_hash)
        if not record:
            return None, AGENT_ERROR_EXTERNAL_AGENT_UNAUTHORIZED
        if record.get('invalidated'):
            return None, record.get('error_code') or AGENT_ERROR_EXTERNAL_AGENT_DISCONNECTED
        if record.get('revoked'):
            return None, AGENT_ERROR_EXTERNAL_AGENT_REVOKED
        carrier_id = record.get('carrier_id')
        if tunnel_ingress.get() and tunnel_ingress.get() != carrier_id:
            return None, AGENT_ERROR_EXTERNAL_AGENT_UNAUTHORIZED
        if carrier_id:
            carrier = agent_tunnels.get(carrier_id)
            if not carrier or not carrier.active or not carrier.transport.is_active():
                return None, AGENT_ERROR_EXTERNAL_AGENT_DISCONNECTED
            grant = carrier.grants.get(record['terminal_id'])
            if not grant or grant['record']['token_hash'] != token_hash:
                return None, AGENT_ERROR_EXTERNAL_AGENT_REVOKED
        expires_at = record.get('expires_at')
        if expires_at is not None and expires_at < time.time():
            return None, AGENT_ERROR_EXTERNAL_AGENT_EXPIRED
        if terminal_id is not None and record.get('terminal_id') != terminal_id:
            return None, AGENT_ERROR_TERMINAL_MISMATCH
        if renew:
            record = self.renew_record(token_hash) or record
        return dict(record), None

    def renew_record(self, token_hash):
        stored = self._tokens.get(token_hash)
        if stored and stored.get('idle_timeout_seconds') is not None:
            now = time.time()
            stored['last_used_at'] = now
            stored['expires_at'] = now + stored['idle_timeout_seconds']
            return dict(stored)
        return dict(stored) if stored else None

    def mark_attached(self, token):
        record, error_code = self.validate(token)
        if error_code:
            return None, error_code
        stored = self._tokens.get(record['token_hash'])
        if stored:
            stored['attached'] = True
            stored['attached_at'] = time.time()
            return dict(stored), None
        return None, AGENT_ERROR_EXTERNAL_AGENT_UNAUTHORIZED

    def revoke(self, token):
        record, error_code = self.validate(token)
        if error_code:
            return None, error_code
        stored = self._tokens.get(record['token_hash'])
        if stored:
            stored['revoked'] = True
            stored['revoked_at'] = time.time()
            return dict(stored), None
        return None, AGENT_ERROR_EXTERNAL_AGENT_UNAUTHORIZED

    def discard(self, session_token, terminal_id=None, sid=None):
        discarded = []
        for token_hash, record in list(self._tokens.items()):
            if record.get('session_token') == session_token \
                    and (terminal_id is None or record.get('terminal_id') == terminal_id) \
                    and (sid is None or record.get('sid') == sid):
                record['invalidated'] = True
                record['error_code'] = AGENT_ERROR_EXTERNAL_AGENT_DISCONNECTED
                record['invalidated_at'] = time.time()
                discarded.append(dict(record))
        return discarded

    def clear(self):
        self._tokens.clear()

external_agent_attach_store = ExternalAgentAttachStore()
agent_tunnels = {}
user_ssh_tunnels = {}
user_ssh_tunnels_lock = threading.RLock()

def get_agent_session_id(session_token):
    if not session_token:
        return None
    session_id = agent_session_ids.get(session_token)
    if not session_id:
        session_id = 'ags_' + secrets.token_urlsafe(12)
        agent_session_ids[session_token] = session_id
    return session_id

def get_agent_viewer_id(sid):
    if not sid:
        return None
    viewer_id = agent_viewer_ids.get(sid)
    if not viewer_id:
        viewer_id = 'agv_' + secrets.token_urlsafe(12)
        agent_viewer_ids[sid] = viewer_id
    return viewer_id

def normalize_agent_privacy_state(value):
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower().replace('-', '_')
    if normalized in AGENT_PRIVACY_STATES:
        return normalized
    return None

class AgentControlState:
    def __init__(self, session_token, terminal_id, sid):
        self.session_token = session_token
        self.session_id = get_agent_session_id(session_token)
        self.terminal_id = terminal_id
        self.sid = sid
        self.viewer_id = get_agent_viewer_id(sid)
        self.agent_binding_id = 'agb_' + secrets.token_urlsafe(12)
        self.mode = AGENT_MODE_DISABLED
        self.paused = False
        self.control_epoch = 0
        self.mode_version = 0
        self.privacy_state = AGENT_PRIVACY_NORMAL
        self.privacy_version = 0
        self.run_id = None
        self.human_activity_seq = 0
        self.human_activity_at = None
        self.human_input_lease_expires_at = None
        self.pending_actions = {}
        self.audit_ring = deque(maxlen=AGENT_AUDIT_EVENTS)

    def public_state(self):
        human_input_lease_active = is_agent_human_input_lease_active(self)
        return {
            'session_id': self.session_id,
            'viewer_id': self.viewer_id,
            'agent_binding_id': self.agent_binding_id,
            'terminal_id': self.terminal_id,
            'mode': self.mode,
            'paused': self.paused,
            'control_epoch': self.control_epoch,
            'mode_version': self.mode_version,
            'privacy_state': self.privacy_state,
            'privacy_version': self.privacy_version,
            'run_id': self.run_id,
            'human_activity_seq': self.human_activity_seq,
            'human_activity_at': self.human_activity_at,
            'human_input_lease_expires_at': self.human_input_lease_expires_at,
            'human_input_lease_active': human_input_lease_active,
            'pending_actions': len([
                action for action in self.pending_actions.values()
                if action.get('status') in AGENT_STATUS_OPEN
            ]),
        }

class MockAgentBridge:
    def create_terminal_input_action(self, state, request_payload):
        data = ''
        if isinstance(request_payload, dict) and isinstance(request_payload.get('mock_input'), str):
            data = request_payload['mock_input']
        return {
            'action_type': AGENT_ACTION_TERMINAL_INPUT,
            'terminal_id': state.terminal_id,
            'data': data,
        }


AGENT_BRIDGE = MockAgentBridge()

class AgentProviderError(Exception):
    def __init__(self, error_code=AGENT_ERROR_PROVIDER_FAILED, message=None):
        super().__init__(message or error_code)
        self.error_code = error_code
        self.message = message

class AgentProvider:
    name = 'base'
    version = '0'

    def create_terminal_input_proposal(self, context, run):
        raise NotImplementedError

    def metadata(self):
        return {
            'provider_name': self.name,
            'provider_version': self.version,
        }

class MockAgentProvider(AgentProvider):
    name = 'mock'
    version = '1'

    def create_terminal_input_proposal(self, context, run):
        return {
            'action_type': AGENT_ACTION_TERMINAL_INPUT,
            'terminal_id': context.get('terminal_id'),
            'data': 'pwd\n',
        }

class StaticEnvAgentProvider(AgentProvider):
    name = 'static_env'
    version = '1'

    def __init__(self, terminal_input):
        self.terminal_input = terminal_input

    def create_terminal_input_proposal(self, context, run):
        return {
            'action_type': AGENT_ACTION_TERMINAL_INPUT,
            'terminal_id': context.get('terminal_id'),
            'data': self.terminal_input,
        }

class UnavailableAgentProvider(AgentProvider):
    version = '0'

    def __init__(self, name, reason):
        self.name = name or 'unavailable'
        self.reason = reason

    def create_terminal_input_proposal(self, context, run):
        raise AgentProviderError(AGENT_ERROR_PROVIDER_UNAVAILABLE, self.reason)

def build_agent_provider_from_env():
    provider_name = get_prefixed_env('AGENT_PROVIDER', 'mock').strip().lower() or 'mock'
    if provider_name == 'mock':
        return MockAgentProvider()
    if provider_name == 'static_env':
        terminal_input = get_prefixed_env('AGENT_STATIC_INPUT')
        if not isinstance(terminal_input, str) or terminal_input == '':
            return UnavailableAgentProvider(
                provider_name,
                f'{get_prefixed_env_name("AGENT_STATIC_INPUT")} is required',
            )
        return StaticEnvAgentProvider(terminal_input)
    return UnavailableAgentProvider(provider_name, 'Unknown Agent provider')

AGENT_PROVIDER = build_agent_provider_from_env()

def set_agent_provider_for_test(provider):
    global AGENT_PROVIDER
    AGENT_PROVIDER = provider

def get_agent_provider():
    return AGENT_PROVIDER

def create_agent_run_id():
    return 'agr_' + secrets.token_urlsafe(12)

class AgentTerminalMirror:
    source = None
    provisional = True

    def get_active_screen(self, session_token, terminal_id, sid):
        raise NotImplementedError

    def metadata(self):
        return {
            'source': self.source,
            'provisional': self.provisional,
        }

class BrowserViewportMirrorAdapter(AgentTerminalMirror):
    source = 'browser_viewport_snapshot'
    provisional = True

    def get_active_screen(self, session_token, terminal_id, sid):
        snapshot = agent_viewport_snapshot_store.get_latest(session_token, terminal_id, sid)
        if not snapshot:
            return None
        return {
            'source': self.source,
            'provisional': self.provisional,
            'terminal_id': terminal_id,
            'cols': snapshot.get('cols'),
            'rows': snapshot.get('rows'),
            'viewport_y': snapshot.get('viewport_y'),
            'base_y': snapshot.get('base_y'),
            'snapshot_seq': snapshot.get('snapshot_seq'),
            'screen_seq': snapshot.get('snapshot_seq'),
            'output_seq': snapshot.get('output_seq'),
            'captured_at': snapshot.get('captured_at'),
            'line_count': snapshot.get('line_count'),
            'byte_length': snapshot.get('byte_length'),
            'lines': list(snapshot.get('lines') or []),
        }

class CompositeTerminalMirrorAdapter(AgentTerminalMirror):
    source = 'browser_viewport_snapshot_with_headless_fallback'
    provisional = True

    def __init__(self):
        self.browser_mirror = BrowserViewportMirrorAdapter()

    def metadata(self):
        payload = super().metadata()
        payload['sources'] = [
            self.browser_mirror.source,
            AGENT_HEADLESS_SCREEN_SOURCE,
        ]
        return payload

    def get_active_screen(self, session_token, terminal_id, sid):
        browser_screen = self.browser_mirror.get_active_screen(session_token, terminal_id, sid)
        if browser_screen:
            return browser_screen
        bridge = get_bridge(session_token, terminal_id)
        if not bridge:
            return None
        return agent_headless_terminal_mirror_store.get_screen(
            session_token,
            terminal_id,
            bridge.cols,
            bridge.rows,
            output_seq=bridge.output_seq,
        )

AGENT_TERMINAL_MIRROR = CompositeTerminalMirrorAdapter()

def parse_external_agent_screen_options(command):
    return parse_external_agent_screen_options_payload(
        command,
        invalid_data_error_code=AGENT_ERROR_ACTION_INVALID_DATA,
    )

def build_external_agent_screen_wait_payload(bridge, state, wait_ms=None, quiet_ms=None):
    wait_ms = parse_external_agent_tail_wait_ms(wait_ms)
    quiet_ms = parse_external_agent_screen_quiet_ms(quiet_ms)
    payload = {
        'wait_ms': wait_ms,
        'quiet_ms': quiet_ms,
        'settled': quiet_ms <= 0,
        'timed_out': False,
    }
    if wait_ms <= 0 or quiet_ms <= 0:
        return payload, None

    deadline = time.monotonic() + wait_ms / 1000.0
    while True:
        if state.paused or state.mode == AGENT_MODE_PAUSED:
            return None, AGENT_ERROR_PAUSED
        if state.mode == AGENT_MODE_DISABLED:
            return None, AGENT_ERROR_EXTERNAL_AGENT_DISABLED
        if not is_agent_context_allowed(state):
            return None, AGENT_ERROR_PRIVACY_BLOCKED
        with bridge.output_condition:
            now = time.time()
            last_output_at = bridge.last_output_at
            terminal_quiet_ms = None
            if last_output_at is not None:
                terminal_quiet_ms = max(0, int((now - last_output_at) * 1000))
            if last_output_at is None or terminal_quiet_ms >= quiet_ms:
                payload['settled'] = True
                payload['terminal_quiet_ms'] = terminal_quiet_ms
                payload['output_seq'] = bridge.output_seq
                return payload, None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                payload['timed_out'] = True
                payload['terminal_quiet_ms'] = terminal_quiet_ms
                payload['output_seq'] = bridge.output_seq
                return payload, None
            quiet_remaining = max(0.0, (quiet_ms - terminal_quiet_ms) / 1000.0)
            bridge.output_condition.wait(timeout=min(remaining, quiet_remaining, 0.25))

def build_agent_context(session_token, terminal_id, sid):
    bridge = get_bridge(session_token, terminal_id)
    session_metadata = bridge.session_metadata() if bridge else {
        'session_token': session_token,
        'terminal_id': terminal_id,
    }
    session_metadata = dict(session_metadata)
    session_metadata.pop('session_token', None)
    session_metadata['session_id'] = get_agent_session_id(session_token)
    state = get_agent_state(session_token, terminal_id, sid)
    privacy_state = state.privacy_state if state else AGENT_PRIVACY_NORMAL
    context_allowed = privacy_state not in AGENT_CONTEXT_BLOCKING_PRIVACY_STATES
    return {
        'session_id': get_agent_session_id(session_token),
        'viewer_id': get_agent_viewer_id(sid),
        'agent_binding_id': state.agent_binding_id if state else None,
        'terminal_id': terminal_id,
        'privacy': {
            'state': privacy_state,
            'version': state.privacy_version if state else 0,
            'context_allowed': context_allowed,
        },
        'terminal_mirror': AGENT_TERMINAL_MIRROR.metadata(),
        'terminal_session': session_metadata,
        'active_screen': AGENT_TERMINAL_MIRROR.get_active_screen(session_token, terminal_id, sid) if context_allowed else None,
        'viewport_snapshot': agent_viewport_snapshot_store.get_latest(session_token, terminal_id, sid) if context_allowed else None,
        'transcript_events': agent_transcript_store.get_recent(session_token, terminal_id) if context_allowed else [],
        'human_input_metadata': agent_user_input_metadata_store.get_recent(session_token, terminal_id) if context_allowed else [],
    }

def agent_state_key(session_token, terminal_id, sid):
    return (session_token, terminal_id, sid)

def normalize_agent_mode(value):
    if not isinstance(value, str):
        return None
    return AGENT_CLIENT_MODE_MAP.get(value.strip().lower().replace('-', '_'))

def bump_agent_mode_version(state):
    state.control_epoch += 1
    state.mode_version = state.control_epoch

def set_agent_privacy_state(state, privacy_state):
    if privacy_state == state.privacy_state:
        return False
    state.privacy_state = privacy_state
    state.privacy_version += 1
    return True

def is_agent_human_input_lease_active(state, now=None):
    if not state or state.human_input_lease_expires_at is None:
        return False
    now = time.time() if now is None else now
    return state.human_input_lease_expires_at > now

def note_agent_human_input(state):
    now = time.time()
    state.human_activity_seq += 1
    state.human_activity_at = now
    state.human_input_lease_expires_at = now + AGENT_HUMAN_INPUT_LEASE_SECONDS

def note_agent_human_input_for_terminal(session_token, terminal_id):
    updated_states = []
    for state in agent_states.values():
        if state.session_token == session_token and state.terminal_id == terminal_id:
            note_agent_human_input(state)
            updated_states.append(state)
    return updated_states

def is_agent_context_allowed(state):
    return state and state.privacy_state not in AGENT_CONTEXT_BLOCKING_PRIVACY_STATES

def get_agent_state(session_token, terminal_id, sid):
    return agent_states.get(agent_state_key(session_token, terminal_id, sid))

def get_or_create_agent_state(session_token, terminal_id, sid):
    key = agent_state_key(session_token, terminal_id, sid)
    state = agent_states.get(key)
    if not state:
        state = AgentControlState(session_token, terminal_id, sid)
        agent_states[key] = state
    return state

def external_agent_error(error_code, terminal_id=None):
    payload = {
        'status': AGENT_STATUS_FAILED,
        'error_code': error_code,
    }
    if terminal_id:
        payload['terminal_id'] = terminal_id
    return payload

def is_external_agent_state_visible(state):
    return (
        state
        and not state.paused
        and state.mode != AGENT_MODE_DISABLED
        and state.mode != AGENT_MODE_PAUSED
    )

def get_external_agent_authorized_state(record):
    if not isinstance(record, dict):
        return None, AGENT_ERROR_EXTERNAL_AGENT_UNAUTHORIZED
    state = get_agent_state(
        record.get('session_token'),
        record.get('terminal_id'),
        record.get('sid'),
    )
    if not state:
        return None, AGENT_ERROR_NOT_ATTACHED
    if state.session_id != record.get('session_id') \
            or state.viewer_id != record.get('viewer_id') \
            or state.agent_binding_id != record.get('agent_binding_id'):
        return state, AGENT_ERROR_STALE_PROPOSAL
    if not is_external_agent_state_visible(state):
        return state, AGENT_ERROR_EXTERNAL_AGENT_DISABLED
    return state, None

def validate_external_agent_record(record):
    with external_agent_lock:
        _, error_code = external_agent_attach_store.validate_hash(record.get('token_hash'))
    return error_code

def mint_external_agent_attach_token(session_token, terminal_id, sid,
                                     idle_timeout_seconds=AGENT_EXTERNAL_ATTACH_TOKEN_IDLE_TIMEOUT_SECONDS,
                                     carrier_id=None):
    with agent_lock:
        if not get_bridge(session_token, terminal_id):
            return None, None, AGENT_ERROR_TERMINAL_NOT_FOUND
        state = get_agent_state(session_token, terminal_id, sid)
        if not state:
            return None, None, AGENT_ERROR_NOT_ATTACHED
        if not is_external_agent_state_visible(state):
            return None, None, AGENT_ERROR_EXTERNAL_AGENT_DISABLED
        with external_agent_lock:
            token, record = external_agent_attach_store.create(
                state,
                idle_timeout_seconds=idle_timeout_seconds,
                carrier_id=carrier_id,
            )
        record_agent_audit_event(
            state,
            AGENT_AUDIT_EXTERNAL_AGENT_TOKEN_CREATED,
            external_agent_id=record.get('external_agent_id'),
            expires_at=record.get('expires_at'),
        )
        emit_external_agent_token_state(record)
        return token, record, None

def mint_external_agent_attach_token_for_viewer(session_token, terminal_id, viewer_id,
                                                agent_binding_id, mode_version=None,
                                                privacy_version=None,
                                                idle_timeout_multiplier=1,
                                                session_lifetime=False):
    if not session_token or not terminal_id:
        return None, None, AGENT_ERROR_ACTION_INVALID_DATA
    if type(idle_timeout_multiplier) is not int \
            or idle_timeout_multiplier not in AGENT_EXTERNAL_ATTACH_TOKEN_IDLE_TIMEOUT_MULTIPLIERS:
        return None, None, AGENT_ERROR_ACTION_INVALID_DATA
    with agent_lock:
        matches = [
            state for state in agent_states.values()
            if state.session_token == session_token
            and state.terminal_id == terminal_id
            and state.viewer_id == viewer_id
            and state.agent_binding_id == agent_binding_id
        ]
        if not matches:
            return None, None, AGENT_ERROR_NOT_ATTACHED
        state = matches[-1]
        if mode_version is not None and state.mode_version != mode_version:
            return None, None, AGENT_ERROR_STALE_MODE_VERSION
        if privacy_version is not None and state.privacy_version != privacy_version:
            return None, None, AGENT_ERROR_STALE_PROPOSAL
        idle_timeout_seconds = AGENT_EXTERNAL_ATTACH_TOKEN_IDLE_TIMEOUT_SECONDS
        if idle_timeout_seconds is not None:
            idle_timeout_seconds = None if session_lifetime else idle_timeout_seconds * idle_timeout_multiplier
        result = mint_external_agent_attach_token(
            session_token,
            terminal_id,
            state.sid,
            idle_timeout_seconds=idle_timeout_seconds,
        )
    if not result[2]:
        schedule_agent_tunnel_enrollment(state)
    return result

def validate_external_agent_command_token(command, require_terminal=True, renew_token=True):
    if not isinstance(command, dict):
        return None, None, None, AGENT_ERROR_ACTION_INVALID_DATA
    terminal_id = command.get('terminal_id')
    if require_terminal and not validate_terminal_id_payload(command):
        return None, None, terminal_id if isinstance(terminal_id, str) else None, AGENT_ERROR_ACTION_INVALID_DATA
    if require_terminal:
        terminal_id = validate_terminal_id_payload(command)
    token = command.get('token')
    with external_agent_lock:
        record, error_code = external_agent_attach_store.validate(
            token,
            terminal_id=terminal_id,
            renew=renew_token,
        )
    if error_code:
        return None, None, terminal_id, error_code
    if renew_token:
        emit_external_agent_token_state(record)
    with agent_lock:
        state, error_code = get_external_agent_authorized_state(record)
        if error_code:
            return record, state, terminal_id, error_code
        carrier_id = record.get('carrier_id')
        if not carrier_id or tunnel_ingress.get() == carrier_id:
            with external_agent_lock:
                _, error_code = external_agent_attach_store.validate_hash(record['token_hash'])
                if error_code:
                    return record, state, terminal_id, error_code
                received_at = time.time()
                external_agent_attach_store._tokens[record['token_hash']]['last_request_at'] = received_at
            socketio.emit('agent_connection_activity', {
                'terminal_id': record['terminal_id'],
                'carrier_id': carrier_id,
                'last_request_at': received_at,
            }, room=record['sid'])
    return record, state, terminal_id, None

def get_external_agent_recommended_keepalive_ms(idle_timeout_seconds):
    if idle_timeout_seconds is None:
        return None
    try:
        idle_ms = int(float(idle_timeout_seconds) * 1000)
    except (TypeError, ValueError):
        if AGENT_EXTERNAL_ATTACH_TOKEN_IDLE_TIMEOUT_SECONDS is None:
            return None
        idle_ms = int(AGENT_EXTERNAL_ATTACH_TOKEN_IDLE_TIMEOUT_SECONDS * 1000)
    if idle_ms <= 0:
        return 1000
    return max(1000, min(AGENT_EXTERNAL_RECOMMENDED_KEEPALIVE_MAX_MS, idle_ms // 2))

def build_external_agent_monitoring_policy_payload(record=None):
    idle_timeout_seconds = (
        record.get('idle_timeout_seconds')
        if isinstance(record, dict)
        else AGENT_EXTERNAL_ATTACH_TOKEN_IDLE_TIMEOUT_SECONDS
    )
    return {
        'passive_monitoring_supported': True,
        'keepalive_op': 'heartbeat',
        'recommended_keepalive_ms': get_external_agent_recommended_keepalive_ms(idle_timeout_seconds),
        'display_polling_is_not_required_for_keepalive': True,
        'tail_wait_max_ms': AGENT_EXTERNAL_TAIL_MAX_WAIT_MS,
        'screen_quiet_max_ms': AGENT_EXTERNAL_SCREEN_MAX_QUIET_MS,
    }

def build_external_agent_terminal_session_payload(record):
    bridge = get_bridge(record.get('session_token'), record.get('terminal_id')) if isinstance(record, dict) else None
    if not bridge:
        return None
    session = dict(bridge.session_metadata())
    session.pop('session_token', None)
    session['session_id'] = get_agent_session_id(record.get('session_token'))
    return session

def build_external_agent_token_state_payload(record, now=None):
    if not isinstance(record, dict):
        return None
    now = time.time() if now is None else now
    expires_at = record.get('expires_at')
    remaining_idle_ms = None
    if expires_at is not None:
        remaining_idle_ms = max(0, int((expires_at - now) * 1000))
    return {
        'token_lifetime': 'session' if record.get('idle_timeout_seconds') is None else 'idle_timeout',
        'idle_timeout_seconds': record.get('idle_timeout_seconds'),
        'expires_at': expires_at,
        'last_used_at': record.get('last_used_at'),
        'remaining_idle_ms': remaining_idle_ms,
        'recommended_keepalive_ms': get_external_agent_recommended_keepalive_ms(record.get('idle_timeout_seconds')),
    }

def build_external_agent_token_state_event_payload(record, token_status=None):
    if not isinstance(record, dict):
        return None
    if token_status is None:
        if record.get('revoked'):
            token_status = 'revoked'
        elif record.get('invalidated'):
            token_status = 'invalidated'
        else:
            token_status = 'active'
    return {
        'status': 'ok',
        'terminal_id': record.get('terminal_id'),
        'external_agent_id': record.get('external_agent_id'),
        'token_status': token_status,
        'attached': bool(record.get('attached')),
        'revoked': bool(record.get('revoked')),
        'external_agent_token': build_external_agent_token_state_payload(record),
    }

def emit_external_agent_token_state(record, token_status=None):
    if record.get('carrier_id'):
        return
    payload = build_external_agent_token_state_event_payload(record, token_status=token_status)
    sid = record.get('sid') if isinstance(record, dict) else None
    if payload and sid:
        socketio.emit(AGENT_EVENT_EXTERNAL_TOKEN_STATE, payload, room=sid)

def build_external_agent_state_payload(record, state):
    payload = state.public_state()
    payload['external_agent_id'] = record.get('external_agent_id')
    payload['external_agent_token'] = build_external_agent_token_state_payload(record)
    payload['monitoring_policy'] = build_external_agent_monitoring_policy_payload(record)
    terminal_session = build_external_agent_terminal_session_payload(record)
    if terminal_session:
        payload['terminal_session'] = terminal_session
    bridge = get_bridge(record.get('session_token'), record.get('terminal_id'))
    if bridge and bridge.agent_notes:
        payload['operator_notes'] = bridge.agent_notes
    payload['status'] = 'ok'
    return payload

def build_external_agent_heartbeat_payload(record, terminal_id):
    return {
        'status': 'ok',
        'terminal_id': terminal_id,
        'external_agent_id': record.get('external_agent_id'),
        'external_agent_token': build_external_agent_token_state_payload(record),
        'monitoring_policy': build_external_agent_monitoring_policy_payload(record),
    }

def build_external_agent_tail_payload(bridge, since_output_seq=None, limit=AGENT_EXTERNAL_TAIL_MAX_EVENTS):
    try:
        since_output_seq = int(since_output_seq if since_output_seq is not None else 0)
    except (TypeError, ValueError):
        since_output_seq = 0
    since_output_seq = max(0, since_output_seq)
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = AGENT_EXTERNAL_TAIL_MAX_EVENTS
    limit = max(1, min(limit, AGENT_EXTERNAL_TAIL_MAX_EVENTS))
    with bridge.output_condition:
        output_seq = bridge.output_seq
        replay_events = [
            dict(payload) for payload in list(bridge.replay_buffer)
            if isinstance(payload.get('output_seq'), int)
        ]
    events = [
        payload for payload in replay_events
        if payload.get('output_seq') > since_output_seq
    ]
    returned_events = events[:limit]
    last_returned_output_seq = None
    if returned_events:
        last_seq = returned_events[-1].get('output_seq')
        if isinstance(last_seq, int):
            last_returned_output_seq = last_seq
    next_since_output_seq = last_returned_output_seq
    if next_since_output_seq is None:
        next_since_output_seq = output_seq
    first_available_output_seq = None
    if replay_events:
        first_available_output_seq = replay_events[0].get('output_seq')
    elif output_seq > 0:
        first_available_output_seq = output_seq + 1
    dropped_before_output_seq = max(0, (first_available_output_seq or 1) - 1)
    gap_detected = (
        output_seq > 0
        and first_available_output_seq is not None
        and since_output_seq < first_available_output_seq - 1
    )
    gap = {
        'detected': gap_detected,
        'from_output_seq': since_output_seq + 1 if gap_detected else None,
        'to_output_seq': dropped_before_output_seq if gap_detected else None,
        'missing_count': dropped_before_output_seq - since_output_seq if gap_detected else 0,
    }
    return {
        'output_seq': output_seq,
        'since_output_seq': since_output_seq,
        'limit': limit,
        'available_event_count': len(events),
        'returned_event_count': len(returned_events),
        'last_returned_output_seq': last_returned_output_seq,
        'next_since_output_seq': next_since_output_seq,
        'more_available': len(returned_events) < len(events),
        'first_available_output_seq': first_available_output_seq,
        'dropped_before_output_seq': dropped_before_output_seq,
        'gap': gap,
        'events': returned_events,
    }

def format_external_agent_tail_payload(tail, strip_ansi=False):
    payload = dict(tail)
    payload['events'] = [dict(event) for event in tail.get('events', [])]
    if not strip_ansi:
        return payload
    payload['strip_ansi'] = True
    payload['data_format'] = 'plain'
    for event in payload['events']:
        data = event.get('data')
        if isinstance(data, str):
            stripped = strip_terminal_display_text(data)
            event['data'] = stripped
            if 'byte_length' in event:
                event['byte_length'] = len(stripped.encode('utf-8', errors='ignore'))
    return payload

def parse_external_agent_tail_wait_ms(value):
    return parse_external_agent_tail_wait_ms_payload(
        value,
        max_wait_ms=AGENT_EXTERNAL_TAIL_MAX_WAIT_MS,
    )

def parse_external_agent_screen_quiet_ms(value):
    return parse_external_agent_screen_quiet_ms_payload(
        value,
        max_quiet_ms=AGENT_EXTERNAL_SCREEN_MAX_QUIET_MS,
    )

def parse_external_agent_send_capture_wait_ms(value):
    return parse_external_agent_send_capture_wait_ms_payload(
        value,
        default_wait_ms=AGENT_EXTERNAL_SEND_CAPTURE_DEFAULT_WAIT_MS,
        max_wait_ms=AGENT_EXTERNAL_TAIL_MAX_WAIT_MS,
    )

def parse_external_agent_send_capture_settle_ms(value):
    return parse_external_agent_send_capture_settle_ms_payload(
        value,
        default_settle_ms=AGENT_EXTERNAL_SEND_CAPTURE_DEFAULT_SETTLE_MS,
        max_settle_ms=AGENT_EXTERNAL_SEND_CAPTURE_MAX_SETTLE_MS,
    )

def parse_external_agent_send_input(command):
    return parse_external_agent_send_input_payload(
        command,
        invalid_data_error_code=AGENT_ERROR_ACTION_INVALID_DATA,
    )

def get_external_agent_capture_context_error(state):
    if state.paused or state.mode == AGENT_MODE_PAUSED:
        return AGENT_ERROR_PAUSED
    if state.mode == AGENT_MODE_DISABLED:
        return AGENT_ERROR_EXTERNAL_AGENT_DISABLED
    if not is_agent_context_allowed(state):
        return AGENT_ERROR_PRIVACY_BLOCKED
    return None

def get_agent_viewport_snapshot_policy_error(state):
    if not state:
        return None
    if state.paused or state.mode == AGENT_MODE_PAUSED:
        return AGENT_ERROR_PAUSED
    if state.mode == AGENT_MODE_DISABLED:
        return AGENT_ERROR_EXTERNAL_AGENT_DISABLED
    if not is_agent_context_allowed(state):
        return AGENT_ERROR_PRIVACY_BLOCKED
    return None

def wait_for_shell_command(bridge, state, since_output_seq, deadline):
    """Wait for a command that finishes after since_output_seq, as reported by the shell."""
    while True:
        context_error = get_external_agent_capture_context_error(state)
        if context_error:
            return None, context_error
        with bridge.output_condition:
            result = bridge.shell_commands.public_state()
            if not result:
                return {'status': 'unsupported', 'exit_code': None}, None
            if result['finished_output_seq'] > since_output_seq:
                return {'status': 'completed', **result}, None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {'status': 'running', **result, 'exit_code': None}, None
            bridge.output_condition.wait(timeout=min(remaining, 0.25))

def build_external_agent_wait_command_payload(bridge, state, command):
    wait_ms = parse_external_agent_tail_wait_ms(command.get('wait_ms'))
    since_output_seq = command.get('since_output_seq')
    if type(since_output_seq) is not int or since_output_seq < 0:
        return None, AGENT_ERROR_ACTION_INVALID_DATA
    result, error_code = wait_for_shell_command(
        bridge, state, since_output_seq, time.monotonic() + wait_ms / 1000.0)
    if error_code:
        return None, error_code
    return {
        'condition': 'command',
        'status': 'timeout' if result['status'] == 'running' else result['status'],
        'timed_out': result['status'] == 'running',
        'wait_ms': wait_ms,
        'since_output_seq': since_output_seq,
        'output_seq': bridge.output_seq,
        'command': result,
    }, None

def build_external_agent_send_capture_payload(bridge, state, before_output_seq,
                                              limit=AGENT_EXTERNAL_TAIL_MAX_EVENTS,
                                              wait_ms=None, settle_ms=None,
                                              strip_ansi=False, until_command=False):
    wait_ms = parse_external_agent_send_capture_wait_ms(wait_ms)
    settle_ms = parse_external_agent_send_capture_settle_ms(settle_ms)
    deadline = time.monotonic() + wait_ms / 1000.0
    command_result = None
    if until_command:
        command_result, command_error = wait_for_shell_command(bridge, state, before_output_seq, deadline)
        if command_error:
            return None, command_error
        if command_result['status'] != 'unsupported':
            # The command mark, not a quiet interval, decided when to return.
            settle_ms = 0
    context_error = get_external_agent_capture_context_error(state)
    if context_error:
        return None, context_error
    tail = build_external_agent_tail_payload(
        bridge,
        since_output_seq=before_output_seq,
        limit=limit,
    )
    timed_out = False

    while not tail['events'] and not tail['gap']['detected']:
        context_error = get_external_agent_capture_context_error(state)
        if context_error:
            return None, context_error
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            timed_out = True
            break
        with bridge.output_condition:
            bridge.output_condition.wait(timeout=min(remaining, 0.25))
        tail = build_external_agent_tail_payload(
            bridge,
            since_output_seq=before_output_seq,
            limit=limit,
        )

    if command_result and command_result['status'] == 'running':
        timed_out = True
    settled = not timed_out
    if tail['events'] and settle_ms > 0:
        settle_deadline = time.monotonic() + settle_ms / 1000.0
        last_output_seq = tail['output_seq']
        while True:
            context_error = get_external_agent_capture_context_error(state)
            if context_error:
                return None, context_error
            remaining = min(settle_deadline, deadline) - time.monotonic()
            if remaining <= 0:
                timed_out = settle_deadline > deadline
                break
            with bridge.output_condition:
                bridge.output_condition.wait(timeout=min(remaining, 0.25))
            latest = build_external_agent_tail_payload(
                bridge,
                since_output_seq=before_output_seq,
                limit=limit,
            )
            if latest['output_seq'] != last_output_seq:
                tail = latest
                last_output_seq = latest['output_seq']
                settle_deadline = time.monotonic() + settle_ms / 1000.0
        settled = not timed_out

    context_error = get_external_agent_capture_context_error(state)
    if context_error:
        return None, context_error
    return format_external_agent_tail_payload({
        'status': 'timeout' if timed_out else 'ok',
        'mode': 'tail',
        'before_output_seq': before_output_seq,
        'output_seq': tail['output_seq'],
        'after_output_seq': tail['output_seq'],
        'since_output_seq': tail['since_output_seq'],
        'limit': tail['limit'],
        'wait_ms': wait_ms,
        'settle_ms': settle_ms,
        'settled': settled,
        'timed_out': timed_out,
        **({'command': command_result} if command_result else {}),
        'available_event_count': tail.get('available_event_count'),
        'returned_event_count': tail.get('returned_event_count', len(tail['events'])),
        'last_returned_output_seq': tail.get('last_returned_output_seq'),
        'next_since_output_seq': tail.get('next_since_output_seq'),
        'more_available': bool(tail.get('more_available')),
        'first_available_output_seq': tail['first_available_output_seq'],
        'dropped_before_output_seq': tail['dropped_before_output_seq'],
        'gap': tail['gap'],
        'events': tail['events'],
    }, strip_ansi=strip_ansi), None

def build_external_agent_wait_output_payload(bridge, state, command):
    wait_ms = parse_external_agent_tail_wait_ms(command.get('wait_ms'))
    tail, error_code = build_external_agent_tail_payload_waiting(
        bridge,
        state,
        since_output_seq=command.get('since_output_seq'),
        limit=command.get('limit', AGENT_EXTERNAL_TAIL_MAX_EVENTS),
        wait_ms=wait_ms,
    )
    if error_code:
        return None, error_code
    gap_detected = bool(tail['gap']['detected'])
    event_count = len(tail['events'])
    timed_out = wait_ms > 0 and event_count == 0 and not gap_detected
    status = 'gap' if gap_detected else 'changed' if event_count else 'timeout' if timed_out else 'idle'
    payload = {
        'condition': 'output',
        'status': status,
        'timed_out': timed_out,
        'changed': event_count > 0 or gap_detected,
        'wait_ms': wait_ms,
        'since_output_seq': tail['since_output_seq'],
        'output_seq': tail['output_seq'],
        'event_count': event_count,
        'available_event_count': tail.get('available_event_count'),
        'returned_event_count': tail.get('returned_event_count', event_count),
        'last_returned_output_seq': tail.get('last_returned_output_seq'),
        'next_since_output_seq': tail.get('next_since_output_seq'),
        'more_available': bool(tail.get('more_available')),
        'first_available_output_seq': tail['first_available_output_seq'],
        'dropped_before_output_seq': tail['dropped_before_output_seq'],
        'gap': tail['gap'],
    }
    if external_agent_flag_enabled(command.get('include_events')):
        formatted_tail = format_external_agent_tail_payload(
            tail,
            strip_ansi=should_external_agent_strip_ansi(command),
        )
        payload['events'] = formatted_tail['events']
        payload['limit'] = formatted_tail['limit']
        if formatted_tail.get('strip_ansi'):
            payload['strip_ansi'] = True
            payload['data_format'] = formatted_tail['data_format']
    return payload, None

def build_external_agent_wait_quiet_payload(bridge, state, command):
    quiet_ms = parse_external_agent_screen_quiet_ms(command.get('quiet_ms'))
    if quiet_ms <= 0:
        return None, AGENT_ERROR_ACTION_INVALID_DATA
    screen_wait, error_code = build_external_agent_screen_wait_payload(
        bridge,
        state,
        wait_ms=command.get('wait_ms'),
        quiet_ms=quiet_ms,
    )
    if error_code:
        return None, error_code
    return {
        'condition': 'quiet',
        'status': 'timeout' if screen_wait['timed_out'] else 'settled',
        'timed_out': screen_wait['timed_out'],
        'settled': screen_wait['settled'],
        'wait_ms': screen_wait['wait_ms'],
        'quiet_ms': screen_wait['quiet_ms'],
        'terminal_quiet_ms': screen_wait.get('terminal_quiet_ms'),
        'output_seq': screen_wait.get('output_seq'),
    }, None

def build_external_agent_wait_payload(bridge, state, command):
    condition = parse_external_agent_wait_condition(command)
    if condition == 'output':
        return build_external_agent_wait_output_payload(bridge, state, command)
    if condition == 'quiet':
        return build_external_agent_wait_quiet_payload(bridge, state, command)
    if condition == 'command':
        return build_external_agent_wait_command_payload(bridge, state, command)
    return None, AGENT_ERROR_ACTION_INVALID_DATA

def parse_external_agent_sequence_steps(command):
    return parse_external_agent_sequence_steps_payload(
        command,
        max_steps=AGENT_EXTERNAL_SEQUENCE_MAX_STEPS,
        allowed_ops=EXTERNAL_AGENT_SEQUENCE_OPS,
        invalid_data_error_code=AGENT_ERROR_ACTION_INVALID_DATA,
    )

def classify_external_agent_sequence_stop(result):
    if not isinstance(result, dict):
        return 'failed'
    status = result.get('status')
    if status == AGENT_STATUS_FAILED:
        return 'failed'
    if status == AGENT_STATUS_PENDING_APPROVAL:
        return AGENT_STATUS_PENDING_APPROVAL
    wait = result.get('wait')
    if isinstance(wait, dict) and wait.get('timed_out') is True:
        return 'timeout'
    screen_wait = result.get('screen_wait')
    if isinstance(screen_wait, dict) and screen_wait.get('timed_out') is True:
        return 'timeout'
    capture = result.get('capture')
    if isinstance(capture, dict) and (
        capture.get('status') == AGENT_STATUS_FAILED or capture.get('error_code')
    ):
        return 'failed'
    if isinstance(capture, dict) and (
        capture.get('timed_out') is True or capture.get('status') == 'timeout'
    ):
        return 'timeout'
    return None

def extract_external_agent_sequence_error_code(result):
    if not isinstance(result, dict):
        return None
    if result.get('error_code'):
        return result.get('error_code')
    capture = result.get('capture')
    if isinstance(capture, dict):
        return capture.get('error_code')
    return None

def build_external_agent_sequence_payload(record, state, terminal_id, command):
    steps, error_code = parse_external_agent_sequence_steps(command)
    if error_code:
        return None, error_code
    results = []
    stop_reason = None
    stopped_step_index = None
    final_error_code = None
    for index, step in enumerate(steps):
        step_command = dict(step)
        step_command['token'] = command.get('token')
        step_command['terminal_id'] = terminal_id
        result = process_external_agent_command(step_command)
        step_stop_reason = classify_external_agent_sequence_stop(result)
        if step_stop_reason:
            stop_reason = step_stop_reason
            stopped_step_index = index
            final_error_code = extract_external_agent_sequence_error_code(result)
        results.append({
            'index': index,
            'op': step['op'],
            'status': result.get('status') if isinstance(result, dict) else AGENT_STATUS_FAILED,
            'stop_reason': step_stop_reason,
            'result': result,
        })
        if step_stop_reason:
            break
    completed = stop_reason is None and len(results) == len(steps)
    sequence = {
        'status': AGENT_STATUS_COMPLETED if completed else 'stopped',
        'completed': completed,
        'stop_reason': stop_reason,
        'stopped_step_index': stopped_step_index,
        'step_count': len(steps),
        'executed_count': len(results),
        'max_steps': AGENT_EXTERNAL_SEQUENCE_MAX_STEPS,
        'results': results,
    }
    record_agent_audit_event(
        state,
        AGENT_AUDIT_EXTERNAL_AGENT_SEQUENCE,
        external_agent_id=record.get('external_agent_id'),
        step_count=sequence['step_count'],
        executed_count=sequence['executed_count'],
        completed=sequence['completed'],
        stop_reason=sequence['stop_reason'],
        stopped_step_index=sequence['stopped_step_index'],
        final_status=sequence['status'],
    )
    with agent_lock:
        current_state = get_agent_state(record.get('session_token'), terminal_id, state.sid)
    payload = {
        'status': AGENT_STATUS_FAILED if stop_reason == 'failed' else 'ok',
        'terminal_id': terminal_id,
        'external_agent_id': record.get('external_agent_id'),
        'output_seq': (
            results[-1]['result'].get('output_seq')
            if results and isinstance(results[-1].get('result'), dict) else None
        ),
        'state': current_state.public_state() if current_state else state.public_state(),
        'sequence': sequence,
    }
    if payload['status'] == AGENT_STATUS_FAILED:
        payload['error_code'] = final_error_code or AGENT_ERROR_ACTION_NOT_ALLOWED
    return payload, None

def build_external_agent_tail_payload_waiting(bridge, state, since_output_seq=None,
                                              limit=AGENT_EXTERNAL_TAIL_MAX_EVENTS,
                                              wait_ms=0):
    tail = build_external_agent_tail_payload(
        bridge,
        since_output_seq=since_output_seq,
        limit=limit,
    )
    wait_ms = parse_external_agent_tail_wait_ms(wait_ms)
    if wait_ms <= 0 or tail['events'] or tail['gap']['detected']:
        return tail, None

    deadline = time.monotonic() + wait_ms / 1000.0
    while True:
        if state.paused or state.mode == AGENT_MODE_PAUSED:
            return None, AGENT_ERROR_PAUSED
        if state.mode == AGENT_MODE_DISABLED:
            return None, AGENT_ERROR_EXTERNAL_AGENT_DISABLED
        if not is_agent_context_allowed(state):
            return None, AGENT_ERROR_PRIVACY_BLOCKED
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return tail, None
        with bridge.output_condition:
            bridge.output_condition.wait(timeout=min(remaining, 0.25))
        tail = build_external_agent_tail_payload(
            bridge,
            since_output_seq=tail['since_output_seq'],
            limit=tail['limit'],
        )
        if tail['events'] or tail['gap']['detected']:
            return tail, None

def build_external_agent_mirror_screen_render_payload(record, terminal_id):
    context = build_agent_context(record.get('session_token'), terminal_id, record.get('sid'))
    active_screen = context.get('active_screen') or {}
    render = dict(active_screen)
    render['render_mode'] = AGENT_RENDER_MODE_MIRROR_SCREEN
    render['render_type'] = 'terminal_screen'
    render['data_format'] = 'terminal_screen'
    render['mime_type'] = 'application/vnd.standterm.screen+json'
    return render, context

def build_external_agent_viewport_render_payload(record, state, terminal_id, bridge,
                                                 wait_ms=None, render_mode=None):
    wait_ms = parse_agent_viewport_render_wait_ms(wait_ms)
    request_payload = agent_viewport_render_request_store.create(
        record.get('session_token'),
        terminal_id,
        record.get('sid'),
        state,
        bridge,
        render_mode=render_mode,
    )
    socketio.emit(AGENT_EVENT_VIEWPORT_RENDER_REQUEST, request_payload, room=state.sid)
    result, error_code = agent_viewport_render_request_store.wait(
        request_payload['request_id'],
        wait_ms,
    )
    if error_code:
        return None, error_code, request_payload, wait_ms
    return result, None, request_payload, wait_ms

def external_agent_build_terminal_input_action(state, data, submit_after=False, input_metadata=None):
    action = {
        'action_type': AGENT_ACTION_TERMINAL_INPUT,
        'terminal_id': state.terminal_id,
        'data': data,
        'provider_name': 'external_agent',
        'provider_version': '1',
    }
    if isinstance(input_metadata, dict):
        action.update(input_metadata)
    if submit_after:
        action['submit_after'] = True
    return action

def escape_agent_preview(value):
    return value.encode('unicode_escape', errors='backslashreplace').decode('ascii')

def has_agent_control_chars(value):
    return any(ord(ch) < 32 and ch not in '\r\n\t' for ch in value)

def summarize_agent_input(value):
    encoded = value.encode('utf-8', errors='ignore')
    preview = escape_agent_preview(value)
    if len(preview) > AGENT_PREVIEW_CHARS:
        preview = preview[:AGENT_PREVIEW_CHARS] + '...'
    return {
        'byte_length': len(encoded),
        'line_count': value.count('\n') + (1 if value and not value.endswith('\n') else 0),
        'contains_control_chars': has_agent_control_chars(value),
        'ends_with_newline': value.endswith('\n') or value.endswith('\r'),
        'escaped_preview': preview,
    }

def reserve_agent_action_slot(state):
    if len(state.pending_actions) < AGENT_ACTION_MAX_RECORDS:
        return True
    terminal_actions = sorted(
        (
            action for action in state.pending_actions.values()
            if action.get('status') not in AGENT_STATUS_RETAINED
        ),
        key=lambda action: action.get('created_at', 0),
    )
    for action in terminal_actions:
        state.pending_actions.pop(action.get('action_id'), None)
        if len(state.pending_actions) < AGENT_ACTION_MAX_RECORDS:
            return True
    return False

def transition_agent_file_copy_action(state, action, event, *, error_code=None, result=None,
                                      record_status_audit=True):
    if not isinstance(action, dict) or action.get('action_type') != AGENT_ACTION_FILE_COPY:
        return False
    current_status = action.get('status')
    target_status = AGENT_FILE_COPY_TRANSITIONS.get(current_status, {}).get(event)
    if not target_status:
        return False

    action['status'] = target_status
    action['action_revision'] = action.get('action_revision', 0) + 1
    if event == AGENT_FILE_COPY_EVENT_START:
        action['approval_granted'] = True
        action['bytes_copied'] = 0
        action['total_bytes'] = action.get('source_size')
        action['progress_updated_at'] = time.time()
    if target_status == AGENT_STATUS_FAILED:
        action.pop('result', None)
        failure_code = error_code
        if event == AGENT_FILE_COPY_EVENT_PUBLISH_UNKNOWN:
            failure_code = AGENT_ERROR_FILE_COPY_PUBLISH_OUTCOME_UNKNOWN
        if not isinstance(failure_code, str) or not failure_code:
            failure_code = 'file_copy_failed'
        action['error_code'] = failure_code
    elif target_status == AGENT_STATUS_COMPLETED:
        action.pop('error_code', None)
        action['result'] = dict(result) if isinstance(result, dict) else {}
        copied = action['result'].get('bytes_copied')
        if isinstance(copied, int) and copied >= 0:
            action['bytes_copied'] = copied
        action['total_bytes'] = action.get('source_size')
        action['progress_updated_at'] = time.time()
    else:
        action.pop('error_code', None)
        action.pop('result', None)

    if state and record_status_audit and event in AGENT_FILE_COPY_AUDITED_EVENTS:
        record_agent_audit(
            state,
            action,
            target_status,
            error_code=action.get('error_code'),
        )
    return True

def split_sftp_remote_file_path(path):
    path = SSHBridge._validate_sftp_path(path)
    separator = path.rfind('/')
    if separator < 0:
        directory = '.'
        filename = path
    elif separator == 0:
        directory = '/'
        filename = path[1:]
    else:
        directory = path[:separator]
        filename = path[separator + 1:]
    return directory, SSHBridge._validate_sftp_name(filename)

def normalize_agent_file_copy_conflict_mode(value):
    mode = 'fail' if value is None else value
    if not isinstance(mode, str):
        return None
    mode = mode.strip().lower().replace('-', '_')
    return mode if mode in {'fail', 'keep_both', 'replace'} else None

def is_files_bridge(bridge):
    if isinstance(bridge, SSHBridge):
        return True
    return isinstance(bridge, LocalShellBridge) and bridge.files_available()

def browse_bridge_files(bridge, path=None, *, child=None, parent=False):
    if isinstance(bridge, SSHBridge):
        return bridge.browse_sftp(path, child=child, parent=parent)
    if isinstance(bridge, LocalShellBridge) and bridge.files_available():
        return bridge.browse_local_files(path, child=child, parent=parent)
    raise SFTPTransferError('files_unavailable', 'Files is unavailable for this terminal.')

def resolve_bridge_file_reference(bridge, file_id):
    if isinstance(bridge, SSHBridge):
        return bridge.resolve_sftp_file_reference(file_id)
    if isinstance(bridge, LocalShellBridge) and bridge.files_available():
        return bridge.resolve_local_file_reference(file_id)
    raise SFTPTransferError('files_unavailable', 'Files is unavailable for this terminal.')

def prepare_current_bridge_file(bridge, file_snapshot):
    if isinstance(bridge, SSHBridge):
        current = bridge.prepare_sftp_file(file_snapshot['directory'], file_snapshot['filename'])
    elif isinstance(bridge, LocalShellBridge) and bridge.files_available():
        current = bridge.prepare_local_file(file_snapshot['path'])
    else:
        raise SFTPTransferError('files_unavailable', 'Files is unavailable for this terminal.')
    if not agent_file_copy_snapshot_matches(file_snapshot, current):
        raise SFTPTransferError('files_file_changed', 'The file changed after the directory was listed.')
    return current

def prepare_bridge_upload(bridge, directory, filename, conflict_mode):
    if isinstance(bridge, SSHBridge):
        return bridge.prepare_sftp_upload(directory, filename, conflict_mode)
    if isinstance(bridge, LocalShellBridge) and bridge.files_available():
        filename = bridge.validate_files_name(filename)
        local_conflict_mode = 'fail' if conflict_mode == 'ask' else conflict_mode
        return bridge.prepare_local_upload(str(Path(directory) / filename), local_conflict_mode)
    raise SFTPTransferError('files_unavailable', 'Files is unavailable for this terminal.')

def download_bridge_file_chunks(bridge, file_snapshot):
    if isinstance(bridge, SSHBridge):
        return bridge.download_sftp_chunks(file_snapshot)
    if isinstance(bridge, LocalShellBridge) and bridge.files_available():
        return bridge.download_local_chunks(file_snapshot)
    raise SFTPTransferError('files_unavailable', 'Files is unavailable for this terminal.')

def upload_bridge_file_stream(bridge, stream, upload, expected_size):
    if isinstance(bridge, SSHBridge):
        return bridge.upload_sftp_stream(stream, upload, expected_size)
    if isinstance(bridge, LocalShellBridge) and bridge.files_available():
        return bridge.upload_local_stream(stream, upload, expected_size)
    raise SFTPTransferError('files_unavailable', 'Files is unavailable for this terminal.')

def rename_bridge_file(bridge, file_snapshot, new_filename):
    if isinstance(bridge, SSHBridge):
        return bridge.rename_sftp_file(
            file_snapshot['directory'],
            file_snapshot['filename'],
            new_filename,
            file_snapshot['size'],
            file_snapshot['mtime'],
        )
    if isinstance(bridge, LocalShellBridge) and bridge.files_available():
        return bridge.rename_local_file(file_snapshot, new_filename)
    raise SFTPTransferError('files_unavailable', 'Files is unavailable for this terminal.')

def delete_bridge_file(bridge, file_snapshot):
    if isinstance(bridge, SSHBridge):
        return bridge.delete_sftp_file(
            file_snapshot['directory'],
            file_snapshot['filename'],
            file_snapshot['size'],
            file_snapshot['mtime'],
        )
    if isinstance(bridge, LocalShellBridge) and bridge.files_available():
        return bridge.delete_local_file(file_snapshot)
    raise SFTPTransferError('files_unavailable', 'Files is unavailable for this terminal.')

def is_agent_file_copy_bridge(bridge):
    return isinstance(bridge, (SSHBridge, LocalShellBridge))

def prepare_agent_file_copy_source(bridge, path):
    if isinstance(bridge, SSHBridge):
        directory, filename = split_sftp_remote_file_path(path)
        return bridge.prepare_sftp_file(directory, filename)
    if isinstance(bridge, LocalShellBridge):
        return bridge.prepare_local_file(path)
    raise SFTPTransferError('file_copy_unsupported_terminal', 'File copy terminal is unsupported.')

def prepare_agent_file_copy_destination(bridge, path, conflict_mode):
    if isinstance(bridge, SSHBridge):
        directory, filename = split_sftp_remote_file_path(path)
        upload_conflict_mode = 'ask' if conflict_mode == 'fail' else conflict_mode
        return bridge.prepare_sftp_upload(directory, filename, upload_conflict_mode)
    if isinstance(bridge, LocalShellBridge):
        return bridge.prepare_local_upload(path, conflict_mode)
    raise SFTPTransferError('file_copy_unsupported_terminal', 'File copy terminal is unsupported.')

def download_agent_file_copy_chunks(bridge, file_snapshot):
    if isinstance(bridge, SSHBridge):
        return bridge.download_sftp_chunks(file_snapshot)
    return bridge.download_local_chunks(file_snapshot)

def upload_agent_file_copy_stream(bridge, stream, upload, expected_size,
                                  before_read_callback=None, progress_callback=None,
                                  pre_commit_callback=None):
    if isinstance(bridge, SSHBridge):
        return bridge.upload_sftp_stream(
            stream,
            upload,
            expected_size,
            before_read_callback=before_read_callback,
            progress_callback=progress_callback,
            pre_commit_callback=pre_commit_callback,
            report_publish_outcome_unknown=True,
        )
    return bridge.upload_local_stream(
        stream,
        upload,
        expected_size,
        before_read_callback=before_read_callback,
        progress_callback=progress_callback,
        pre_commit_callback=pre_commit_callback,
    )

def agent_file_copy_snapshot_matches(original, current):
    common_keys = {'path', 'size'}
    snapshot_keys = common_keys | (
        {'mtime'} if 'mtime' in original else {'mtime_ns', 'device', 'inode'}
    )
    return all(original.get(key) == current.get(key) for key in snapshot_keys)


def validate_distinct_file_copy_target(source_bridge, destination_bridge, source_file, upload):
    if isinstance(source_bridge, LocalShellBridge) and isinstance(destination_bridge, LocalShellBridge):
        same_path = source_file['path'] == upload['destination_path']
        existing = upload.get('existing')
        same_file = bool(existing) and all(
            source_file.get(key) == existing.get(key)
            for key in ('device', 'inode')
        )
        if same_path or same_file:
            raise LocalFileTransferError(
                'file_copy_same_path',
                'Source and destination must identify different local files.',
            )
    if (
        isinstance(source_bridge, SSHBridge)
        and isinstance(destination_bridge, SSHBridge)
        and source_file.get('endpoint') == upload.get('endpoint')
        and source_file['path'] == upload['destination_path']
    ):
        raise SFTPTransferError(
            'file_copy_same_path',
            'Source and destination must identify different remote files.',
        )

def prepare_agent_file_copy_plan(source_bridge, destination_bridge, command):
    if source_bridge is destination_bridge:
        raise SFTPTransferError('file_copy_same_terminal', 'Source and destination terminals must differ.')
    conflict_mode = normalize_agent_file_copy_conflict_mode(command.get('conflict_mode'))
    if not conflict_mode:
        raise SFTPTransferError(AGENT_ERROR_ACTION_INVALID_DATA, 'File copy conflict mode is invalid.')
    source_file = prepare_agent_file_copy_source(source_bridge, command.get('source_path'))
    if source_file['size'] > SFTP_MAX_UPLOAD_BYTES:
        raise SFTPTransferError(
            'file_copy_too_large',
            'The source file exceeds the configured SFTP transfer limit.',
        )
    upload = prepare_agent_file_copy_destination(
        destination_bridge,
        command.get('destination_path'),
        conflict_mode,
    )
    validate_distinct_file_copy_target(
        source_bridge,
        destination_bridge,
        source_file,
        upload,
    )
    return source_file, upload, conflict_mode

def build_agent_file_copy_action(state, record, destination_state, destination_record,
                                 source_bridge, destination_bridge, source_file, upload,
                                 conflict_mode):

    for owner in (record, destination_record):
        error_code = validate_external_agent_record(owner)
        if error_code:
            return None, error_code
    if not reserve_agent_action_slot(state):
        return None, 'agent_action_limit_reached'
    action_id = secrets.token_urlsafe(12)
    proposal_id = 'agp_' + secrets.token_urlsafe(12)
    source_path = source_file['path']
    destination_path = upload['destination_path']
    preview = escape_agent_preview(
        f'Copy {state.terminal_id}:{source_path} -> '
        f'{destination_state.terminal_id}:{destination_path} ({conflict_mode})'
    )
    if len(preview) > AGENT_PREVIEW_CHARS:
        preview = preview[:AGENT_PREVIEW_CHARS] + '...'
    action = {
        'action_id': action_id,
        'proposal_id': proposal_id,
        'action_type': AGENT_ACTION_FILE_COPY,
        'session_id': state.session_id,
        'viewer_id': state.viewer_id,
        'agent_binding_id': state.agent_binding_id,
        'terminal_id': state.terminal_id,
        'source_terminal_id': state.terminal_id,
        'destination_terminal_id': destination_state.terminal_id,
        'source_path': source_path,
        'destination_path': destination_path,
        'source_size': source_file['size'],
        'bytes_copied': 0,
        'total_bytes': source_file['size'],
        'progress_updated_at': None,
        'destination_exists': upload.get('status') == 'conflict' or upload.get('existing_size') is not None,
        'destination_existing_size': upload.get('existing_size'),
        'source_file': dict(source_file),
        'destination_upload': dict(upload),
        'conflict_mode': conflict_mode,
        'source_endpoint': source_file.get('endpoint') or source_bridge.sftp_endpoint(),
        'destination_endpoint': upload.get('endpoint') or destination_bridge.sftp_endpoint(),
        'source_bridge': source_bridge,
        'destination_bridge': destination_bridge,
        'destination_session_id': destination_state.session_id,
        'destination_viewer_id': destination_state.viewer_id,
        'destination_agent_binding_id': destination_state.agent_binding_id,
        'destination_control_epoch': destination_state.control_epoch,
        'destination_mode_version': destination_state.mode_version,
        'destination_privacy_version': destination_state.privacy_version,
        'destination_external_agent_id': destination_record.get('external_agent_id'),
        'external_agent_id': record.get('external_agent_id'),
        'external_agent_token_hash': record.get('token_hash'),
        'destination_external_agent_token_hash': destination_record.get('token_hash'),
        'requires_approval': True,
        'approval_granted': False,
        'status': AGENT_STATUS_PENDING_APPROVAL,
        'created_at': time.time(),
        'action_revision': 0,
        'control_epoch': state.control_epoch,
        'mode_version': state.mode_version,
        'privacy_state': state.privacy_state,
        'privacy_version': state.privacy_version,
        'run_id': create_agent_run_id(),
        'provider_name': 'external_agent',
        'provider_version': '1',
        'escaped_preview': preview,
    }
    state.pending_actions[action_id] = action
    state.run_id = action['run_id']
    record_agent_audit_event(
        state,
        AGENT_AUDIT_PROPOSAL_CREATED,
        action=action,
        status=action['status'],
    )
    return action, None

def build_agent_action(state, proposal, requires_approval):
    action_data = proposal.get('data')
    if not isinstance(action_data, str):
        return None, AGENT_ERROR_ACTION_INVALID_DATA
    submit_after = proposal.get('submit_after') is True
    extra_submit_bytes = 1 if submit_after else 0
    if len(action_data.encode('utf-8', errors='ignore')) + extra_submit_bytes > AGENT_MAX_INPUT_BYTES:
        return None, AGENT_ERROR_ACTION_TOO_LARGE
    if not reserve_agent_action_slot(state):
        return None, 'agent_action_limit_reached'
    action_id = secrets.token_urlsafe(12)
    proposal_id = 'agp_' + secrets.token_urlsafe(12)
    run_id = proposal.get('run_id') if isinstance(proposal.get('run_id'), str) else None
    run_id = run_id or state.run_id or create_agent_run_id()
    provider_name = proposal.get('provider_name') if isinstance(proposal.get('provider_name'), str) else None
    provider_version = proposal.get('provider_version') if isinstance(proposal.get('provider_version'), str) else None
    provider_status = proposal.get('provider_status') if isinstance(proposal.get('provider_status'), str) else None
    action = {
        'action_id': action_id,
        'proposal_id': proposal_id,
        'action_type': AGENT_ACTION_TERMINAL_INPUT,
        'session_id': state.session_id,
        'viewer_id': state.viewer_id,
        'agent_binding_id': state.agent_binding_id,
        'terminal_id': state.terminal_id,
        'data': action_data,
        'requires_approval': requires_approval,
        'status': AGENT_STATUS_PENDING_APPROVAL if requires_approval else AGENT_STATUS_DIRECT_PENDING,
        'created_at': time.time(),
        'control_epoch': state.control_epoch,
        'mode_version': state.mode_version,
        'privacy_state': state.privacy_state,
        'privacy_version': state.privacy_version,
        'run_id': run_id,
    }
    if submit_after:
        action['submit_after'] = True
    if provider_name:
        action['provider_name'] = provider_name
    if provider_version:
        action['provider_version'] = provider_version
    if provider_status:
        action['provider_status'] = provider_status
    input_kind = proposal.get('input_kind') if isinstance(proposal.get('input_kind'), str) else None
    if input_kind in EXTERNAL_AGENT_SEND_INPUT_KINDS:
        action['input_kind'] = input_kind
    key_names = proposal.get('key_names')
    if isinstance(key_names, list) and all(isinstance(key, str) for key in key_names):
        action['key_names'] = list(key_names)
        action['key_count'] = len(key_names)
    action.update(summarize_agent_input(action_data))
    state.pending_actions[action_id] = action
    state.run_id = run_id
    record_agent_audit_event(
        state,
        AGENT_AUDIT_PROPOSAL_CREATED,
        action=action,
        status=action['status'],
    )
    return action, None

def public_agent_action(action):
    payload = {
        'action_id': action.get('action_id'),
        'proposal_id': action.get('proposal_id'),
        'action_type': action.get('action_type'),
        'action_revision': action.get('action_revision'),
        'session_id': action.get('session_id'),
        'viewer_id': action.get('viewer_id'),
        'agent_binding_id': action.get('agent_binding_id'),
        'terminal_id': action.get('terminal_id'),
        'requires_approval': action.get('requires_approval'),
        'status': action.get('status'),
        'control_epoch': action.get('control_epoch'),
        'mode_version': action.get('mode_version'),
        'privacy_state': action.get('privacy_state'),
        'privacy_version': action.get('privacy_version'),
        'run_id': action.get('run_id'),
        'provider_name': action.get('provider_name'),
        'provider_version': action.get('provider_version'),
        'provider_status': action.get('provider_status'),
        'input_kind': action.get('input_kind'),
        'key_names': list(action.get('key_names') or []),
        'key_count': action.get('key_count'),
        'byte_length': action.get('byte_length'),
        'line_count': action.get('line_count'),
        'contains_control_chars': action.get('contains_control_chars'),
        'ends_with_newline': action.get('ends_with_newline'),
        'submit_after': action.get('submit_after') is True,
        'escaped_preview': action.get('escaped_preview'),
        'source_terminal_id': action.get('source_terminal_id'),
        'destination_terminal_id': action.get('destination_terminal_id'),
        'source_path': action.get('source_path'),
        'destination_path': action.get('destination_path'),
        'source_size': action.get('source_size'),
        'bytes_copied': action.get('bytes_copied'),
        'total_bytes': action.get('total_bytes'),
        'progress_updated_at': action.get('progress_updated_at'),
        'destination_exists': action.get('destination_exists'),
        'destination_existing_size': action.get('destination_existing_size'),
        'conflict_mode': action.get('conflict_mode'),
        'source_endpoint': action.get('source_endpoint'),
        'destination_endpoint': action.get('destination_endpoint'),
    }
    if isinstance(action.get('result'), dict):
        payload['result'] = dict(action['result'])
    if isinstance(action.get('error_code'), str):
        payload['error_code'] = action['error_code']
    return payload

def external_agent_action_status_payload(action):
    if action.get('approval_granted') is True or action.get('status') == AGENT_STATUS_COMPLETED:
        return public_agent_action(action)
    payload = {
        'status': action.get('status'),
        'action_id': action.get('action_id'),
        'proposal_id': action.get('proposal_id'),
        'action_type': action.get('action_type'),
        'terminal_id': action.get('terminal_id'),
        'destination_terminal_id': action.get('destination_terminal_id'),
        'requires_approval': action.get('requires_approval'),
    }
    if isinstance(action.get('error_code'), str):
        payload['error_code'] = action['error_code']
    return payload

def build_agent_audit_identity(state):
    if not state:
        return {}
    return {
        'viewer_id': state.viewer_id,
        'agent_binding_id': state.agent_binding_id,
        'mode': state.mode,
        'control_epoch': state.control_epoch,
        'mode_version': state.mode_version,
        'privacy_state': state.privacy_state,
        'privacy_version': state.privacy_version,
        'run_id': state.run_id,
    }

def record_agent_audit_event(state, event_type, action=None, **fields):
    if not state:
        return None
    event_fields = build_agent_audit_identity(state)
    event_fields.update(fields)
    if action:
        action_metadata = public_agent_action(action)
        for sensitive_key in (
            'escaped_preview',
            'source_path',
            'destination_path',
            'source_endpoint',
            'destination_endpoint',
            'result',
        ):
            action_metadata.pop(sensitive_key, None)
        event_fields['action'] = action_metadata
    entry = agent_audit_store.append(
        state.session_token,
        state.terminal_id,
        event_type,
        **event_fields,
    )
    if entry:
        state.audit_ring.append(entry)
    return entry

def summarize_agent_context_for_audit(context):
    if not isinstance(context, dict):
        return None
    active_screen = context.get('active_screen') or {}
    terminal_session = context.get('terminal_session') or {}
    privacy = context.get('privacy') or {}
    return {
        'privacy_state': privacy.get('state'),
        'context_allowed': privacy.get('context_allowed'),
        'terminal_output_seq': terminal_session.get('output_seq'),
        'active_screen_source': active_screen.get('source'),
        'active_screen_provisional': active_screen.get('provisional'),
        'active_screen_output_seq': active_screen.get('output_seq'),
        'active_screen_rows': active_screen.get('rows'),
        'active_screen_cols': active_screen.get('cols'),
        'transcript_event_count': len(context.get('transcript_events') or []),
        'human_input_event_count': len(context.get('human_input_metadata') or []),
    }

def record_agent_audit(state, action, status, error_code=None):
    record_agent_audit_event(
        state,
        AGENT_AUDIT_ACTION_RESULT,
        action=action,
        status=status,
        error_code=error_code,
    )

def emit_agent_state(sid, state):
    socketio.emit(AGENT_EVENT_STATE, state.public_state(), room=sid)

def emit_agent_action_result(sid, action, status, error_code=None):
    payload = public_agent_action(action)
    payload['status'] = AGENT_STATUS_FAILED if error_code else status
    if error_code:
        payload['error_code'] = error_code
    socketio.emit(AGENT_EVENT_ACTION_RESULT, payload, room=sid)

def emit_agent_error(sid, terminal_id, error_code, message=None):
    payload = {
        'terminal_id': terminal_id,
        'status': AGENT_STATUS_FAILED,
        'error_code': error_code,
    }
    if message:
        payload['message'] = message
    socketio.emit(AGENT_EVENT_ACTION_RESULT, payload, room=sid)

def emit_agent_action_failure(sid, action, error_code):
    emit_agent_action_result(sid, action, AGENT_STATUS_FAILED, error_code=error_code)

def emit_agent_decision_error(sid, terminal_id, state, action, error_code):
    if action and action.get('status') != AGENT_STATUS_PENDING_APPROVAL:
        emit_agent_action_result(sid, action, action.get('status') or AGENT_STATUS_FAILED)
    elif action:
        emit_agent_action_failure(sid, action, error_code)
    else:
        emit_agent_error(sid, terminal_id, error_code)
    if state:
        emit_agent_state(sid, state)

def cancel_agent_pending_actions(state, reason):
    cancelled = []
    for action in state.pending_actions.values():
        if action.get('action_type') == AGENT_ACTION_FILE_COPY:
            if transition_agent_file_copy_action(
                state,
                action,
                AGENT_FILE_COPY_EVENT_CANCEL,
                error_code=reason,
            ):
                cancelled.append(dict(action))
            continue
        if action.get('status') in AGENT_STATUS_OPEN:
            action['status'] = AGENT_STATUS_FAILED
            action['error_code'] = reason
            record_agent_audit(state, action, AGENT_STATUS_FAILED, error_code=reason)
            cancelled.append(dict(action))
    return cancelled

def find_agent_action_for_decision(state, action_id, proposal_id):
    action = state.pending_actions.get(action_id) if isinstance(action_id, str) else None
    if not action and isinstance(proposal_id, str):
        action = next(
            (
                candidate for candidate in state.pending_actions.values()
                if candidate.get('proposal_id') == proposal_id
            ),
            None,
        )
    return action

def validate_agent_action_decision(state, data):
    action_id = data.get('action_id')
    proposal_id = data.get('proposal_id')
    action = find_agent_action_for_decision(state, action_id, proposal_id)
    if data.get('session_id') is not None and data.get('session_id') != state.session_id:
        return action, AGENT_ERROR_STALE_PROPOSAL
    if data.get('viewer_id') is not None and data.get('viewer_id') != state.viewer_id:
        return action, AGENT_ERROR_STALE_PROPOSAL
    if data.get('agent_binding_id') is not None and data.get('agent_binding_id') != state.agent_binding_id:
        return action, AGENT_ERROR_STALE_PROPOSAL
    if data.get('mode_version') is not None and data.get('mode_version') != state.mode_version:
        return action, AGENT_ERROR_STALE_MODE_VERSION
    if data.get('privacy_version') is not None and data.get('privacy_version') != state.privacy_version:
        return action, AGENT_ERROR_STALE_PROPOSAL

    if not action:
        return None, AGENT_ERROR_ACTION_NOT_FOUND
    if isinstance(proposal_id, str) and action.get('proposal_id') != proposal_id:
        return action, AGENT_ERROR_STALE_PROPOSAL
    if action.get('session_id') != state.session_id:
        return action, AGENT_ERROR_STALE_PROPOSAL
    if action.get('viewer_id') != state.viewer_id:
        return action, AGENT_ERROR_STALE_PROPOSAL
    if action.get('agent_binding_id') != state.agent_binding_id:
        return action, AGENT_ERROR_STALE_PROPOSAL
    return action, None

def invalidate_agent_states(session_token, terminal_id=None, sid=None, reason=AGENT_REASON_INVALIDATED):
    with agent_lock:
        matching_keys = [
            key for key, state in agent_states.items()
            if state.session_token == session_token
            and (terminal_id is None or state.terminal_id == terminal_id)
            and (sid is None or state.sid == sid)
        ]
        invalidated = []
        for key in matching_keys:
            state = agent_states.pop(key)
            state.paused = True
            state.mode = AGENT_MODE_DISABLED
            set_agent_privacy_state(state, AGENT_PRIVACY_PAUSED)
            bump_agent_mode_version(state)
            with external_agent_lock:
                discarded_records = external_agent_attach_store.discard(
                    state.session_token,
                    state.terminal_id,
                    state.sid,
                )
                for record in discarded_records:
                    remove_external_agent_handoff_for_record(record)
            invalidated.extend((state.sid, action) for action in cancel_agent_pending_actions(state, reason))
        return invalidated

def iter_text_chunks(value, max_chunk_bytes):
    chunk = []
    chunk_bytes = 0
    for ch in value:
        ch_bytes = len(ch.encode('utf-8', errors='ignore'))
        if chunk and chunk_bytes + ch_bytes > max_chunk_bytes:
            yield ''.join(chunk)
            chunk = []
            chunk_bytes = 0
        chunk.append(ch)
        chunk_bytes += ch_bytes
    if chunk:
        yield ''.join(chunk)

def check_agent_write_allowed(session_token, terminal_id, sid, action_id, control_epoch,
                              mode_version=None, proposal_id=None):
    state = get_agent_state(session_token, terminal_id, sid)
    if not state:
        return None, None, AGENT_ERROR_NOT_ATTACHED
    if state.paused or state.mode == AGENT_MODE_PAUSED:
        return state, None, AGENT_ERROR_PAUSED
    if state.privacy_state in AGENT_CONTEXT_BLOCKING_PRIVACY_STATES:
        return state, None, AGENT_ERROR_PRIVACY_BLOCKED
    if state.control_epoch != control_epoch:
        return state, None, AGENT_ERROR_STALE_EPOCH
    if mode_version is not None and state.mode_version != mode_version:
        return state, None, AGENT_ERROR_STALE_MODE_VERSION
    action = state.pending_actions.get(action_id)
    if not action:
        return state, None, AGENT_ERROR_ACTION_NOT_FOUND
    if action.get('external_agent_token_hash'):
        error_code = validate_external_agent_record({'token_hash': action['external_agent_token_hash']})
        if error_code:
            return state, action, error_code
    if proposal_id is not None and action.get('proposal_id') != proposal_id:
        return state, action, AGENT_ERROR_STALE_PROPOSAL
    if action.get('session_id') != state.session_id:
        return state, action, AGENT_ERROR_STALE_PROPOSAL
    if action.get('viewer_id') != state.viewer_id:
        return state, action, AGENT_ERROR_STALE_PROPOSAL
    if action.get('agent_binding_id') != state.agent_binding_id:
        return state, action, AGENT_ERROR_STALE_PROPOSAL
    if action.get('control_epoch') != control_epoch:
        return state, action, AGENT_ERROR_STALE_ACTION
    if action.get('mode_version') != state.mode_version:
        return state, action, AGENT_ERROR_STALE_MODE_VERSION
    if action.get('privacy_version') != state.privacy_version:
        return state, action, AGENT_ERROR_PRIVACY_BLOCKED
    if action.get('status') not in AGENT_STATUS_WRITABLE:
        return state, action, AGENT_ERROR_ACTION_NOT_WRITABLE
    if action.get('terminal_id') != terminal_id:
        return state, action, AGENT_ERROR_TERMINAL_MISMATCH
    if is_agent_human_input_lease_active(state):
        return state, action, AGENT_ERROR_HUMAN_INPUT_ACTIVE
    bridge = get_bridge(session_token, terminal_id)
    if not bridge:
        return state, action, AGENT_ERROR_TERMINAL_NOT_FOUND
    return state, action, None

def write_agent_terminal_input(session_token, terminal_id, sid, action_id, control_epoch,
                               mode_version=None, proposal_id=None):
    bytes_written = 0
    while True:
        with agent_lock:
            state, action, error_code = check_agent_write_allowed(
                session_token,
                terminal_id,
                sid,
                action_id,
                control_epoch,
                mode_version=mode_version,
                proposal_id=proposal_id,
            )
            if error_code:
                if state and action:
                    action['status'] = AGENT_STATUS_FAILED
                    record_agent_audit(state, action, AGENT_STATUS_FAILED, error_code=error_code)
                return False, {'error_code': error_code, 'bytes_written': bytes_written}
            data = action.get('data', '')
            if not isinstance(data, str):
                return False, {'error_code': AGENT_ERROR_ACTION_INVALID_DATA, 'bytes_written': bytes_written}
            chunks = list(iter_text_chunks(data, AGENT_INPUT_CHUNK_BYTES))
            submit_after = action.get('submit_after') is True
            if not chunks:
                if submit_after:
                    chunks = ['\r']
                else:
                    action['status'] = AGENT_STATUS_COMPLETED
                    record_agent_audit(state, action, AGENT_STATUS_COMPLETED)
                    return True, {'bytes_written': 0}
            elif submit_after:
                chunks.append('\r')
            break

    for chunk in chunks:
        bridge = get_bridge(session_token, terminal_id)
        if not bridge:
            return False, {'error_code': AGENT_ERROR_TERMINAL_NOT_FOUND, 'bytes_written': bytes_written}
        with bridge.input_lock:
            with agent_lock:
                state, action, error_code = check_agent_write_allowed(
                    session_token,
                    terminal_id,
                    sid,
                    action_id,
                    control_epoch,
                    mode_version=mode_version,
                    proposal_id=proposal_id,
                )
                if error_code:
                    if state and action:
                        action['status'] = AGENT_STATUS_FAILED
                        record_agent_audit(state, action, AGENT_STATUS_FAILED, error_code=error_code)
                    return False, {'error_code': error_code, 'bytes_written': bytes_written}
            # This chunk is dispatched; revocation fences subsequent chunks.
            # Never hold the global Agent lock across potentially blocked I/O.
            bridge.write(chunk)
        bytes_written += len(chunk.encode('utf-8', errors='ignore'))

    with agent_lock:
        state = get_agent_state(session_token, terminal_id, sid)
        if state:
            action = state.pending_actions.get(action_id)
            if action:
                error_code = None
                if action.get('external_agent_token_hash'):
                    error_code = validate_external_agent_record({'token_hash': action['external_agent_token_hash']})
                if error_code or action.get('status') not in AGENT_STATUS_WRITABLE:
                    if action.get('status') in AGENT_STATUS_OPEN:
                        action['status'] = AGENT_STATUS_FAILED
                        action['error_code'] = error_code or AGENT_ERROR_ACTION_NOT_WRITABLE
                        record_agent_audit(state, action, AGENT_STATUS_FAILED, error_code=action['error_code'])
                    return False, {
                        'error_code': error_code or action.get('error_code') or AGENT_ERROR_ACTION_NOT_WRITABLE,
                        'bytes_written': bytes_written,
                    }
                if not action.get('requires_approval'):
                    record_agent_audit_event(
                        state,
                        AGENT_AUDIT_DIRECT_WRITE,
                        action=action,
                        bytes_written=bytes_written,
                    )
                action['status'] = AGENT_STATUS_COMPLETED
                record_agent_audit(state, action, AGENT_STATUS_COMPLETED)
    return True, {'bytes_written': bytes_written}

def is_valid_access_token(token):
    if not isinstance(token, str):
        return False
    return secrets.compare_digest(token.strip(), ACCESS_TOKEN)

def is_valid_launcher_shutdown_token(token):
    if not isinstance(token, str):
        return False
    return secrets.compare_digest(token.strip(), LAUNCHER_SHUTDOWN_TOKEN)

def is_valid_session(session_token):
    if not isinstance(session_token, str):
        return False
    expires_at = active_sessions.get(session_token, 0)
    if expires_at is None:
        return True
    if not expires_at:
        return False
    if time.time() > expires_at:
        active_sessions.pop(session_token, None)
        session_recovery_service.unbind_session(session_token)
        close_all_terminal_bridges(session_token)
        agent_session_ids.pop(session_token, None)
        return False
    return True

def cleanup_expired_sessions():
    now = time.time()
    expired_tokens = [
        session_token
        for session_token, expires_at in list(active_sessions.items())
        if expires_at is not None and now > expires_at
    ]
    for session_token in expired_tokens:
        active_sessions.pop(session_token, None)
        session_recovery_service.unbind_session(session_token)
        close_all_terminal_bridges(session_token)
        for sid, sid_session_token in list(socket_session_tokens.items()):
            if sid_session_token == session_token:
                socket_session_tokens.pop(sid, None)
                socket_client_ips.pop(sid, None)
                socket_browser_identities.pop(sid, None)
                socket_browser_authorized.pop(sid, None)
                socket_browser_auth_challenges.pop(sid, None)
                agent_viewer_ids.pop(sid, None)
        agent_session_ids.pop(session_token, None)

def session_cleanup_loop():
    while True:
        socketio.sleep(SESSION_CLEANUP_INTERVAL_SECONDS)
        cleanup_expired_sessions()

def ensure_session_cleanup_task():
    global session_cleanup_task_started
    if session_cleanup_task_started:
        return
    session_cleanup_task_started = True
    socketio.start_background_task(target=session_cleanup_loop)

def get_request_session_token():
    session_token = request.cookies.get(SESSION_COOKIE_NAME)
    if not is_valid_session(session_token):
        return None
    return session_token

def has_control_chars(value):
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)

def add_common_headers(response):
    response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Referrer-Policy'] = 'no-referrer'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response

def build_access_required_response():
    response = make_response('''
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>StandTerm access required</title>
  <style>
    body {
      font-family: system-ui, sans-serif;
      margin: 0;
      min-height: 100vh;
      display: grid;
      place-items: center;
      background: #0b0b0c;
      color: #f2f2f2;
      line-height: 1.45;
    }
    main {
      width: min(420px, calc(100vw - 32px));
      border: 1px solid #303033;
      background: #171719;
      padding: 24px;
      border-radius: 8px;
      box-sizing: border-box;
    }
    h1 { margin: 0 0 14px; color: #64a9ff; font-size: 1.25rem; }
    p { margin: 0 0 16px; color: #b8b8bd; }
    label { display: block; margin-bottom: 8px; color: #ddd; font-size: 0.9rem; }
    input {
      width: 100%;
      box-sizing: border-box;
      margin-bottom: 14px;
      padding: 10px 12px;
      background: #242427;
      border: 1px solid #4a4a4f;
      border-radius: 5px;
      color: #fff;
      font: 14px/1.3 ui-monospace, SFMono-Regular, Consolas, monospace;
      outline: none;
    }
    button {
      width: 100%;
      padding: 10px 12px;
      background: #0a84ff;
      color: #fff;
      border: none;
      border-radius: 5px;
      cursor: pointer;
      font-weight: 700;
    }
    button.secondary {
      margin-top: 10px;
      background: #2c2c2e;
      border: 1px solid #4a4a4f;
    }
    .divider {
      display: flex;
      align-items: center;
      gap: 10px;
      margin: 16px 0 6px;
      color: #777;
      font-size: 0.8rem;
    }
    .divider::before, .divider::after { content: ""; height: 1px; flex: 1; background: #3a3a3c; }
    .hint { margin-top: 14px; font-size: 0.85rem; color: #8e8e93; }
    #access-login-status { min-height: 18px; color: #ff9f0a; }
  </style>
</head>
<body>
  <main>
    <h1 data-i18n="browser.access.required">StandTerm access required</h1>
    <p data-i18n="browser.access.instructions">Enter the launcher’s access token, or open its full Access URL.</p>
    <form id="access-login-form" method="post" action="/login" autocomplete="off">
      <label for="access-token" data-i18n="browser.recovery.token_label">Access token</label>
      <input id="access-token" name="token" type="password" autofocus required>
      <button type="submit" data-i18n="browser.recovery.submit">Use access token</button>
    </form>
    <div id="access-recovery-divider" class="divider" data-i18n="common.or">or</div>
    <button id="access-recovery-button" class="secondary" type="button" data-i18n="browser.recovery.device">Verify with device</button>
    <p id="access-login-status" class="hint" role="status"></p>
    <p class="hint" data-i18n="browser.recovery.hint">Use a device registered for this hostname and enabled for a still-valid session, or enter the current launcher’s access token. After StandTerm restarts, use the current access token.</p>
    <p class="hint" data-i18n="browser.access.ca_hint">For Windows browsers connecting to a WSL IP over HTTPS, the browser may also require trusting the StandTerm local CA.</p>
  </main>
  <script src="/static/js/standterm-messages.js"></script>
  <script src="/static/js/standterm-i18n.js"></script>
  <script>
    (() => {
      const form = document.getElementById('access-login-form');
      const tokenInput = document.getElementById('access-token');
      const statusEl = document.getElementById('access-login-status');
      const recoveryButton = document.getElementById('access-recovery-button');
      const recoveryDivider = document.getElementById('access-recovery-divider');
      if (!form || !tokenInput) return;

      let requestedLocale = 'en';
      try {
        const stored = JSON.parse(localStorage.getItem('terminal.pref.v1'));
        if (stored && typeof stored === 'object' && !Array.isArray(stored)) {
          requestedLocale = stored.uiLanguage;
        }
      } catch (exc) {
        // Invalid or unavailable preferences retain the English access form.
      }
      let uiText = null;
      if (window.StandTermI18n && window.StandTermMessages) {
        uiText = window.StandTermI18n.create(window.StandTermMessages, requestedLocale);
      }
      const t = (key, fallback) => {
        if (!uiText) return fallback;
        const translated = uiText.t(key);
        return translated === key ? fallback : translated;
      };
      document.querySelectorAll('[data-i18n]').forEach(element => {
        element.textContent = t(element.dataset.i18n, element.textContent);
      });
      document.documentElement.lang = uiText ? uiText.locale : 'en';
      document.title = t('browser.access.required', 'StandTerm access required');

      const base64urlToBytes = value => {
        const padding = '='.repeat((4 - (value.length % 4)) % 4);
        const binary = atob(value.replace(/-/g, '+').replace(/_/g, '/') + padding);
        return Uint8Array.from(binary, character => character.charCodeAt(0));
      };
      const bytesToBase64url = value => {
        const bytes = new Uint8Array(value);
        let binary = '';
        bytes.forEach(byte => { binary += String.fromCharCode(byte); });
        return btoa(binary).replace(/\\+/g, '-').replace(/\\//g, '_').replace(/=+$/g, '');
      };
      const prepareRequestOptions = source => {
        const options = { ...source };
        delete options.ceremony_id;
        options.challenge = base64urlToBytes(options.challenge);
        if (Array.isArray(options.allowCredentials)) {
          options.allowCredentials = options.allowCredentials.map(item => ({
            ...item,
            id: base64urlToBytes(item.id),
          }));
        }
        return options;
      };
      const serializeAssertion = credential => ({
        id: credential.id,
        rawId: bytesToBase64url(credential.rawId),
        type: credential.type,
        authenticatorAttachment: credential.authenticatorAttachment || undefined,
        clientExtensionResults: credential.getClientExtensionResults(),
        response: {
          authenticatorData: bytesToBase64url(credential.response.authenticatorData),
          clientDataJSON: bytesToBase64url(credential.response.clientDataJSON),
          signature: bytesToBase64url(credential.response.signature),
          userHandle: credential.response.userHandle
            ? bytesToBase64url(credential.response.userHandle)
            : null,
        },
      });
      const readJsonResponse = async response => {
        const payload = await response.json().catch(() => ({}));
        if (!response.ok || payload.status !== 'ok') {
          let message = payload.message || t('browser.recovery.failed', 'Device recovery failed.');
          if (payload.error_code === 'session_recovery_not_configured') {
            message = t('browser.recovery.not_configured', message);
          } else if (payload.error_code === 'session_recovery_no_live_session') {
            message = t('browser.recovery.no_live_session', message);
          }
          throw new Error(message);
        }
        return payload;
      };

      if (!window.isSecureContext || !window.PublicKeyCredential || !navigator.credentials) {
        if (recoveryButton) recoveryButton.hidden = true;
        if (recoveryDivider) recoveryDivider.hidden = true;
      }

      if (recoveryButton) recoveryButton.addEventListener('click', async () => {
        recoveryButton.disabled = true;
        if (statusEl) statusEl.textContent = t('browser.recovery.verifying_device', 'Waiting for device verification…');
        try {
          const optionsResponse = await fetch('/session-recovery/authenticate/options', {
            method: 'POST',
            headers: { 'Accept': 'application/json' },
          });
          const optionsPayload = await readJsonResponse(optionsResponse);
          const sourceOptions = optionsPayload.public_key || {};
          const ceremonyId = sourceOptions.ceremony_id;
          const credential = await navigator.credentials.get({
            publicKey: prepareRequestOptions(sourceOptions),
          });
          const completeResponse = await fetch('/session-recovery/authenticate/complete', {
            method: 'POST',
            headers: {
              'Accept': 'application/json',
              'Content-Type': 'application/json',
            },
            body: JSON.stringify({
              ceremony_id: ceremonyId,
              credential: serializeAssertion(credential),
            }),
          });
          await readJsonResponse(completeResponse);
          const appUrl = new URL(window.location.href);
          appUrl.searchParams.delete('token');
          window.location.replace(`${appUrl.pathname}${appUrl.search}${appUrl.hash}` || '/');
        } catch (exc) {
          if (statusEl) statusEl.textContent = exc && exc.name === 'NotAllowedError'
            ? t('browser.recovery.device_cancelled', 'Device verification was cancelled or no matching passkey is available.')
            : (exc && exc.message ? exc.message
              : t('browser.recovery.cancelled_or_failed', 'Device verification was cancelled or failed.'));
          recoveryButton.disabled = false;
        }
      });

      form.addEventListener('submit', async event => {
        event.preventDefault();
        const token = tokenInput.value || '';
        const body = new URLSearchParams();
        body.set('token', token);
        if (statusEl) statusEl.textContent = t('browser.recovery.checking', 'Checking access token…');
        try {
          const response = await fetch('/login', {
            method: 'POST',
            headers: {
              'Accept': 'text/html',
              'Content-Type': 'application/x-www-form-urlencoded',
            },
            body,
          });
          if (!response.ok) {
            if (statusEl) statusEl.textContent = t('browser.recovery.token_rejected', 'Access token was not accepted.');
            return;
          }
          const appUrl = new URL(window.location.href);
          appUrl.searchParams.delete('token');
          const appPath = `${appUrl.pathname}${appUrl.search}${appUrl.hash}` || '/';
          const appResponse = await fetch(appPath, {
            method: 'GET',
            headers: { 'Accept': 'text/html' },
          });
          if (!appResponse.ok) {
            throw new Error(t('browser.access.load_failed', 'Unable to load StandTerm.'));
          }
          const html = await appResponse.text();
          window.standtermPendingAccessToken = token;
          history.replaceState(null, document.title, appPath);
          document.open();
          document.write(html);
          document.close();
        } catch (exc) {
          if (statusEl) statusEl.textContent = t('browser.access.unlock_failed', 'Cannot restore access. Check the connection and try again.');
        }
      });
    })();
  </script>
</body>
</html>
''', 401)
    return add_common_headers(response)

def build_access_login_failed_response():
    response = build_access_required_response()
    response.status_code = 401
    return response

def close_bridge(bridge):
    if not bridge:
        return
    bridge.closing = True
    with user_ssh_tunnels_lock:
        user_tunnels = [record['tunnel'] for record in user_ssh_tunnels.values() if record['bridge'] is bridge]
    for user_tunnel in user_tunnels:
        user_tunnel.stop()
    tunnel = getattr(bridge, 'agent_tunnel', None)
    if tunnel:
        tunnel.close()
    bridge.close()

def record_agent_terminal_cleanup(session_token, terminal_id, reason):
    if not session_token or not terminal_id:
        return
    states = [
        state for state in agent_states.values()
        if state.session_token == session_token and state.terminal_id == terminal_id
    ]
    if states:
        for state in states:
            record_agent_audit_event(state, AGENT_AUDIT_TERMINAL_CLEANUP, reason=reason)
        return
    agent_audit_store.append(
        session_token,
        terminal_id,
        AGENT_AUDIT_TERMINAL_CLEANUP,
        reason=reason,
    )

def get_bridge(session_token, terminal_id):
    return bridges.get(session_token, {}).get(terminal_id)

def begin_terminal_start(session_token, terminal_id, sid=None, attempt_id=None):
    start_token = secrets.token_urlsafe(18)
    key = (session_token, terminal_id)
    with terminal_start_lock:
        previous = pending_terminal_bridges.get(key)
        if isinstance(previous, SSHBridge):
            previous.cancel_connection()
        previous = pending_terminal_bridges.pop(key, None)
        pending_terminal_starts[key] = start_token
        pending_terminal_start_context[key] = {'sid': sid, 'attempt_id': attempt_id}
    close_bridge(previous)
    return start_token

def is_current_terminal_start(session_token, terminal_id, start_token):
    with terminal_start_lock:
        return pending_terminal_starts.get((session_token, terminal_id)) == start_token

def finish_terminal_start(session_token, terminal_id, start_token):
    with terminal_start_lock:
        key = (session_token, terminal_id)
        if pending_terminal_starts.get(key) != start_token:
            return False
        pending_terminal_starts.pop(key, None)
        pending_terminal_bridges.pop(key, None)
        pending_terminal_start_context.pop(key, None)
        return True

def cancel_terminal_starts(session_token, terminal_id=None, *, sid=None, attempt_id=None):
    pending = []
    with terminal_start_lock:
        for key in list(pending_terminal_starts):
            context = pending_terminal_start_context.get(key, {})
            if key[0] != session_token or (terminal_id is not None and key[1] != terminal_id):
                continue
            if sid is not None and context.get('sid') != sid:
                continue
            if attempt_id is not None and context.get('attempt_id') != attempt_id:
                continue
            bridge = pending_terminal_bridges.get(key)
            if isinstance(bridge, SSHBridge):
                bridge.cancel_connection()
            pending_terminal_starts.pop(key, None)
            pending_terminal_start_context.pop(key, None)
            bridge = pending_terminal_bridges.pop(key, None)
            if bridge:
                pending.append(bridge)
    for bridge in pending:
        close_bridge(bridge)

def set_bridge(session_token, terminal_id, bridge):
    bridges.setdefault(session_token, {})[terminal_id] = bridge

def pop_bridge(session_token, terminal_id):
    terminals = bridges.get(session_token)
    if not terminals:
        return None
    bridge = terminals.pop(terminal_id, None)
    if not terminals:
        bridges.pop(session_token, None)
    return bridge

def unregister_terminal_bridge(session_token, terminal_id, bridge):
    if get_bridge(session_token, terminal_id) is not bridge:
        return
    pop_bridge(session_token, terminal_id)
    stop_operator_observation(session_token, terminal_id, AGENT_REASON_TERMINAL_CLOSED)
    record_agent_terminal_cleanup(session_token, terminal_id, AGENT_REASON_TERMINAL_CLOSED)
    invalidate_agent_states(session_token, terminal_id=terminal_id, reason=AGENT_REASON_TERMINAL_CLOSED)
    agent_transcript_store.discard(session_token, terminal_id)
    agent_user_input_metadata_store.discard(session_token, terminal_id)
    agent_headless_terminal_mirror_store.discard(session_token, terminal_id)
    agent_viewport_snapshot_store.discard(session_token, terminal_id=terminal_id)
    agent_viewport_render_request_store.discard(session_token, terminal_id=terminal_id)
    browser_ssh_sign_request_store.discard(session_token, terminal_id=terminal_id)
    sftp_upload_ticket_store.discard(session_token, terminal_id=terminal_id)
    sftp_download_ticket_store.discard(session_token, terminal_id=terminal_id)
    close_bridge(bridge)

def close_terminal_bridge(session_token, terminal_id):
    cancel_terminal_starts(session_token, terminal_id)
    stop_operator_observation(session_token, terminal_id, AGENT_REASON_TERMINAL_CLOSED)
    record_agent_terminal_cleanup(session_token, terminal_id, AGENT_REASON_TERMINAL_CLOSED)
    invalidate_agent_states(session_token, terminal_id=terminal_id, reason=AGENT_REASON_TERMINAL_CLOSED)
    agent_transcript_store.discard(session_token, terminal_id)
    agent_user_input_metadata_store.discard(session_token, terminal_id)
    agent_headless_terminal_mirror_store.discard(session_token, terminal_id)
    agent_viewport_snapshot_store.discard(session_token, terminal_id=terminal_id)
    agent_viewport_render_request_store.discard(session_token, terminal_id=terminal_id)
    browser_ssh_sign_request_store.discard(session_token, terminal_id=terminal_id)
    sftp_upload_ticket_store.discard(session_token, terminal_id=terminal_id)
    sftp_download_ticket_store.discard(session_token, terminal_id=terminal_id)
    close_bridge(pop_bridge(session_token, terminal_id))

def close_all_terminal_bridges(session_token):
    cancel_terminal_starts(session_token)
    for terminal_id in list(bridges.get(session_token, {})):
        stop_operator_observation(session_token, terminal_id, AGENT_REASON_TERMINAL_CLOSED)
        record_agent_terminal_cleanup(session_token, terminal_id, AGENT_REASON_TERMINAL_CLOSED)
    invalidate_agent_states(session_token, reason=AGENT_REASON_TERMINAL_CLOSED)
    agent_transcript_store.discard(session_token)
    agent_user_input_metadata_store.discard(session_token)
    agent_headless_terminal_mirror_store.discard(session_token)
    agent_viewport_snapshot_store.discard(session_token)
    agent_viewport_render_request_store.discard(session_token)
    browser_ssh_sign_request_store.discard(session_token)
    sftp_upload_ticket_store.discard(session_token)
    sftp_download_ticket_store.discard(session_token)
    terminals = bridges.pop(session_token, {})
    for bridge in list(terminals.values()):
        close_bridge(bridge)

def detach_session_bridges(session_token, sid):
    for bridge in bridges.get(session_token, {}).values():
        bridge.detach(sid)

def get_session_sids(session_token):
    return [
        sid
        for sid, sid_session_token in socket_session_tokens.items()
        if sid_session_token == session_token
    ]

def is_terminal_bridge_allowed_for_sid(bridge, sid):
    client_ip = socket_client_ips.get(sid, 'unknown')
    browser_authorized = socket_browser_authorized.get(sid, False)
    if bridge.connection_type == CONNECTION_TYPE_SSH:
        return is_ssh_allowed_for_client(client_ip, browser_authorized=browser_authorized)
    if bridge.connection_type == 'telnet':
        return is_local_client_ip(client_ip) or browser_authorized
    if bridge.connection_type == CONNECTION_TYPE_LOCAL_SHELL:
        return is_local_shell_allowed_for_client(client_ip, browser_authorized=browser_authorized)
    if bridge.connection_type == CONNECTION_TYPE_UART:
        return is_uart_allowed_for_client(client_ip, browser_authorized=browser_authorized)
    return is_local_client_ip(client_ip) or browser_authorized

def emit_terminal_access_denied(sid, terminal_id, connection_type=None):
    error_code = f'{connection_type}_remote_unauthorized' if connection_type else 'terminal_remote_unauthorized'
    emit_connection_error(
        sid,
        'Terminal access requires a local client or browser authorization.',
        error_code=error_code,
        terminal_id=terminal_id,
    )

def get_allowed_bridge(session_token, terminal_id, sid, *, emit_error=False):
    bridge = get_bridge(session_token, terminal_id)
    if not bridge:
        return None
    if is_terminal_bridge_allowed_for_sid(bridge, sid):
        return bridge
    if emit_error:
        emit_terminal_access_denied(sid, terminal_id, bridge.connection_type)
    return None

def build_terminal_list(session_token, sid=None):
    terminals = []
    for terminal_id, bridge in sorted(bridges.get(session_token, {}).items()):
        if sid is not None and not is_terminal_bridge_allowed_for_sid(bridge, sid):
            continue
        terminal_info = {
            'terminal_id': terminal_id,
            'connection_type': bridge.connection_type,
            'terminal_kind': bridge.terminal_kind,
            'terminal_label': bridge.terminal_label,
            'term': SSH_TERM,
            'connected': True,
            'buffered_events': len(bridge.replay_buffer),
            'files_available': bool(bridge.files_available()),
        }
        if isinstance(bridge, SSHBridge):
            terminal_info['ssh_target'] = bridge.metadata().get('ssh_target')
        if bridge.agent_mode_limit:
            terminal_info['agent_mode_limit'] = bridge.agent_mode_limit
        terminals.append(terminal_info)
    return terminals

def emit_terminal_list(sid, session_token):
    socketio.emit(
        'terminal_list',
        {
            'terminals': build_terminal_list(session_token, sid=sid),
        },
        room=sid,
    )

def emit_terminal_policy(sid, refresh_serial_ports=False):
    browser_authorized = socket_browser_authorized.get(sid, False)
    client_ip = socket_client_ips.get(sid, 'unknown')
    policy = build_terminal_policy(
        browser_authorized=browser_authorized,
        client_ip=client_ip,
        refresh_serial_ports=refresh_serial_ports,
    )
    local_shell_option = next(
        (
            option for option in policy.get('connection_options', [])
            if option.get('connection_type') == CONNECTION_TYPE_LOCAL_SHELL
        ),
        {},
    )
    if DEBUG_POLICY:
        log_message(
            '[policy] '
            f'sid={sid} client_ip={client_ip} '
            f'browser_authorized={browser_authorized} '
            f'default={policy.get("default_connection")} '
            f'local_shell_allowed={local_shell_option.get("allowed")}',
        )
    socketio.emit(
        'terminal_policy',
        policy,
        room=sid,
    )

def is_valid_terminal_id(terminal_id):
    if not isinstance(terminal_id, str):
        return False
    if not terminal_id or len(terminal_id) > MAX_TERMINAL_ID_LENGTH:
        return False
    return bool(TERMINAL_ID_PATTERN.fullmatch(terminal_id))

def validate_terminal_id_payload(data, default=None):
    if not isinstance(data, dict):
        return None
    terminal_id = data.get('terminal_id', default)
    if not is_valid_terminal_id(terminal_id):
        return None
    return terminal_id

def get_detected_serial_port(device):
    if not isinstance(device, str):
        return None
    selected_device = device.strip()
    if not selected_device or len(selected_device) > MAX_UART_PORT_LENGTH:
        return None
    if has_control_chars(selected_device):
        return None
    for port_info in detect_serial_ports():
        if port_info['device'] == selected_device:
            return port_info
    return get_manual_serial_port(selected_device)

def escape_debug_text(value):
    return value.encode('unicode_escape', errors='backslashreplace').decode('ascii')

def log_terminal_input(sid, terminal_id, data):
    if not DEBUG_INPUT:
        return
    data_bytes = data.encode('utf-8', errors='backslashreplace')
    hex_bytes = ' '.join(f'{byte:02x}' for byte in data_bytes)
    codepoints = ' '.join(f'U+{ord(ch):04X}' for ch in data)
    log_message(
        '[debug-input] '
        f'sid={sid} terminal_id={terminal_id} '
        f'chars={len(data)} bytes={len(data_bytes)} '
        f'hex={hex_bytes} '
        f'codepoints={codepoints} '
        f'text={escape_debug_text(data)}',
    )

def emit_connection_error(sid, message, error_code=None, action_type=None, action_message=None,
                          action_question=None, action_id=None, terminal_id=TERMINAL_ID_MAIN, attempt_id=None, route_context=None):
    socketio.emit(
        'ssh_output',
        {
            'message_type': 'connection_error',
            'terminal_id': terminal_id,
            'message': message,
            'error_code': error_code,
            'action_type': action_type,
            'action_message': action_message,
            'action_question': action_question,
            'action_id': action_id,
            'attempt_id': attempt_id,
            'route_context': route_context,
        },
        room=sid,
    )

def parse_agent_notes(value):
    if value is None:
        return '', None
    if isinstance(value, str):
        notes = value.replace('\r\n', '\n').strip()
        if len(notes) <= AGENT_NOTES_MAX_CHARS and not any(
            (ord(char) < 32 and char not in '\n\t') or ord(char) == 127 for char in notes
        ):
            return notes, None
    return None, {
        'message': f'Notes for AI agents must be text of at most {AGENT_NOTES_MAX_CHARS} characters.',
        'error_code': 'invalid_agent_notes',
    }

def parse_agent_mode_limit(value):
    if value is None or value == AGENT_MODE_DIRECT_ACTIVE:
        return None, None
    if value in (AGENT_MODE_OBSERVE, AGENT_MODE_APPROVAL_PENDING):
        return value, None
    return None, {
        'message': 'Agent permission limit is invalid.',
        'error_code': 'invalid_agent_mode_limit',
    }

def parse_agent_history(value):
    if value is None:
        return 'standard', None
    if isinstance(value, str) and value in AGENT_HISTORY_SCALES:
        return value, None
    return None, {
        'message': 'Agent history size is invalid.',
        'error_code': 'invalid_agent_history',
    }

def is_agent_mode_within_limit(session_token, terminal_id, mode):
    bridge = get_bridge(session_token, terminal_id)
    limit = bridge.agent_mode_limit if bridge else None
    return not limit or mode not in AGENT_MODE_LIMITS \
        or AGENT_MODE_LIMITS.index(mode) <= AGENT_MODE_LIMITS.index(limit)

def validate_start_ssh_payload(data, client_ip, browser_authorized=False):
    if not isinstance(data, dict):
        return None, 'Invalid connection payload.'

    connection_type = normalize_connection_type(data.get('connection_type', DEFAULT_CONNECTION_TYPE))
    if not connection_type:
        return None, 'Connection type must be ssh, local_shell, uart, or telnet.'
    plugin = TERMINAL_BACKEND_REGISTRY.get(connection_type)
    if not plugin:
        return None, 'Connection type must be ssh, local_shell, uart, or telnet.'
    if FORCE_CONNECTION_TYPE and connection_type != FORCE_CONNECTION_TYPE:
        return None, f'Connection type is locked to {FORCE_CONNECTION_TYPE}.'

    terminal_id = validate_terminal_id_payload(data, default=TERMINAL_ID_MAIN)
    if not terminal_id:
        return None, 'Invalid terminal id.'

    agent_notes, validation_error = parse_agent_notes(data.get('agent_notes'))
    if validation_error:
        return None, validation_error
    agent_mode_limit, validation_error = parse_agent_mode_limit(data.get('agent_mode_limit'))
    if validation_error:
        return None, validation_error

    agent_history, validation_error = parse_agent_history(data.get('agent_history'))
    if validation_error:
        return None, validation_error

    plugin_payload, validation_error = plugin.validate_start_payload(
        data,
        terminal_id,
        client_ip,
        browser_authorized=browser_authorized,
        context=BackendPolicyContext(
            client_ip=client_ip,
            browser_authorized=bool(browser_authorized),
            settings_snapshot=build_effective_runtime_settings(),
        ),
    )
    if validation_error:
        return None, validation_error
    if plugin_payload is None:
        plugin_payload = {}
    if not isinstance(plugin_payload, dict):
        return None, {
            'message': 'Backend payload is invalid.',
            'error_code': 'invalid_backend_payload',
        }
    reserved_keys = RESERVED_BACKEND_PAYLOAD_KEYS.intersection(plugin_payload)
    if reserved_keys:
        return None, {
            'message': 'Backend payload used reserved fields.',
            'error_code': 'backend_payload_reserved_fields',
        }
    payload = {
        'connection_type': connection_type,
        'terminal_id': terminal_id,
    }
    payload.update(plugin_payload)
    if agent_notes:
        payload['agent_notes'] = agent_notes
    if agent_mode_limit:
        payload['agent_mode_limit'] = agent_mode_limit
    if agent_history != 'standard':
        payload['agent_history'] = agent_history
    return payload, None

def parse_terminal_size(data):
    if not isinstance(data, dict):
        return None
    try:
        cols = int(data.get('cols'))
        rows = int(data.get('rows'))
    except (TypeError, ValueError):
        return None
    if cols < MIN_TERMINAL_COLS or cols > MAX_TERMINAL_COLS:
        return None
    if rows < MIN_TERMINAL_ROWS or rows > MAX_TERMINAL_ROWS:
        return None
    return cols, rows

def create_desktop_session():
    # Called only by the owned Desktop launcher, never by an HTTP login route.
    # The private pipe conveys the cookie; process exit destroys the authority.
    session_token = secrets.token_urlsafe(32)
    active_sessions[session_token] = None
    ensure_session_cleanup_task()
    return session_token

def session_cookie_max_age(session_token):
    return None if active_sessions.get(session_token, 0) is None else SESSION_COOKIE_MAX_AGE

def refresh_session_deadline(session_token):
    if session_cookie_max_age(session_token) is not None:
        active_sessions[session_token] = time.time() + SESSION_COOKIE_MAX_AGE

def set_session_cookie(response, session_token):
    response.set_cookie(
        SESSION_COOKIE_NAME,
        session_token,
        max_age=session_cookie_max_age(session_token),
        httponly=True,
        samesite='Strict',
        secure=HTTPS_ENABLED,
    )
    return response

def build_index_response():
    return make_response(render_template(
        'index.html',
        xterm_stylesheet=(APP_DIR / 'static/css/xterm.css').read_text(encoding='utf-8'),
        ssh_term=SSH_TERM,
        terminal_policy=build_terminal_policy(),
        launcher_instance_id=LAUNCHER_INSTANCE_ID,
        desktop_floating_windows=app.config.get('DESKTOP_FLOATING_WINDOWS', False) is True,
    ))

def build_session_response():
    ensure_session_cleanup_task()
    session_token = secrets.token_urlsafe(32)
    active_sessions[session_token] = time.time() + SESSION_COOKIE_MAX_AGE
    response = set_session_cookie(build_index_response(), session_token)
    return add_common_headers(response)

def build_session_redirect_response():
    ensure_session_cleanup_task()
    session_token = secrets.token_urlsafe(32)
    active_sessions[session_token] = time.time() + SESSION_COOKIE_MAX_AGE
    response = set_session_cookie(redirect('/'), session_token)
    return add_common_headers(response)

def build_existing_session_response(session_token):
    refresh_session_deadline(session_token)
    response = set_session_cookie(build_index_response(), session_token)
    return add_common_headers(response)

def renew_session_response(session_token):
    refresh_session_deadline(session_token)
    response = jsonify({
        'status': 'ok',
        'session_expires_at': active_sessions[session_token],
        'session_max_age_seconds': session_cookie_max_age(session_token),
        'renew_interval_seconds': SESSION_RENEW_INTERVAL_SECONDS,
    })
    set_session_cookie(response, session_token)
    return add_common_headers(response)

def get_pending_backend_action(sid, action_id, expected_action_type=None):
    action, error_code = pending_backend_actions.get(sid, action_id, secrets.compare_digest)
    if error_code:
        if error_code == 'backend_action_expired':
            return None, 'localhost_key_setup_expired'
        return None, 'localhost_key_setup_no_pending_action'
    if expected_action_type and action.action_type != expected_action_type:
        return None, 'localhost_key_setup_no_pending_action'
    return action, None

@app.route('/')
def index():
    token = request.args.get('token')
    if is_valid_access_token(token):
        return build_session_response()

    session_token = request.cookies.get(SESSION_COOKIE_NAME)
    if not is_valid_session(session_token):
        return build_access_required_response()

    return build_existing_session_response(session_token)

@app.route('/login', methods=['POST'])
def login():
    token = request.form.get('token')
    if not is_valid_access_token(token):
        return build_access_login_failed_response()
    return build_session_redirect_response()

@app.route('/session/renew', methods=['POST'])
def renew_session():
    session_token = request.cookies.get(SESSION_COOKIE_NAME)
    if not is_valid_session(session_token):
        return external_agent_json_response({
            'status': 'failed',
            'error_code': 'session_required',
            'message': 'Session expired. Enter the access token again.',
        }, status_code=403)
    return renew_session_response(session_token)

def get_session_recovery_request_payload():
    content_length = request.content_length
    if content_length is not None and content_length > 64 * 1024:
        raise SessionRecoveryError(
            'session_recovery_payload_too_large',
            'The platform recovery response is too large.',
            413,
        )
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise SessionRecoveryError(
            'session_recovery_invalid_request',
            'The platform recovery request is invalid.',
        )
    return data

def session_recovery_error_response(error):
    return external_agent_json_response({
        'status': 'failed',
        'error_code': error.error_code,
        'message': error.message,
    }, status_code=error.status_code)

@app.route('/session-recovery/status', methods=['GET'])
def session_recovery_status():
    session_token = get_request_session_token()
    if not session_token:
        return external_agent_json_response({
            'status': 'failed',
            'error_code': 'session_required',
            'message': 'A current StandTerm session is required.',
        }, status_code=403)
    try:
        payload = session_recovery_service.get_status(request.url_root, session_token)
    except SessionRecoveryError as exc:
        return external_agent_json_response({
            'status': 'ok',
            'available': False,
            'error_code': exc.error_code,
            'message': exc.message,
            'scope': 'live_backend_session',
        })
    return external_agent_json_response(payload)

@app.route('/session-recovery/register/options', methods=['POST'])
def session_recovery_register_options():
    session_token = get_request_session_token()
    if not session_token:
        return external_agent_json_response({
            'status': 'failed',
            'error_code': 'session_required',
            'message': 'A current StandTerm session is required.',
        }, status_code=403)
    try:
        payload = session_recovery_service.begin_registration(
            request.url_root,
            session_token,
            get_request_client_ip(),
        )
    except SessionRecoveryError as exc:
        return session_recovery_error_response(exc)
    return external_agent_json_response({'status': 'ok', 'public_key': payload})

@app.route('/session-recovery/register/complete', methods=['POST'])
def session_recovery_register_complete():
    session_token = get_request_session_token()
    if not session_token:
        return external_agent_json_response({
            'status': 'failed',
            'error_code': 'session_required',
            'message': 'A current StandTerm session is required.',
        }, status_code=403)
    try:
        data = get_session_recovery_request_payload()
        result = session_recovery_service.finish_registration(
            request.url_root,
            session_token,
            data.get('ceremony_id'),
            data.get('credential'),
        )
    except SessionRecoveryError as exc:
        return session_recovery_error_response(exc)
    return external_agent_json_response(result)

@app.route('/session-recovery/authenticate/options', methods=['POST'])
def session_recovery_authenticate_options():
    try:
        payload = session_recovery_service.begin_authentication(
            request.url_root,
            get_request_client_ip(),
            bound_only=not bool(get_request_session_token()),
        )
    except SessionRecoveryError as exc:
        return session_recovery_error_response(exc)
    return external_agent_json_response({'status': 'ok', 'public_key': payload})

@app.route('/session-recovery/authenticate/complete', methods=['POST'])
def session_recovery_authenticate_complete():
    try:
        data = get_session_recovery_request_payload()
        verification = session_recovery_service.finish_authentication(
            request.url_root,
            data.get('ceremony_id'),
            data.get('credential'),
        )
    except SessionRecoveryError as exc:
        return session_recovery_error_response(exc)

    current_session_token = get_request_session_token()
    if current_session_token:
        session_recovery_service.bind(
            verification['rp_id'],
            verification['credential_id'],
            current_session_token,
        )
        return external_agent_json_response({
            'status': 'ok',
            'result': 'armed',
            'scope': 'live_backend_session',
        })

    recovered_session_token = session_recovery_service.get_binding(
        verification['rp_id'],
        verification['credential_id'],
    )
    if not is_valid_session(recovered_session_token):
        session_recovery_service.unbind_credential(
            verification['rp_id'],
            verification['credential_id'],
        )
        return external_agent_json_response({
            'status': 'failed',
            'error_code': 'session_recovery_no_live_session',
            'message': 'No live StandTerm session is available for this platform credential. Enter the current access token.',
        }, status_code=409)

    refresh_session_deadline(recovered_session_token)
    response = jsonify({
        'status': 'ok',
        'result': 'recovered',
        'scope': 'live_backend_session',
    })
    set_session_cookie(response, recovered_session_token)
    return add_common_headers(response)

@app.route('/session-recovery/credentials/remove', methods=['POST'])
def session_recovery_remove_credentials():
    if not get_request_session_token():
        return external_agent_json_response({
            'status': 'failed',
            'error_code': 'session_required',
            'message': 'A current StandTerm session is required.',
        }, status_code=403)
    try:
        result = session_recovery_service.remove_credentials(request.url_root)
    except SessionRecoveryError as exc:
        return session_recovery_error_response(exc)
    return external_agent_json_response(result)

def build_current_access_url():
    return urllib.parse.urljoin(request.url_root, f'?token={ACCESS_TOKEN}')

@app.route('/access-url')
def access_url():
    if not is_valid_session(request.cookies.get(SESSION_COOKIE_NAME)):
        return external_agent_json_response({
            'status': 'failed',
            'error_code': 'session_required',
            'message': 'Session expired. Enter the access token again.',
        }, status_code=403)
    return external_agent_json_response({
        'status': 'ok',
        'access_url': build_current_access_url(),
        'localhost_access_url': get_localhost_access_url(DEFAULT_PORT) if is_wsl() else None,
    })

def schedule_launcher_shutdown():
    def shutdown_after_response():
        time.sleep(0.25)
        cleanup_access_window()
        cleanup_windows_proxy_bypass()
        os._exit(0)

    for session_token in list(active_sessions):
        close_all_terminal_bridges(session_token)
    threading.Thread(target=shutdown_after_response, daemon=True).start()

def build_launcher_status_payload():
    terminal_count = sum(len(terminals) for terminals in bridges.values())
    return {
        'status': 'ok',
        'app': APP_NAME,
        'runtime': get_runtime_name(),
        'core_version': CORE_VERSION,
        'instance_id': LAUNCHER_INSTANCE_ID,
        'uptime_seconds': max(0, int(time.time() - SERVER_STARTED_AT)),
        'sessions': len(active_sessions),
        'sockets': len(socket_session_tokens),
        'terminals': terminal_count,
        'bind_host': get_bind_host(),
        'port': DEFAULT_PORT,
        'https': bool(HTTPS_ENABLED),
    }

def is_launcher_shutdown_client_allowed():
    client_ip = get_request_client_ip()
    address = normalize_ip_address(client_ip)
    if address and address.is_loopback:
        return True
    if is_wsl() and address and address in get_wsl_host_addresses():
        return True
    return client_ip in {'localhost'}

def get_launcher_token_from_request():
    return request.headers.get('X-StandTerm-Launcher-Token') or request.headers.get('X-StandTerm-Shutdown-Token') or request.form.get('token')

@app.route('/launcher/status', methods=['GET', 'POST'])
def launcher_status():
    if not is_launcher_shutdown_client_allowed():
        return external_agent_json_response({
            'status': 'failed',
            'error_code': 'launcher_status_local_only',
            'message': 'Launcher status is only available from the local host.',
        }, status_code=403)
    if not is_valid_launcher_shutdown_token(get_launcher_token_from_request()):
        return external_agent_json_response({
            'status': 'failed',
            'error_code': 'launcher_status_unauthorized',
            'message': 'Launcher token was not accepted.',
        }, status_code=403)
    return external_agent_json_response(build_launcher_status_payload())

@app.route('/launcher/browser_authorization_url', methods=['POST'])
def launcher_browser_authorization_url():
    if not is_launcher_shutdown_client_allowed():
        return external_agent_json_response({
            'status': 'failed',
            'error_code': 'launcher_authorization_url_local_only',
            'message': 'Browser authorization URL minting is only available from the local host.',
        }, status_code=403)
    if not is_valid_launcher_shutdown_token(get_launcher_token_from_request()):
        return external_agent_json_response({
            'status': 'failed',
            'error_code': 'launcher_authorization_url_unauthorized',
            'message': 'Launcher token was not accepted.',
        }, status_code=403)
    access_url = request.form.get('access_url') or build_current_access_url()
    return external_agent_json_response({
        'status': 'ok',
        'authorization_url': mint_browser_authorization_url(access_url),
        'expires_at': BROWSER_AUTH_GRANT_EXPIRES_AT,
        'ttl_seconds': BROWSER_AUTH_GRANT_TTL_SECONDS,
    })

@app.route('/launcher/shutdown', methods=['POST'])
def launcher_shutdown():
    if not is_launcher_shutdown_client_allowed():
        return external_agent_json_response({
            'status': 'failed',
            'error_code': 'launcher_shutdown_local_only',
            'message': 'Launcher shutdown is only available from the local host.',
        }, status_code=403)
    if not is_valid_launcher_shutdown_token(get_launcher_token_from_request()):
        return external_agent_json_response({
            'status': 'failed',
            'error_code': 'launcher_shutdown_unauthorized',
            'message': 'Shutdown token was not accepted.',
        }, status_code=403)
    schedule_launcher_shutdown()
    return external_agent_json_response({'status': 'ok'})

def is_loopback_client_request():
    client_ip = get_request_client_ip()
    try:
        return ipaddress.ip_address(client_ip).is_loopback
    except ValueError:
        return client_ip in {'localhost'}

def external_agent_json_response(payload, status_code=200):
    response = jsonify(payload)
    response.status_code = status_code
    return add_common_headers(response)

def get_external_agent_tls_ca_cert_path():
    if HTTPS_ENABLED and not (CLI_ARGS.certfile or CLI_ARGS.keyfile) and LOCAL_CA_CERT_PATH.is_file():
        return str(LOCAL_CA_CERT_PATH)
    return None

def get_external_agent_cli_tls_args():
    ca_cert_path = get_external_agent_tls_ca_cert_path()
    if ca_cert_path:
        return ['--ca-file', ca_cert_path]
    return []

def is_loopback_url_host(host):
    if not host:
        return False
    if host == 'localhost':
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False

def build_external_agent_loopback_base_url(base_url):
    base_url = base_url.rstrip('/')
    try:
        parsed = urllib.parse.urlsplit(base_url)
        if is_loopback_url_host(parsed.hostname):
            return base_url
        netloc = '127.0.0.1'
        if parsed.port is not None:
            netloc = f'{netloc}:{parsed.port}'
        return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path.rstrip('/'), '', ''))
    except ValueError:
        return base_url

def get_external_agent_local_base_url():
    scheme = 'https' if HTTPS_ENABLED else 'http'
    return f'{scheme}://127.0.0.1:{DEFAULT_PORT}'

def build_external_agent_cli_command(base_url, token, terminal_id, op='send', text='pwd\n',
                                     extra_args=None, runtime=None):
    args = [
        'tools/.venv_wsl/bin/python',
        'scripts/agent_cli.py',
        '--url',
        base_url,
        '--token',
        token,
        '--terminal',
        terminal_id,
    ]
    if runtime:
        args = [runtime['python_path'], str(runtime['root'] / args[1]),
                '--handoff', runtime['terminal_handoffs'][terminal_id]['handoff_path'],
                '--terminal', terminal_id]
    else:
        args.extend(get_external_agent_cli_tls_args())
    if op == 'send':
        args.extend(['send', '--text', text])
    elif op == 'send-wait':
        args.extend(['send-wait', '--text', text])
    else:
        args.append(op)
    if extra_args:
        args.extend(extra_args)
    return ' '.join(shlex.quote(arg) for arg in args)

def build_external_agent_repl_command(base_url, token, terminal_id, runtime=None):
    args = [
        'tools/.venv_wsl/bin/python',
        'scripts/agent_repl.py',
        '--url',
        base_url,
        '--token',
        token,
        '--terminal',
        terminal_id,
    ]
    if runtime:
        args = [runtime['python_path'], str(runtime['root'] / args[1]),
                '--handoff', runtime['terminal_handoffs'][terminal_id]['handoff_path'],
                '--terminal', terminal_id]
    else:
        args.extend(get_external_agent_cli_tls_args())
    return ' '.join(shlex.quote(arg) for arg in args)

def build_external_agent_shcmd_command(base_url, token, terminal_id, command='pwd', extra_args=None, runtime=None):
    args = [
        'tools/.venv_wsl/bin/python',
        'scripts/agent_shcmd.py',
        '--url',
        base_url,
        '--token',
        token,
        '--terminal',
        terminal_id,
    ]
    if runtime:
        args = [runtime['python_path'], str(runtime['root'] / args[1]),
                '--handoff', runtime['terminal_handoffs'][terminal_id]['handoff_path'],
                '--terminal', terminal_id]
    else:
        args.extend(get_external_agent_cli_tls_args())
    if extra_args:
        args.extend(extra_args)
    args.append(command)
    return ' '.join(shlex.quote(arg) for arg in args)

def build_external_agent_jsonl_command(base_url, token, terminal_id, runtime=None):
    args = [
        'tools/.venv_wsl/bin/python',
        'scripts/agent_jsonl.py',
        '--url',
        base_url,
        '--token',
        token,
        '--terminal',
        terminal_id,
    ]
    if runtime:
        args = [runtime['python_path'], str(runtime['root'] / args[1]),
                '--handoff', runtime['terminal_handoffs'][terminal_id]['handoff_path'],
                '--terminal', terminal_id]
    else:
        args.extend(get_external_agent_cli_tls_args())
    return ' '.join(shlex.quote(arg) for arg in args)

def build_external_agent_cli_commands(base_url, token, terminal_id, runtime=None):
    cli_command = partial(build_external_agent_cli_command, runtime=runtime)
    repl_command = partial(build_external_agent_repl_command, runtime=runtime)
    shcmd_command = partial(build_external_agent_shcmd_command, runtime=runtime)
    jsonl_command = partial(build_external_agent_jsonl_command, runtime=runtime)
    return {
        'hello': cli_command(base_url, token, terminal_id, op='hello'),
        'state': cli_command(base_url, token, terminal_id, op='state'),
        'heartbeat': cli_command(base_url, token, terminal_id, op='heartbeat'),
        'screen': cli_command(base_url, token, terminal_id, op='screen'),
        'screen_tail': cli_command(
            base_url,
            token,
            terminal_id,
            op='screen',
            extra_args=['--tail-lines', '12'],
        ),
        'screen_region': cli_command(
            base_url,
            token,
            terminal_id,
            op='screen',
            extra_args=['--region', '0:12'],
        ),
        'screen_wait': cli_command(
            base_url,
            token,
            terminal_id,
            op='screen',
            extra_args=['--wait-ms', '3000', '--quiet-ms', '500'],
        ),
        'render': cli_command(base_url, token, terminal_id, op='render'),
        'render_visible_xterm_png': cli_command(
            base_url,
            token,
            terminal_id,
            op='render',
            extra_args=['--mode', 'visible-xterm-png'],
        ),
        'render_mirror_screen': cli_command(
            base_url,
            token,
            terminal_id,
            op='render',
            extra_args=['--mode', 'mirror-screen'],
        ),
        'tail': cli_command(base_url, token, terminal_id, op='tail'),
        'tail_wait': cli_command(
            base_url,
            token,
            terminal_id,
            op='tail',
            extra_args=['--wait-ms', str(AGENT_EXTERNAL_TAIL_MAX_WAIT_MS)],
        ),
        'tail_plain': cli_command(
            base_url,
            token,
            terminal_id,
            op='tail',
            extra_args=['--strip-ansi'],
        ),
        'send_pwd': cli_command(base_url, token, terminal_id, op='send', text='pwd\n'),
        'send_submit': cli_command(
            base_url,
            token,
            terminal_id,
            op='send',
            text='codex prompt',
            extra_args=['--submit'],
        ),
        'send_wait_pwd': cli_command(base_url, token, terminal_id, op='send-wait', text='pwd\n'),
        'send_wait_plain_pwd': cli_command(
            base_url,
            token,
            terminal_id,
            op='send-wait',
            text='pwd\n',
            extra_args=['--strip-ansi'],
        ),
        'repl': repl_command(base_url, token, terminal_id),
        'shcmd_pwd': shcmd_command(base_url, token, terminal_id),
        'shcmd_json_pwd': shcmd_command(
            base_url,
            token,
            terminal_id,
            extra_args=['--json'],
        ),
        'jsonl': jsonl_command(base_url, token, terminal_id),
    }

def build_external_agent_discovery_payload(
        base_url, token, terminal_id,
        idle_timeout_seconds=AGENT_EXTERNAL_ATTACH_TOKEN_IDLE_TIMEOUT_SECONDS, runtime=None):
    command_base_url = build_external_agent_loopback_base_url(base_url)
    transport = {
        'type': 'loopback_http_json',
        'command_endpoint': command_base_url.rstrip('/') + '/agent/external/command',
        'loopback_only': True,
        'tls_verify': True,
    }
    ca_cert_path = None if runtime else get_external_agent_tls_ca_cert_path()
    if ca_cert_path:
        transport['tls_ca_cert_path'] = ca_cert_path
    return {
        'handoff_schema': 'standterm_external_agent_handoff',
        'schema_version': 1,
        'protocol_version': EXTERNAL_AGENT_PROTOCOL_VERSION,
        'transport': transport,
        'capabilities': list(EXTERNAL_AGENT_CAPABILITIES),
        'render_policy': {
            'default_mode': AGENT_RENDER_DEFAULT_MODE,
            'effective_auto_mode': AGENT_RENDER_EFFECTIVE_AUTO_MODE,
            'supported_modes': [
                AGENT_RENDER_MODE_AUTO,
                AGENT_RENDER_MODE_VISIBLE_XTERM_PNG,
                AGENT_RENDER_MODE_MIRROR_SCREEN,
            ],
            AGENT_RENDER_MODE_VISIBLE_XTERM_PNG: {
                'render_type': 'xterm_viewport',
                'mime_type': 'image/png',
                'requires_browser_viewer': True,
                'save_supported': True,
            },
            AGENT_RENDER_MODE_MIRROR_SCREEN: {
                'render_type': 'terminal_screen',
                'data_format': 'terminal_screen',
                'uses_terminal_mirror': True,
                'save_supported': False,
            },
        },
        'operations': {
            'hello': {'op': 'hello'},
            'state': {'op': 'state'},
            'heartbeat': {'op': 'heartbeat'},
            'screen': {'op': 'screen'},
            'screen_tail': {'op': 'screen', 'tail_lines': 12},
            'screen_region': {'op': 'screen', 'region': {'top': 0, 'bottom': 12}},
            'screen_wait': {'op': 'screen', 'wait_ms': 3000, 'quiet_ms': 500},
            'wait_output': {
                'op': 'wait',
                'condition': 'output',
                'since_output_seq': 0,
                'wait_ms': AGENT_EXTERNAL_TAIL_MAX_WAIT_MS,
            },
            'wait_quiet': {'op': 'wait', 'condition': 'quiet', 'wait_ms': 3000, 'quiet_ms': 500},
            'sequence': {
                'op': 'sequence',
                'steps': [
                    {'op': 'send', 'kind': 'text', 'text': 'pwd\n'},
                    {
                        'op': 'wait',
                        'condition': 'output',
                        'since_output_seq': 0,
                        'wait_ms': AGENT_EXTERNAL_TAIL_MAX_WAIT_MS,
                    },
                ],
            },
            'render': {
                'op': 'render',
                'render_mode': AGENT_RENDER_DEFAULT_MODE,
                'wait_ms': AGENT_VIEWPORT_RENDER_WAIT_MS,
            },
            'render_visible_xterm_png': {
                'op': 'render',
                'render_mode': AGENT_RENDER_MODE_VISIBLE_XTERM_PNG,
                'wait_ms': AGENT_VIEWPORT_RENDER_WAIT_MS,
            },
            'render_mirror_screen': {
                'op': 'render',
                'render_mode': AGENT_RENDER_MODE_MIRROR_SCREEN,
            },
            'tail': {
                'op': 'tail',
                'since_output_seq': 0,
                'limit': AGENT_EXTERNAL_TAIL_MAX_EVENTS,
                'wait_ms': AGENT_EXTERNAL_TAIL_MAX_WAIT_MS,
            },
            'tail_plain': {
                'op': 'tail',
                'since_output_seq': 0,
                'limit': AGENT_EXTERNAL_TAIL_MAX_EVENTS,
                'wait_ms': AGENT_EXTERNAL_TAIL_MAX_WAIT_MS,
                'strip_ansi': True,
            },
            'send': {'op': 'send', 'kind': 'text', 'text': 'pwd\n'},
            'send_keys': {'op': 'send', 'kind': 'keys', 'keys': ['Down', 'Enter']},
            'send_submit': {'op': 'send', 'kind': 'text', 'text': 'codex prompt', 'submit_after': True},
            'send_capture': {
                'op': 'send',
                'kind': 'text',
                'text': 'pwd\n',
                'capture': True,
                'wait_ms': AGENT_EXTERNAL_SEND_CAPTURE_DEFAULT_WAIT_MS,
                'settle_ms': AGENT_EXTERNAL_SEND_CAPTURE_DEFAULT_SETTLE_MS,
                'limit': AGENT_EXTERNAL_TAIL_MAX_EVENTS,
            },
            'send_wait': {
                'op': 'send-wait',
                'kind': 'text',
                'text': 'pwd\n',
                'capture': True,
                'wait_ms': AGENT_EXTERNAL_SEND_CAPTURE_DEFAULT_WAIT_MS,
                'settle_ms': AGENT_EXTERNAL_SEND_CAPTURE_DEFAULT_SETTLE_MS,
                'limit': AGENT_EXTERNAL_TAIL_MAX_EVENTS,
            },
            'send_wait_plain': {
                'op': 'send-wait',
                'kind': 'text',
                'text': 'pwd\n',
                'capture': True,
                'wait_ms': AGENT_EXTERNAL_SEND_CAPTURE_DEFAULT_WAIT_MS,
                'settle_ms': AGENT_EXTERNAL_SEND_CAPTURE_DEFAULT_SETTLE_MS,
                'limit': AGENT_EXTERNAL_TAIL_MAX_EVENTS,
                'strip_ansi': True,
            },
            'revoke': {'op': 'revoke'},
        },
        'cli_commands': build_external_agent_cli_commands(command_base_url, token, terminal_id, runtime=runtime),
        'monitoring_policy': build_external_agent_monitoring_policy_payload({
            'idle_timeout_seconds': idle_timeout_seconds,
        }),
        'security': {
            'token_prefix': 'agt_',
            'token_is_secret': True,
            'token_lifetime': 'session' if idle_timeout_seconds is None else 'idle_timeout',
            'idle_timeout_seconds': idle_timeout_seconds,
            'remote_use_requires_loopback_tunnel': True,
            'image_bytes_in_audit': False,
        },
    }

def build_external_agentinfo_recommended_commands(agentinfo_path=None, agentinfo_url=None, runtime=None):
    root = runtime['root'] if runtime else APP_DIR
    python_arg = sys.executable
    cli_arg = str(root / 'scripts' / 'agent_cli.py')
    shcmd_arg = str(root / 'scripts' / 'agent_shcmd.py')
    handoff_arg = str(EXTERNAL_AGENT_HANDOFF_PATH)
    agentinfo_arg = str(agentinfo_url or agentinfo_path or EXTERNAL_AGENT_INFO_PATH)
    tls_args = [] if runtime else get_external_agent_cli_tls_args()
    if runtime:
        python_arg = runtime['python_path']
        cli_arg = str(runtime['root'] / 'scripts/agent_cli.py')
        shcmd_arg = str(runtime['root'] / 'scripts/agent_shcmd.py')
        handoff_arg = str(runtime['root'] / 'handoff.json')
    quote = partial(quote_local_command, platform_name='linux' if runtime else sys.platform)
    return {
        'discover': quote([
            python_arg, cli_arg, '--agentinfo', agentinfo_arg, *tls_args, 'discover',
        ]),
        'hello_after_token_mint': quote([
            python_arg, cli_arg, '--handoff', handoff_arg, *tls_args, 'hello',
        ]),
        'render_after_token_mint': quote([
            python_arg, cli_arg, '--handoff', handoff_arg, *tls_args, 'render',
        ]),
        'shcmd_after_token_mint': quote([
            python_arg, shcmd_arg, '--handoff', handoff_arg, *tls_args, '--json', 'pwd',
        ]),
    }

def build_external_agentinfo_status_hints(states=None):
    now = time.time()
    with agent_lock:
        states = list(agent_states.values()) if states is None else states
        bridged_states = [
            state for state in states
            if get_bridge(state.session_token, state.terminal_id)
        ]
        visible_states = [
            state for state in bridged_states
            if is_external_agent_state_visible(state)
        ]
        return {
            'agent_attached': bool(states),
            'terminal_count': len(bridged_states),
            'external_agent_available': bool(visible_states),
            'modes': sorted({state.mode for state in states}),
            'paused': any(state.paused or state.mode == AGENT_MODE_PAUSED for state in states),
            'human_input_lease_active': any(
                is_agent_human_input_lease_active(state, now=now) for state in states
            ),
            'privacy_blocking': any(
                state.privacy_state in AGENT_CONTEXT_BLOCKING_PRIVACY_STATES for state in states
            ),
        }

def build_external_agentinfo_payload(base_url=None, agentinfo_path=None, runtime=None):
    command_base_url = build_external_agent_loopback_base_url(base_url or get_external_agent_local_base_url())
    agentinfo_url = command_base_url.rstrip('/') + '/agentinfo'
    command_endpoint = command_base_url.rstrip('/') + '/agent/external/command'
    root = runtime['root'] if runtime else APP_DIR
    if runtime:
        agentinfo_path = root / 'agentinfo.json'
    handoff_path = root / 'handoff.json' if runtime else EXTERNAL_AGENT_HANDOFF_PATH
    terminal_handoffs = runtime['terminal_handoffs'] if runtime else build_external_agent_terminal_handoff_index()
    skills = {}
    for name, directory in (
        ('standterm-external-agent', 'standterm-external-agent-skill'),
        ('standterm-file-transfer', 'standterm-file-transfer'),
        ('standterm-privileged-hitl', 'standterm-privileged-hitl'),
    ):
        skill_dir = root / 'docs' / 'examples' / directory
        paths = {
            'path': skill_dir / 'SKILL.md',
            'boot_prompt_path': skill_dir / 'boot_prompt.txt',
            'install_prompt_path': skill_dir / 'skill_prompt.txt',
        }
        skills[name] = {
            **{key: str(value) for key, value in paths.items()},
            'available': True if runtime else all(value.is_file() for value in paths.values()),
        }
    transport = {
        'type': 'loopback_http_json',
        'base_url': command_base_url,
        'agentinfo_url': agentinfo_url,
        'command_endpoint': command_endpoint,
        'loopback_only': True,
        'tls_verify': True,
    }
    ca_cert_path = None if runtime else get_external_agent_tls_ca_cert_path()
    if ca_cert_path:
        transport['tls_ca_cert_path'] = ca_cert_path
    payload = {
        'schema': 'standterm_agentinfo',
        'schema_version': 1,
        'instance_id': LAUNCHER_INSTANCE_ID,
        'protocol_version': EXTERNAL_AGENT_PROTOCOL_VERSION,
        'generated_at': time.time(),
        'base_url': command_base_url,
        'agentinfo_url': agentinfo_url,
        'command_endpoint': command_endpoint,
        'loopback_only': True,
        'launch_dir': str(root),
        'runtime_dir': str(root) if runtime else str(Path(agentinfo_path or EXTERNAL_AGENT_INFO_PATH).parent),
        'agentinfo_path': str(agentinfo_path or EXTERNAL_AGENT_INFO_PATH),
        'current_agentinfo_path': str(root / 'agentinfo.json') if runtime else (str(EXTERNAL_AGENT_CURRENT_INFO_PATH) if EXTERNAL_AGENT_CURRENT_INFO_PATH else None),
        'handoff_path': str(handoff_path),
        'handoff_exists': bool(terminal_handoffs) if runtime else handoff_path.is_file(),
        'handoff_contains_secret': True,
        'terminal_handoff_directory': str(root / 'handoffs') if runtime else str(get_external_agent_handoff_directory()),
        'terminal_handoffs': terminal_handoffs,
        'transport': transport,
        'python_path': runtime['python_path'] if runtime else sys.executable,
        'scripts': {
            'agent_cli': str(root / 'scripts' / 'agent_cli.py'),
            'agent_jsonl': str(root / 'scripts' / 'agent_jsonl.py'),
            'agent_repl': str(root / 'scripts' / 'agent_repl.py'),
            'agent_scp': str(root / 'scripts' / 'agent_scp.py'),
            'agent_shcmd': str(root / 'scripts' / 'agent_shcmd.py'),
            'agent_type': str(root / 'scripts' / 'agent_type.py'),
            'agent_rsfile': str(root / 'scripts' / 'agent_rsfile.py'),
            'agent_mcp': str(root / 'scripts' / 'agent_mcp.py'),
        },
        'skill': skills['standterm-external-agent'],
        'skills': skills,
        'capabilities': list(EXTERNAL_AGENT_CAPABILITIES),
        'recommended_commands': build_external_agentinfo_recommended_commands(
            agentinfo_path=agentinfo_path,
            agentinfo_url=agentinfo_url,
            runtime=runtime,
        ),
        'status_hints': build_external_agentinfo_status_hints(runtime['states'] if runtime else None),
        'monitoring_policy': build_external_agent_monitoring_policy_payload(),
        'security': {
            'tokenless': True,
            'contains_secret': False,
            'handoff_contains_secret': True,
            'terminal_handoff_files_contain_secrets': True,
            'terminal_display_included': False,
            'token_bearing_commands_included': False,
        },
    }
    if ca_cert_path:
        payload['tls_ca_cert_path'] = ca_cert_path
    return payload

def ensure_private_agent_directory(path):
    path = Path(path)
    if path.is_symlink():
        raise OSError(f'refusing symlinked External Agent runtime directory: {path}')
    path.mkdir(parents=True, exist_ok=True)
    if not sys.platform.startswith('win'):
        os.chmod(path, 0o700)
    return path

def write_json_file_atomic(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f'.{path.name}.{secrets.token_urlsafe(8)}.tmp')
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(json.dumps(payload, indent=2, sort_keys=True) + '\n')
        tmp_path.replace(path)
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise

def write_external_agentinfo_files(base_url=None):
    payload = build_external_agentinfo_payload(base_url=base_url, agentinfo_path=EXTERNAL_AGENT_INFO_PATH)
    written = []
    try:
        ensure_private_agent_directory(EXTERNAL_AGENT_INFO_PATH.parent)
        write_json_file_atomic(EXTERNAL_AGENT_INFO_PATH, payload)
        written.append(str(EXTERNAL_AGENT_INFO_PATH))
    except OSError as exc:
        log_message(f"[!] Failed to write External Agent Info {EXTERNAL_AGENT_INFO_PATH}: {exc}", file=sys.stderr)
    if EXTERNAL_AGENT_CURRENT_INFO_PATH:
        try:
            ensure_private_agent_directory(EXTERNAL_AGENT_CURRENT_INFO_PATH.parent)
            current_payload = dict(payload)
            current_payload['agentinfo_path'] = str(EXTERNAL_AGENT_INFO_PATH)
            current_payload['current_agentinfo_path'] = str(EXTERNAL_AGENT_CURRENT_INFO_PATH)
            write_json_file_atomic(EXTERNAL_AGENT_CURRENT_INFO_PATH, current_payload)
            written.append(str(EXTERNAL_AGENT_CURRENT_INFO_PATH))
        except OSError as exc:
            log_message(f"[!] Failed to write External Agent Info pointer {EXTERNAL_AGENT_CURRENT_INFO_PATH}: {exc}", file=sys.stderr)
    return written

def get_external_agent_handoff_directory():
    return EXTERNAL_AGENT_HANDOFF_PATH.parent / 'standterm_external_agent_handoffs'

def get_external_agent_terminal_handoff_path(terminal_id):
    digest = hashlib.sha256(terminal_id.encode('utf-8')).hexdigest()[:24]
    return get_external_agent_handoff_directory() / f'terminal-{digest}.json'

def ensure_external_agent_handoff_directory():
    handoff_dir = get_external_agent_handoff_directory()
    instance_dir = handoff_dir.parent
    if instance_dir.is_symlink() or handoff_dir.is_symlink():
        raise OSError(f'refusing symlinked External Agent handoff directory: {handoff_dir}')
    ensure_private_agent_directory(instance_dir)
    ensure_private_agent_directory(handoff_dir)
    return handoff_dir

def read_external_agent_handoff_file(handoff_path):
    try:
        payload = json.loads(handoff_path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None

def remove_external_agent_handoff_file_if_matching(handoff_path, token_hash):
    payload = read_external_agent_handoff_file(handoff_path)
    token = payload.get('token') if payload else None
    if not isinstance(token, str) or hash_external_agent_token(token) != token_hash:
        return False
    try:
        handoff_path.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        log_message(f"[!] Failed to remove External Agent handoff {handoff_path}: {exc}", file=sys.stderr)
        return False

def remove_external_agent_handoff_for_record(record):
    if not isinstance(record, dict):
        return []
    terminal_id = record.get('terminal_id')
    token_hash = record.get('token_hash')
    if not is_valid_terminal_id(terminal_id) or not isinstance(token_hash, str):
        return []
    removed = []
    for handoff_path in (
        get_external_agent_terminal_handoff_path(terminal_id),
        EXTERNAL_AGENT_HANDOFF_PATH,
    ):
        if remove_external_agent_handoff_file_if_matching(handoff_path, token_hash):
            removed.append(str(handoff_path))
    return removed

def build_external_agent_terminal_handoff_index():
    handoff_dir = get_external_agent_handoff_directory()
    if handoff_dir.parent.is_symlink() or handoff_dir.is_symlink() or not handoff_dir.is_dir():
        return {}
    active = {}
    with external_agent_lock:
        for handoff_path in handoff_dir.glob('terminal-*.json'):
            payload = read_external_agent_handoff_file(handoff_path)
            terminal_id = payload.get('terminal_id') if payload else None
            token = payload.get('token') if payload else None
            if not is_valid_terminal_id(terminal_id) or not isinstance(token, str):
                continue
            record, error_code = external_agent_attach_store.validate(
                token,
                terminal_id=terminal_id,
                renew=False,
            )
            if error_code:
                token_hash = hash_external_agent_token(token)
                remove_external_agent_handoff_file_if_matching(
                    handoff_path,
                    token_hash,
                )
                remove_external_agent_handoff_file_if_matching(
                    EXTERNAL_AGENT_HANDOFF_PATH,
                    token_hash,
                )
                continue
            active[terminal_id] = {
                'terminal_id': terminal_id,
                'handoff_path': str(handoff_path),
                'expires_at': record.get('expires_at'),
            }
    return active

def write_external_agent_handoff(payload):
    terminal_id = payload.get('terminal_id') if isinstance(payload, dict) else None
    if not is_valid_terminal_id(terminal_id):
        raise ValueError('external agent handoff requires a valid terminal_id')
    ensure_external_agent_handoff_directory()
    handoff_path = EXTERNAL_AGENT_HANDOFF_PATH
    terminal_handoff_path = get_external_agent_terminal_handoff_path(terminal_id)
    payload['handoff_path'] = str(handoff_path)
    payload['terminal_handoff_path'] = str(terminal_handoff_path)
    write_external_agent_handoff_file(terminal_handoff_path, payload)
    write_external_agent_handoff_file(handoff_path, payload)
    return str(handoff_path)

def write_external_agent_handoff_file(handoff_path, payload):
    write_json_file_atomic(handoff_path, payload)

def cleanup_external_agent_handoff_artifacts():
    handoff_dir = get_external_agent_handoff_directory()
    if handoff_dir.parent.is_symlink() or handoff_dir.is_symlink():
        log_message(f"[!] Refusing to clean symlinked External Agent handoff directory {handoff_dir}", file=sys.stderr)
        return
    if not handoff_dir.is_dir():
        return
    for handoff_path in handoff_dir.glob('terminal-*.json'):
        payload = read_external_agent_handoff_file(handoff_path)
        token = payload.get('token') if payload else None
        token_hash = hash_external_agent_token(token) if isinstance(token, str) else None
        try:
            handoff_path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            log_message(f"[!] Failed to remove stale External Agent handoff {handoff_path}: {exc}", file=sys.stderr)
        if token_hash:
            remove_external_agent_handoff_file_if_matching(EXTERNAL_AGENT_HANDOFF_PATH, token_hash)
    try:
        handoff_dir.rmdir()
    except OSError:
        pass

def unlink_external_agent_artifact(path):
    if not path:
        return False
    try:
        Path(path).unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        log_message(f"[!] Failed to remove External Agent artifact {path}: {exc}", file=sys.stderr)
        return False

def cleanup_external_agent_runtime_artifacts():
    cleanup_external_agent_handoff_artifacts()

    current_payload = (
        read_external_agent_handoff_file(EXTERNAL_AGENT_CURRENT_INFO_PATH)
        if EXTERNAL_AGENT_CURRENT_INFO_PATH
        else None
    )
    if current_payload and current_payload.get('agentinfo_path') == str(EXTERNAL_AGENT_INFO_PATH):
        unlink_external_agent_artifact(EXTERNAL_AGENT_CURRENT_INFO_PATH)

    unlink_external_agent_artifact(EXTERNAL_AGENT_HANDOFF_PATH)
    unlink_external_agent_artifact(EXTERNAL_AGENT_INFO_PATH)

    candidate_dirs = {
        get_external_agent_handoff_directory(),
        EXTERNAL_AGENT_HANDOFF_PATH.parent,
        EXTERNAL_AGENT_INFO_PATH.parent,
        EXTERNAL_AGENT_RUNTIME_ROOT,
    }
    for directory in sorted(candidate_dirs, key=lambda item: len(Path(item).parts), reverse=True):
        try:
            Path(directory).rmdir()
        except OSError:
            pass

def build_external_agent_token_payload(token, record, terminal_id, base_url, runtime=None):
    command_base_url = build_external_agent_loopback_base_url(base_url)
    discovery = build_external_agent_discovery_payload(
        command_base_url,
        token,
        terminal_id,
        idle_timeout_seconds=record.get('idle_timeout_seconds'),
        runtime=runtime,
    )
    cli_command = discovery['cli_commands']['send_pwd']
    payload = {
        'status': 'ok',
        'token': token,
        'terminal_id': terminal_id,
        'external_agent_id': record.get('external_agent_id'),
        'expires_at': record.get('expires_at'),
        'external_agent_token': build_external_agent_token_state_payload(record),
        'url': command_base_url,
        'browser_url': base_url,
        'cli_command': cli_command,
    }
    payload.update(discovery)
    if runtime:
        payload['handoff_path'] = runtime['terminal_handoffs'][terminal_id]['handoff_path']
        payload['terminal_handoff_path'] = payload['handoff_path']
    else:
        write_external_agent_handoff(payload)
    return payload

def quote_local_command(args, platform_name=None):
    platform_name = sys.platform if platform_name is None else platform_name
    if platform_name.startswith('win'):
        return subprocess.list2cmdline(args)
    return ' '.join(shlex.quote(arg) for arg in args)

def build_external_agent_startup_lines():
    python_arg = sys.executable
    cli_arg = str(APP_DIR / 'scripts' / 'agent_cli.py')
    handoff_arg = str(EXTERNAL_AGENT_HANDOFF_PATH)
    loopback_url = build_external_agent_loopback_base_url(get_external_agent_local_base_url())
    agentinfo_url = loopback_url.rstrip('/') + '/agentinfo'
    discover_command = quote_local_command([
        python_arg, cli_arg, '--agentinfo', agentinfo_url,
        *get_external_agent_cli_tls_args(), 'discover',
    ])
    hello_command = quote_local_command([
        python_arg, cli_arg, '--handoff', handoff_arg, '--url', loopback_url,
        *get_external_agent_cli_tls_args(), 'hello',
    ])
    heartbeat_command = quote_local_command([
        python_arg, cli_arg, '--handoff', handoff_arg, '--url', loopback_url,
        *get_external_agent_cli_tls_args(), 'heartbeat',
    ])
    render_command = quote_local_command([
        python_arg, cli_arg, '--handoff', handoff_arg, '--url', loopback_url,
        *get_external_agent_cli_tls_args(), 'render',
    ])
    return [
        f"External Agent Info: {EXTERNAL_AGENT_INFO_PATH}",
        f"External Agent Info URL: {agentinfo_url}",
        f"External Agent Info Current: {EXTERNAL_AGENT_CURRENT_INFO_PATH}" if EXTERNAL_AGENT_CURRENT_INFO_PATH else "External Agent Info Current: disabled",
        f"External Agent CLI discover: {discover_command}",
        f"External Agent Handoff: {EXTERNAL_AGENT_HANDOFF_PATH}",
        f"External Agent Terminal Handoffs: {get_external_agent_handoff_directory()}",
        "External Agent Handoff is created or refreshed after browser Agent attach and external token mint.",
        f"External Agent CLI hello: {hello_command}",
        f"External Agent CLI heartbeat: {heartbeat_command}",
        f"External Agent CLI render: {render_command}",
        "External Agent multi-terminal use: pass --agentinfo with explicit --terminal for local handoffs, or explicit --url, --token, and --terminal; the top-level handoff stores the latest minted token.",
    ]

def find_external_agent_dev_state(terminal_id):
    with agent_lock:
        matches = [
            state for state in agent_states.values()
            if state.terminal_id == terminal_id
            and get_bridge(state.session_token, state.terminal_id)
            and is_external_agent_state_visible(state)
        ]
        return matches[-1] if matches else None

def build_agent_tunnel_info(tunnel, include_pending=False):
    runtime = dict(tunnel.runtime)
    handoffs = {}
    states = []
    with agent_lock:
        for terminal_id, grant in list(tunnel.grants.items()):
            if not include_pending and not grant.get('published'):
                continue
            record = grant['record']
            if validate_external_agent_record(record):
                continue
            state, error_code = get_external_agent_authorized_state(record)
            if error_code:
                continue
            with external_agent_lock:
                stored = external_agent_attach_store._tokens[record['token_hash']]
                expires_at = stored.get('expires_at')
            states.append(state)
            handoffs[terminal_id] = {
                'terminal_id': terminal_id,
                'handoff_path': str(runtime['root'] / grant['path']),
                'expires_at': expires_at,
            }
    runtime.update(terminal_handoffs=handoffs, states=states)
    return build_external_agentinfo_payload(base_url=runtime['base_url'], runtime=runtime)


def revoke_agent_tunnel_grants(tunnel, terminal_ids=None):
    with agent_lock:
        for terminal_id in list(tunnel.grants):
            if terminal_ids is not None and terminal_id not in terminal_ids:
                continue
            grant = tunnel.grants.pop(terminal_id)
            record = grant['record']
            with external_agent_lock:
                stored = external_agent_attach_store._tokens.get(record['token_hash'])
                if stored:
                    stored['revoked'] = True
                    stored['revoked_at'] = time.time()
            state = get_agent_state(record['session_token'], terminal_id, record['sid'])
            if state:
                record_external_agent_revoked(state, record)
    if terminal_ids is None:
        agent_tunnels.pop(tunnel.id, None)
        socketio.emit('agent_tunnel_state', {
            'terminal_id': tunnel.bridge.terminal_id, 'carrier_id': tunnel.id, 'status': 'stopped',
        }, room=tunnel.sid)


def agent_tunnel_panel_targets(tunnel):
    with agent_lock:
        return [{
            'terminal_id': state.terminal_id, 'agent_binding_id': state.agent_binding_id,
        } for state in agent_states.values()
            if state.session_token == tunnel.bridge.owner_session and state.sid == tunnel.sid
            and is_external_agent_state_visible(state)
            and get_bridge(state.session_token, state.terminal_id)
            and is_terminal_bridge_allowed_for_sid(
                get_bridge(state.session_token, state.terminal_id), tunnel.sid)]


def schedule_agent_tunnel_enrollment(state, renew=True):
    session_token, sid = state.session_token, state.sid
    terminal_id, binding_id = state.terminal_id, state.agent_binding_id

    def grant_version(tunnel):
        grant = tunnel.grants.get(terminal_id)
        if not grant:
            return None
        with external_agent_lock:
            stored = external_agent_attach_store._tokens.get(grant['record']['token_hash'], {})
            return grant['record']['token_hash'], stored.get('revoked_at')

    def enroll(tunnel, expected_grant):
        # Wait for initial provisioning too; new Enable events must not be lost.
        with tunnel.bridge.agent_tunnel_setup_lock, tunnel.setup_lock:
            if not tunnel.active or not tunnel.ready:
                return
            selected = [target for target in agent_tunnel_panel_targets(tunnel)
                        if target['terminal_id'] == terminal_id and target['agent_binding_id'] == binding_id]
            if not selected:
                return
            try:
                update_agent_tunnel_targets(
                    tunnel, selected, replace=False, renew=renew,
                    expected_grant=(grant_version, expected_grant),
                )
            except Exception:
                with agent_lock:
                    current = get_agent_state(session_token, terminal_id, sid)
                    if (not is_external_agent_state_visible(current)
                            or current.agent_binding_id != binding_id):
                        return
                    grant = tunnel.grants.get(terminal_id)
                    revoke_agent_tunnel_grants(tunnel, {terminal_id})
                    if grant and tunnel.active:
                        tunnel.grants[terminal_id] = grant
                if tunnel.active:
                    socketio.emit('agent_tunnel_state', {
                        'terminal_id': tunnel.bridge.terminal_id, 'carrier_id': tunnel.id,
                        'status': 'sync_failed',
                        'message': 'Could not update Agent access. Start / Renew Access to retry.',
                    }, room=tunnel.sid)

    for tunnel in list(agent_tunnels.values()):
        if tunnel.bridge.owner_session == session_token and tunnel.sid == sid and not tunnel._closed.is_set():
            with agent_lock:
                expected_grant = grant_version(tunnel)
            socketio.start_background_task(enroll, tunnel, expected_grant)


def update_agent_tunnel_targets(tunnel, targets, replace=True, renew=True, expected_grant=None):
    if not isinstance(targets, list):
        raise ValueError('Invalid Agent Panel authorization.')
    with agent_lock:
        if expected_grant and expected_grant[0](tunnel) != expected_grant[1]:
            return
        selected = {}
        for target in targets:
            terminal_id = validate_terminal_id_payload(target)
            if not terminal_id or terminal_id in selected:
                raise ValueError('Invalid or duplicate terminal authorization.')
            state = get_agent_state(tunnel.bridge.owner_session, terminal_id, tunnel.sid)
            if (not state or not is_external_agent_state_visible(state)
                    or not get_bridge(tunnel.bridge.owner_session, terminal_id)
                    or not is_terminal_bridge_allowed_for_sid(
                        get_bridge(tunnel.bridge.owner_session, terminal_id), tunnel.sid)
                    or target.get('agent_binding_id') != state.agent_binding_id):
                raise ValueError('Terminal authorization changed during setup.')
            selected[terminal_id] = state
        if not tunnel.active or not tunnel.transport.is_active():
            raise ValueError('SSH tunnel is disconnected.')
        removed = set(tunnel.grants) - set(selected) if replace else set()
        old_paths = [tunnel.grants[terminal_id]['path'] for terminal_id in removed]
        revoke_agent_tunnel_grants(tunnel, removed)
        publishing = {}
        for terminal_id, state in selected.items():
            grant = tunnel.grants.get(terminal_id)
            if grant and (validate_external_agent_record(grant['record'])
                          or get_external_agent_authorized_state(grant['record'])[1]):
                if not renew:
                    continue
                revoke_agent_tunnel_grants(tunnel, {terminal_id})
                grant = None
            if not grant:
                token, record, error_code = mint_external_agent_attach_token(
                    state.session_token, terminal_id, tunnel.sid, carrier_id=tunnel.id,
                )
                if error_code:
                    raise ValueError('Cannot authorize the selected terminal: ' + error_code)
                tunnel.grants[terminal_id] = {
                    'token': token, 'record': record,
                    'published': False,
                    'path': 'handoffs/terminal-' + hashlib.sha256(terminal_id.encode()).hexdigest()[:24] + '.json',
                }
            publishing[terminal_id] = tunnel.grants[terminal_id]
    for path in old_paths:
        tunnel.remove_file(path)
    info = build_agent_tunnel_info(tunnel, include_pending=True)
    runtime = {**tunnel.runtime, 'terminal_handoffs': info['terminal_handoffs']}
    for terminal_id, grant in publishing.items():
        if terminal_id not in runtime['terminal_handoffs']:
            raise ValueError('Terminal authorization changed during setup.')
        payload = build_external_agent_token_payload(
            grant['token'], grant['record'], terminal_id, runtime['base_url'], runtime=runtime,
        )
        tunnel.write_json(grant['path'], payload)
        tunnel.write_json('handoff.json', payload)
    tunnel.write_json('agentinfo.json', info)
    with agent_lock:
        if not tunnel.active or not tunnel.transport.is_active():
            raise ValueError('SSH tunnel disconnected during setup.')
        for terminal_id, grant in publishing.items():
            if (tunnel.grants.get(terminal_id) is not grant
                    or validate_external_agent_record(grant['record'])
                    or get_external_agent_authorized_state(grant['record'])[1]):
                raise ValueError('Terminal authorization changed during setup.')
        for grant in publishing.values():
            grant['published'] = True
        tunnel.ready = True


def build_agent_connect_info(info, terminal_ids, runtime_label='Core host environment'):
    return '\n'.join([
        'StandTerm Agent Connection Prompt',
        'Run the agent in: ' + runtime_label + '. The loopback URL and paths below belong to that environment.',
        'Fetch AgentInfoURL below and read the reported skill. Run discover, then hello for each intended tab and report the result.',
        'If hello returns operator_notes, follow them for that tab. The operator wrote them; they grant no extra permission.',
        'Verify instance_id before proceeding. Do not run terminal input until the user specifies a task.',
        'AgentInfoURL: ' + info['agentinfo_url'],
        'Instance ID: ' + info['instance_id'],
        'Python: ' + info['python_path'],
        'Skill: ' + info['skill']['path'],
        'Discover: ' + info['recommended_commands']['discover'],
        'Authorized tabs: ' + (', '.join(terminal_ids) or 'none; authorize the intended tabs first'),
        'Use --agentinfo with an explicit --terminal for each authorized tab. Never expose handoff tokens.',
    ])


def build_agent_connection_activity(records):
    terminals = {}
    with agent_lock:
        for record in records:
            with external_agent_lock:
                current, error_code = external_agent_attach_store.validate_hash(record['token_hash'])
            if error_code:
                continue
            state, error_code = get_external_agent_authorized_state(current)
            if error_code:
                continue
            terminal_id = current['terminal_id']
            last_request_at = current.get('last_request_at')
            previous = terminals.get(terminal_id, {}).get('last_request_at')
            terminals[terminal_id] = {
                'terminal_id': terminal_id,
                'mode': state.mode,
                'last_request_at': max(previous or 0, last_request_at or 0) or None,
            }
    return list(terminals.values())


@socketio.on('agent_connect_info')
def on_agent_connect_info():
    session_token = socket_session_tokens.get(request.sid)
    if not session_token or not (
            is_local_client_ip(socket_client_ips.get(request.sid, 'unknown'))
            or socket_browser_authorized.get(request.sid, False)):
        return {'status': 'failed', 'message': 'Agent connection info requires a local or authorized browser.'}
    info = build_external_agentinfo_payload()
    with external_agent_lock:
        records = [dict(record) for record in external_agent_attach_store._tokens.values()
                   if record['session_token'] == session_token and record['sid'] == request.sid
                   and not record.get('carrier_id')]
    activity = build_agent_connection_activity(records)
    return {
        'status': 'ok', 'agentinfo_url': info['agentinfo_url'],
        'connect_info': build_agent_connect_info(info, [entry['terminal_id'] for entry in activity]),
        'terminals': activity,
    }


def agent_tunnel_status(tunnel):
    if not tunnel or not tunnel.ready or not tunnel.active:
        return {
            'status': 'stopped', 'terminal_ids': [],
            'cleanup_pending': bool(tunnel and (tunnel._forward_pending.is_set() or not tunnel._cleanup_done.is_set())),
        }
    info = build_agent_tunnel_info(tunnel)
    endpoint = tunnel.bridge.sftp_endpoint() or {}
    ssh_context = {'ssh_tab': tunnel.bridge.terminal_id}
    ssh_context.update({key: endpoint[key] for key in ('host', 'port', 'user') if key in endpoint})
    return {
        'status': 'ready',
        'carrier_id': tunnel.id,
        'agentinfo_url': info['agentinfo_url'],
        'verified_at': tunnel.verified_at,
        'ssh_context': ssh_context,
        'terminals': build_agent_connection_activity([
            grant['record'] for terminal_id, grant in list(tunnel.grants.items())
            if terminal_id in info['terminal_handoffs']
        ]),
        'terminal_ids': list(info['terminal_handoffs']),
        'connect_info': build_agent_connect_info(
            info, list(info['terminal_handoffs']), runtime_label='SSH host ' + json.dumps(ssh_context)),
    }


def user_ssh_tunnel_authorized(record):
    bridge = record['bridge']
    return (socket_session_tokens.get(record['sid']) == record['session_token']
            and get_bridge(record['session_token'], record['terminal_id']) is bridge
            and not bridge.closing and bridge.ssh is not None
            and bridge.ssh.get_transport() is record['transport']
            and is_terminal_bridge_allowed_for_sid(bridge, record['sid']))


def emit_user_ssh_tunnel(record):
    if not user_ssh_tunnel_authorized(record):
        return
    with user_ssh_tunnels_lock:
        if user_ssh_tunnels.get(record['tunnel'].id) is not record:
            return
    socketio.emit('ssh_tunnel_state', {
        'terminal_id': record['terminal_id'], 'connection_id': record['tunnel'].forwarding.id,
        'tunnel': record['tunnel'].snapshot(),
    }, room=record['sid'])


@socketio.on('ssh_tunnel')
def on_user_ssh_tunnel(data):
    # This adapter requires browser-session authentication. Do not register it
    # in the external-agent command table without a separate authorization flow.
    session_token = socket_session_tokens.get(request.sid)
    terminal_id = validate_terminal_id_payload(data)
    if not session_token or not terminal_id:
        return {'status': 'failed', 'message': 'Invalid SSH terminal.'}
    bridge = get_allowed_bridge(session_token, terminal_id, request.sid)
    transport = bridge.ssh.get_transport() if isinstance(bridge, SSHBridge) and bridge.ssh else None
    if not transport or not transport.is_authenticated() or bridge.closing:
        return {'status': 'failed', 'message': 'Tunnels require a connected SSH terminal.'}
    operation = data.get('operation')
    if operation == 'status':
        with user_ssh_tunnels_lock:
            records = [record for record in user_ssh_tunnels.values()
                       if record['bridge'] is bridge and record['sid'] == request.sid and record['transport'] is transport]
        return {'status': 'ok', 'terminal_id': terminal_id,
                'tunnels': [record['tunnel'].snapshot() for record in records],
                'connection_id': UserTunnel.connection_id(transport),
                'ssh_endpoint': bridge.sftp_endpoint()}
    if operation == 'stop':
        tunnel_id = data.get('tunnel_id')
        if not isinstance(tunnel_id, str) or len(tunnel_id) > 128:
            return {'status': 'failed', 'message': 'Invalid tunnel.'}
        with user_ssh_tunnels_lock:
            record = user_ssh_tunnels.get(tunnel_id)
            if not record or record['bridge'] is not bridge or record['sid'] != request.sid or record['transport'] is not transport:
                return {'status': 'failed', 'message': 'This tunnel is unavailable to this viewer.'}
        record['tunnel'].stop()
        return {'status': 'ok', 'tunnel': record['tunnel'].snapshot()}
    if operation != 'start':
        return {'status': 'failed', 'message': 'Invalid tunnel operation.'}
    try:
        spec = parse_tunnel_spec(data.get('spec'))
    except ValueError as exc:
        return {'status': 'failed', 'message': str(exc)}
    record = {'session_token': session_token, 'sid': request.sid, 'terminal_id': terminal_id,
              'bridge': bridge, 'transport': transport}
    tunnel = UserTunnel(transport, spec, authorized=lambda: user_ssh_tunnel_authorized(record),
                        changed=lambda: emit_user_ssh_tunnel(record))
    record['tunnel'] = tunnel
    with user_ssh_tunnels_lock:
        if not user_ssh_tunnel_authorized(record):
            return {'status': 'failed', 'message': 'The SSH connection or viewer changed during setup.'}
        active = [item for item in user_ssh_tunnels.values() if not item['tunnel'].closed.is_set()]
        if len(active) >= USER_TUNNEL_MAX_RECORDS or sum(item['bridge'] is bridge for item in active) >= USER_TUNNEL_MAX_ACTIVE:
            return {'status': 'failed', 'message': 'The active tunnel limit was reached. Stop an unused tunnel first.'}
        finished = sorted((item for item in user_ssh_tunnels.values() if item['tunnel'].closed.is_set()),
                          key=lambda item: item['tunnel'].created_at)
        while len(user_ssh_tunnels) >= USER_TUNNEL_MAX_RECORDS and finished:
            user_ssh_tunnels.pop(finished.pop(0)['tunnel'].id, None)
        # Reserve the pending owner before any network I/O or background work.
        user_ssh_tunnels[tunnel.id] = record
    try:
        socketio.start_background_task(tunnel.start)
    except Exception:
        tunnel.setup_done.set()
        tunnel.stop('The tunnel worker could not be started.')
    return {'status': 'ok', 'tunnel': tunnel.snapshot()}


@socketio.on('agent_tunnel')
def on_agent_tunnel(data):
    session_token = socket_session_tokens.get(request.sid)
    terminal_id = validate_terminal_id_payload(data)
    if not session_token or not terminal_id:
        return {'status': 'failed', 'message': 'Invalid terminal.'}
    bridge = get_allowed_bridge(session_token, terminal_id, request.sid)
    if not isinstance(bridge, SSHBridge):
        return {'status': 'failed', 'message': 'Agent tunnel requires a connected SSH terminal.'}
    operation = data.get('operation')
    tunnel = getattr(bridge, 'agent_tunnel', None)
    if tunnel and tunnel.sid != request.sid and tunnel.active:
        return {'status': 'failed', 'message': 'This SSH tunnel belongs to another browser viewer.'}
    if operation == 'status':
        return agent_tunnel_status(tunnel)
    if operation == 'stop':
        if tunnel:
            tunnel.close()
        return agent_tunnel_status(tunnel)
    if operation not in {'apply', 'check'}:
        return {'status': 'failed', 'message': 'Invalid tunnel operation.'}
    if operation == 'check' and (not tunnel or not tunnel.ready):
        return agent_tunnel_status(tunnel)
    if tunnel and tunnel._closed.is_set() and (tunnel._forward_pending.is_set() or not tunnel._cleanup_done.is_set()):
        return {'status': 'failed', 'message': 'Previous tunnel cleanup is pending. Retry after it finishes; reconnect SSH if its server never replies.'}
    if not hasattr(bridge, 'agent_tunnel_setup_lock'):
        bridge.agent_tunnel_setup_lock = threading.Lock()
    if not bridge.agent_tunnel_setup_lock.acquire(blocking=False):
        return {'status': 'failed', 'message': 'Agent tunnel setup is already in progress.'}
    try:
        if operation == 'check':
            tunnel.check_connection()
            return agent_tunnel_status(tunnel)
        if not tunnel or not tunnel.active:
            tunnel = AgentTunnel(
                bridge, request.sid, APP_DIR, build_info=build_agent_tunnel_info,
                dispatch=process_external_agent_command, revoke=revoke_agent_tunnel_grants,
            )
            bridge.agent_tunnel = tunnel
            agent_tunnels[tunnel.id] = tunnel
            tunnel.start()
        with tunnel.setup_lock:
            update_agent_tunnel_targets(tunnel, agent_tunnel_panel_targets(tunnel))
        return agent_tunnel_status(tunnel)
    except Exception as exc:
        if tunnel:
            tunnel.close()
        return {'status': 'failed', 'message': str(exc)}
    finally:
        bridge.agent_tunnel_setup_lock.release()


@app.route('/agentinfo', methods=['GET'])
def external_agentinfo():
    if not is_loopback_client_request():
        return external_agent_json_response(external_agent_error(AGENT_ERROR_EXTERNAL_AGENT_ORIGIN_BLOCKED), 403)
    payload = build_external_agentinfo_payload(
        base_url=request.host_url.rstrip('/'),
        agentinfo_path=EXTERNAL_AGENT_INFO_PATH,
    )
    return external_agent_json_response(payload)

@app.route('/agent/external/token', methods=['POST'])
def external_agent_token():
    session_token = get_request_session_token()
    if not session_token:
        return external_agent_json_response(external_agent_error(AGENT_ERROR_EXTERNAL_AGENT_UNAUTHORIZED), 403)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return external_agent_json_response(external_agent_error(AGENT_ERROR_ACTION_INVALID_DATA), 400)
    terminal_id = validate_terminal_id_payload(data)
    if not terminal_id:
        return external_agent_json_response(external_agent_error(AGENT_ERROR_ACTION_INVALID_DATA), 400)
    mode_version = data.get('mode_version')
    privacy_version = data.get('privacy_version')
    idle_timeout_multiplier = data.get('idle_timeout_multiplier', 1)
    # A session token has no idle limit; it still ends with the terminal, page or permission.
    token_lifetime = data.get('token_lifetime', 'idle_timeout')
    if token_lifetime not in ('idle_timeout', 'session'):
        return external_agent_json_response(external_agent_error(AGENT_ERROR_ACTION_INVALID_DATA), 400)
    if mode_version is not None:
        try:
            mode_version = int(mode_version)
        except (TypeError, ValueError):
            return external_agent_json_response(external_agent_error(AGENT_ERROR_ACTION_INVALID_DATA), 400)
    if privacy_version is not None:
        try:
            privacy_version = int(privacy_version)
        except (TypeError, ValueError):
            return external_agent_json_response(external_agent_error(AGENT_ERROR_ACTION_INVALID_DATA), 400)
    if type(idle_timeout_multiplier) is not int \
            or idle_timeout_multiplier not in AGENT_EXTERNAL_ATTACH_TOKEN_IDLE_TIMEOUT_MULTIPLIERS:
        return external_agent_json_response(external_agent_error(AGENT_ERROR_ACTION_INVALID_DATA), 400)
    token, record, error_code = mint_external_agent_attach_token_for_viewer(
        session_token,
        terminal_id,
        data.get('viewer_id'),
        data.get('agent_binding_id'),
        mode_version=mode_version,
        privacy_version=privacy_version,
        idle_timeout_multiplier=idle_timeout_multiplier,
        session_lifetime=token_lifetime == 'session',
    )
    if error_code:
        return external_agent_json_response(external_agent_error(error_code, terminal_id=terminal_id), 409)
    return external_agent_json_response(build_external_agent_token_payload(
        token,
        record,
        terminal_id,
        request.host_url.rstrip('/'),
    ))

@app.route('/agent/external/dev-token', methods=['GET', 'POST'])
def external_agent_dev_token():
    if not AGENT_EXTERNAL_DEV_TOKEN_ENABLED or not is_loopback_client_request():
        return external_agent_json_response(external_agent_error(AGENT_ERROR_EXTERNAL_AGENT_UNAUTHORIZED), 403)
    requested_terminal_id = request.args.get('terminal_id') or TERMINAL_ID_MAIN
    if not is_valid_terminal_id(requested_terminal_id):
        return external_agent_json_response(external_agent_error(AGENT_ERROR_ACTION_INVALID_DATA), 400)
    state = find_external_agent_dev_state(requested_terminal_id)
    if not state:
        return external_agent_json_response(
            external_agent_error(AGENT_ERROR_NOT_ATTACHED, terminal_id=requested_terminal_id),
            404,
        )
    token, record, error_code = mint_external_agent_attach_token(
        state.session_token,
        state.terminal_id,
        state.sid,
    )
    if error_code:
        return external_agent_json_response(external_agent_error(error_code, terminal_id=requested_terminal_id), 409)
    payload = build_external_agent_token_payload(
        token,
        record,
        state.terminal_id,
        request.host_url.rstrip('/'),
    )
    payload['dev_token'] = True
    return external_agent_json_response(payload)

@app.route('/agent/external/dev-command', methods=['POST'])
def external_agent_dev_command():
    if not AGENT_EXTERNAL_DEV_TOKEN_ENABLED or not is_loopback_client_request():
        return external_agent_json_response(external_agent_error(AGENT_ERROR_EXTERNAL_AGENT_UNAUTHORIZED), 403)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return external_agent_json_response(external_agent_error(AGENT_ERROR_ACTION_INVALID_DATA), 400)
    terminal_id = validate_terminal_id_payload(data, default=TERMINAL_ID_MAIN)
    if not terminal_id:
        return external_agent_json_response(external_agent_error(AGENT_ERROR_ACTION_INVALID_DATA), 400)
    state = find_external_agent_dev_state(terminal_id)
    if not state:
        return external_agent_json_response(
            external_agent_error(AGENT_ERROR_NOT_ATTACHED, terminal_id=terminal_id),
            404,
        )
    token, _record, error_code = mint_external_agent_attach_token(
        state.session_token,
        state.terminal_id,
        state.sid,
    )
    if error_code:
        return external_agent_json_response(external_agent_error(error_code, terminal_id=terminal_id), 409)
    command = dict(data)
    command['token'] = token
    command['terminal_id'] = state.terminal_id
    payload = process_external_agent_command(command)
    status_code = 200 if payload.get('status') != AGENT_STATUS_FAILED else 400
    payload['dev_token'] = True
    return external_agent_json_response(payload, status_code)

@app.route('/agent/external/command', methods=['POST'])
def external_agent_command():
    if not is_loopback_client_request():
        return external_agent_json_response(external_agent_error(AGENT_ERROR_EXTERNAL_AGENT_ORIGIN_BLOCKED), 403)
    data = request.get_json(silent=True)
    payload = process_external_agent_command(data)
    status_code = 200 if payload.get('status') != AGENT_STATUS_FAILED else 400
    return external_agent_json_response(payload, status_code)


@socketio.on('image_preview_set')
def on_image_preview_set(data):
    session_token = socket_session_tokens.get(request.sid)
    enabled = isinstance(data, dict) and data.get('enabled') is True
    with image_preview_lock:
        image_preview_viewers.pop(request.sid, None)
        if enabled and session_token and is_valid_session(session_token) \
                and (not HTTPS_ENABLED or socket_browser_authorized.get(request.sid, False)):
            image_preview_viewers[request.sid] = session_token


@app.route('/preview/image', methods=['POST'])
def preview_image():
    # CLI-only, loopback delivery. Web pages cannot use this as a cross-origin sink.
    if not is_loopback_client_request() or request.headers.get('Origin'):
        return external_agent_json_response({'status': 'failed', 'error_code': 'preview_origin_blocked'}, 403)
    if request.mimetype != 'application/json':
        return external_agent_json_response({'status': 'failed', 'error_code': 'preview_invalid'}, 400)
    body = request.stream.read(IMAGE_PREVIEW_MAX_REQUEST_BYTES + 1)
    if len(body) > IMAGE_PREVIEW_MAX_REQUEST_BYTES:
        return external_agent_json_response({'status': 'failed', 'error_code': 'preview_too_large'}, 413)
    try:
        preview = validate_preview(json.loads(body))
    except (ValueError, UnicodeDecodeError) as exc:
        return external_agent_json_response({'status': 'failed', 'error_code': 'preview_invalid', 'message': str(exc)}, 400)
    with image_preview_lock:
        viewers = [sid for sid, token in image_preview_viewers.items()
                   if socket_session_tokens.get(sid) == token and is_valid_session(token)
                   and (not HTTPS_ENABLED or socket_browser_authorized.get(sid, False))]
        if not viewers:
            return external_agent_json_response({'status': 'failed', 'error_code': 'preview_disabled',
                'message': 'Enable Allow agents to show images in Settings > General, then save.'}, 409)
        for sid in viewers:
            socketio.emit('image_preview', preview, room=sid)
    return external_agent_json_response({'status': 'sent', 'viewers': len(viewers),
        'preview': {key: preview[key] for key in ('mime_type', 'width', 'height', 'byte_length')}})

@app.route('/download_ca')
def download_ca():
    if not is_valid_session(request.cookies.get(SESSION_COOKIE_NAME)):
        return abort(403, description="Invalid or missing session.")
    if not HTTPS_ENABLED or CLI_ARGS.certfile or CLI_ARGS.keyfile or not LOCAL_CA_CERT_PATH.is_file():
        return abort(404, description="Local CA certificate is not available.")
    response = send_file(
        LOCAL_CA_CERT_PATH,
        mimetype='application/x-x509-ca-cert',
        as_attachment=True,
        download_name='standterm-local-ca.crt',
    )
    return add_common_headers(response)


@app.route('/sftp/upload/<ticket>', methods=['POST'])
def upload_sftp_file(ticket):
    session_token = get_request_session_token()
    if not session_token:
        return add_common_headers(jsonify({
            'status': 'failed',
            'error_code': 'session_required',
            'message': 'Session expired. Enter the access token again.',
        })), 403
    record, error_code = sftp_upload_ticket_store.consume(ticket, session_token)
    if not record:
        status_code = 410 if error_code == 'sftp_upload_ticket_expired' else 404
        return add_common_headers(jsonify({
            'status': 'failed',
            'error_code': error_code,
            'message': 'The Files upload request is invalid or expired.',
        })), status_code
    bridge = record['bridge']
    if (
        get_bridge(session_token, record['terminal_id']) is not bridge
        or socket_session_tokens.get(record['sid']) != session_token
        or not is_terminal_bridge_allowed_for_sid(bridge, record['sid'])
    ):
        return add_common_headers(jsonify({
            'status': 'failed',
            'error_code': 'sftp_upload_not_authorized',
            'message': 'The terminal is no longer available for this upload.',
        })), 403
    content_length = request.content_length
    if content_length is None:
        return add_common_headers(jsonify({
            'status': 'failed',
            'error_code': 'sftp_upload_length_required',
            'message': 'Upload size is required.',
        })), 411
    if content_length != record['expected_size']:
        return add_common_headers(jsonify({
            'status': 'failed',
            'error_code': 'sftp_upload_size_changed',
            'message': 'The selected file size changed before upload started.',
        })), 400
    if content_length > SFTP_MAX_UPLOAD_BYTES:
        return add_common_headers(jsonify({
            'status': 'failed',
            'error_code': 'sftp_upload_too_large',
            'message': 'The selected file exceeds the configured upload limit.',
        })), 413
    try:
        result = upload_bridge_file_stream(
            bridge,
            request.stream,
            record['upload'],
            record['expected_size'],
        )
    except (SFTPTransferError, LocalFileTransferError) as exc:
        status_code = 409 if exc.error_code in {
            'sftp_atomic_replace_unavailable',
            'sftp_destination_changed',
            'sftp_destination_not_file',
            'sftp_destination_symlink',
            'local_copy_destination_changed',
            'local_copy_destination_not_file',
            'local_copy_destination_symlink',
        } else 502
        return add_common_headers(jsonify({
            'status': 'failed',
            'error_code': exc.error_code,
            'message': str(exc),
        })), status_code
    return add_common_headers(jsonify({
        'status': 'completed',
        'upload_id': record['upload_id'],
        **result,
    }))


@app.route('/sftp/download/<ticket>', methods=['GET'])
def download_sftp_file(ticket):
    session_token = get_request_session_token()
    if not session_token:
        log_message('[sftp] Download rejected: session_required')
        return add_common_headers(jsonify({
            'status': 'failed',
            'error_code': 'session_required',
            'message': 'Session expired. Enter the access token again.',
        })), 403
    record, error_code = sftp_download_ticket_store.consume(ticket, session_token)
    if not record:
        log_message(f'[sftp] Download rejected: {error_code}')
        status_code = 410 if error_code == 'sftp_download_ticket_expired' else 404
        return add_common_headers(jsonify({
            'status': 'failed',
            'error_code': error_code,
            'message': 'The Files download request is invalid or expired.',
        })), status_code
    bridge = record['bridge']
    if (
        get_bridge(session_token, record['terminal_id']) is not bridge
        or socket_session_tokens.get(record['sid']) != session_token
        or not is_terminal_bridge_allowed_for_sid(bridge, record['sid'])
    ):
        log_message('[sftp] Download rejected: sftp_download_not_authorized')
        return add_common_headers(jsonify({
            'status': 'failed',
            'error_code': 'sftp_download_not_authorized',
            'message': 'The terminal is no longer available for this download.',
        })), 403
    file_snapshot = record['file']
    filename = file_snapshot['filename']
    terminal_id = record['terminal_id']
    download_id = record['download_id']
    expected_size = file_snapshot['size']
    log_message(
        f'[sftp] Download accepted: download_id={download_id} method={request.method} '
        f'terminal={terminal_id} expected_bytes={expected_size}'
    )

    def stream_download():
        bytes_sent = 0
        try:
            for chunk in download_bridge_file_chunks(bridge, file_snapshot):
                bytes_sent += len(chunk)
                yield chunk
        except GeneratorExit:
            log_message(
                f'[sftp] Download interrupted: download_id={download_id} terminal={terminal_id} '
                f'bytes_sent={bytes_sent} expected_bytes={expected_size}'
            )
            raise
        except (SFTPTransferError, LocalFileTransferError) as exc:
            log_message(
                f'[sftp] Download stream failed: download_id={download_id} terminal={terminal_id} '
                f'error_code={exc.error_code} bytes_sent={bytes_sent} '
                f'expected_bytes={expected_size}'
            )
            raise
        except Exception as exc:
            log_message(
                f'[sftp] Download stream failed: download_id={download_id} terminal={terminal_id} '
                f'error={type(exc).__name__} bytes_sent={bytes_sent} '
                f'expected_bytes={expected_size}'
            )
            raise
        else:
            log_message(
                f'[sftp] Download completed: download_id={download_id} terminal={terminal_id} '
                f'bytes_sent={bytes_sent}'
            )

    fallback_filename = re.sub(r'[^A-Za-z0-9._ -]', '_', filename).strip() or 'download'
    encoded_filename = urllib.parse.quote(filename, safe='')
    response = Response(
        stream_with_context(stream_download()),
        mimetype='application/octet-stream',
    )
    response.headers['Content-Length'] = str(file_snapshot['size'])
    response.headers['Content-Disposition'] = (
        f'attachment; filename="{fallback_filename}"; filename*=UTF-8\'\'{encoded_filename}'
    )
    return add_common_headers(response)

@socketio.on('connect')
def on_connect():
    ensure_session_cleanup_task()
    cleanup_expired_sessions()
    session_token = get_request_session_token()
    client_ip = get_request_client_ip()
    if not session_token:
        log_message(f"[!] Unauthorized WebSocket attempt: {request.sid} from {client_ip}")
        message = 'Session expired. Enter the access token again.'
        raise ConnectionRefusedError(message, {
            'error_code': 'session_required',
            'message': message,
        })
    socket_session_tokens[request.sid] = session_token
    socket_client_ips[request.sid] = client_ip
    socket_browser_authorized[request.sid] = False
    get_agent_session_id(session_token)
    get_agent_viewer_id(request.sid)
    log_message(f"[+] Client connected: {request.sid} from {client_ip}")

@socketio.on('register_browser_identity')
def on_register_browser_identity(data):
    session_token = socket_session_tokens.get(request.sid)
    if not session_token or not isinstance(data, dict):
        return

    browser_id = data.get('browser_id')
    public_key = data.get('public_key')
    if not validate_browser_identity(browser_id, public_key):
        socketio.emit(
            'browser_authorization_status',
            {
                'status': 'failed',
                'message': 'Browser identity is invalid.',
                'error_code': 'browser_identity_invalid',
            },
            room=request.sid,
        )
        emit_terminal_policy(request.sid)
        return

    socket_browser_identities[request.sid] = {
        'browser_id': browser_id,
        'public_key': public_key,
    }
    socket_browser_authorized[request.sid] = False

    if accept_browser_pairing_file(browser_id, public_key) or is_browser_authorized(browser_id, public_key):
        nonce = secrets.token_urlsafe(32)
        socket_browser_auth_challenges[request.sid] = nonce
        socketio.emit(
            'browser_auth_challenge',
            {
                'nonce': nonce,
                'browser_id': browser_id,
            },
            room=request.sid,
        )
        return

    emit_terminal_policy(request.sid)

@socketio.on('browser_auth_signature')
def on_browser_auth_signature(data):
    session_token = socket_session_tokens.get(request.sid)
    identity = socket_browser_identities.get(request.sid)
    nonce = socket_browser_auth_challenges.pop(request.sid, None)
    if not session_token or not identity or not nonce or not isinstance(data, dict):
        return

    signature = data.get('signature')
    if verify_browser_signature(identity['public_key'], nonce, signature):
        socket_browser_authorized[request.sid] = True
        socketio.emit(
            'browser_authorization_status',
            {
                'status': 'authorized',
                'message': 'Browser authorized for local resources.',
            },
            room=request.sid,
        )
        emit_terminal_policy(request.sid)
        emit_terminal_list(request.sid, session_token)
    else:
        socket_browser_authorized[request.sid] = False
        socketio.emit(
            'browser_authorization_status',
            {
                'status': 'failed',
                'message': 'Browser authorization signature failed.',
                'error_code': 'browser_signature_invalid',
            },
            room=request.sid,
        )
        emit_terminal_policy(request.sid)

@socketio.on('browser_authorization_grant')
def on_browser_authorization_grant(data):
    global BROWSER_AUTH_GRANT_TOKEN, BROWSER_AUTH_GRANT_USED
    session_token = socket_session_tokens.get(request.sid)
    identity = socket_browser_identities.get(request.sid)
    if not session_token:
        return
    if not identity:
        socketio.emit(
            'browser_authorization_status',
            {
                'status': 'failed',
                'message': 'Browser identity is not registered yet. Refresh the page and try again.',
                'error_code': 'browser_identity_missing',
            },
            room=request.sid,
        )
        return

    data = data if isinstance(data, dict) else {}
    grant_token = data.get('grant_token')
    pairing_path = None
    with BROWSER_AUTH_GRANT_LOCK:
        if BROWSER_AUTH_GRANT_USED:
            grant_error = 'browser_authorization_grant_used'
        elif time.time() > BROWSER_AUTH_GRANT_EXPIRES_AT:
            BROWSER_AUTH_GRANT_TOKEN = None
            BROWSER_AUTH_GRANT_USED = True
            grant_error = 'browser_authorization_grant_expired'
        elif (
            not isinstance(grant_token, str)
            or not isinstance(BROWSER_AUTH_GRANT_TOKEN, str)
            or not secrets.compare_digest(grant_token, BROWSER_AUTH_GRANT_TOKEN)
        ):
            grant_error = 'browser_authorization_grant_invalid'
        else:
            BROWSER_AUTH_GRANT_TOKEN = None
            BROWSER_AUTH_GRANT_USED = True
            grant_error = None
            try:
                pairing_path = write_browser_pairing_file(
                    build_pairing_file(identity['browser_id'], identity['public_key'])
                )
                if not accept_browser_pairing_file(identity['browser_id'], identity['public_key']):
                    grant_error = 'browser_authorization_pairing_not_accepted'
            except OSError:
                grant_error = 'browser_authorized_dir_unavailable'

    if grant_error:
        message = 'Browser authorization link is invalid or expired.'
        if grant_error == 'browser_authorized_dir_unavailable':
            message = f'Browser authorization directory is unavailable: {AUTHORIZED_DIR}'
        elif grant_error == 'browser_authorization_pairing_not_accepted':
            message = f'Browser authorization file was not accepted: {pairing_path}'
        socketio.emit(
            'browser_authorization_status',
            {
                'status': 'failed',
                'message': message,
                'error_code': grant_error,
            },
            room=request.sid,
        )
        emit_terminal_policy(request.sid)
        return

    nonce = secrets.token_urlsafe(32)
    socket_browser_auth_challenges[request.sid] = nonce
    socketio.emit(
        'browser_auth_challenge',
        {
            'nonce': nonce,
            'browser_id': identity['browser_id'],
        },
        room=request.sid,
    )

@socketio.on('request_browser_pairing')
def on_request_browser_pairing():
    session_token = socket_session_tokens.get(request.sid)
    identity = socket_browser_identities.get(request.sid)
    if not session_token:
        return
    if not identity:
        socketio.emit(
            'browser_authorization_status',
            {
                'status': 'failed',
                'message': 'Browser identity is not registered yet. Refresh the page and try again.',
                'error_code': 'browser_identity_missing',
            },
            room=request.sid,
        )
        return

    if not ensure_authorized_dir():
        socketio.emit(
            'browser_authorization_status',
            {
                'status': 'failed',
                'message': f'Browser authorization directory is unavailable: {AUTHORIZED_DIR}',
                'error_code': 'browser_authorized_dir_unavailable',
            },
            room=request.sid,
        )
        return
    pairing = build_pairing_file(identity['browser_id'], identity['public_key'])
    filename = f"browser-authorize_{pairing['pairing_id']}.json"
    socketio.emit(
        'browser_pairing_file',
        {
            'filename': filename,
            'content': json.dumps(pairing, indent=2, sort_keys=True) + '\n',
            'authorized_dir': str(AUTHORIZED_DIR),
            'expires_at': pairing['expires_at'],
        },
        room=request.sid,
    )

@socketio.on('check_browser_pairing')
def on_check_browser_pairing():
    session_token = socket_session_tokens.get(request.sid)
    identity = socket_browser_identities.get(request.sid)
    if not session_token:
        return
    if not identity:
        socketio.emit(
            'browser_authorization_status',
            {
                'status': 'failed',
                'message': 'Browser identity is not registered yet. Refresh the page and try again.',
                'error_code': 'browser_identity_missing',
            },
            room=request.sid,
        )
        return

    if accept_browser_pairing_file(identity['browser_id'], identity['public_key']):
        nonce = secrets.token_urlsafe(32)
        socket_browser_auth_challenges[request.sid] = nonce
        socketio.emit(
            'browser_auth_challenge',
            {
                'nonce': nonce,
                'browser_id': identity['browser_id'],
            },
            room=request.sid,
        )
        return

    socketio.emit(
        'browser_authorization_status',
        {
            'status': 'pending',
            'message': 'Authorization file has not been accepted yet.',
            'error_code': 'browser_pairing_pending',
        },
        room=request.sid,
    )
    emit_terminal_policy(request.sid)

@socketio.on('browser_authorization_revoke_current')
def on_browser_authorization_revoke_current():
    session_token = socket_session_tokens.get(request.sid)
    identity = socket_browser_identities.get(request.sid)
    if not session_token:
        return
    if not identity:
        socketio.emit(
            'browser_authorization_status',
            {
                'status': 'failed',
                'message': 'Browser identity is not registered.',
                'error_code': 'browser_identity_missing',
            },
            room=request.sid,
        )
        return
    revoked = revoke_authorized_browser(identity.get('browser_id'))
    socket_browser_authorized[request.sid] = False
    revoke_settings_admin_grant(
        request.sid,
        session_token,
        socket_client_ips.get(request.sid, 'unknown'),
    )
    socketio.emit(
        'browser_authorization_status',
        {
            'status': 'revoked' if revoked else 'not_found',
            'message': 'Browser authorization was revoked.' if revoked else 'Browser authorization was not present.',
            'browser_id': identity.get('browser_id'),
        },
        room=request.sid,
    )
    emit_terminal_policy(request.sid)

@socketio.on('list_terminals')
def on_list_terminals():
    cleanup_expired_sessions()
    session_token = socket_session_tokens.get(request.sid)
    if not session_token:
        return
    emit_terminal_list(request.sid, session_token)

@socketio.on('refresh_terminal_policy')
def on_refresh_terminal_policy(data=None):
    session_token = socket_session_tokens.get(request.sid)
    if not session_token:
        return
    refresh_serial_ports = isinstance(data, dict) and data.get('refresh_serial_ports') is True
    emit_terminal_policy(request.sid, refresh_serial_ports=refresh_serial_ports)

@socketio.on(SETTINGS_EVENT_SNAPSHOT_REQUEST)
def on_settings_snapshot_request():
    session_token = socket_session_tokens.get(request.sid)
    if not session_token:
        return
    client_ip = socket_client_ips.get(request.sid, 'unknown')
    browser_authorized = socket_browser_authorized.get(request.sid, False)
    if not is_settings_view_allowed_for_client(
        client_ip,
        browser_authorized=browser_authorized,
    ):
        socketio.emit(
            SETTINGS_EVENT_SNAPSHOT,
            {
                'status': 'failed',
                'error_code': 'settings_view_unauthorized',
                'message': 'Settings are not available for this client.',
            },
            room=request.sid,
        )
        return
    socketio.emit(
        SETTINGS_EVENT_SNAPSHOT,
        build_readonly_settings_snapshot(
            client_ip,
            browser_authorized=browser_authorized,
            sid=request.sid,
            session_token=session_token,
        ),
        room=request.sid,
    )

@socketio.on(SETTINGS_EVENT_ADMIN_GRANT_REQUEST)
def on_settings_admin_grant_request(data=None):
    session_token = socket_session_tokens.get(request.sid)
    if not session_token:
        return
    client_ip = socket_client_ips.get(request.sid, 'unknown')
    browser_authorized = socket_browser_authorized.get(request.sid, False)
    if not is_settings_auth_manage_allowed_for_client(
        client_ip,
        browser_authorized=browser_authorized,
    ):
        record_settings_audit_event(
            SETTINGS_AUDIT_GRANT_DENIED,
            session_token=session_token,
            sid=request.sid,
            client_ip=client_ip,
            capability=CAPABILITY_SETTINGS_AUTH_MANAGE,
            error_code='settings_admin_grant_unauthorized',
        )
        socketio.emit(
            SETTINGS_EVENT_ADMIN_GRANT_RESULT,
            {
                'status': 'failed',
                'error_code': 'settings_admin_grant_unauthorized',
                'message': 'Settings admin grant is not available for this client.',
            },
            room=request.sid,
        )
        return
    grant = create_settings_admin_grant(
        session_token,
        request.sid,
        client_ip,
        capabilities=(CAPABILITY_SETTINGS_UPDATE_LOW_RISK,),
    )
    socketio.emit(
        SETTINGS_EVENT_ADMIN_GRANT_RESULT,
        {
            'status': 'ok',
            'grant_id': grant['grant_id'],
            'capabilities': list(grant['capabilities']),
            'created_at': grant['created_at'],
            'expires_at': grant['expires_at'],
            'ttl_seconds': SETTINGS_ADMIN_GRANT_TTL_SECONDS,
        },
        room=request.sid,
    )

@socketio.on(SETTINGS_EVENT_ADMIN_GRANT_REVOKE)
def on_settings_admin_grant_revoke(data=None):
    session_token = socket_session_tokens.get(request.sid)
    if not session_token:
        return
    client_ip = socket_client_ips.get(request.sid, 'unknown')
    grant_id = data.get('grant_id') if isinstance(data, dict) else None
    revoked = revoke_settings_admin_grant(
        request.sid,
        session_token,
        client_ip,
        grant_id=grant_id,
    )
    socketio.emit(
        SETTINGS_EVENT_ADMIN_GRANT_RESULT,
        {
            'status': 'ok',
            'revoked': bool(revoked),
        },
        room=request.sid,
    )

@socketio.on(SETTINGS_EVENT_UPDATE_REQUEST)
def on_settings_update_request(data=None):
    session_token = socket_session_tokens.get(request.sid)
    if not session_token:
        return
    payload = data if isinstance(data, dict) else {}
    client_ip = socket_client_ips.get(request.sid, 'unknown')
    browser_authorized = socket_browser_authorized.get(request.sid, False)
    request_id = payload.get('request_id') if isinstance(payload.get('request_id'), str) else None
    setting_key = payload.get('setting_key')
    grant_id = payload.get('grant_id') if isinstance(payload.get('grant_id'), str) else None
    grant, grant_error = get_valid_settings_admin_grant(
        request.sid,
        session_token,
        client_ip,
        CAPABILITY_SETTINGS_UPDATE_LOW_RISK,
        grant_id=grant_id,
    )
    if grant:
        record_settings_audit_event(
            SETTINGS_AUDIT_GRANT_USED,
            session_token=session_token,
            sid=request.sid,
            client_ip=client_ip,
            grant_id=grant.get('grant_id'),
            capability=CAPABILITY_SETTINGS_UPDATE_LOW_RISK,
        )
    allowed = is_settings_update_low_risk_allowed_for_client(
        client_ip,
        browser_authorized=browser_authorized,
        settings_admin_grant=grant,
    )
    if not allowed:
        error_code = grant_error if browser_authorized else 'settings_update_unauthorized'
        record_settings_audit_event(
            SETTINGS_AUDIT_UPDATE_DENIED,
            session_token=session_token,
            sid=request.sid,
            client_ip=client_ip,
            request_id=request_id,
            setting_key=setting_key if isinstance(setting_key, str) else None,
            capability=CAPABILITY_SETTINGS_UPDATE_LOW_RISK,
            error_code=error_code,
        )
        socketio.emit(
            SETTINGS_EVENT_UPDATE_RESULT,
            {
                'status': 'failed',
                'request_id': request_id,
                'error_code': error_code,
                'message': 'Settings update is not available for this client.',
                'settings_version': get_runtime_settings_version(),
            },
            room=request.sid,
        )
        return
    try:
        expected_version = int(payload.get('expected_version'))
    except (TypeError, ValueError):
        record_settings_audit_event(
            SETTINGS_AUDIT_UPDATE_FAILED,
            session_token=session_token,
            sid=request.sid,
            client_ip=client_ip,
            request_id=request_id,
            setting_key=setting_key if isinstance(setting_key, str) else None,
            error_code='settings_invalid_expected_version',
        )
        socketio.emit(
            SETTINGS_EVENT_UPDATE_RESULT,
            {
                'status': 'failed',
                'request_id': request_id,
                'error_code': 'settings_invalid_expected_version',
                'message': 'expected_version must be an integer.',
                'settings_version': get_runtime_settings_version(),
            },
            room=request.sid,
        )
        return
    expected_schema_digest = payload.get('expected_schema_digest')
    current_schema_digest = build_settings_schema_digest(build_settings_schema_payload())
    if (
        isinstance(expected_schema_digest, str)
        and expected_schema_digest
        and expected_schema_digest != current_schema_digest
    ):
        record_settings_audit_event(
            SETTINGS_AUDIT_UPDATE_FAILED,
            session_token=session_token,
            sid=request.sid,
            client_ip=client_ip,
            request_id=request_id,
            setting_key=setting_key if isinstance(setting_key, str) else None,
            error_code='settings_schema_conflict',
        )
        socketio.emit(
            SETTINGS_EVENT_UPDATE_RESULT,
            {
                'status': 'failed',
                'request_id': request_id,
                'error_code': 'settings_schema_conflict',
                'message': 'Settings schema no longer matches current server state.',
                'settings_version': get_runtime_settings_version(),
                'settings_schema_digest': current_schema_digest,
            },
            room=request.sid,
        )
        return
    result, error = apply_runtime_setting_update(
        setting_key,
        payload.get('value'),
        expected_version,
    )
    if error:
        record_settings_audit_event(
            SETTINGS_AUDIT_UPDATE_FAILED,
            session_token=session_token,
            sid=request.sid,
            client_ip=client_ip,
            request_id=request_id,
            setting_key=setting_key if isinstance(setting_key, str) else None,
            error_code=error.get('error_code'),
        )
        response = {
            'status': 'failed',
            'request_id': request_id,
            'setting_key': setting_key,
            'settings_version': get_runtime_settings_version(),
        }
        response.update(error)
        socketio.emit(SETTINGS_EVENT_UPDATE_RESULT, response, room=request.sid)
        return
    result_schema = build_settings_schema_by_key().get(result['setting_key'], {})
    record_settings_audit_event(
        SETTINGS_AUDIT_UPDATE_SUCCEEDED,
        session_token=session_token,
        sid=request.sid,
        client_ip=client_ip,
        request_id=request_id,
        setting_key=result['setting_key'],
        risk_level=result_schema.get('risk_level', 'low'),
        required_capability=result_schema.get('required_capability', CAPABILITY_SETTINGS_UPDATE_LOW_RISK),
        storage_owner=result_schema.get('storage_owner', 'core'),
        apply_scope=result_schema.get('apply_scope', 'next_connection'),
        old_value=redact_setting_value(result['setting_key'], result['old_value']),
        new_value=redact_setting_value(result['setting_key'], result['new_value']),
        settings_version=result['settings_version'],
        grant_id=grant.get('grant_id') if grant else None,
    )
    socketio.emit(
        SETTINGS_EVENT_UPDATE_RESULT,
        {
            'status': 'ok',
            'request_id': request_id,
            'setting_key': result['setting_key'],
            'value': result['new_value'],
            'settings_version': result['settings_version'],
            'settings_schema_digest': current_schema_digest,
        },
        room=request.sid,
    )
    socketio.emit(
        SETTINGS_EVENT_SNAPSHOT,
        build_readonly_settings_snapshot(
            client_ip,
            browser_authorized=browser_authorized,
            sid=request.sid,
            session_token=session_token,
        ),
        room=request.sid,
    )
    emit_terminal_policy(request.sid)

@socketio.on('replay_terminal')
def on_replay_terminal(data):
    session_token = socket_session_tokens.get(request.sid)
    terminal_id = validate_terminal_id_payload(data)
    if not session_token or not terminal_id:
        return
    bridge = get_allowed_bridge(session_token, terminal_id, request.sid, emit_error=True)
    if bridge:
        bridge.attach(request.sid)
        bridge.replay_to(request.sid)

@socketio.on(AGENT_EVENT_ATTACH)
def on_agent_attach(data):
    session_token = socket_session_tokens.get(request.sid)
    terminal_id = validate_terminal_id_payload(data)
    if not session_token or not terminal_id:
        return
    bridge = get_allowed_bridge(session_token, terminal_id, request.sid, emit_error=True)
    if not bridge:
        emit_agent_error(request.sid, terminal_id, AGENT_ERROR_TERMINAL_NOT_FOUND)
        return
    bridge.attach(request.sid)
    with agent_lock:
        previous = get_agent_state(session_token, terminal_id, request.sid)
        enabled = not previous or previous.mode == AGENT_MODE_DISABLED
        state = get_or_create_agent_state(session_token, terminal_id, request.sid)
        if state.mode == AGENT_MODE_DISABLED:
            state.mode = AGENT_MODE_OBSERVE
            bump_agent_mode_version(state)
        record_agent_audit_event(state, AGENT_AUDIT_VIEWER_ATTACH)
        emit_agent_state(request.sid, state)
    if enabled:
        schedule_agent_tunnel_enrollment(state)

@socketio.on(AGENT_EVENT_DETACH)
def on_agent_detach(data):
    session_token = socket_session_tokens.get(request.sid)
    terminal_id = validate_terminal_id_payload(data)
    if not session_token or not terminal_id:
        return
    with agent_lock:
        state = get_agent_state(session_token, terminal_id, request.sid)
        if state:
            record_agent_audit_event(state, AGENT_AUDIT_VIEWER_DETACH, reason=AGENT_REASON_DETACHED)
    cancelled = invalidate_agent_states(
        session_token,
        terminal_id=terminal_id,
        sid=request.sid,
        reason=AGENT_REASON_DETACHED,
    )
    for sid, action in cancelled:
        emit_agent_action_failure(sid, action, AGENT_REASON_DETACHED)
    socketio.emit(
        AGENT_EVENT_STATE,
        {
            'session_id': get_agent_session_id(session_token),
            'viewer_id': get_agent_viewer_id(request.sid),
            'agent_binding_id': None,
            'terminal_id': terminal_id,
            'mode': AGENT_MODE_DISABLED,
            'paused': False,
            'control_epoch': None,
            'mode_version': None,
            'privacy_state': AGENT_PRIVACY_NORMAL,
            'privacy_version': None,
            'run_id': None,
            'human_activity_seq': 0,
            'human_activity_at': None,
            'human_input_lease_expires_at': None,
            'human_input_lease_active': False,
            'pending_actions': 0,
        },
        room=request.sid,
    )

@socketio.on(AGENT_EVENT_MODE_SET)
def on_agent_mode_set(data):
    session_token = socket_session_tokens.get(request.sid)
    terminal_id = validate_terminal_id_payload(data)
    if not session_token or not terminal_id or not isinstance(data, dict):
        return
    mode = normalize_agent_mode(data.get('mode'))
    if not mode:
        emit_agent_error(request.sid, terminal_id, AGENT_ERROR_INVALID_MODE)
        return
    bridge = get_allowed_bridge(session_token, terminal_id, request.sid, emit_error=True)
    if not bridge:
        emit_agent_error(request.sid, terminal_id, AGENT_ERROR_TERMINAL_NOT_FOUND)
        return
    bridge.attach(request.sid)
    with agent_lock:
        state = get_or_create_agent_state(session_token, terminal_id, request.sid)
        if state.paused and mode != AGENT_MODE_DISABLED:
            emit_agent_error(request.sid, terminal_id, AGENT_ERROR_PAUSED)
            emit_agent_state(request.sid, state)
            return
        if not is_agent_mode_within_limit(session_token, terminal_id, mode):
            emit_agent_error(request.sid, terminal_id, AGENT_ERROR_MODE_LIMITED)
            emit_agent_state(request.sid, state)
            return
        previous_mode = state.mode
        if mode != state.mode:
            bump_agent_mode_version(state)
            state.run_id = None
            cancel_reason = AGENT_REASON_DISABLED if mode == AGENT_MODE_DISABLED else AGENT_REASON_MODE_CHANGED
            for action in cancel_agent_pending_actions(state, cancel_reason):
                emit_agent_action_result(request.sid, action, cancel_reason, error_code=cancel_reason)
        state.mode = mode
        state.paused = False
        if mode == AGENT_MODE_DISABLED:
            agent_viewport_snapshot_store.discard(session_token, terminal_id=terminal_id, sid=request.sid)
        record_agent_audit_event(
            state,
            AGENT_AUDIT_MODE_SET,
            previous_mode=previous_mode,
            requested_mode=mode,
        )
        record_operator_observation_event(
            session_token,
            terminal_id,
            'agent_mode_set',
            metadata={
                'previous_mode': previous_mode,
                'requested_mode': mode,
            },
            sid=request.sid,
        )
        emit_agent_state(request.sid, state)
    if previous_mode == AGENT_MODE_DISABLED and mode != AGENT_MODE_DISABLED:
        schedule_agent_tunnel_enrollment(state)

@socketio.on(AGENT_EVENT_PAUSE)
def on_agent_pause(data):
    session_token = socket_session_tokens.get(request.sid)
    terminal_id = validate_terminal_id_payload(data)
    if not session_token or not terminal_id:
        return
    if not get_allowed_bridge(session_token, terminal_id, request.sid, emit_error=True):
        emit_agent_error(request.sid, terminal_id, AGENT_ERROR_TERMINAL_NOT_FOUND)
        return
    with agent_lock:
        state = get_or_create_agent_state(session_token, terminal_id, request.sid)
        state.paused = True
        state.mode = AGENT_MODE_PAUSED
        set_agent_privacy_state(state, AGENT_PRIVACY_PAUSED)
        bump_agent_mode_version(state)
        state.run_id = None
        agent_viewport_snapshot_store.discard(session_token, terminal_id=terminal_id, sid=request.sid)
        cancelled = cancel_agent_pending_actions(state, AGENT_ERROR_PAUSED)
        for action in cancelled:
            emit_agent_action_failure(request.sid, action, AGENT_ERROR_PAUSED)
        record_agent_audit_event(state, AGENT_AUDIT_PAUSE, cancelled_actions=len(cancelled))
        record_operator_observation_event(
            session_token,
            terminal_id,
            'agent_pause',
            metadata={'cancelled_actions': len(cancelled)},
            sid=request.sid,
        )
        emit_agent_state(request.sid, state)

@socketio.on(AGENT_EVENT_RESUME)
def on_agent_resume(data):
    session_token = socket_session_tokens.get(request.sid)
    terminal_id = validate_terminal_id_payload(data)
    if not session_token or not terminal_id:
        return
    if not get_allowed_bridge(session_token, terminal_id, request.sid, emit_error=True):
        emit_agent_error(request.sid, terminal_id, AGENT_ERROR_TERMINAL_NOT_FOUND)
        return
    target_mode = AGENT_MODE_OBSERVE
    if isinstance(data, dict) and data.get('mode') is not None:
        requested_mode = normalize_agent_mode(data.get('mode'))
        if requested_mode in {AGENT_MODE_OBSERVE, AGENT_MODE_APPROVAL_PENDING, AGENT_MODE_DIRECT_ACTIVE}:
            target_mode = requested_mode
        else:
            emit_agent_error(request.sid, terminal_id, AGENT_ERROR_INVALID_MODE)
            return
    with agent_lock:
        state = get_or_create_agent_state(session_token, terminal_id, request.sid)
        if not is_agent_mode_within_limit(session_token, terminal_id, target_mode):
            emit_agent_error(request.sid, terminal_id, AGENT_ERROR_MODE_LIMITED)
            emit_agent_state(request.sid, state)
            return
        state.paused = False
        state.mode = target_mode
        set_agent_privacy_state(state, AGENT_PRIVACY_NORMAL)
        bump_agent_mode_version(state)
        state.run_id = secrets.token_urlsafe(12)
        record_agent_audit_event(state, AGENT_AUDIT_RESUME, requested_mode=target_mode)
        record_operator_observation_event(
            session_token,
            terminal_id,
            'agent_resume',
            metadata={'requested_mode': target_mode},
            sid=request.sid,
        )
        emit_agent_state(request.sid, state)
    schedule_agent_tunnel_enrollment(state, renew=False)

@socketio.on(AGENT_EVENT_PRIVACY_SET)
def on_agent_privacy_set(data):
    session_token = socket_session_tokens.get(request.sid)
    terminal_id = validate_terminal_id_payload(data)
    if not session_token or not terminal_id or not isinstance(data, dict):
        return
    privacy_state = normalize_agent_privacy_state(data.get('privacy_state'))
    if not privacy_state:
        emit_agent_error(request.sid, terminal_id, AGENT_ERROR_ACTION_INVALID_DATA)
        return
    if not get_allowed_bridge(session_token, terminal_id, request.sid, emit_error=True):
        emit_agent_error(request.sid, terminal_id, AGENT_ERROR_TERMINAL_NOT_FOUND)
        return
    with agent_lock:
        state = get_or_create_agent_state(session_token, terminal_id, request.sid)
        cancelled = []
        previous_privacy_state = state.privacy_state
        if privacy_state == AGENT_PRIVACY_PAUSED:
            state.paused = True
            state.mode = AGENT_MODE_PAUSED
            set_agent_privacy_state(state, AGENT_PRIVACY_PAUSED)
            bump_agent_mode_version(state)
            state.run_id = None
            agent_viewport_snapshot_store.discard(session_token, terminal_id=terminal_id, sid=request.sid)
            cancelled = cancel_agent_pending_actions(state, AGENT_ERROR_PRIVACY_BLOCKED)
        elif state.paused or state.mode == AGENT_MODE_PAUSED:
            emit_agent_error(request.sid, terminal_id, AGENT_ERROR_PAUSED)
            emit_agent_state(request.sid, state)
            return
        elif set_agent_privacy_state(state, privacy_state):
            state.run_id = None
            if privacy_state in AGENT_CONTEXT_BLOCKING_PRIVACY_STATES:
                agent_viewport_snapshot_store.discard(session_token, terminal_id=terminal_id, sid=request.sid)
            cancelled = cancel_agent_pending_actions(state, AGENT_ERROR_PRIVACY_BLOCKED)
        for action in cancelled:
            emit_agent_action_failure(request.sid, action, AGENT_ERROR_PRIVACY_BLOCKED)
        record_agent_audit_event(
            state,
            AGENT_AUDIT_PRIVACY_SET,
            previous_privacy_state=previous_privacy_state,
            requested_privacy_state=privacy_state,
            cancelled_actions=len(cancelled),
        )
        record_operator_observation_event(
            session_token,
            terminal_id,
            'agent_privacy_set',
            metadata={
                'previous_privacy_state': previous_privacy_state,
                'requested_privacy_state': privacy_state,
                'cancelled_actions': len(cancelled),
            },
            sid=request.sid,
        )
        emit_agent_state(request.sid, state)

@socketio.on(OPERATOR_OBSERVATION_EVENT_STATE_REQUEST)
def on_operator_observation_state_request(data):
    session_token = socket_session_tokens.get(request.sid)
    terminal_id = validate_terminal_id_payload(data)
    if not session_token or not terminal_id:
        return
    socketio.emit(
        OPERATOR_OBSERVATION_EVENT_STATE,
        public_operator_observation_state(session_token, terminal_id),
        room=request.sid,
    )

@socketio.on(OPERATOR_OBSERVATION_EVENT_START)
def on_operator_observation_start(data):
    session_token = socket_session_tokens.get(request.sid)
    terminal_id = validate_terminal_id_payload(data)
    if not session_token or not terminal_id:
        return
    if not OPERATOR_OBSERVATION_DIR:
        socketio.emit(
            OPERATOR_OBSERVATION_EVENT_STATE,
            public_operator_observation_state(session_token, terminal_id),
            room=request.sid,
        )
        return
    if not get_allowed_bridge(session_token, terminal_id, request.sid, emit_error=True):
        emit_agent_error(request.sid, terminal_id, AGENT_ERROR_TERMINAL_NOT_FOUND)
        return
    with operator_observation_lock:
        key = operator_observation_key(session_token, terminal_id)
        record = operator_observations.get(key)
        if not record:
            started_at = time.time()
            observation_id = 'obs_' + secrets.token_urlsafe(12)
            record = {
                'observation_id': observation_id,
                'session_token': session_token,
                'terminal_id': terminal_id,
                'started_at': started_at,
                'started_by_sid': request.sid,
                'started_by_viewer_id': get_agent_viewer_id(request.sid),
                'event_count': 0,
                'path': operator_observation_path(observation_id, started_at=started_at),
            }
            operator_observations[key] = record
            write_operator_observation_event(record, {
                'event_type': 'operator_observation_start',
                'observation_id': observation_id,
                'terminal_id': terminal_id,
                'timestamp': started_at,
                'viewer_id': record['started_by_viewer_id'],
                'metadata': {
                    'raw_input_preview_recorded': False,
                },
            })
    emit_operator_observation_state(session_token, terminal_id)

@socketio.on(OPERATOR_OBSERVATION_EVENT_STOP)
def on_operator_observation_stop(data):
    session_token = socket_session_tokens.get(request.sid)
    terminal_id = validate_terminal_id_payload(data)
    if not session_token or not terminal_id:
        return
    stop_operator_observation(session_token, terminal_id, 'operator_stop', sid=request.sid)
    emit_operator_observation_state(session_token, terminal_id)

@socketio.on(OPERATOR_OBSERVATION_EVENT_MARK)
def on_operator_observation_mark(data):
    session_token = socket_session_tokens.get(request.sid)
    terminal_id = validate_terminal_id_payload(data)
    if not session_token or not terminal_id:
        return
    record_operator_observation_event(
        session_token,
        terminal_id,
        'operator_mark',
        metadata={},
        sid=request.sid,
    )
    emit_operator_observation_state(session_token, terminal_id)

def process_agent_terminal_input_proposal(data, proposal_builder,
                                          invalid_proposal_error=AGENT_ERROR_ACTION_NOT_ALLOWED):
    session_token = socket_session_tokens.get(request.sid)
    terminal_id = validate_terminal_id_payload(data)
    if not session_token or not terminal_id or not isinstance(data, dict):
        return
    bridge = get_allowed_bridge(session_token, terminal_id, request.sid, emit_error=True)
    if not bridge:
        emit_agent_error(request.sid, terminal_id, AGENT_ERROR_TERMINAL_NOT_FOUND)
        return
    bridge.attach(request.sid)
    with bridge.input_lock:
        with agent_lock:
            state = get_agent_state(session_token, terminal_id, request.sid)
            if not state:
                emit_agent_error(request.sid, terminal_id, AGENT_ERROR_NOT_ATTACHED)
                return
            if state.paused or state.mode == AGENT_MODE_PAUSED:
                emit_agent_error(request.sid, terminal_id, AGENT_ERROR_PAUSED)
                emit_agent_state(request.sid, state)
                return
            if not is_agent_context_allowed(state):
                emit_agent_error(request.sid, terminal_id, AGENT_ERROR_PRIVACY_BLOCKED)
                emit_agent_state(request.sid, state)
                return
            if is_agent_human_input_lease_active(state):
                emit_agent_error(request.sid, terminal_id, AGENT_ERROR_HUMAN_INPUT_ACTIVE)
                emit_agent_state(request.sid, state)
                return
            if state.mode not in {AGENT_MODE_APPROVAL_PENDING, AGENT_MODE_DIRECT_ACTIVE}:
                emit_agent_error(request.sid, terminal_id, AGENT_ERROR_MODE_NOT_WRITABLE)
                emit_agent_state(request.sid, state)
                return
            try:
                proposal = proposal_builder(session_token, terminal_id, request.sid, state, data)
            except AgentProviderError as exc:
                if invalid_proposal_error != AGENT_ERROR_PROVIDER_INVALID_PROPOSAL:
                    raise
                record_agent_audit_event(
                    state,
                    AGENT_AUDIT_PROVIDER_RUN_ERROR,
                    status=AGENT_RUN_STATUS_FAILED,
                    error_code=exc.error_code,
                )
                emit_agent_error(request.sid, terminal_id, exc.error_code, message=exc.message)
                emit_agent_state(request.sid, state)
                return
            except TimeoutError:
                if invalid_proposal_error != AGENT_ERROR_PROVIDER_INVALID_PROPOSAL:
                    raise
                record_agent_audit_event(
                    state,
                    AGENT_AUDIT_PROVIDER_RUN_ERROR,
                    status=AGENT_RUN_STATUS_TIMEOUT,
                    error_code=AGENT_ERROR_PROVIDER_TIMEOUT,
                )
                emit_agent_error(request.sid, terminal_id, AGENT_ERROR_PROVIDER_TIMEOUT)
                emit_agent_state(request.sid, state)
                return
            except Exception:
                if invalid_proposal_error != AGENT_ERROR_PROVIDER_INVALID_PROPOSAL:
                    raise
                record_agent_audit_event(
                    state,
                    AGENT_AUDIT_PROVIDER_RUN_ERROR,
                    status=AGENT_RUN_STATUS_FAILED,
                    error_code=AGENT_ERROR_PROVIDER_FAILED,
                )
                emit_agent_error(request.sid, terminal_id, AGENT_ERROR_PROVIDER_FAILED)
                emit_agent_state(request.sid, state)
                return
            if not isinstance(proposal, dict) or proposal.get('action_type') != AGENT_ACTION_TERMINAL_INPUT:
                if invalid_proposal_error == AGENT_ERROR_PROVIDER_INVALID_PROPOSAL:
                    record_agent_audit_event(
                        state,
                        AGENT_AUDIT_PROVIDER_RUN_ERROR,
                        status=AGENT_RUN_STATUS_FAILED,
                        error_code=invalid_proposal_error,
                    )
                emit_agent_error(request.sid, terminal_id, invalid_proposal_error)
                return
            requires_approval = state.mode != AGENT_MODE_DIRECT_ACTIVE
            action, error_code = build_agent_action(state, proposal, requires_approval)
            if error_code:
                emit_agent_error(request.sid, terminal_id, error_code)
                return
            socketio.emit(AGENT_EVENT_ACTION_REQUEST, public_agent_action(action), room=request.sid)
            emit_agent_state(request.sid, state)

        if requires_approval:
            return

        ok, result = write_agent_terminal_input(
            session_token,
            terminal_id,
            request.sid,
            action['action_id'],
            action['control_epoch'],
            mode_version=action['mode_version'],
            proposal_id=action['proposal_id'],
        )
    status = AGENT_STATUS_COMPLETED if ok else AGENT_STATUS_FAILED
    emit_agent_action_result(request.sid, action, status, error_code=result.get('error_code'))
    with agent_lock:
        state = get_agent_state(session_token, terminal_id, request.sid)
        if state:
            emit_agent_state(request.sid, state)


def process_external_agent_sequence_command(_op, command, record, state, terminal_id):
    payload, error_code = build_external_agent_sequence_payload(record, state, terminal_id, command)
    if error_code:
        return external_agent_error(error_code, terminal_id=terminal_id)
    return payload


def process_external_agent_viewport_render_command(
    _op,
    command,
    record,
    state,
    terminal_id,
    bridge,
    *,
    requested_render_mode,
    render_mode,
):
    render, render_error, request_payload, wait_ms = build_external_agent_viewport_render_payload(
        record,
        state,
        terminal_id,
        bridge,
        wait_ms=command.get('wait_ms'),
        render_mode=render_mode,
    )
    record_agent_audit_event(
        state,
        AGENT_AUDIT_EXTERNAL_AGENT_RENDER,
        external_agent_id=record.get('external_agent_id'),
        request_id=request_payload.get('request_id'),
        status=AGENT_STATUS_FAILED if render_error else 'ok',
        error_code=render_error,
        wait_ms=wait_ms,
        requested_render_mode=requested_render_mode,
        render_mode=request_payload.get('render_mode'),
        render_type=request_payload.get('render_type'),
        mime_type=request_payload.get('mime_type'),
        source=render.get('source') if render else None,
        image_byte_length=render.get('image_byte_length') if render else None,
        cols=render.get('cols') if render else None,
        rows=render.get('rows') if render else None,
        pixel_width=render.get('pixel_width') if render else None,
        pixel_height=render.get('pixel_height') if render else None,
        output_seq=render.get('output_seq') if render else bridge.output_seq,
    )
    if render_error:
        return external_agent_error(render_error, terminal_id=terminal_id)
    return {
        'status': 'ok',
        'terminal_id': terminal_id,
        'external_agent_id': record.get('external_agent_id'),
        'output_seq': render.get('output_seq') if render else bridge.output_seq,
        'state': state.public_state(),
        'render': render,
    }


def process_external_agent_send_command(op, command, record, state, terminal_id):
    data, input_metadata, input_error = parse_external_agent_send_input(command)
    if input_error:
        return external_agent_error(input_error, terminal_id=terminal_id)
    bridge = get_bridge(record.get('session_token'), terminal_id)
    if not bridge:
        return external_agent_error(AGENT_ERROR_TERMINAL_NOT_FOUND, terminal_id=terminal_id)
    capture_requested = op == 'send-wait' or should_external_agent_capture_send(command)
    strip_ansi = should_external_agent_strip_ansi(command)
    until = command.get('until')
    if until not in (None, 'command') or (until and not capture_requested):
        return external_agent_error(AGENT_ERROR_ACTION_INVALID_DATA, terminal_id=terminal_id)
    # Inside a running program, such as ssh, the outer shell cannot report this input.
    until_command = bool(until) and not bridge.shell_commands.running
    send_result, send_error = external_agent_send_action_executor.execute_send_action(
        command,
        record,
        state,
        terminal_id,
        bridge,
        data,
        input_metadata,
        capture_requested=capture_requested,
        strip_ansi=strip_ansi,
    )
    if send_error:
        return external_agent_error(send_error, terminal_id=terminal_id)
    if send_result.get('requires_approval'):
        return external_agent_send_response_builder.build_pending_payload(
            send_result['action'],
            capture_requested=capture_requested,
        )
    payload = external_agent_send_response_builder.build_write_payload(send_result)
    if external_agent_send_response_builder.should_capture_after_write(
        send_result,
        capture_requested=capture_requested,
    ):
        capture, capture_error = build_external_agent_send_capture_payload(
            bridge,
            state,
            (
                send_result['before_output_seq']
                if isinstance(send_result['before_output_seq'], int)
                else 0
            ),
            limit=command.get('limit', AGENT_EXTERNAL_TAIL_MAX_EVENTS),
            wait_ms=command.get('wait_ms'),
            settle_ms=command.get('settle_ms'),
            strip_ansi=strip_ansi,
            until_command=until_command,
        )
        if until and capture and not until_command:
            capture['command'] = {'status': 'unsupported', 'exit_code': None}
        if capture_error:
            payload['capture'] = external_agent_send_response_builder.build_failed_capture_payload(
                capture_error,
            )
        else:
            external_agent_send_response_builder.attach_capture_payload(payload, capture)
    return payload


def get_agent_file_copy_state_error(state):
    if not state:
        return AGENT_ERROR_NOT_ATTACHED
    if state.paused or state.mode == AGENT_MODE_PAUSED:
        return AGENT_ERROR_PAUSED
    if not is_agent_context_allowed(state):
        return AGENT_ERROR_PRIVACY_BLOCKED
    if state.mode not in {AGENT_MODE_APPROVAL_PENDING, AGENT_MODE_DIRECT_ACTIVE}:
        return AGENT_ERROR_MODE_NOT_WRITABLE
    return None


def process_external_agent_file_copy_command(_op, command, record, state, terminal_id):
    destination_terminal_id = validate_terminal_id_payload({
        'terminal_id': command.get('destination_terminal_id'),
    })
    if not destination_terminal_id:
        return external_agent_error(AGENT_ERROR_ACTION_INVALID_DATA, terminal_id=terminal_id)
    destination_record, destination_state, _destination_terminal_id, error_code = (
        validate_external_agent_command_token({
            'token': command.get('destination_token'),
            'terminal_id': destination_terminal_id,
        })
    )
    if error_code:
        return external_agent_error(error_code, terminal_id=destination_terminal_id)
    if (
        record.get('session_token') != destination_record.get('session_token')
        or record.get('sid') != destination_record.get('sid')
    ):
        return external_agent_error('file_copy_terminal_scope_mismatch', terminal_id=terminal_id)

    source_bridge = get_bridge(record.get('session_token'), terminal_id)
    destination_bridge = get_bridge(record.get('session_token'), destination_terminal_id)
    if not is_agent_file_copy_bridge(source_bridge) or not is_agent_file_copy_bridge(destination_bridge):
        return external_agent_error('file_copy_unsupported_terminal', terminal_id=terminal_id)

    with agent_lock:
        source_state_error = get_agent_file_copy_state_error(state)
        destination_state_error = get_agent_file_copy_state_error(destination_state)
        if source_state_error:
            return external_agent_error(source_state_error, terminal_id=terminal_id)
        if destination_state_error:
            return external_agent_error(destination_state_error, terminal_id=destination_terminal_id)
    try:
        source_file, upload, conflict_mode = prepare_agent_file_copy_plan(
            source_bridge,
            destination_bridge,
            command,
        )
    except (SFTPTransferError, LocalFileTransferError) as exc:
        emit_agent_error(state.sid, terminal_id, exc.error_code)
        return external_agent_error('file_copy_preflight_failed', terminal_id=terminal_id)

    with agent_lock:
        current_source_state = get_agent_state(record.get('session_token'), terminal_id, state.sid)
        current_destination_state = get_agent_state(
            record.get('session_token'),
            destination_terminal_id,
            state.sid,
        )
        if current_source_state is not state or current_destination_state is not destination_state:
            return external_agent_error(AGENT_ERROR_STALE_PROPOSAL, terminal_id=terminal_id)
        source_state_error = get_agent_file_copy_state_error(state)
        destination_state_error = get_agent_file_copy_state_error(destination_state)
        if source_state_error:
            return external_agent_error(source_state_error, terminal_id=terminal_id)
        if destination_state_error:
            return external_agent_error(destination_state_error, terminal_id=destination_terminal_id)
        if (
            get_bridge(record.get('session_token'), terminal_id) is not source_bridge
            or get_bridge(record.get('session_token'), destination_terminal_id) is not destination_bridge
        ):
            return external_agent_error(AGENT_ERROR_TERMINAL_NOT_FOUND, terminal_id=terminal_id)
        action, error_code = build_agent_file_copy_action(
            state,
            record,
            destination_state,
            destination_record,
            source_bridge,
            destination_bridge,
            source_file,
            upload,
            conflict_mode,
        )
        if error_code:
            return external_agent_error(error_code, terminal_id=terminal_id)
        record_agent_audit_event(
            state,
            AGENT_AUDIT_EXTERNAL_AGENT_FILE_COPY,
            action=action,
            external_agent_id=record.get('external_agent_id'),
            destination_terminal_id=destination_terminal_id,
            destination_external_agent_id=destination_record.get('external_agent_id'),
            conflict_mode=action.get('conflict_mode'),
            status=AGENT_STATUS_PENDING_APPROVAL,
        )
        socketio.emit(AGENT_EVENT_ACTION_REQUEST, public_agent_action(action), room=state.sid)
        emit_agent_state(state.sid, state)
    return {
        'status': AGENT_STATUS_PENDING_APPROVAL,
        'requires_approval': True,
        'action_id': action['action_id'],
        'proposal_id': action['proposal_id'],
        'action_type': action['action_type'],
        'terminal_id': action['terminal_id'],
        'destination_terminal_id': action['destination_terminal_id'],
    }


def process_external_agent_action_status_command(_op, command, record, state, terminal_id):
    action_id = command.get('action_id')
    if not isinstance(action_id, str) or not action_id or len(action_id) > 128:
        return external_agent_error(AGENT_ERROR_ACTION_INVALID_DATA, terminal_id=terminal_id)
    with agent_lock:
        action = state.pending_actions.get(action_id)
        if not action or action.get('external_agent_id') != record.get('external_agent_id'):
            return external_agent_error(AGENT_ERROR_ACTION_NOT_FOUND, terminal_id=terminal_id)
        return external_agent_action_status_payload(action)


def validate_agent_file_copy_execution(state, action):
    if not state or not action:
        return None, None, AGENT_ERROR_ACTION_NOT_FOUND
    if action.get('action_type') != AGENT_ACTION_FILE_COPY:
        return None, None, AGENT_ERROR_ACTION_NOT_ALLOWED
    if action.get('status') not in {AGENT_STATUS_APPROVED, AGENT_STATUS_RUNNING}:
        return None, None, action.get('error_code') or AGENT_ERROR_ACTION_NOT_WRITABLE
    for key in ('external_agent_token_hash', 'destination_external_agent_token_hash'):
        if action.get(key):
            error_code = validate_external_agent_record({'token_hash': action[key]})
            if error_code:
                return None, None, error_code
    if action.get('session_id') != state.session_id:
        return None, None, AGENT_ERROR_STALE_PROPOSAL
    if action.get('viewer_id') != state.viewer_id:
        return None, None, AGENT_ERROR_STALE_PROPOSAL
    if action.get('agent_binding_id') != state.agent_binding_id:
        return None, None, AGENT_ERROR_STALE_PROPOSAL
    if action.get('control_epoch') != state.control_epoch:
        return None, None, AGENT_ERROR_STALE_ACTION
    if action.get('mode_version') != state.mode_version:
        return None, None, AGENT_ERROR_STALE_MODE_VERSION
    if action.get('privacy_version') != state.privacy_version:
        return None, None, AGENT_ERROR_PRIVACY_BLOCKED
    state_error = get_agent_file_copy_state_error(state)
    if state_error:
        return None, None, state_error

    destination_state = get_agent_state(
        state.session_token,
        action.get('destination_terminal_id'),
        state.sid,
    )
    destination_error = get_agent_file_copy_state_error(destination_state)
    if destination_error:
        return None, None, destination_error
    if action.get('destination_session_id') != destination_state.session_id:
        return None, None, AGENT_ERROR_STALE_PROPOSAL
    if action.get('destination_viewer_id') != destination_state.viewer_id:
        return None, None, AGENT_ERROR_STALE_PROPOSAL
    if action.get('destination_agent_binding_id') != destination_state.agent_binding_id:
        return None, None, AGENT_ERROR_STALE_PROPOSAL
    if action.get('destination_control_epoch') != destination_state.control_epoch:
        return None, None, AGENT_ERROR_STALE_ACTION
    if action.get('destination_mode_version') != destination_state.mode_version:
        return None, None, AGENT_ERROR_STALE_MODE_VERSION
    if action.get('destination_privacy_version') != destination_state.privacy_version:
        return None, None, AGENT_ERROR_PRIVACY_BLOCKED

    source_bridge = get_bridge(state.session_token, state.terminal_id)
    destination_bridge = get_bridge(state.session_token, destination_state.terminal_id)
    if source_bridge is not action.get('source_bridge') or destination_bridge is not action.get('destination_bridge'):
        return None, None, AGENT_ERROR_TERMINAL_NOT_FOUND
    if not is_agent_file_copy_bridge(source_bridge) or not is_agent_file_copy_bridge(destination_bridge):
        return None, None, 'file_copy_unsupported_terminal'
    if source_bridge is destination_bridge:
        return None, None, 'file_copy_same_terminal'
    return source_bridge, destination_bridge, None


def copy_file_between_bridges(source_bridge, destination_bridge, source_file, upload, *,
                              before_read_callback=None, progress_callback=None,
                              pre_commit_callback=None):
    with agent_file_copy_lock:
        source_file = dict(source_file)
        upload = dict(upload)
        if upload.get('status') == 'conflict':
            raise SFTPTransferError(
                'file_copy_destination_exists',
                'The destination file already exists. Choose keep_both or replace explicitly.',
            )
        if before_read_callback:
            before_read_callback(0, source_file['size'])

        def begin_copy_commit(_transferred, _expected_size):
            current_source = prepare_agent_file_copy_source(source_bridge, source_file['path'])
            if not agent_file_copy_snapshot_matches(source_file, current_source):
                raise SFTPTransferError(
                    'sftp_file_changed',
                    'The remote source file changed during transfer.',
                )
            if pre_commit_callback:
                pre_commit_callback(_transferred, _expected_size)

        chunks = download_agent_file_copy_chunks(source_bridge, source_file)
        stream = AgentFileCopyStream(chunks, expected_size=source_file['size'])
        try:
            upload_result = upload_agent_file_copy_stream(
                destination_bridge,
                stream,
                upload,
                source_file['size'],
                before_read_callback=before_read_callback,
                progress_callback=progress_callback,
                pre_commit_callback=begin_copy_commit,
            )
        finally:
            stream.close()
    return upload_result


def copy_file_between_agent_bridges(state, action):
    with agent_lock:
        source_bridge, destination_bridge, error_code = validate_agent_file_copy_execution(
            state,
            action,
        )
    if error_code:
        raise SFTPTransferError(error_code, 'The approved file copy is no longer authorized.')

    conflict_mode = action['conflict_mode']
    source_file = dict(action['source_file'])
    last_progress_emit = {
        'bytes': 0,
        'at': time.monotonic(),
    }

    def ensure_copy_still_authorized(transferred, expected_size, *, report_progress=False):
        emit_progress = False
        with agent_lock:
            _source, _destination, progress_error = validate_agent_file_copy_execution(
                state,
                action,
            )
            if not progress_error and report_progress:
                action['bytes_copied'] = transferred
                action['total_bytes'] = expected_size
                action['progress_updated_at'] = time.time()
                now = time.monotonic()
                emit_progress = (
                    transferred >= expected_size
                    or transferred - last_progress_emit['bytes'] >= AGENT_FILE_COPY_PROGRESS_EMIT_BYTES
                    or now - last_progress_emit['at'] >= AGENT_FILE_COPY_PROGRESS_EMIT_SECONDS
                )
                if emit_progress:
                    last_progress_emit['bytes'] = transferred
                    last_progress_emit['at'] = now
                    action['action_revision'] = action.get('action_revision', 0) + 1
                    emit_agent_action_result(state.sid, action, AGENT_STATUS_RUNNING)
        if progress_error:
            raise SFTPTransferError(
                progress_error,
                'The approved file copy authorization changed during transfer.',
            )

    def begin_copy_commit(_transferred, _expected_size):
        with agent_lock:
            _source, _destination, commit_error = validate_agent_file_copy_execution(
                state,
                action,
            )
            if commit_error:
                raise SFTPTransferError(
                    commit_error,
                    'The approved file copy authorization changed before commit.',
                )
            if action.get('status') != AGENT_STATUS_RUNNING:
                raise SFTPTransferError(
                    AGENT_ERROR_ACTION_NOT_WRITABLE,
                    'The approved file copy is no longer running.',
                )
            if not transition_agent_file_copy_action(
                state,
                action,
                AGENT_FILE_COPY_EVENT_BEGIN_COMMIT,
            ):
                raise SFTPTransferError(
                    action.get('error_code') or AGENT_ERROR_ACTION_NOT_WRITABLE,
                    'The approved file copy could not enter the commit barrier.',
                )
            emit_agent_action_result(state.sid, action, AGENT_STATUS_COMMITTING)

    upload_result = copy_file_between_bridges(
        source_bridge,
        destination_bridge,
        source_file,
        action['destination_upload'],
        before_read_callback=lambda transferred, expected: ensure_copy_still_authorized(
            transferred,
            expected,
        ),
        progress_callback=lambda transferred, expected: ensure_copy_still_authorized(
            transferred,
            expected,
            report_progress=True,
        ),
        pre_commit_callback=begin_copy_commit,
    )
    return {
        'source_terminal_id': state.terminal_id,
        'destination_terminal_id': action['destination_terminal_id'],
        'source_path': source_file['path'],
        'destination_path': upload_result['destination_path'],
        'bytes_copied': upload_result['bytes_written'],
        'conflict_mode': conflict_mode,
        'source_preserved': True,
    }


def fail_agent_file_copy_action(session_token, terminal_id, sid, action_id, action,
                                error_code, *, unexpected=False):
    with agent_lock:
        current_state = get_agent_state(session_token, terminal_id, sid)
        stored_action = current_state.pending_actions.get(action_id) if current_state else None
        current_action = stored_action or action
        audit_state = current_state if stored_action is not None else None
        if current_action.get('status') == AGENT_STATUS_COMMITTING:
            event = (
                AGENT_FILE_COPY_EVENT_PUBLISH_UNKNOWN
                if unexpected or error_code == AGENT_ERROR_FILE_COPY_PUBLISH_OUTCOME_UNKNOWN
                else AGENT_FILE_COPY_EVENT_PUBLISH_FAILED
            )
        else:
            event = AGENT_FILE_COPY_EVENT_EXECUTION_FAILED
        transition_agent_file_copy_action(
            audit_state,
            current_action,
            event,
            error_code=error_code,
        )
        return current_action.get('error_code') or error_code


def execute_agent_file_copy(session_token, terminal_id, sid, action_id):
    with agent_lock:
        state = get_agent_state(session_token, terminal_id, sid)
        action = state.pending_actions.get(action_id) if state else None
        if not state or not action:
            return False, {'error_code': AGENT_ERROR_ACTION_NOT_FOUND}
        _source, _destination, error_code = validate_agent_file_copy_execution(state, action)
        if error_code:
            transition_agent_file_copy_action(
                state,
                action,
                AGENT_FILE_COPY_EVENT_EXECUTION_FAILED,
                error_code=error_code,
            )
            return False, {'error_code': action.get('error_code') or error_code}
        if not transition_agent_file_copy_action(
            state,
            action,
            AGENT_FILE_COPY_EVENT_START,
        ):
            return False, {
                'error_code': action.get('error_code') or AGENT_ERROR_ACTION_NOT_WRITABLE,
            }
        emit_agent_action_result(sid, action, AGENT_STATUS_RUNNING)
    try:
        result = copy_file_between_agent_bridges(state, action)
    except (SFTPTransferError, LocalFileTransferError) as exc:
        failure_code = fail_agent_file_copy_action(
            session_token,
            terminal_id,
            sid,
            action_id,
            action,
            exc.error_code,
        )
        return False, {'error_code': failure_code}
    except Exception:
        failure_code = fail_agent_file_copy_action(
            session_token,
            terminal_id,
            sid,
            action_id,
            action,
            'file_copy_failed',
            unexpected=True,
        )
        return False, {'error_code': failure_code}

    with agent_lock:
        current_state = get_agent_state(session_token, terminal_id, sid)
        stored_action = current_state.pending_actions.get(action_id) if current_state else None
        current_action = stored_action or action
        audit_state = current_state if stored_action is not None else None
        if not transition_agent_file_copy_action(
            audit_state,
            current_action,
            AGENT_FILE_COPY_EVENT_PUBLISH_CONFIRMED,
            result=result,
        ):
            return False, {
                'error_code': current_action.get('error_code') or AGENT_ERROR_ACTION_NOT_WRITABLE,
            }
    return True, result


def execute_agent_file_copy_in_background(session_token, terminal_id, sid, action_id, action):
    try:
        try:
            ok, result = execute_agent_file_copy(
                session_token,
                terminal_id,
                sid,
                action_id,
            )
        except Exception:
            failure_code = fail_agent_file_copy_action(
                session_token,
                terminal_id,
                sid,
                action_id,
                action,
                'file_copy_failed',
                unexpected=True,
            )
            ok, result = False, {'error_code': failure_code}
        status = AGENT_STATUS_COMPLETED if ok else AGENT_STATUS_FAILED
        emit_agent_action_result(sid, action, status, error_code=result.get('error_code'))
        with agent_lock:
            state = get_agent_state(session_token, terminal_id, sid)
            if state:
                emit_agent_state(sid, state)
    finally:
        agent_file_copy_worker_slots.release()


def emit_external_agent_send_action_request(sid, action):
    socketio.emit(AGENT_EVENT_ACTION_REQUEST, public_agent_action(action), room=sid)


def emit_external_agent_send_state(sid, state):
    emit_agent_state(sid, state)


def emit_external_agent_send_action_result(sid, action, status, error_code=None):
    emit_agent_action_result(sid, action, status, error_code=error_code)


external_agent_basic_command_handlers = ExternalAgentBasicCommandHandlers(
    validate_token=validate_external_agent_command_token,
    build_error=external_agent_error,
    build_state_payload=build_external_agent_state_payload,
)


def renew_external_agent_record(record):
    with external_agent_lock:
        renewed = external_agent_attach_store.renew_record(record.get('token_hash')) or record
    emit_external_agent_token_state(renewed)
    return renewed


def attach_external_agent_record(token):
    with external_agent_lock:
        return external_agent_attach_store.mark_attached(token)


def record_external_agent_attached(state, record):
    record_agent_audit_event(
        state,
        AGENT_AUDIT_EXTERNAL_AGENT_ATTACHED,
        external_agent_id=record.get('external_agent_id'),
    )
    emit_external_agent_token_state(record, token_status='attached')


def revoke_external_agent_record(token):
    with agent_lock:
        with external_agent_lock:
            record, error_code = external_agent_attach_store.revoke(token)
            if record:
                remove_external_agent_handoff_for_record(record)
            return record, error_code


def record_external_agent_revoked(state, record):
    cancelled = []
    with agent_lock:
        for candidate_state in agent_states.values():
            if (
                candidate_state.session_token != record.get('session_token')
                or candidate_state.sid != record.get('sid')
            ):
                continue
            for action in candidate_state.pending_actions.values():
                if record.get('external_agent_id') not in {
                    action.get('external_agent_id'),
                    action.get('destination_external_agent_id'),
                }:
                    continue
                if action.get('action_type') == AGENT_ACTION_FILE_COPY:
                    if not transition_agent_file_copy_action(
                        candidate_state,
                        action,
                        AGENT_FILE_COPY_EVENT_CANCEL,
                        error_code=AGENT_ERROR_EXTERNAL_AGENT_REVOKED,
                    ):
                        continue
                elif action.get('status') in AGENT_STATUS_OPEN:
                    action['status'] = AGENT_STATUS_FAILED
                    action['error_code'] = AGENT_ERROR_EXTERNAL_AGENT_REVOKED
                    record_agent_audit(
                        candidate_state,
                        action,
                        AGENT_STATUS_FAILED,
                        error_code=AGENT_ERROR_EXTERNAL_AGENT_REVOKED,
                    )
                else:
                    continue
                cancelled.append((candidate_state.sid, dict(action)))
    record_agent_audit_event(
        state,
        AGENT_AUDIT_EXTERNAL_AGENT_REVOKED,
        external_agent_id=record.get('external_agent_id'),
    )
    for sid, action in cancelled:
        emit_agent_action_failure(sid, action, AGENT_ERROR_EXTERNAL_AGENT_REVOKED)
    emit_external_agent_token_state(record, token_status='revoked')


external_agent_lifecycle_command_handlers = ExternalAgentLifecycleCommandHandlers(
    validate_token=validate_external_agent_command_token,
    build_error=external_agent_error,
    renew_record=renew_external_agent_record,
    build_heartbeat_payload=build_external_agent_heartbeat_payload,
    attach_record=attach_external_agent_record,
    record_attached=record_external_agent_attached,
    build_state_payload=build_external_agent_state_payload,
    revoke_record=revoke_external_agent_record,
    record_revoked=record_external_agent_revoked,
)


external_agent_screen_command_handler = ExternalAgentScreenCommandHandler(
    parse_screen_options=parse_external_agent_screen_options,
    build_screen_wait=build_external_agent_screen_wait_payload,
    build_context=build_agent_context,
    apply_screen_options=apply_external_agent_screen_options,
    summarize_context=summarize_agent_context_for_audit,
    record_audit=record_agent_audit_event,
    build_error=external_agent_error,
    audit_event_type=AGENT_AUDIT_EXTERNAL_AGENT_SCREEN,
)


external_agent_mirror_screen_render_handler = ExternalAgentMirrorScreenRenderHandler(
    build_render_payload=build_external_agent_mirror_screen_render_payload,
    summarize_context=summarize_agent_context_for_audit,
    record_audit=record_agent_audit_event,
    audit_event_type=AGENT_AUDIT_EXTERNAL_AGENT_RENDER,
)


external_agent_render_command_handler = ExternalAgentRenderCommandHandler(
    parse_render_mode=parse_agent_render_mode,
    resolve_render_mode=resolve_agent_render_mode,
    mirror_screen_render_handler=external_agent_mirror_screen_render_handler,
    process_viewport_render=process_external_agent_viewport_render_command,
    build_error=external_agent_error,
    invalid_data_error_code=AGENT_ERROR_ACTION_INVALID_DATA,
    mirror_screen_render_mode=AGENT_RENDER_MODE_MIRROR_SCREEN,
)


external_agent_tail_command_handler = ExternalAgentTailCommandHandler(
    build_tail_waiting=build_external_agent_tail_payload_waiting,
    format_tail=format_external_agent_tail_payload,
    should_strip_ansi=should_external_agent_strip_ansi,
    parse_tail_wait_ms=parse_external_agent_tail_wait_ms,
    record_audit=record_agent_audit_event,
    build_error=external_agent_error,
    audit_event_type=AGENT_AUDIT_EXTERNAL_AGENT_TAIL,
    default_limit=AGENT_EXTERNAL_TAIL_MAX_EVENTS,
)


external_agent_wait_command_handler = ExternalAgentWaitCommandHandler(
    build_wait_payload=build_external_agent_wait_payload,
    record_audit=record_agent_audit_event,
    build_error=external_agent_error,
    audit_event_type=AGENT_AUDIT_EXTERNAL_AGENT_WAIT,
)


external_agent_send_action_executor = ExternalAgentSendActionExecutor(
    validate_record=validate_external_agent_record,
    agent_lock=agent_lock,
    is_context_allowed=is_agent_context_allowed,
    is_human_input_lease_active=is_agent_human_input_lease_active,
    build_terminal_input_action=external_agent_build_terminal_input_action,
    should_submit_after=should_external_agent_submit_after,
    build_action=build_agent_action,
    record_audit=record_agent_audit_event,
    emit_action_request=emit_external_agent_send_action_request,
    emit_state=emit_external_agent_send_state,
    write_terminal_input=write_agent_terminal_input,
    emit_action_result=emit_external_agent_send_action_result,
    get_agent_state=get_agent_state,
    audit_event_type=AGENT_AUDIT_EXTERNAL_AGENT_SEND,
    status_pending_approval=AGENT_STATUS_PENDING_APPROVAL,
    status_completed=AGENT_STATUS_COMPLETED,
    status_failed=AGENT_STATUS_FAILED,
    mode_paused=AGENT_MODE_PAUSED,
    mode_approval_pending=AGENT_MODE_APPROVAL_PENDING,
    mode_direct_active=AGENT_MODE_DIRECT_ACTIVE,
    error_paused=AGENT_ERROR_PAUSED,
    error_privacy_blocked=AGENT_ERROR_PRIVACY_BLOCKED,
    error_human_input_active=AGENT_ERROR_HUMAN_INPUT_ACTIVE,
    error_mode_not_writable=AGENT_ERROR_MODE_NOT_WRITABLE,
)


external_agent_send_response_builder = ExternalAgentSendResponseBuilder(
    public_action=public_agent_action,
    status_pending_approval=AGENT_STATUS_PENDING_APPROVAL,
    status_completed=AGENT_STATUS_COMPLETED,
    status_failed=AGENT_STATUS_FAILED,
)


EXTERNAL_AGENT_COMMAND_AUTH_HANDLERS = {
    'hello': external_agent_basic_command_handlers.process_hello_command,
    'attach': external_agent_lifecycle_command_handlers.process_attach_command,
    'revoke': external_agent_lifecycle_command_handlers.process_revoke_command,
    'heartbeat': external_agent_lifecycle_command_handlers.process_heartbeat_command,
}

EXTERNAL_AGENT_READ_COMMAND_HANDLERS = {
    'screen': external_agent_screen_command_handler.process_screen_command,
    'render': external_agent_render_command_handler.process_render_command,
    'tail': external_agent_tail_command_handler.process_tail_command,
    'wait': external_agent_wait_command_handler.process_wait_command,
}


external_agent_read_command_router = ExternalAgentReadCommandRouter(
    read_handlers=EXTERNAL_AGENT_READ_COMMAND_HANDLERS,
    build_error=external_agent_error,
    is_context_allowed=is_agent_context_allowed,
    get_bridge=get_bridge,
    privacy_blocked_error_code=AGENT_ERROR_PRIVACY_BLOCKED,
    terminal_not_found_error_code=AGENT_ERROR_TERMINAL_NOT_FOUND,
    action_not_allowed_error_code=AGENT_ERROR_ACTION_NOT_ALLOWED,
)

EXTERNAL_AGENT_AUTHENTICATED_COMMAND_HANDLERS = {
    'state': external_agent_basic_command_handlers.process_state_command,
    'action-status': process_external_agent_action_status_command,
    'sequence': process_external_agent_sequence_command,
    'screen': external_agent_read_command_router.process_read_command,
    'render': external_agent_read_command_router.process_read_command,
    'tail': external_agent_read_command_router.process_read_command,
    'wait': external_agent_read_command_router.process_read_command,
    'send': process_external_agent_send_command,
    'send-wait': process_external_agent_send_command,
    'file-copy': process_external_agent_file_copy_command,
}


external_agent_command_dispatcher = ExternalAgentCommandDispatcher(
    command_auth_handlers=EXTERNAL_AGENT_COMMAND_AUTH_HANDLERS,
    authenticated_handlers=EXTERNAL_AGENT_AUTHENTICATED_COMMAND_HANDLERS,
    validate_token=validate_external_agent_command_token,
    build_error=external_agent_error,
    invalid_data_error_code=AGENT_ERROR_ACTION_INVALID_DATA,
    action_not_allowed_error_code=AGENT_ERROR_ACTION_NOT_ALLOWED,
)


def process_external_agent_command(command):
    return external_agent_command_dispatcher.dispatch(command)


@socketio.on(AGENT_EVENT_SUGGESTION_REQUEST)
def on_agent_suggestion_request(data):
    process_agent_terminal_input_proposal(
        data,
        lambda _session_token, _terminal_id, _sid, state, payload: (
            AGENT_BRIDGE.create_terminal_input_action(state, payload)
        ),
    )


@socketio.on(AGENT_EVENT_PROVIDER_RUN_REQUEST)
def on_agent_provider_run_request(data):
    def build_provider_proposal(session_token, terminal_id, sid, state, _payload):
        provider = get_agent_provider()
        provider_metadata = provider.metadata()
        run_id = create_agent_run_id()
        state.run_id = run_id
        record_agent_audit_event(
            state,
            AGENT_AUDIT_PROVIDER_RUN_REQUEST,
            run_id=run_id,
            status=AGENT_RUN_STATUS_REQUESTED,
            **provider_metadata,
        )
        context = build_agent_context(session_token, terminal_id, sid)
        record_agent_audit_event(
            state,
            AGENT_AUDIT_CONTEXT_BUILT,
            context=summarize_agent_context_for_audit(context),
            run_id=run_id,
            **provider_metadata,
        )
        record_agent_audit_event(
            state,
            AGENT_AUDIT_PROVIDER_RUN_START,
            run_id=run_id,
            status=AGENT_RUN_STATUS_RUNNING,
            **provider_metadata,
        )
        proposal = provider.create_terminal_input_proposal(
            context,
            {
                'run_id': run_id,
                'provider_name': provider_metadata['provider_name'],
                'provider_version': provider_metadata['provider_version'],
            },
        )
        if isinstance(proposal, dict):
            proposal = dict(proposal)
            proposal['run_id'] = run_id
            proposal['provider_name'] = provider_metadata['provider_name']
            proposal['provider_version'] = provider_metadata['provider_version']
            proposal['provider_status'] = AGENT_RUN_STATUS_COMPLETED
            if proposal.get('action_type') == AGENT_ACTION_TERMINAL_INPUT:
                record_agent_audit_event(
                    state,
                    AGENT_AUDIT_PROVIDER_RUN_COMPLETE,
                    run_id=run_id,
                    status=AGENT_RUN_STATUS_COMPLETED,
                    **provider_metadata,
                )
        return proposal

    process_agent_terminal_input_proposal(
        data,
        build_provider_proposal,
        invalid_proposal_error=AGENT_ERROR_PROVIDER_INVALID_PROPOSAL,
    )

@socketio.on(AGENT_EVENT_ACTION_APPROVE)
def on_agent_action_approve(data):
    session_token = socket_session_tokens.get(request.sid)
    terminal_id = validate_terminal_id_payload(data)
    if not session_token or not terminal_id or not isinstance(data, dict):
        return
    action_id = data.get('action_id')
    proposal_id = data.get('proposal_id')
    if not isinstance(action_id, str) and not isinstance(proposal_id, str):
        emit_agent_error(request.sid, terminal_id, AGENT_ERROR_ACTION_NOT_FOUND)
        return
    with agent_lock:
        state = get_agent_state(session_token, terminal_id, request.sid)
        if not state:
            emit_agent_error(request.sid, terminal_id, AGENT_ERROR_NOT_ATTACHED)
            return
        action, error_code = validate_agent_action_decision(state, data)
        if error_code:
            emit_agent_decision_error(request.sid, terminal_id, state, action, error_code)
            return
        action_id = action['action_id']
        if state.paused or state.mode == AGENT_MODE_PAUSED:
            emit_agent_action_failure(request.sid, action, AGENT_ERROR_PAUSED)
            emit_agent_state(request.sid, state)
            return
        if not is_agent_context_allowed(state):
            emit_agent_action_failure(request.sid, action, AGENT_ERROR_PRIVACY_BLOCKED)
            emit_agent_state(request.sid, state)
            return
        if action.get('status') != AGENT_STATUS_PENDING_APPROVAL:
            emit_agent_action_result(
                request.sid,
                action,
                action.get('status') or AGENT_STATUS_FAILED,
            )
            emit_agent_state(request.sid, state)
            return
        if action.get('control_epoch') != state.control_epoch:
            emit_agent_action_failure(request.sid, action, AGENT_ERROR_STALE_ACTION)
            emit_agent_state(request.sid, state)
            return
        action_type = action.get('action_type')
        if action_type == AGENT_ACTION_FILE_COPY:
            if not transition_agent_file_copy_action(
                state,
                action,
                AGENT_FILE_COPY_EVENT_BROWSER_APPROVE,
                record_status_audit=False,
            ):
                emit_agent_action_failure(request.sid, action, AGENT_ERROR_ACTION_NOT_PENDING)
                emit_agent_state(request.sid, state)
                return
        else:
            action['status'] = AGENT_STATUS_APPROVED
        record_agent_audit_event(state, AGENT_AUDIT_ACTION_APPROVE, action=action)
        record_agent_audit(state, action, AGENT_STATUS_APPROVED)
        control_epoch = state.control_epoch
        if action_type == AGENT_ACTION_FILE_COPY:
            emit_agent_action_result(request.sid, action, AGENT_STATUS_APPROVED)
            emit_agent_state(request.sid, state)

    if action_type == AGENT_ACTION_TERMINAL_INPUT:
        ok, result = write_agent_terminal_input(
            session_token,
            terminal_id,
            request.sid,
            action_id,
            control_epoch,
            mode_version=action['mode_version'],
            proposal_id=action['proposal_id'],
        )
    elif action_type == AGENT_ACTION_FILE_COPY:
        if not agent_file_copy_worker_slots.acquire(blocking=False):
            failure_code = fail_agent_file_copy_action(
                session_token,
                terminal_id,
                request.sid,
                action_id,
                action,
                AGENT_ERROR_FILE_COPY_BUSY,
            )
            emit_agent_action_result(
                request.sid,
                action,
                AGENT_STATUS_FAILED,
                error_code=failure_code,
            )
            with agent_lock:
                current_state = get_agent_state(session_token, terminal_id, request.sid)
                if current_state:
                    emit_agent_state(request.sid, current_state)
            return
        try:
            socketio.start_background_task(
                execute_agent_file_copy_in_background,
                session_token,
                terminal_id,
                request.sid,
                action_id,
                action,
            )
        except Exception:
            agent_file_copy_worker_slots.release()
            failure_code = fail_agent_file_copy_action(
                session_token,
                terminal_id,
                request.sid,
                action_id,
                action,
                AGENT_ERROR_FILE_COPY_BUSY,
                unexpected=True,
            )
            emit_agent_action_result(
                request.sid,
                action,
                AGENT_STATUS_FAILED,
                error_code=failure_code,
            )
            with agent_lock:
                current_state = get_agent_state(session_token, terminal_id, request.sid)
                if current_state:
                    emit_agent_state(request.sid, current_state)
        return
    else:
        ok, result = False, {'error_code': AGENT_ERROR_ACTION_NOT_ALLOWED}
        with agent_lock:
            action['status'] = AGENT_STATUS_FAILED
            action['error_code'] = AGENT_ERROR_ACTION_NOT_ALLOWED
            record_agent_audit(
                state,
                action,
                AGENT_STATUS_FAILED,
                error_code=AGENT_ERROR_ACTION_NOT_ALLOWED,
            )
    status = AGENT_STATUS_COMPLETED if ok else AGENT_STATUS_FAILED
    emit_agent_action_result(request.sid, action, status, error_code=result.get('error_code'))
    with agent_lock:
        state = get_agent_state(session_token, terminal_id, request.sid)
        if state:
            emit_agent_state(request.sid, state)

@socketio.on(AGENT_EVENT_ACTION_REJECT)
def on_agent_action_reject(data):
    session_token = socket_session_tokens.get(request.sid)
    terminal_id = validate_terminal_id_payload(data)
    if not session_token or not terminal_id or not isinstance(data, dict):
        return
    action_id = data.get('action_id')
    proposal_id = data.get('proposal_id')
    if not isinstance(action_id, str) and not isinstance(proposal_id, str):
        emit_agent_error(request.sid, terminal_id, AGENT_ERROR_ACTION_NOT_FOUND)
        return
    with agent_lock:
        state = get_agent_state(session_token, terminal_id, request.sid)
        if not state:
            emit_agent_error(request.sid, terminal_id, AGENT_ERROR_NOT_ATTACHED)
            return
        action, error_code = validate_agent_action_decision(state, data)
        if error_code:
            emit_agent_decision_error(request.sid, terminal_id, state, action, error_code)
            return
        if action.get('status') != AGENT_STATUS_PENDING_APPROVAL:
            emit_agent_action_result(
                request.sid,
                action,
                action.get('status') or AGENT_STATUS_FAILED,
            )
            emit_agent_state(request.sid, state)
            return
        if action.get('action_type') == AGENT_ACTION_FILE_COPY:
            if not transition_agent_file_copy_action(
                state,
                action,
                AGENT_FILE_COPY_EVENT_BROWSER_REJECT,
                record_status_audit=False,
            ):
                emit_agent_action_failure(request.sid, action, AGENT_ERROR_ACTION_NOT_PENDING)
                emit_agent_state(request.sid, state)
                return
        else:
            action['status'] = AGENT_STATUS_REJECTED
        record_agent_audit_event(state, AGENT_AUDIT_ACTION_REJECT, action=action)
        record_agent_audit(state, action, AGENT_STATUS_REJECTED)
        emit_agent_action_result(request.sid, action, AGENT_STATUS_REJECTED)
        emit_agent_state(request.sid, state)


@socketio.on(AGENT_EVENT_ACTION_CANCEL)
def on_agent_action_cancel(data):
    session_token = socket_session_tokens.get(request.sid)
    terminal_id = validate_terminal_id_payload(data)
    if not session_token or not terminal_id or not isinstance(data, dict):
        return
    action_id = data.get('action_id')
    proposal_id = data.get('proposal_id')
    if not isinstance(action_id, str) and not isinstance(proposal_id, str):
        emit_agent_error(request.sid, terminal_id, AGENT_ERROR_ACTION_NOT_FOUND)
        return
    with agent_lock:
        state = get_agent_state(session_token, terminal_id, request.sid)
        if not state:
            emit_agent_error(request.sid, terminal_id, AGENT_ERROR_NOT_ATTACHED)
            return
        action, error_code = validate_agent_action_decision(state, data)
        if error_code:
            emit_agent_decision_error(request.sid, terminal_id, state, action, error_code)
            return
        if action.get('action_type') != AGENT_ACTION_FILE_COPY:
            emit_agent_action_failure(request.sid, action, AGENT_ERROR_ACTION_NOT_ALLOWED)
            emit_agent_state(request.sid, state)
            return
        if action.get('status') not in {AGENT_STATUS_APPROVED, AGENT_STATUS_RUNNING}:
            emit_agent_action_result(
                request.sid,
                action,
                action.get('status') or AGENT_STATUS_FAILED,
            )
            emit_agent_state(request.sid, state)
            return
        if not transition_agent_file_copy_action(
            state,
            action,
            AGENT_FILE_COPY_EVENT_CANCEL,
            error_code=AGENT_ERROR_FILE_COPY_CANCELLED,
        ):
            emit_agent_action_result(
                request.sid,
                action,
                action.get('status') or AGENT_STATUS_FAILED,
            )
            emit_agent_state(request.sid, state)
            return
        record_agent_audit_event(state, AGENT_AUDIT_ACTION_CANCEL, action=action)
        emit_agent_action_result(
            request.sid,
            action,
            AGENT_STATUS_FAILED,
            error_code=AGENT_ERROR_FILE_COPY_CANCELLED,
        )
        emit_agent_state(request.sid, state)


@socketio.on(AGENT_EVENT_VIEWPORT_SNAPSHOT)
def on_agent_viewport_snapshot(data):
    session_token = socket_session_tokens.get(request.sid)
    snapshot, error_code = validate_agent_viewport_snapshot_payload(data)
    terminal_id = snapshot['terminal_id'] if snapshot else validate_terminal_id_payload(data)
    if not session_token or not terminal_id:
        return
    result_payload = {
        'terminal_id': terminal_id,
        'status': 'failed',
    }
    if error_code:
        result_payload['error_code'] = error_code
        socketio.emit(AGENT_EVENT_VIEWPORT_SNAPSHOT_RESULT, result_payload, room=request.sid)
        return

    bridge = get_allowed_bridge(session_token, terminal_id, request.sid, emit_error=True)
    if not bridge:
        result_payload['error_code'] = AGENT_ERROR_TERMINAL_NOT_FOUND
        socketio.emit(AGENT_EVENT_VIEWPORT_SNAPSHOT_RESULT, result_payload, room=request.sid)
        return
    if request.sid not in bridge.attached_sids:
        result_payload['error_code'] = AGENT_ERROR_NOT_ATTACHED
        socketio.emit(AGENT_EVENT_VIEWPORT_SNAPSHOT_RESULT, result_payload, room=request.sid)
        return
    with agent_lock:
        state = get_agent_state(session_token, terminal_id, request.sid)
        policy_error = get_agent_viewport_snapshot_policy_error(state)
    if policy_error:
        agent_viewport_snapshot_store.discard(session_token, terminal_id=terminal_id, sid=request.sid)
        result_payload['error_code'] = policy_error
        socketio.emit(AGENT_EVENT_VIEWPORT_SNAPSHOT_RESULT, result_payload, room=request.sid)
        return

    stored, store_error = agent_viewport_snapshot_store.put(
        session_token,
        terminal_id,
        request.sid,
        snapshot,
    )
    if store_error:
        result_payload.update({
            'status': 'stale' if store_error == AGENT_ERROR_SNAPSHOT_STALE else 'failed',
            'error_code': store_error,
            'snapshot_seq': snapshot.get('snapshot_seq'),
        })
        socketio.emit(AGENT_EVENT_VIEWPORT_SNAPSHOT_RESULT, result_payload, room=request.sid)
        return

    socketio.emit(
        AGENT_EVENT_VIEWPORT_SNAPSHOT_RESULT,
        {
            'terminal_id': terminal_id,
            'status': 'accepted',
            'snapshot_seq': stored['snapshot_seq'],
            'cols': stored['cols'],
            'rows': stored['rows'],
            'line_count': stored['line_count'],
            'byte_length': stored['byte_length'],
            'stored_at': stored['stored_at'],
        },
        room=request.sid,
    )

@socketio.on(AGENT_EVENT_VIEWPORT_RENDER_RESULT)
def on_agent_viewport_render_result(data):
    session_token = socket_session_tokens.get(request.sid)
    terminal_id = validate_terminal_id_payload(data)
    request_id = data.get('request_id') if isinstance(data, dict) else None
    if not session_token or not terminal_id or not isinstance(request_id, str):
        return
    bridge = get_allowed_bridge(session_token, terminal_id, request.sid, emit_error=True)
    if not bridge or request.sid not in bridge.attached_sids:
        agent_viewport_render_request_store.fail(
            session_token,
            terminal_id,
            request.sid,
            request_id,
            AGENT_ERROR_TERMINAL_NOT_FOUND if not bridge else AGENT_ERROR_NOT_ATTACHED,
        )
        return
    with agent_lock:
        state = get_agent_state(session_token, terminal_id, request.sid)
        if (
            not state
            or state.paused
            or state.mode == AGENT_MODE_PAUSED
            or state.mode == AGENT_MODE_DISABLED
            or not is_agent_context_allowed(state)
        ):
            if not state:
                error_code = AGENT_ERROR_NOT_ATTACHED
            elif state.paused or state.mode == AGENT_MODE_PAUSED:
                error_code = AGENT_ERROR_PAUSED
            elif state.mode == AGENT_MODE_DISABLED:
                error_code = AGENT_ERROR_EXTERNAL_AGENT_DISABLED
            else:
                error_code = AGENT_ERROR_PRIVACY_BLOCKED
            agent_viewport_render_request_store.fail(
                session_token,
                terminal_id,
                request.sid,
                request_id,
                error_code,
            )
            return
    agent_viewport_render_request_store.resolve(
        session_token,
        terminal_id,
        request.sid,
        data,
    )


def start_terminal_backend(sid, session_token, payload, start_token):
    terminal_id = payload['terminal_id']
    with terminal_start_lock:
        if not is_current_terminal_start(session_token, terminal_id, start_token):
            return
        pending_backend_actions.discard(sid)
    replacing_existing = get_bridge(session_token, terminal_id) is not None
    if not replacing_existing and len(bridges.get(session_token, {})) >= MAX_TERMINALS_PER_CLIENT:
        emit_connection_error(
            sid,
            'Terminal limit reached.',
            error_code='terminal_limit_reached',
            terminal_id=terminal_id,
            attempt_id=payload.get('attempt_id'),
        )
        finish_terminal_start(session_token, terminal_id, start_token)
        return

    connection_type = payload['connection_type']
    plugin = TERMINAL_BACKEND_REGISTRY.get(connection_type)
    if not plugin:
        emit_connection_error(
            sid,
            'Connection type must be ssh, local_shell, uart, or telnet.',
            error_code='invalid_start_ssh_payload',
            terminal_id=terminal_id,
            attempt_id=payload.get('attempt_id'),
        )
        finish_terminal_start(session_token, terminal_id, start_token)
        return
    cols = 80
    rows = 24
    bridge = None
    try:
        bridge = plugin.create_bridge(session_token, terminal_id, payload)
        if not isinstance(bridge, TerminalBridge):
            raise TypeError('Backend did not return a terminal bridge.')
        if bridge.connection_type != connection_type:
            raise ValueError('Backend returned a bridge with a mismatched connection type.')
        bridge.agent_notes = payload.get('agent_notes', '')
        bridge.agent_mode_limit = payload.get('agent_mode_limit')
        bridge.history_scale = AGENT_HISTORY_SCALES[payload.get('agent_history', 'standard')]
        if isinstance(bridge, SSHBridge):
            bridge.set_browser_signer_sid(sid)
        bridge.attach(sid)
        with terminal_start_lock:
            if not is_current_terminal_start(session_token, terminal_id, start_token):
                close_bridge(bridge)
                return
            pending_terminal_bridges[(session_token, terminal_id)] = bridge
        success, result = plugin.connect_bridge(bridge, payload, cols, rows)
    except Exception as exc:
        log_message(f"[!] Backend start error for {connection_type}: {exc}")
        close_bridge(bridge)
        if finish_terminal_start(session_token, terminal_id, start_token):
            emit_connection_error(
                sid,
                'Connection failed.',
                error_code='backend_start_failed',
                terminal_id=terminal_id,
                attempt_id=payload.get('attempt_id'),
            )
        return

    if success:
        with terminal_start_lock:
            current = is_current_terminal_start(session_token, terminal_id, start_token)
            authorized = socket_session_tokens.get(sid) == session_token
            if current:
                finish_terminal_start(session_token, terminal_id, start_token)
            if current and authorized:
                previous = pop_bridge(session_token, terminal_id)
                close_terminal_bridge(session_token, terminal_id)
                bridge.update_terminal_size(cols, rows)
                set_bridge(session_token, terminal_id, bridge)
                if bridge.agent_mode_limit:
                    # A permission change racing this replacement was checked against the old terminal.
                    invalidate_agent_states(session_token, terminal_id=terminal_id, reason=AGENT_REASON_TERMINAL_CLOSED)
            else:
                previous = None
        close_bridge(previous)
        if not current or not authorized:
            close_bridge(bridge)
            return
        connected_payload = {'message_type': 'ssh_connected'}
        if payload.get('attempt_id'):
            connected_payload['attempt_id'] = payload['attempt_id']
        connected_payload.update(bridge.metadata())
        bridge.emit_output(connected_payload)
        socketio.start_background_task(target=bridge.read_loop)
        return

    with terminal_start_lock:
        if (not is_current_terminal_start(session_token, terminal_id, start_token)
                or socket_session_tokens.get(sid) != session_token):
            finish_terminal_start(session_token, terminal_id, start_token)
            failure = None
        else:
            failure = plugin.build_connection_failure(sid, bridge, payload, result)
            finish_terminal_start(session_token, terminal_id, start_token)
            emit_connection_error(
                sid, failure['message'], error_code=failure.get('error_code'),
                action_type=failure.get('action_type'), action_message=failure.get('action_message'),
                action_question=failure.get('action_question'), action_id=failure.get('action_id'),
                terminal_id=terminal_id, attempt_id=payload.get('attempt_id'),
                route_context=result.get('route_context') if isinstance(result, dict) else None)
    close_bridge(bridge)


@socketio.on(SSH_BROWSER_SIGN_RESPONSE_EVENT)
def on_ssh_browser_sign_response(data):
    session_token = socket_session_tokens.get(request.sid)
    if not session_token:
        return
    error_code = browser_ssh_sign_request_store.resolve(session_token, request.sid, data)
    if error_code:
        socketio.emit(
            'ssh_browser_sign_status',
            {
                'status': 'failed',
                'request_id': data.get('request_id') if isinstance(data, dict) else None,
                'error_code': error_code,
            },
            room=request.sid,
        )


def public_files_copy_job(job):
    payload = {
        'request_id': job['request_id'],
        'copy_id': job['copy_id'],
        'status': job['status'],
        'revision': job.get('revision', 0),
        'source_terminal_id': job['source_terminal_id'],
        'destination_terminal_id': job['destination_terminal_id'],
        'source_endpoint': job['source_file'].get('endpoint'),
        'destination_endpoint': job['destination_upload'].get('endpoint'),
        'source_path': job['source_file']['path'],
        'destination_path': job['destination_upload']['destination_path'],
        'source_size': job['source_file']['size'],
        'bytes_copied': job.get('bytes_copied', 0),
        'total_bytes': job['source_file']['size'],
        'conflict_mode': job['conflict_mode'],
        'source_preserved': True,
    }
    if job.get('error_code'):
        payload['error_code'] = job['error_code']
    if job.get('message'):
        payload['message'] = job['message']
    if isinstance(job.get('result'), dict):
        payload['result'] = dict(job['result'])
    return payload


def emit_files_copy_job(job):
    socketio.emit(FILES_COPY_RESULT_EVENT, public_files_copy_job(job), room=job['sid'])


def transition_files_copy_job(job, event, *, error_code=None, message=None, result=None):
    target_status = FILES_COPY_TRANSITIONS.get(job.get('status'), {}).get(event)
    if not target_status:
        return False
    job['status'] = target_status
    job['revision'] = job.get('revision', 0) + 1
    if target_status == 'failed':
        job['error_code'] = error_code or 'files_copy_failed'
        job['message'] = message or 'The Files copy failed.'
    elif target_status == 'cancelled':
        job['message'] = message or 'File copy cancelled before publishing.'
        job.pop('error_code', None)
        job.pop('result', None)
    elif target_status == 'completed':
        job['result'] = dict(result or {})
        job.pop('error_code', None)
        job.pop('message', None)
    return True


def trim_files_copy_jobs_locked(now=None):
    now = time.monotonic() if now is None else now
    for copy_id, job in list(files_copy_jobs.items()):
        if job.get('status') in {'cancelled', 'completed', 'failed'} and job.get('expires_at', 0) <= now:
            files_copy_jobs.pop(copy_id, None)
    completed = [
        (copy_id, job)
        for copy_id, job in files_copy_jobs.items()
        if job.get('status') in {'cancelled', 'completed', 'failed'}
    ]
    while len(files_copy_jobs) >= FILES_COPY_JOB_MAX_RECORDS and completed:
        copy_id, _job = min(completed, key=lambda item: item[1].get('completed_at', 0))
        files_copy_jobs.pop(copy_id, None)
        completed = [item for item in completed if item[0] != copy_id]
    for request_key, record in list(files_copy_requests.items()):
        copy_id = record.get('copy_id')
        if copy_id and copy_id not in files_copy_jobs:
            files_copy_requests.pop(request_key, None)
        elif not copy_id and record.get('created_at', 0) + FILES_COPY_JOB_TTL_SECONDS <= now:
            files_copy_requests.pop(request_key, None)


def validate_files_copy_job(job, *, require_running=True):
    if not isinstance(job, dict):
        return None, None, 'files_copy_not_found'
    if require_running and job.get('status') != 'running':
        return None, None, job.get('error_code') or 'files_copy_not_running'
    session_token = job.get('session_token')
    sid = job.get('sid')
    if socket_session_tokens.get(sid) != session_token:
        return None, None, 'files_copy_browser_disconnected'
    source_bridge = get_bridge(session_token, job.get('source_terminal_id'))
    destination_bridge = get_bridge(session_token, job.get('destination_terminal_id'))
    if (
        source_bridge is not job.get('source_bridge')
        or destination_bridge is not job.get('destination_bridge')
    ):
        return None, None, 'files_copy_terminal_changed'
    if source_bridge is destination_bridge:
        return None, None, 'files_copy_same_terminal'
    if not is_files_bridge(source_bridge) or not is_files_bridge(destination_bridge):
        return None, None, 'files_unavailable'
    if (
        not is_terminal_bridge_allowed_for_sid(source_bridge, sid)
        or not is_terminal_bridge_allowed_for_sid(destination_bridge, sid)
    ):
        return None, None, 'files_copy_not_authorized'
    return source_bridge, destination_bridge, None


def execute_files_copy_job(job):
    last_progress_emit = {'bytes': 0, 'at': time.monotonic()}

    def ensure_copy_available(_transferred, _expected_size):
        with files_copy_jobs_lock:
            _source, _destination, error_code = validate_files_copy_job(job)
        if error_code:
            raise SFTPTransferError(error_code, 'The Files copy is no longer authorized.')

    def report_copy_progress(transferred, expected_size):
        now = time.monotonic()
        with files_copy_jobs_lock:
            _source, _destination, error_code = validate_files_copy_job(job)
            if error_code:
                raise SFTPTransferError(error_code, 'The Files copy is no longer authorized.')
            job['bytes_copied'] = transferred
            should_emit = (
                transferred >= expected_size
                or transferred - last_progress_emit['bytes'] >= AGENT_FILE_COPY_PROGRESS_EMIT_BYTES
                or now - last_progress_emit['at'] >= AGENT_FILE_COPY_PROGRESS_EMIT_SECONDS
            )
            if should_emit:
                last_progress_emit['bytes'] = transferred
                last_progress_emit['at'] = now
                job['revision'] += 1
                emit_files_copy_job(job)

    def begin_copy_commit(_transferred, _expected_size):
        with files_copy_jobs_lock:
            _source, _destination, error_code = validate_files_copy_job(job)
            if error_code:
                raise SFTPTransferError(error_code, 'The Files copy is no longer authorized.')
            if not transition_files_copy_job(job, FILES_COPY_EVENT_BEGIN_COMMIT):
                raise SFTPTransferError(
                    'files_copy_invalid_transition',
                    'The Files copy could not enter the commit barrier.',
                )
            emit_files_copy_job(job)

    try:
        upload_result = copy_file_between_bridges(
            job['source_bridge'],
            job['destination_bridge'],
            job['source_file'],
            job['destination_upload'],
            before_read_callback=ensure_copy_available,
            progress_callback=report_copy_progress,
            pre_commit_callback=begin_copy_commit,
        )
    except (SFTPTransferError, LocalFileTransferError) as exc:
        with files_copy_jobs_lock:
            transitioned = transition_files_copy_job(
                job,
                FILES_COPY_EVENT_FAIL,
                error_code=exc.error_code,
                message=str(exc),
            )
            if transitioned:
                job['completed_at'] = time.monotonic()
                job['expires_at'] = job['completed_at'] + FILES_COPY_JOB_TTL_SECONDS
                emit_files_copy_job(job)
    except Exception as exc:
        log_message(f'[files] Copy failed unexpectedly: {type(exc).__name__}')
        with files_copy_jobs_lock:
            transitioned = transition_files_copy_job(
                job,
                FILES_COPY_EVENT_FAIL,
                error_code='files_copy_failed',
                message='The Files copy failed unexpectedly.',
            )
            if transitioned:
                job['completed_at'] = time.monotonic()
                job['expires_at'] = job['completed_at'] + FILES_COPY_JOB_TTL_SECONDS
                emit_files_copy_job(job)
    else:
        with files_copy_jobs_lock:
            job['bytes_copied'] = upload_result['bytes_written']
            if not transition_files_copy_job(
                job,
                FILES_COPY_EVENT_COMPLETE,
                result={
                    'destination_path': upload_result['destination_path'],
                    'bytes_copied': upload_result['bytes_written'],
                    'source_preserved': True,
                },
            ):
                transitioned = transition_files_copy_job(
                    job,
                    FILES_COPY_EVENT_FAIL,
                    error_code='files_copy_invalid_transition',
                    message='The Files copy reached an invalid completion state.',
                )
                log_message('[files] Copy could not enter the completed state.')
            else:
                transitioned = True
            if transitioned:
                job['completed_at'] = time.monotonic()
                job['expires_at'] = job['completed_at'] + FILES_COPY_JOB_TTL_SECONDS
                emit_files_copy_job(job)
    finally:
        agent_file_copy_worker_slots.release()


@socketio.on(FILES_COPY_REQUEST_EVENT)
def on_files_copy_request(data):
    session_token = socket_session_tokens.get(request.sid)
    request_id = data.get('request_id') if isinstance(data, dict) else None
    source_terminal_id = validate_terminal_id_payload({
        'terminal_id': data.get('source_terminal_id') if isinstance(data, dict) else None,
    })
    destination_terminal_id = validate_terminal_id_payload({
        'terminal_id': data.get('destination_terminal_id') if isinstance(data, dict) else None,
    })
    if (
        not session_token
        or not isinstance(request_id, str)
        or not request_id
        or len(request_id) > 128
        or not source_terminal_id
        or not destination_terminal_id
    ):
        return

    def emit_request_result(payload):
        socketio.emit(
            FILES_COPY_RESULT_EVENT,
            {'request_id': request_id, **payload},
            room=request.sid,
        )

    source_bridge = get_allowed_bridge(session_token, source_terminal_id, request.sid, emit_error=True)
    destination_bridge = get_allowed_bridge(
        session_token,
        destination_terminal_id,
        request.sid,
        emit_error=True,
    )
    if source_bridge is destination_bridge:
        emit_request_result({
            'status': 'failed',
            'error_code': 'files_copy_same_terminal',
            'message': 'Choose a different destination terminal.',
        })
        return
    if not is_files_bridge(source_bridge) or not is_files_bridge(destination_bridge):
        emit_request_result({
            'status': 'failed',
            'error_code': 'files_unavailable',
            'message': 'Files is unavailable for the selected terminal.',
        })
        return
    conflict_mode = data.get('conflict_mode', 'ask')
    if conflict_mode not in {'ask', 'keep_both', 'replace'}:
        emit_request_result({
            'status': 'failed',
            'error_code': 'files_copy_invalid_conflict_mode',
            'message': 'Copy conflict mode is invalid.',
        })
        return
    destination_directory = data.get('destination_directory')
    destination_filename = data.get('destination_filename')
    if not isinstance(destination_directory, str) or not isinstance(destination_filename, str):
        emit_request_result({
            'status': 'failed',
            'error_code': 'files_copy_invalid_destination',
            'message': 'Copy destination is invalid.',
        })
        return
    try:
        source_file_id = parse_sftp_file_reference_id({'file_id': data.get('source_file_id')})
    except SFTPTransferError as exc:
        emit_request_result({
            'status': 'failed',
            'error_code': exc.error_code,
            'message': str(exc),
        })
        return
    request_key = (request.sid, request_id)
    request_fingerprint = (
        source_terminal_id,
        source_file_id,
        destination_terminal_id,
        destination_directory,
        destination_filename,
        conflict_mode,
    )
    with files_copy_jobs_lock:
        trim_files_copy_jobs_locked()
        existing_request = files_copy_requests.get(request_key)
        if existing_request:
            existing_copy_id = existing_request.get('copy_id')
            existing_job = files_copy_jobs.get(existing_copy_id) if existing_copy_id else None
            duplicate_payload = (
                public_files_copy_job(existing_job)
                if existing_job and existing_request.get('fingerprint') == request_fingerprint
                else None
            )
            duplicate_mismatch = existing_request.get('fingerprint') != request_fingerprint
        else:
            files_copy_requests[request_key] = {
                'fingerprint': request_fingerprint,
                'copy_id': None,
                'created_at': time.monotonic(),
            }
            duplicate_payload = None
            duplicate_mismatch = False
    if existing_request:
        if duplicate_mismatch:
            emit_request_result({
                'status': 'failed',
                'error_code': 'files_copy_request_reused',
                'message': 'This Files copy request id was already used for another operation.',
            })
        elif duplicate_payload:
            socketio.emit(FILES_COPY_RESULT_EVENT, duplicate_payload, room=request.sid)
        else:
            emit_request_result({'status': 'preparing'})
        return

    def discard_request_reservation():
        with files_copy_jobs_lock:
            current = files_copy_requests.get(request_key)
            if current and current.get('fingerprint') == request_fingerprint:
                files_copy_requests.pop(request_key, None)

    try:
        source_file = resolve_bridge_file_reference(
            source_bridge,
            source_file_id,
        )
        upload = prepare_bridge_upload(
            destination_bridge,
            destination_directory,
            destination_filename,
            conflict_mode,
        )
        # Ask about an existing destination before waiting for a busy source's
        # transfer lock. Revalidate the source after the user chooses an action.
        if upload.get('status') != 'conflict':
            source_file = prepare_current_bridge_file(source_bridge, source_file)
        validate_distinct_file_copy_target(
            source_bridge,
            destination_bridge,
            source_file,
            upload,
        )
    except (SFTPTransferError, LocalFileTransferError) as exc:
        discard_request_reservation()
        emit_request_result({
            'status': 'failed',
            'error_code': exc.error_code,
            'message': str(exc),
        })
        return
    if upload.get('status') == 'conflict':
        discard_request_reservation()
        emit_request_result({
            'status': 'conflict',
            'source_terminal_id': source_terminal_id,
            'destination_terminal_id': destination_terminal_id,
            'source_path': source_file['path'],
            'destination_path': upload['destination_path'],
            'source_size': source_file['size'],
            'existing_size': upload.get('existing_size'),
        })
        return
    if not agent_file_copy_worker_slots.acquire(blocking=False):
        discard_request_reservation()
        emit_request_result({
            'status': 'failed',
            'error_code': AGENT_ERROR_FILE_COPY_BUSY,
            'message': 'No Files copy worker is currently available.',
        })
        return
    copy_id = 'filesc_' + secrets.token_urlsafe(12)
    job = {
        'request_id': request_id,
        'copy_id': copy_id,
        'session_token': session_token,
        'sid': request.sid,
        'source_terminal_id': source_terminal_id,
        'destination_terminal_id': destination_terminal_id,
        'source_bridge': source_bridge,
        'destination_bridge': destination_bridge,
        'source_file': source_file,
        'destination_upload': upload,
        'conflict_mode': 'fail' if conflict_mode == 'ask' else conflict_mode,
        'status': 'running',
        'bytes_copied': 0,
        'revision': 0,
        'created_at': time.monotonic(),
    }
    try:
        with files_copy_jobs_lock:
            trim_files_copy_jobs_locked()
            if len(files_copy_jobs) >= FILES_COPY_JOB_MAX_RECORDS:
                raise RuntimeError('files_copy_job_store_full')
            files_copy_jobs[copy_id] = job
            files_copy_requests[request_key]['copy_id'] = copy_id
            emit_files_copy_job(job)
        socketio.start_background_task(execute_files_copy_job, job)
    except Exception:
        with files_copy_jobs_lock:
            stored_job = files_copy_jobs.get(copy_id)
            if stored_job is job and transition_files_copy_job(
                job,
                FILES_COPY_EVENT_FAIL,
                error_code='files_copy_start_failed',
                message='The Files copy could not be started.',
            ):
                job['completed_at'] = time.monotonic()
                job['expires_at'] = job['completed_at'] + FILES_COPY_JOB_TTL_SECONDS
                stored_failure = True
            else:
                files_copy_jobs.pop(copy_id, None)
                files_copy_requests.pop(request_key, None)
                stored_failure = False
        agent_file_copy_worker_slots.release()
        if stored_failure:
            emit_files_copy_job(job)
        else:
            emit_request_result({
                'status': 'failed',
                'error_code': 'files_copy_start_failed',
                'message': 'The Files copy could not be started.',
            })


@socketio.on(FILES_COPY_CANCEL_REQUEST_EVENT)
def on_files_copy_cancel_request(data):
    session_token = socket_session_tokens.get(request.sid)
    copy_id = data.get('copy_id') if isinstance(data, dict) else None
    if (
        not session_token
        or not isinstance(copy_id, str)
        or not copy_id
        or len(copy_id) > 128
    ):
        return
    with files_copy_jobs_lock:
        trim_files_copy_jobs_locked()
        job = files_copy_jobs.get(copy_id)
        if (
            not job
            or job.get('session_token') != session_token
            or job.get('sid') != request.sid
        ):
            return
        if transition_files_copy_job(job, FILES_COPY_EVENT_CANCEL):
            job['completed_at'] = time.monotonic()
            job['expires_at'] = job['completed_at'] + FILES_COPY_JOB_TTL_SECONDS
        payload = public_files_copy_job(job)
        if job.get('status') == 'committing':
            payload['message'] = 'Publishing has started and can no longer be cancelled.'
        socketio.emit(FILES_COPY_RESULT_EVENT, payload, room=request.sid)


def emit_sftp_result(event_name, sid, request_id, terminal_id, *, result=None, error=None):
    payload = {
        'request_id': request_id,
        'terminal_id': terminal_id,
    }
    if error:
        payload.update({
            'status': 'failed',
            'error_code': getattr(error, 'error_code', 'files_failed'),
            'message': str(error),
        })
    elif result:
        payload.update(result)
    socketio.emit(event_name, payload, room=sid)


@socketio.on(SFTP_BROWSE_REQUEST_EVENT)
def on_sftp_browse_request(data):
    session_token = socket_session_tokens.get(request.sid)
    terminal_id = validate_terminal_id_payload(data)
    request_id = data.get('request_id') if isinstance(data, dict) else None
    if not session_token or not terminal_id or not isinstance(request_id, str) or len(request_id) > 128:
        return
    bridge = get_allowed_bridge(session_token, terminal_id, request.sid, emit_error=True)
    if not is_files_bridge(bridge):
        emit_sftp_result(
            SFTP_BROWSE_RESULT_EVENT,
            request.sid,
            request_id,
            terminal_id,
            error=SFTPTransferError('files_unavailable', 'Files is unavailable for this terminal.'),
        )
        return
    path = data.get('path')
    child = data.get('child')
    parent = data.get('parent') is True
    if path is not None and not isinstance(path, str):
        return
    if child is not None and not isinstance(child, str):
        return
    try:
        result = browse_bridge_files(bridge, path, child=child, parent=parent)
        result.update({
            'status': 'ready',
            'max_upload_bytes': SFTP_MAX_UPLOAD_BYTES,
        })
        emit_sftp_result(
            SFTP_BROWSE_RESULT_EVENT,
            request.sid,
            request_id,
            terminal_id,
            result=result,
        )
    except (SFTPTransferError, LocalFileTransferError) as exc:
        emit_sftp_result(
            SFTP_BROWSE_RESULT_EVENT,
            request.sid,
            request_id,
            terminal_id,
            error=exc,
        )


@socketio.on(SFTP_UPLOAD_TICKET_REQUEST_EVENT)
def on_sftp_upload_ticket_request(data):
    session_token = socket_session_tokens.get(request.sid)
    terminal_id = validate_terminal_id_payload(data)
    request_id = data.get('request_id') if isinstance(data, dict) else None
    if not session_token or not terminal_id or not isinstance(request_id, str) or len(request_id) > 128:
        return
    bridge = get_allowed_bridge(session_token, terminal_id, request.sid, emit_error=True)
    if not is_files_bridge(bridge):
        emit_sftp_result(
            SFTP_UPLOAD_TICKET_RESULT_EVENT,
            request.sid,
            request_id,
            terminal_id,
            error=SFTPTransferError('files_unavailable', 'Files is unavailable for this terminal.'),
        )
        return
    directory = data.get('directory')
    filename = data.get('filename')
    conflict_mode = data.get('conflict_mode', 'ask')
    size = data.get('size')
    if not isinstance(directory, str) or not isinstance(filename, str) or isinstance(size, bool):
        return
    try:
        size = int(size)
    except (TypeError, ValueError):
        return
    if size < 0 or size > SFTP_MAX_UPLOAD_BYTES:
        emit_sftp_result(
            SFTP_UPLOAD_TICKET_RESULT_EVENT,
            request.sid,
            request_id,
            terminal_id,
            error=SFTPTransferError('sftp_upload_too_large', 'The selected file exceeds the configured upload limit.'),
        )
        return
    try:
        upload = prepare_bridge_upload(bridge, directory, filename, conflict_mode)
        if upload['status'] == 'conflict':
            emit_sftp_result(
                SFTP_UPLOAD_TICKET_RESULT_EVENT,
                request.sid,
                request_id,
                terminal_id,
                result=upload,
            )
            return
        ticket, record = sftp_upload_ticket_store.create(
            session_token,
            terminal_id,
            request.sid,
            bridge,
            upload,
            size,
        )
        emit_sftp_result(
            SFTP_UPLOAD_TICKET_RESULT_EVENT,
            request.sid,
            request_id,
            terminal_id,
            result={
                'status': 'ready',
                'upload_id': record['upload_id'],
                'upload_url': f'/sftp/upload/{ticket}',
                'destination_path': upload['destination_path'],
                'filename': upload['filename'],
                'endpoint': upload['endpoint'],
                'expires_in_seconds': SFTP_UPLOAD_TICKET_TTL_SECONDS,
            },
        )
    except (SFTPTransferError, LocalFileTransferError) as exc:
        emit_sftp_result(
            SFTP_UPLOAD_TICKET_RESULT_EVENT,
            request.sid,
            request_id,
            terminal_id,
            error=exc,
        )


def parse_sftp_file_reference_id(data):
    if not isinstance(data, dict) or not isinstance(data.get('file_id'), str) or len(data['file_id']) > 128:
        raise SFTPTransferError('sftp_invalid_file_request', 'Remote file request is invalid.')
    return data['file_id']


@socketio.on(SFTP_DOWNLOAD_TICKET_REQUEST_EVENT)
def on_sftp_download_ticket_request(data):
    session_token = socket_session_tokens.get(request.sid)
    terminal_id = validate_terminal_id_payload(data)
    request_id = data.get('request_id') if isinstance(data, dict) else None
    if not session_token or not terminal_id or not isinstance(request_id, str) or len(request_id) > 128:
        return
    bridge = get_allowed_bridge(session_token, terminal_id, request.sid, emit_error=True)
    if not is_files_bridge(bridge):
        emit_sftp_result(
            SFTP_DOWNLOAD_TICKET_RESULT_EVENT,
            request.sid,
            request_id,
            terminal_id,
            error=SFTPTransferError('files_unavailable', 'Files is unavailable for this terminal.'),
        )
        return
    try:
        file_snapshot = resolve_bridge_file_reference(bridge, parse_sftp_file_reference_id(data))
        file_snapshot = prepare_current_bridge_file(bridge, file_snapshot)
        ticket, record = sftp_download_ticket_store.create(
            session_token,
            terminal_id,
            request.sid,
            bridge,
            file_snapshot,
        )
        log_message(
            f'[sftp] Download ticket ready: download_id={record["download_id"]} terminal={terminal_id} '
            f'expected_bytes={file_snapshot["size"]}'
        )
        emit_sftp_result(
            SFTP_DOWNLOAD_TICKET_RESULT_EVENT,
            request.sid,
            request_id,
            terminal_id,
            result={
                'status': 'ready',
                'download_url': f'/sftp/download/{ticket}',
                'download_id': record['download_id'],
                'path': file_snapshot['path'],
                'filename': file_snapshot['filename'],
                'size': file_snapshot['size'],
                'expires_in_seconds': SFTP_DOWNLOAD_TICKET_TTL_SECONDS,
                'endpoint': record['file']['endpoint'],
            },
        )
    except (SFTPTransferError, LocalFileTransferError) as exc:
        log_message(
            f'[sftp] Download ticket failed: terminal={terminal_id} '
            f'error_code={exc.error_code}'
        )
        emit_sftp_result(
            SFTP_DOWNLOAD_TICKET_RESULT_EVENT,
            request.sid,
            request_id,
            terminal_id,
            error=exc,
        )


@socketio.on(SFTP_FILE_ACTION_REQUEST_EVENT)
def on_sftp_file_action_request(data):
    session_token = socket_session_tokens.get(request.sid)
    terminal_id = validate_terminal_id_payload(data)
    request_id = data.get('request_id') if isinstance(data, dict) else None
    if not session_token or not terminal_id or not isinstance(request_id, str) or len(request_id) > 128:
        return
    bridge = get_allowed_bridge(session_token, terminal_id, request.sid, emit_error=True)
    if not is_files_bridge(bridge):
        emit_sftp_result(
            SFTP_FILE_ACTION_RESULT_EVENT,
            request.sid,
            request_id,
            terminal_id,
            error=SFTPTransferError('files_unavailable', 'Files is unavailable for this terminal.'),
        )
        return
    action = data.get('action') if isinstance(data, dict) else None
    if action not in {'rename', 'delete'}:
        emit_sftp_result(
            SFTP_FILE_ACTION_RESULT_EVENT,
            request.sid,
            request_id,
            terminal_id,
            error=SFTPTransferError('sftp_invalid_file_action', 'Remote file action is invalid.'),
        )
        return
    try:
        file_snapshot = resolve_bridge_file_reference(bridge, parse_sftp_file_reference_id(data))
        if action == 'rename':
            result = rename_bridge_file(bridge, file_snapshot, data.get('new_filename'))
        else:
            if data.get('delete_confirmation') != 'permanent_delete_confirmed':
                raise SFTPTransferError('sftp_delete_confirmation_required', 'Permanent deletion was not confirmed.')
            result = delete_bridge_file(bridge, file_snapshot)
        emit_sftp_result(
            SFTP_FILE_ACTION_RESULT_EVENT,
            request.sid,
            request_id,
            terminal_id,
            result=result,
        )
    except (SFTPTransferError, LocalFileTransferError) as exc:
        emit_sftp_result(
            SFTP_FILE_ACTION_RESULT_EVENT,
            request.sid,
            request_id,
            terminal_id,
            error=exc,
        )


@socketio.on('start_ssh')
def on_start_ssh(data):
    cleanup_expired_sessions()
    session_token = socket_session_tokens.get(request.sid)
    if not session_token:
        return
    client_ip = socket_client_ips.get(request.sid, 'unknown')
    payload, validation_error = validate_start_ssh_payload(
        data,
        client_ip,
        browser_authorized=socket_browser_authorized.get(request.sid, False),
    )
    if validation_error:
        if isinstance(validation_error, dict):
            message = validation_error.get('message', 'Invalid connection payload.')
            error_code = validation_error.get('error_code', 'invalid_start_ssh_payload')
        else:
            message = validation_error
            error_code = 'invalid_start_ssh_payload'
        terminal_id = validate_terminal_id_payload(data, default=TERMINAL_ID_MAIN) or TERMINAL_ID_MAIN
        attempt_id = data.get('attempt_id') if isinstance(data, dict) else None
        if (not isinstance(attempt_id, str) or len(attempt_id) > SSH_BROWSER_KEY_ID_MAX_LENGTH
                or not SSH_BROWSER_KEY_ID_PATTERN.fullmatch(attempt_id)):
            attempt_id = None
        emit_connection_error(request.sid, message, error_code=error_code, terminal_id=terminal_id, attempt_id=attempt_id)
        return

    browser_ssh_sign_request_store.discard(session_token, terminal_id=payload['terminal_id'])
    start_token = begin_terminal_start(session_token, payload['terminal_id'], request.sid, payload.get('attempt_id'))
    if payload.get('browser_key') or payload.get('route'):
        socketio.start_background_task(start_terminal_backend, request.sid, session_token, payload, start_token)
        return
    start_terminal_backend(request.sid, session_token, payload, start_token)

@socketio.on('setup_localhost_key_access')
def on_setup_localhost_key_access(data):
    session_token = socket_session_tokens.get(request.sid)
    if not session_token:
        return
    data = data if isinstance(data, dict) else {}
    client_ip = socket_client_ips.get(request.sid, 'unknown')
    browser_authorized = socket_browser_authorized.get(request.sid, False)
    if not is_ssh_allowed_for_client(client_ip, browser_authorized=browser_authorized):
        socketio.emit(
            'ssh_output',
            {
                'message_type': 'setup_result',
                'terminal_id': validate_terminal_id_payload(data, default=TERMINAL_ID_MAIN) or TERMINAL_ID_MAIN,
                'message': 'SSH access requires a local client or browser authorization.',
                'setup_status': 'failed',
                'error_code': 'ssh_remote_unauthorized',
            },
            room=request.sid,
        )
        return
    action_id = data.get('action_id')
    action, pending_error_code = get_pending_backend_action(
        request.sid,
        action_id,
        expected_action_type='offer_localhost_key_setup',
    )

    if not action:
        result = {
            'status': 'failed',
            'message': 'No pending localhost key setup request is available.',
            'error_code': pending_error_code,
        }
    else:
        pending_backend_actions.discard(request.sid)
        plugin = TERMINAL_BACKEND_REGISTRY.get(CONNECTION_TYPE_SSH)
        result = plugin.execute_backend_action(action)

    socketio.emit(
        'ssh_output',
        {
            'message_type': 'setup_result',
            'terminal_id': action.terminal_id if action else TERMINAL_ID_MAIN,
            'action_id': action_id,
            'attempt_id': action.metadata.get('attempt_id') if action else None,
            'message': result['message'],
            'setup_status': result['status'],
            'error_code': result.get('error_code'),
        },
        room=request.sid,
    )

@socketio.on('ssh_host_identity')
def on_ssh_host_identity(data):
    if not socket_session_tokens.get(request.sid) or not isinstance(data, dict):
        return {'status': 'failed', 'message': 'SSH host identity request is invalid.'}
    terminal_id = validate_terminal_id_payload(data)
    operation = data.get('operation')
    if not terminal_id or operation not in {'inspect', 'prepare_forget', 'confirm', 'cancel'}:
        return {'status': 'failed', 'message': 'SSH host identity request is invalid.'}
    for field in ('editor_id', 'node_id', 'request_id'):
        value = data.get(field)
        if not isinstance(value, str) or not SSH_BROWSER_KEY_ID_PATTERN.fullmatch(value) or len(value) > SSH_BROWSER_KEY_ID_MAX_LENGTH:
            return {'status': 'failed', 'message': 'SSH host identity context is invalid.'}
    payload, error = validate_start_ssh_payload({
        'connection_type': CONNECTION_TYPE_SSH, 'terminal_id': terminal_id,
        'host': data.get('host'), 'port': data.get('port'), 'host_key_alias': data.get('host_key_alias'),
    }, socket_client_ips.get(request.sid, 'unknown'),
        browser_authorized=socket_browser_authorized.get(request.sid, False))
    reply = {field: data[field] for field in ('editor_id', 'node_id', 'request_id')}
    if error:
        return {**reply, 'status': 'failed', 'message': error.get('message') if isinstance(error, dict) else error}
    context = {field: data[field] for field in ('editor_id', 'node_id')}
    context.update(terminal_id=terminal_id, host=payload['host'], port=payload['port'], host_key_alias=payload['host_key_alias'])
    plugin = TERMINAL_BACKEND_REGISTRY.get(CONNECTION_TYPE_SSH)
    try:
        if operation == 'inspect':
            return {**reply, 'status': 'success', **plugin.inspect_host_key(payload)}
        if operation == 'prepare_forget':
            action_id, action = plugin.prepare_host_key_forget(request.sid, payload)
            if not action:
                return {**reply, 'status': 'success', **plugin.inspect_host_key(payload)}
            action.metadata['editor_context'] = context
            return {**reply, 'status': 'confirm', 'action_id': action_id, 'message': action.message,
                    'question': 'Forget these saved fingerprints now? Cancelling route edits will not undo this change.'}
        action_id = data.get('action_id')
        if not isinstance(action_id, str):
            return {**reply, 'status': 'failed', 'message': 'SSH fingerprint confirmation is stale.'}
        action, _ = pending_backend_actions.get(request.sid, action_id, secrets.compare_digest)
        if (not action or action.action_type != 'forget_ssh_host_key'
                or action.metadata.get('editor_context') != context):
            return {**reply, 'status': 'failed', 'message': 'SSH fingerprint confirmation is stale.'}
        action, _ = pending_backend_actions.get(request.sid, action_id, secrets.compare_digest, consume=True)
        if not action or action.metadata.get('editor_context') != context:
            return {**reply, 'status': 'failed', 'message': 'SSH fingerprint confirmation is stale.'}
        if operation == 'cancel':
            return {**reply, 'status': 'cancelled'}
        result = plugin.execute_backend_action(action)
        return {**reply, **result, **(plugin.inspect_host_key(payload) if result['status'] == 'success' else {})}
    except (OSError, ValueError) as exc:
        return {**reply, 'status': 'failed', 'message': str(exc)}


@socketio.on('ssh_host_key_action')
def on_ssh_host_key_action(data):
    if not socket_session_tokens.get(request.sid):
        return
    data = data if isinstance(data, dict) else {}
    terminal_id = validate_terminal_id_payload(data)
    if not terminal_id:
        return
    client_ip = socket_client_ips.get(request.sid, 'unknown')
    browser_authorized = socket_browser_authorized.get(request.sid, False)
    result = {'status': 'failed', 'message': 'Invalid SSH host key action.', 'error_code': 'ssh_host_key_invalid_action'}
    action = None
    if not is_ssh_allowed_for_client(client_ip, browser_authorized=browser_authorized):
        result.update(message='SSH access requires a local client or browser authorization.', error_code='ssh_remote_unauthorized')
    elif data.get('operation') == 'forget':
        pending_backend_actions.discard(request.sid)
        payload, error = validate_start_ssh_payload({
            'connection_type': CONNECTION_TYPE_SSH,
            'terminal_id': terminal_id,
            'host': data.get('host'),
            'port': data.get('port'),
            'host_key_alias': data.get('host_key_alias'),
        }, client_ip, browser_authorized=browser_authorized)
        if error:
            result['message'] = error.get('message') if isinstance(error, dict) else error
        else:
            try:
                plugin = TERMINAL_BACKEND_REGISTRY.get(CONNECTION_TYPE_SSH)
                action_id, action = plugin.prepare_host_key_forget(request.sid, payload)
                if action:
                    socketio.emit('ssh_output', {
                        'message_type': 'host_key_prompt', 'terminal_id': terminal_id,
                        'action_type': action.action_type, 'action_id': action_id,
                        'action_message': action.message, 'action_question': action.question,
                    }, room=request.sid)
                    return
                result = {'status': 'success', 'message': 'No saved SSH host key exists for this host and port.'}
            except (OSError, ValueError) as exc:
                result['message'] = str(exc)
    elif data.get('operation') in {'confirm', 'cancel'}:
        candidate, _ = pending_backend_actions.get(
            request.sid, data.get('action_id') if isinstance(data.get('action_id'), str) else '', secrets.compare_digest,
        )
        if candidate and candidate.metadata.get('editor_context'):
            return
        action, error = pending_backend_actions.get(
            request.sid, data.get('action_id') if isinstance(data.get('action_id'), str) else '',
            secrets.compare_digest, consume=True,
        )
        if action and action.action_type in {'confirm_ssh_host_key', 'forget_ssh_host_key'} and action.terminal_id == terminal_id:
            if data['operation'] == 'cancel':
                return
            plugin = TERMINAL_BACKEND_REGISTRY.get(CONNECTION_TYPE_SSH)
            result = plugin.execute_backend_action(action)
        else:
            result.update(message='No current SSH host key confirmation is available. Try again.',
                          error_code=error or 'ssh_host_key_invalid_action')
    socketio.emit('ssh_output', {
        'message_type': 'host_key_result', 'terminal_id': terminal_id,
        'message': result['message'], 'status': result['status'], 'error_code': result.get('error_code'),
        'action_id': data.get('action_id'), 'operation': data.get('operation'),
        'action_type': action.action_type if action else None,
        'attempt_id': action.metadata.get('attempt_id') if action else None,
    }, room=request.sid)

@socketio.on('cancel_ssh_start')
def on_cancel_ssh_start(data):
    session_token = socket_session_tokens.get(request.sid)
    terminal_id = validate_terminal_id_payload(data)
    if not session_token or not terminal_id:
        return
    with terminal_start_lock:
        context = pending_terminal_start_context.get((session_token, terminal_id))
        if not context or context.get('sid') != request.sid or context.get('attempt_id') != data.get('attempt_id'):
            return
        cancel_terminal_starts(session_token, terminal_id, sid=request.sid, attempt_id=data.get('attempt_id'))
        browser_ssh_sign_request_store.discard(session_token, terminal_id=terminal_id)
        pending_backend_actions.discard(request.sid)

@socketio.on('ssh_login_response')
def on_ssh_login_response(data):
    session_token = socket_session_tokens.get(request.sid)
    terminal_id = validate_terminal_id_payload(data)
    if not session_token or not terminal_id:
        return
    if not is_ssh_allowed_for_client(socket_client_ips.get(request.sid, 'unknown'),
                                     browser_authorized=socket_browser_authorized.get(request.sid, False)):
        return
    with terminal_start_lock:
        context = pending_terminal_start_context.get((session_token, terminal_id))
        bridge = pending_terminal_bridges.get((session_token, terminal_id))
        if (not context or context.get('sid') != request.sid or context.get('attempt_id') != data.get('attempt_id')
                or not isinstance(bridge, SSHBridge)):
            return
        bridge.resolve_login_input(request.sid, data)

@socketio.on('terminal_capability_query')
def on_terminal_capability_query(data):
    session_token = socket_session_tokens.get(request.sid)
    terminal_id = validate_terminal_id_payload(data)
    if not session_token or not terminal_id:
        return
    bridge = get_allowed_bridge(session_token, terminal_id, request.sid)
    if not bridge or request.sid not in bridge.attached_sids:
        return
    response = build_capability_response(data.get('kind'), data.get('names'))
    if response:
        query_identity = (data.get('kind'), data.get('names') if data.get('kind') == 'terminfo' else None)
        bridge.write_capability_response(data.get('capability_epoch'), data.get('output_seq'),
                                         data.get('query_index'), response,
                                         query_identity=query_identity)


@socketio.on('ssh_input')
def on_ssh_input(data):
    session_token = socket_session_tokens.get(request.sid)
    terminal_id = validate_terminal_id_payload(data)
    if not session_token or not terminal_id:
        return
    sequence = data.get('sequence')
    if type(sequence) is not int or sequence < 1:
        write_terminal_input(session_token, terminal_id, data)
        return
    terminal_input_order.submit(request.sid, terminal_id, sequence, data,
                                lambda item: write_terminal_input(session_token, terminal_id, item))


def write_terminal_input(session_token, terminal_id, data):
    bridge = get_allowed_bridge(session_token, terminal_id, request.sid, emit_error=True)
    if not bridge:
        return
    bridge.attach(request.sid)
    ssh_input = data.get('data')
    if not isinstance(ssh_input, str):
        return
    if len(ssh_input.encode('utf-8', errors='ignore')) > MAX_SSH_INPUT_BYTES:
        return
    log_terminal_input(request.sid, terminal_id, ssh_input)
    with bridge.input_lock:
        with agent_lock:
            state = get_agent_state(session_token, terminal_id, request.sid)
            privacy_state = state.privacy_state if state else AGENT_PRIVACY_NORMAL
            updated_states = note_agent_human_input_for_terminal(session_token, terminal_id)
        agent_user_input_metadata_store.append_input(session_token, terminal_id, ssh_input, privacy_state=privacy_state)
        record_operator_observation_event(
            session_token,
            terminal_id,
            'terminal_input',
            metadata=summarize_operator_input_metadata(ssh_input, privacy_state=privacy_state),
            sid=request.sid,
        )
        bridge.write(ssh_input)
    for updated_state in updated_states:
        emit_agent_state(updated_state.sid, updated_state)

@socketio.on('resize')
def on_resize(data):
    session_token = socket_session_tokens.get(request.sid)
    terminal_id = validate_terminal_id_payload(data)
    if not session_token or not terminal_id:
        return
    bridge = get_allowed_bridge(session_token, terminal_id, request.sid)
    size = parse_terminal_size(data)
    if bridge and size:
        cols, rows = size
        bridge.update_terminal_size(cols, rows)
        bridge.resize(cols, rows)

@socketio.on('close_terminal')
def on_close_terminal(data):
    session_token = socket_session_tokens.get(request.sid)
    terminal_id = validate_terminal_id_payload(data)
    if not session_token or not terminal_id:
        return
    cancel_terminal_starts(session_token, terminal_id, sid=request.sid)
    browser_ssh_sign_request_store.discard(session_token, terminal_id=terminal_id, sid=request.sid)
    bridge = get_allowed_bridge(session_token, terminal_id, request.sid, emit_error=True)
    if bridge:
        bridge.emit_output({
            'message_type': 'ssh_closed',
            'message': 'Terminal session closed.',
        })
        close_terminal_bridge(session_token, terminal_id)

@socketio.on('close_all_terminals')
def on_close_all_terminals():
    session_token = socket_session_tokens.get(request.sid)
    if not session_token:
        return
    cancel_terminal_starts(session_token, sid=request.sid)
    browser_ssh_sign_request_store.discard(session_token, sid=request.sid)
    session_sids = get_session_sids(session_token)
    for terminal_id, bridge in list(bridges.get(session_token, {}).items()):
        if is_terminal_bridge_allowed_for_sid(bridge, request.sid):
            close_terminal_bridge(session_token, terminal_id)
    for sid in session_sids:
        socketio.emit(
            'terminal_list',
            {
                'terminals': build_terminal_list(session_token, sid=sid),
            },
            room=sid,
        )

@socketio.on('disconnect')
def on_disconnect(reason=None):
    pending_backend_actions.discard(request.sid)
    with image_preview_lock:
        image_preview_viewers.pop(request.sid, None)
    session_token = socket_session_tokens.pop(request.sid, None)
    terminal_input_order.discard(request.sid)
    client_ip = socket_client_ips.pop(request.sid, 'unknown')
    socket_browser_identities.pop(request.sid, None)
    socket_browser_authorized.pop(request.sid, None)
    socket_browser_auth_challenges.pop(request.sid, None)
    socket_settings_admin_grant_ids.pop(request.sid, None)
    agent_viewer_ids.pop(request.sid, None)
    if session_token:
        cancel_terminal_starts(session_token, sid=request.sid)
        with user_ssh_tunnels_lock:
            user_tunnels = [record['tunnel'] for record in user_ssh_tunnels.values() if record['sid'] == request.sid]
        for user_tunnel in user_tunnels:
            user_tunnel.stop()
        for tunnel in list(agent_tunnels.values()):
            if tunnel.sid == request.sid:
                tunnel.close()
        browser_ssh_sign_request_store.discard(session_token, sid=request.sid)
        sftp_upload_ticket_store.discard(session_token, sid=request.sid)
        sftp_download_ticket_store.discard(session_token, sid=request.sid)
        with agent_lock:
            for state in [
                state for state in agent_states.values()
                if state.session_token == session_token and state.sid == request.sid
            ]:
                record_agent_audit_event(state, AGENT_AUDIT_VIEWER_DETACH, reason=AGENT_REASON_DISCONNECTED)
        invalidate_agent_states(session_token, sid=request.sid, reason=AGENT_REASON_DISCONNECTED)
        agent_viewport_snapshot_store.discard(session_token, sid=request.sid)
        agent_viewport_render_request_store.discard(session_token, sid=request.sid)
        detach_session_bridges(session_token, request.sid)
    log_message(f"[-] Client disconnected: {request.sid} from {client_ip}; reason={reason or 'unknown'}")

def is_wsl():
    if not sys.platform.startswith('linux'):
        return False

    if os.getenv('WSL_DISTRO_NAME'):
        return True

    try:
        with open('/proc/version', 'r', encoding='utf-8') as version_file:
            return 'microsoft' in version_file.read().lower()
    except OSError:
        return False

def get_primary_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"

def get_wsl_ip():
    global wsl_ip_cache
    if wsl_ip_cache:
        return wsl_ip_cache
    try:
        result = subprocess.run(['hostname', '-I'], capture_output=True, text=True, check=False)
        ips = result.stdout.strip().split()
        if ips:
            wsl_ip_cache = ips[0]
            return wsl_ip_cache
    except Exception:
        pass

    primary_ip = get_primary_ip()
    if primary_ip != "127.0.0.1":
        wsl_ip_cache = primary_ip
    return primary_ip

def get_bind_host():
    if DEFAULT_BIND_HOST:
        return DEFAULT_BIND_HOST

    if is_wsl():
        return "0.0.0.0"

    return "127.0.0.1"

def get_access_host(bind_host):
    if is_wsl() and bind_host in {"0.0.0.0", "::"}:
        return get_wsl_ip()
    if bind_host in {"0.0.0.0", "::"}:
        return get_primary_ip()
    if is_loopback_bind(bind_host):
        return "localhost"

    return bind_host

def get_url_scheme():
    return "https" if HTTPS_ENABLED else "http"

def get_localhost_access_url(port):
    return f"{get_url_scheme()}://localhost:{port}/?token={ACCESS_TOKEN}"

def get_ssl_context(bind_host, access_host):
    if CLI_ARGS.certfile or CLI_ARGS.keyfile:
        if not CLI_ARGS.certfile or not CLI_ARGS.keyfile:
            raise SystemExit('--certfile and --keyfile must be provided together.')
        return CLI_ARGS.certfile, CLI_ARGS.keyfile
    if HTTPS_ENABLED:
        return ensure_local_https_certificates(bind_host, access_host)
    return None

def is_loopback_bind(bind_host):
    if not isinstance(bind_host, str):
        return False
    normalized = bind_host.strip().lower().strip('[]')
    if normalized in {'127.0.0.1', 'localhost', '::1'}:
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False

def should_enable_https(bind_host):
    if HTTPS_REQUESTED:
        return True
    if HTTPS_AUTO_DISABLED:
        return False
    return not is_loopback_bind(bind_host)

def normalize_ip_address(value):
    if not isinstance(value, str):
        return None
    try:
        address = ipaddress.ip_address(value.strip())
    except ValueError:
        return None
    ipv4_mapped = getattr(address, 'ipv4_mapped', None)
    if ipv4_mapped:
        return ipv4_mapped
    return address

def get_wsl_host_addresses():
    addresses = set()
    resolv_conf = Path('/etc/resolv.conf')
    try:
        for line in resolv_conf.read_text(encoding='utf-8').splitlines():
            parts = line.strip().split()
            if len(parts) == 2 and parts[0] == 'nameserver':
                address = normalize_ip_address(parts[1])
                if address:
                    addresses.add(address)
    except OSError:
        pass

    try:
        result = subprocess.run(
            ['ip', 'route', 'show', 'default'],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        for line in result.stdout.splitlines():
            parts = line.strip().split()
            if 'via' not in parts:
                continue
            gateway = parts[parts.index('via') + 1]
            address = normalize_ip_address(gateway)
            if address:
                addresses.add(address)
    except Exception:
        pass

    try:
        result = subprocess.run(
            [
                'powershell.exe',
                '-NoProfile',
                '-Command',
                'Get-NetIPAddress -AddressFamily IPv4 | ForEach-Object { $_.IPAddress }',
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                address = normalize_ip_address(line.strip())
                if address:
                    addresses.add(address)
    except Exception:
        pass

    route_path = Path('/proc/net/route')
    try:
        for line in route_path.read_text(encoding='utf-8').splitlines()[1:]:
            parts = line.strip().split()
            if len(parts) < 3 or parts[1] != '00000000':
                continue
            gateway_hex = parts[2]
            if len(gateway_hex) != 8:
                continue
            gateway_bytes = bytes.fromhex(gateway_hex)[::-1]
            address = normalize_ip_address('.'.join(str(byte) for byte in gateway_bytes))
            if address:
                addresses.add(address)
    except Exception:
        pass
    return addresses

def is_local_client_ip(client_ip):
    address = normalize_ip_address(client_ip)
    if not address:
        return False
    if address.is_loopback:
        return True
    if is_wsl_client_ip_trust_enabled():
        if is_wsl() and address in get_wsl_host_addresses():
            return True
        if is_wsl() and is_wsl_nat_client_ip(address):
            return True
    return False

def is_wsl_client_ip_trust_enabled():
    return is_prefixed_env_enabled('TRUST_WSL_CLIENT_IPS')

def is_wsl_nat_client_ip(address):
    if not getattr(address, 'version', None) == 4 or not address.is_private:
        return False
    wsl_address = normalize_ip_address(get_wsl_ip())
    if not wsl_address or getattr(wsl_address, 'version', None) != 4 or not wsl_address.is_private:
        return False
    # WSL NAT host/client addresses can differ outside /24. A /20 fallback
    # covers the vEthernet subnet without treating all RFC1918 clients as local.
    try:
        return address in ipaddress.ip_network(f'{wsl_address}/20', strict=False)
    except ValueError:
        return False

def is_local_shell_allowed_for_client(client_ip, browser_authorized=False):
    if get_prefixed_env('ALLOW_REMOTE_LOCAL_SHELL') == '1':
        return True
    if browser_authorized:
        return True
    return is_local_client_ip(client_ip)

def is_ssh_allowed_for_client(client_ip, browser_authorized=False):
    if get_prefixed_env('ALLOW_REMOTE_SSH') == '1':
        return True
    if browser_authorized:
        return True
    return is_local_client_ip(client_ip)

def is_uart_allowed_for_client(client_ip, browser_authorized=False):
    if get_prefixed_env('ALLOW_REMOTE_UART') == '1':
        return True
    if browser_authorized:
        return True
    return is_local_client_ip(client_ip)

def is_settings_view_allowed_for_client(client_ip, browser_authorized=False):
    if browser_authorized:
        return True
    return is_local_client_ip(client_ip)

def is_settings_update_low_risk_allowed_for_client(client_ip, browser_authorized=False, settings_admin_grant=None):
    if is_local_client_ip(client_ip):
        return True
    if settings_admin_grant:
        return True
    return False

def is_settings_update_high_risk_allowed_for_client(client_ip, browser_authorized=False):
    return False

def is_settings_auth_manage_allowed_for_client(client_ip, browser_authorized=False):
    return is_local_client_ip(client_ip)

def is_local_shell_enabled():
    return DEFAULT_CONNECTION_TYPE == CONNECTION_TYPE_LOCAL_SHELL or FORCE_CONNECTION_TYPE == CONNECTION_TYPE_LOCAL_SHELL

def is_uart_enabled():
    return DEFAULT_CONNECTION_TYPE == CONNECTION_TYPE_UART or FORCE_CONNECTION_TYPE == CONNECTION_TYPE_UART

def get_runtime_name():
    if is_wsl():
        return "WSL"
    if sys.platform == 'darwin':
        return "macOS"
    if sys.platform.startswith('win'):
        return "Windows"
    return "Linux"

def get_clipboard_command(platform_name=None, wsl_runtime=None, which=None):
    platform_name = sys.platform if platform_name is None else platform_name
    wsl_runtime = is_wsl() if wsl_runtime is None else wsl_runtime
    which = shutil.which if which is None else which
    if wsl_runtime and which('clip.exe'):
        return ['clip.exe']
    if platform_name.startswith('win'):
        return ['clip.exe']
    if platform_name == 'darwin':
        return ['pbcopy']
    if which('wl-copy'):
        return ['wl-copy']
    if which('xclip'):
        return ['xclip', '-selection', 'clipboard']
    if which('xsel'):
        return ['xsel', '--clipboard', '--input']
    return None

def copy_text_to_clipboard(text, command=None, run=None):
    if not isinstance(text, str) or not text:
        return False, 'Nothing to copy.'
    command = get_clipboard_command() if command is None else command
    if not command:
        return False, 'No clipboard command is available.'
    run = subprocess.run if run is None else run
    try:
        result = run(
            command,
            input=text,
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=5,
            check=False,
        )
    except Exception as exc:
        return False, str(exc)
    if result.returncode != 0:
        message = (result.stderr or '').strip() or f'clipboard command exited with {result.returncode}'
        return False, message
    return True, 'copied'

def read_console_key(stdin=None):
    stdin = sys.stdin if stdin is None else stdin
    if sys.platform.startswith('win'):
        try:
            import msvcrt
            return msvcrt.getwch()
        except Exception:
            return None
    try:
        import termios
        import tty
        fd = stdin.fileno()
        previous = termios.tcgetattr(fd)
        try:
            tty.setcbreak(fd)
            return stdin.read(1)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, previous)
    except Exception:
        return None

def handle_console_copy_shortcut(key, access_url, access_token, authorization_url=None, copy_func=None):
    if not isinstance(key, str) or not key:
        return False
    key = key.lower()
    if key == 't':
        label = 'Access Token'
        text = access_token
    elif key == 'u':
        label = 'Access URL'
        text = access_url
    elif key == 'a':
        label = 'Browser Authorization URL'
        text = authorization_url or mint_browser_authorization_url(access_url)
    else:
        return False
    copy_func = copy_text_to_clipboard if copy_func is None else copy_func
    ok, message = copy_func(text)
    if ok:
        log_message(f"[clipboard] Copied {label}.")
    else:
        log_message(f"[clipboard] Failed to copy {label}: {message}")
    return True

def console_copy_shortcuts_available(stdin=None):
    stdin = sys.stdin if stdin is None else stdin
    return bool(getattr(stdin, 'isatty', lambda: False)() and get_clipboard_command())

def console_copy_shortcut_loop(access_url, access_token, authorization_url=None, stdin=None):
    while True:
        key = read_console_key(stdin=stdin)
        if key is None:
            return
        handle_console_copy_shortcut(key, access_url, access_token, authorization_url=authorization_url)

def start_console_copy_shortcuts(access_url, access_token, authorization_url=None, stdin=None):
    stdin = sys.stdin if stdin is None else stdin
    if not console_copy_shortcuts_available(stdin=stdin):
        return False
    thread = threading.Thread(
        target=console_copy_shortcut_loop,
        args=(access_url, access_token, authorization_url, stdin),
        daemon=True,
    )
    thread.start()
    return True

def access_window_mode():
    return get_prefixed_env('ACCESS_UI', 'auto').strip().lower()

def access_window_enabled():
    mode = access_window_mode()
    if mode in {'0', 'false', 'no', 'off', 'disabled'}:
        return False
    if mode in {'1', 'true', 'yes', 'on', 'enabled'}:
        return True
    if is_wsl():
        return True
    if sys.platform.startswith('win') or sys.platform == 'darwin':
        return True
    return bool(os.getenv('DISPLAY') or os.getenv('WAYLAND_DISPLAY'))

def wslpath_to_windows(path):
    try:
        result = subprocess.run(
            ['wslpath', '-w', str(path)],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except Exception:
        return ''
    if result.returncode != 0:
        return ''
    return result.stdout.strip()

def windows_proxy_bypass_enabled():
    mode = get_prefixed_env('WINDOWS_PROXY_BYPASS', 'auto').strip().lower()
    return mode not in {'0', 'false', 'no', 'off', 'disabled'}

def is_private_non_loopback_host(host):
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.version == 4 and address.is_private and not address.is_loopback

def get_windows_proxy_bypass_command():
    powershell = shutil.which('powershell.exe')
    script_path = wslpath_to_windows(APP_DIR / 'scripts' / 'windows_proxy_bypass.ps1')
    if not powershell or not script_path:
        return []
    return [
        powershell,
        '-NoProfile',
        '-NonInteractive',
        '-ExecutionPolicy',
        'Bypass',
        '-File',
        script_path,
    ]

def parse_proxy_helper_result(output):
    for line in reversed((output or '').splitlines()):
        try:
            payload = json.loads(line.strip())
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict) and isinstance(payload.get('status'), str):
            return payload
    return {}

def start_windows_proxy_bypass(host):
    global windows_proxy_bypass_state
    if not windows_proxy_bypass_enabled() or not is_wsl() or not is_private_non_loopback_host(host):
        return 'skipped'
    command = get_windows_proxy_bypass_command()
    if not command:
        log_message('[proxy] Windows proxy check skipped: PowerShell helper is unavailable.')
        return 'unavailable'
    try:
        result = subprocess.run(
            command + [
                '-Action',
                'Apply',
                '-HostAddress',
                host,
                '-SessionId',
                LAUNCHER_INSTANCE_ID,
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except Exception as exc:
        log_message(f'[proxy] Windows proxy check failed: {exc}')
        return 'failed'
    payload = parse_proxy_helper_result(result.stdout)
    status = payload.get('status', 'failed')
    if result.returncode != 0 or not payload:
        message = (result.stderr or '').strip().splitlines()
        detail = message[-1] if message else f'exit code {result.returncode}'
        log_message(f'[proxy] Windows proxy check failed: {detail}')
        return 'failed'
    if status == 'applied':
        state_file = payload.get('state_file')
        if not isinstance(state_file, str) or not state_file:
            log_message('[proxy] Windows proxy bypass was applied without a restorable state file.')
            return 'failed'
        with windows_proxy_bypass_lock:
            windows_proxy_bypass_state = {
                'command': command,
                'state_file': state_file,
                'session_id': LAUNCHER_INSTANCE_ID,
            }
        log_message(f'[proxy] Temporarily bypassing the Windows system proxy for {host}.')
    elif status == 'already_bypassed':
        log_message(f'[proxy] Windows system proxy already bypasses {host}.')
    elif status == 'proxy_disabled':
        log_message('[proxy] Windows system proxy is not configured; no bypass is needed.')
    elif status != 'ignored_host':
        log_message(f'[proxy] Windows proxy check returned status={status}.')
    return status

def cleanup_windows_proxy_bypass():
    global windows_proxy_bypass_state
    with windows_proxy_bypass_lock:
        state = windows_proxy_bypass_state
        windows_proxy_bypass_state = None
    if state is None:
        return False
    try:
        result = subprocess.run(
            state['command'] + [
                '-Action',
                'Restore',
                '-SessionId',
                state['session_id'],
                '-StateFile',
                state['state_file'],
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        payload = parse_proxy_helper_result(result.stdout)
        status = payload.get('status')
        if result.returncode != 0 or not status:
            message = (result.stderr or '').strip().splitlines()
            detail = message[-1] if message else f'exit code {result.returncode}'
            log_message(f'[proxy] Windows proxy bypass restore failed: {detail}')
        elif status == 'restored':
            log_message('[proxy] Restored the previous Windows system proxy bypass settings.')
        elif status == 'changed_externally':
            log_message('[proxy] Windows proxy settings changed externally; leaving the newer settings untouched.')
        elif status not in {'state_missing', 'session_mismatch'}:
            log_message(f'[proxy] Windows proxy bypass restore returned status={status}.')
    except Exception as exc:
        log_message(f'[proxy] Windows proxy bypass restore failed: {exc}')
    return True

atexit.register(cleanup_windows_proxy_bypass)

def get_access_window_script_path(for_windows=False):
    script_path = APP_DIR / 'scripts' / 'access_window.py'
    if for_windows:
        return wslpath_to_windows(script_path)
    return str(script_path)

def find_wsl_windows_python_for_access_window():
    candidates = [
        APP_DIR / 'tools' / '.venv_win' / 'Scripts' / 'python.exe',
        APP_DIR / 'tools' / '.venv_win' / 'Scripts' / 'pythonw.exe',
    ]
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    for executable in ('python.exe', 'pythonw.exe'):
        path = shutil.which(executable)
        if path:
            return path
    return ''

def get_access_window_python_command():
    if is_wsl():
        helper_python = find_wsl_windows_python_for_access_window()
        script_path = get_access_window_script_path(for_windows=True)
        if helper_python and script_path:
            return [helper_python, script_path]
        return []
    python_executable = sys.executable
    if sys.platform.startswith('win') and python_executable:
        pythonw_path = Path(python_executable).with_name('pythonw.exe')
        if pythonw_path.exists():
            python_executable = str(pythonw_path)
    script_path = get_access_window_script_path()
    if python_executable and script_path:
        return [python_executable, script_path]
    return []

def append_access_url_path(url, path):
    return url.split('?', 1)[0].rstrip('/') + path

def append_access_url_query(url, **params):
    parts = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    query.extend(
        (key, value)
        for key, value in params.items()
        if value is not None and value != ''
    )
    return urllib.parse.urlunsplit((
        parts.scheme,
        parts.netloc,
        parts.path,
        urllib.parse.urlencode(query),
        parts.fragment,
    ))

def mint_browser_authorization_url(access_url):
    global BROWSER_AUTH_GRANT_TOKEN, BROWSER_AUTH_GRANT_EXPIRES_AT, BROWSER_AUTH_GRANT_USED
    with BROWSER_AUTH_GRANT_LOCK:
        BROWSER_AUTH_GRANT_TOKEN = secrets.token_urlsafe(32)
        BROWSER_AUTH_GRANT_EXPIRES_AT = int(time.time() + BROWSER_AUTH_GRANT_TTL_SECONDS)
        BROWSER_AUTH_GRANT_USED = False
        grant_token = BROWSER_AUTH_GRANT_TOKEN
    return append_access_url_query(access_url, authorize=grant_token)

def unique_strings(values):
    result = []
    seen = set()
    for value in values:
        if not value or value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result

def build_access_window_handoff(access_url, access_token):
    localhost_url = get_localhost_access_url(DEFAULT_PORT)
    status_urls = unique_strings([
        append_access_url_path(localhost_url, '/launcher/status'),
        append_access_url_path(access_url, '/launcher/status'),
    ])
    shutdown_urls = unique_strings([
        append_access_url_path(localhost_url, '/launcher/shutdown'),
        append_access_url_path(access_url, '/launcher/shutdown'),
    ])
    authorization_urls = unique_strings([
        append_access_url_path(localhost_url, '/launcher/browser_authorization_url'),
        append_access_url_path(access_url, '/launcher/browser_authorization_url'),
    ])
    control = {
        'instance_id': LAUNCHER_INSTANCE_ID,
        'status_urls': status_urls,
        'shutdown_urls': shutdown_urls,
        'authorization_urls': authorization_urls,
        'token': LAUNCHER_SHUTDOWN_TOKEN,
    }
    return {
        'url': access_url,
        'token': access_token,
        'instance_id': LAUNCHER_INSTANCE_ID,
        'control': control,
        'status_url': status_urls[0] if status_urls else '',
        'status_urls': status_urls,
        'shutdown_url': shutdown_urls[0] if shutdown_urls else '',
        'shutdown_urls': shutdown_urls,
        'authorization_url_endpoint': authorization_urls[0] if authorization_urls else '',
        'authorization_url_endpoints': authorization_urls,
        'shutdown_token': LAUNCHER_SHUTDOWN_TOKEN,
        'title': f'{APP_NAME} Access ({get_runtime_name()})',
    }

def access_window_python_supports_tk(command):
    # Apple's bundled Tk 8.5 opens a window but renders no widgets, so a
    # too-old Tk is worse than no window at all. The non-WSL launch command
    # reuses this interpreter, so check tkinter in-process; helper Pythons
    # (WSL python.exe) ship a modern Tk and are not probed.
    if not command or command[0] != sys.executable:
        return True
    try:
        import tkinter
    except Exception:
        return False
    try:
        return float(tkinter.TkVersion) >= 8.6
    except (TypeError, ValueError):
        return False

def cleanup_access_window():
    global access_window_process
    with access_window_process_lock:
        process = access_window_process
        access_window_process = None
    if process is None:
        return False
    try:
        if process.poll() is not None:
            return True
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)
    except Exception as exc:
        log_message(f'[!] Access window cleanup failed: {exc}')
    return True

def start_access_window(access_url, access_token):
    global access_window_process
    if not access_window_enabled():
        return False
    command = get_access_window_python_command()
    if not command:
        log_message('[!] Access window unavailable: no suitable Python/Tk runtime found.')
        return False
    if not access_window_python_supports_tk(command):
        log_message('[!] Access window skipped: tkinter with Tk 8.6+ is required.')
        log_message('    macOS: brew install python3 python-tk, or sudo port install python313 py313-tkinter tk +quartz,')
        log_message('    then delete tools/.venv_* and rerun the launcher. Use the Access URL/Token above meanwhile.')
        return False

    handoff = build_access_window_handoff(access_url, access_token)
    cleanup_access_window()

    try:
        process = subprocess.Popen(
            command + ['--stdin'],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            close_fds=True,
        )
        with access_window_process_lock:
            access_window_process = process
        process.stdin.write(json.dumps(handoff, separators=(',', ':')))
        process.stdin.close()
    except Exception as exc:
        cleanup_access_window()
        log_message(f'[!] Access window failed to start: {exc}')
        return False
    log_message('[*] Access window started.')
    return True

def announce_server_started(bind_host, access_host, port):
    scheme = get_url_scheme()
    log_message("="*60)
    log_message(f"{APP_NAME} Server Starting...")
    log_message(f"Runtime: {get_runtime_name()}")
    log_message(f"Async Mode: {ASYNC_MODE}")
    log_message(f"Debug Input: {'on' if DEBUG_INPUT else 'off'}")
    log_message(f"Debug Policy: {'on' if DEBUG_POLICY else 'off'}")
    log_message(f"HTTPS: {'on' if HTTPS_ENABLED else 'off'}")
    if HTTPS_ENABLED and not HTTPS_REQUESTED:
        log_message("HTTPS Mode: auto-enabled because bind host is non-loopback.")
    log_message(f"Default Connection: {DEFAULT_CONNECTION_TYPE}")
    if FORCE_CONNECTION_TYPE:
        log_message(f"Forced Connection: {FORCE_CONNECTION_TYPE}")
    access_url = f"{scheme}://{access_host}:{port}/?token={ACCESS_TOKEN}"
    start_windows_proxy_bypass(access_host)
    log_message(f"Listening on: {bind_host}:{port}")
    write_external_agentinfo_files(base_url=f'{scheme}://{access_host}:{port}')
    for line in build_external_agent_startup_lines():
        log_message(line)
    if is_wsl() and not is_loopback_bind(bind_host):
        log_message(f"WSL Localhost URL: {get_localhost_access_url(port)}")
        log_message("WSL Localhost URL is useful when browsers require a secure context for authorization.")
    if HTTPS_ENABLED and not (CLI_ARGS.certfile and CLI_ARGS.keyfile):
        log_message(f"HTTPS Local CA: {LOCAL_CA_CERT_PATH}")
        log_message("Import the HTTPS Local CA into Windows Trusted Root Certification Authorities to trust the WSL IP URL.")
    if not is_loopback_bind(bind_host) and get_prefixed_env('ALLOW_REMOTE_SSH') != '1':
        log_message("[!] SSH requires browser authorization for non-loopback clients.")
        log_message(f"[!] Set {get_prefixed_env_name('ALLOW_REMOTE_SSH')}=1 only if remote clients should bypass browser authorization for SSH.")
    if is_local_shell_enabled() and not is_loopback_bind(bind_host) and get_prefixed_env('ALLOW_REMOTE_LOCAL_SHELL') != '1':
        log_message("[!] WARNING: Local Shell is enabled while listening on a non-loopback address.")
        log_message("[!] Non-loopback clients must use browser authorization unless explicitly trusted.")
        log_message(f"[!] Set {get_prefixed_env_name('TRUST_WSL_CLIENT_IPS')}=1 only if the WSL host/NAT network is private and trusted.")
        log_message(f"[!] Set {get_prefixed_env_name('ALLOW_REMOTE_LOCAL_SHELL')}=1 only if remote clients should bypass browser authorization.")
    if is_uart_enabled() and not is_loopback_bind(bind_host) and get_prefixed_env('ALLOW_REMOTE_UART') != '1':
        log_message("[!] WARNING: UART is enabled while listening on a non-loopback address.")
        log_message("[!] Non-loopback clients must use browser authorization unless explicitly trusted.")
        log_message(f"[!] Set {get_prefixed_env_name('TRUST_WSL_CLIENT_IPS')}=1 only if the WSL host/NAT network is private and trusted.")
        log_message(f"[!] Set {get_prefixed_env_name('ALLOW_REMOTE_UART')}=1 only if remote clients should bypass browser authorization.")
    if sys.platform == 'darwin':
        log_message("Tip: Enable Remote Login in macOS if you want localhost SSH access.")
    console_shortcuts_available = console_copy_shortcuts_available()
    url_hint = " (Press u to copy)" if console_shortcuts_available else ""
    token_hint = " (Press t to copy)" if console_shortcuts_available else ""
    authorization_hint = "Press a to mint and copy." if console_shortcuts_available else "Use the access window to mint one."
    log_message(f"Access URL: {access_url}{url_hint}")
    log_message(f"Session ID: {LAUNCHER_INSTANCE_ID}")
    log_message(f"Browser Authorization URL: {authorization_hint}")
    log_message(f"Access Token: {ACCESS_TOKEN}{token_hint}")
    start_console_copy_shortcuts(access_url, ACCESS_TOKEN)
    start_access_window(access_url, ACCESS_TOKEN)
    log_message("="*60)
    sys.stdout.flush()
    if is_prefixed_env_enabled('OPEN_BROWSER'):
        from server_startup import open_browser
        try:
            open_browser(access_url, wsl=is_wsl())
        except OSError as exc:
            log_message(f'[!] Could not open a browser. Use the Access URL above: {exc}')


def main():
    global DEFAULT_PORT, HTTPS_ENABLED
    from server_startup import LAUNCHER_SETTINGS, launch_server, load_port

    log_message("[*] Python imports completed; resolving bind host...")
    try:
        port = load_port(5000, os.environ, log_message, LAUNCHER_SETTINGS)
        bind_host = get_bind_host()
        access_host = get_access_host(bind_host)
        HTTPS_ENABLED = should_enable_https(bind_host)
        ssl_context = get_ssl_context(bind_host, access_host)
        settings_path = LAUNCHER_SETTINGS if is_prefixed_env_enabled('LAUNCHER') else None
        with launch_server(app, socketio, bind_host, port, ssl_context, log_message,
                           settings_path=settings_path) as (actual_port, serve):
            DEFAULT_PORT = actual_port
            announce_server_started(bind_host, access_host, actual_port)
            serve()
    except KeyboardInterrupt:
        return 130
    except (OSError, RuntimeError, ValueError) as exc:
        log_message(f'[!] StandTerm could not start: {exc}', file=sys.stderr)
        return 1
    finally:
        cleanup_external_agent_runtime_artifacts()
        cleanup_access_window()
        cleanup_windows_proxy_bypass()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
