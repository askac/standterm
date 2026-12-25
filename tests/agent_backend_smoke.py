import base64
import contextlib
import hashlib
import sys
import tempfile
import threading
import time
import json
import io
import os
import re
import stat
import struct
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as standterm
import scripts.access_window as access_window
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import agent_cli
import agent_scp
from session_recovery import (
    SessionRecoveryCeremonyStore,
    SessionRecoveryCredentialStore,
    SessionRecoveryError,
    SessionRecoveryService,
    build_webauthn_context,
)
from terminal_backends.ssh import BrowserEd25519Key, BrowserSSHKeyError


SESSION_RECOVERY_TEST_DIR = tempfile.TemporaryDirectory(prefix='standterm-session-recovery-smoke-')
standterm.session_recovery_service = SessionRecoveryService(
    SessionRecoveryCredentialStore(
        Path(SESSION_RECOVERY_TEST_DIR.name) / 'session_recovery_credentials.json'
    )
)


def make_test_png_base64(width, height):
    def png_chunk(chunk_type, data):
        checksum = zlib.crc32(chunk_type + data) & 0xffffffff
        return struct.pack('>I', len(data)) + chunk_type + data + struct.pack('>I', checksum)

    scanline = b'\x00' + (b'\x00\x00\x00\xff' * width)
    image_bytes = (
        b'\x89PNG\r\n\x1a\n'
        + png_chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 6, 0, 0, 0))
        + png_chunk(b'IDAT', zlib.compress(scanline * height))
        + png_chunk(b'IEND', b'')
    )
    return base64.b64encode(image_bytes).decode('ascii')


class DummyBridge(standterm.TerminalBridge):
    connection_type = standterm.CONNECTION_TYPE_LOCAL_SHELL
    terminal_kind = 'local'
    terminal_label = 'Dummy'

    def __init__(self, owner_session, terminal_id):
        super().__init__(owner_session, terminal_id)
        self.writes = []

    def write(self, data):
        self.writes.append(data)

    def close(self):
        self.closing = True


class RecordingProvider(standterm.AgentProvider):
    name = 'recording'
    version = 'test-1'

    def __init__(self, terminal_input='provider\n'):
        self.terminal_input = terminal_input
        self.contexts = []
        self.runs = []

    def create_terminal_input_proposal(self, context, run):
        self.contexts.append(context)
        self.runs.append(run)
        return {
            'action_type': standterm.AGENT_ACTION_TERMINAL_INPUT,
            'terminal_id': context['terminal_id'],
            'data': self.terminal_input,
        }


class FailingProvider(standterm.AgentProvider):
    name = 'failing'
    version = 'test-1'

    def create_terminal_input_proposal(self, context, run):
        raise standterm.AgentProviderError(standterm.AGENT_ERROR_PROVIDER_FAILED, 'provider failed')


class InvalidProvider(standterm.AgentProvider):
    name = 'invalid'
    version = 'test-1'

    def create_terminal_input_proposal(self, context, run):
        return {
            'action_type': 'unsupported',
            'terminal_id': context['terminal_id'],
            'data': 'invalid\n',
        }


def reset_state():
    standterm.bridges.clear()
    standterm.pending_terminal_starts.clear()
    standterm.pending_terminal_bridges.clear()
    standterm.pending_terminal_start_context.clear()
    standterm.pending_localhost_key_setups.clear()
    standterm.active_sessions.clear()
    standterm.socket_session_tokens.clear()
    standterm.socket_client_ips.clear()
    standterm.socket_browser_identities.clear()
    standterm.socket_browser_authorized.clear()
    standterm.socket_browser_auth_challenges.clear()
    standterm.socket_settings_admin_grant_ids.clear()
    standterm.settings_admin_grants.clear()
    standterm.settings_audit_store.clear()
    standterm.reset_runtime_settings_for_test()
    standterm.session_recovery_service.clear_runtime_state()
    standterm.agent_states.clear()
    standterm.agent_session_ids.clear()
    standterm.agent_viewer_ids.clear()
    standterm.agent_audit_store.clear()
    standterm.agent_transcript_store.clear()
    standterm.agent_user_input_metadata_store.clear()
    standterm.agent_headless_terminal_mirror_store.clear()
    standterm.agent_viewport_snapshot_store.clear()
    standterm.agent_viewport_render_request_store.clear()
    standterm.browser_ssh_sign_request_store.clear()
    standterm.sftp_upload_ticket_store.clear()
    standterm.sftp_download_ticket_store.clear()
    with standterm.files_copy_jobs_lock:
        standterm.files_copy_jobs.clear()
        standterm.files_copy_requests.clear()
    standterm.external_agent_attach_store.clear()
    standterm.operator_observations.clear()
    standterm.serial_port_cache['expires_at'] = 0
    standterm.serial_port_cache['ports'] = []
    standterm.set_agent_provider_for_test(standterm.MockAgentProvider())


def make_client():
    flask_client = standterm.app.test_client()
    response = flask_client.get('/?token=' + standterm.ACCESS_TOKEN)
    assert response.status_code == 200, response.status_code
    socket_client = standterm.socketio.test_client(standterm.app, flask_test_client=flask_client)
    assert socket_client.is_connected()
    return socket_client


def make_flask_client():
    flask_client = standterm.app.test_client()
    response = flask_client.get('/?token=' + standterm.ACCESS_TOKEN)
    assert response.status_code == 200, response.status_code
    return flask_client


def make_socket_client(flask_client):
    socket_client = standterm.socketio.test_client(standterm.app, flask_test_client=flask_client)
    assert socket_client.is_connected()
    return socket_client


def test_runtime_messages_include_local_iso_timestamp():
    output = io.StringIO()
    standterm.log_message('[*] first line\n[-] second line', file=output)
    lines = output.getvalue().splitlines()
    check_pattern = re.compile(
        r'^\[\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}[+-]\d{2}:\d{2}\] '
    )
    assert len(lines) == 2
    assert check_pattern.match(lines[0]), lines[0]
    assert check_pattern.match(lines[1]), lines[1]
    assert lines[0].endswith('[*] first line')
    assert lines[1].endswith('[-] second line')


def flask_session_cookie_value(flask_client):
    cookie = flask_client.get_cookie(standterm.SESSION_COOKIE_NAME)
    if cookie is None:
        return None
    return getattr(cookie, 'value', cookie)


def test_access_required_page_accepts_login_token():
    flask_client = standterm.app.test_client()
    response = flask_client.get('/')
    assert response.status_code == 401
    assert b'Access token' in response.data
    assert standterm.active_sessions == {}

    response = flask_client.post('/login', data={'token': standterm.ACCESS_TOKEN})
    assert response.status_code == 302
    assert response.headers['Location'] == '/'
    session_token = flask_session_cookie_value(flask_client)
    assert session_token in standterm.active_sessions

    socket_client = standterm.socketio.test_client(standterm.app, flask_test_client=flask_client)
    assert socket_client.is_connected()
    socket_client.disconnect()


def test_access_required_page_rejects_invalid_login_token():
    flask_client = standterm.app.test_client()
    response = flask_client.post('/login', data={'token': 'wrong'})
    assert response.status_code == 401
    assert flask_session_cookie_value(flask_client) is None
    assert standterm.active_sessions == {}


def test_session_renew_extends_existing_cookie_session():
    flask_client = make_flask_client()
    session_token = flask_session_cookie_value(flask_client)
    old_expires_at = standterm.time.time() + 1
    standterm.active_sessions[session_token] = old_expires_at

    response = flask_client.post('/session/renew')
    assert response.status_code == 200
    payload = response.get_json()
    assert payload['status'] == 'ok'
    assert payload['session_max_age_seconds'] == standterm.SESSION_COOKIE_MAX_AGE
    assert payload['renew_interval_seconds'] == standterm.SESSION_RENEW_INTERVAL_SECONDS
    assert standterm.active_sessions[session_token] > old_expires_at
    assert 'Set-Cookie' in response.headers


def test_session_renew_rejects_missing_or_expired_session():
    flask_client = standterm.app.test_client()
    response = flask_client.post('/session/renew')
    assert response.status_code == 403
    assert response.get_json()['error_code'] == 'session_required'

    flask_client = make_flask_client()
    session_token = flask_session_cookie_value(flask_client)
    standterm.active_sessions[session_token] = standterm.time.time() - 1
    response = flask_client.post('/session/renew')
    assert response.status_code == 403
    assert response.get_json()['error_code'] == 'session_required'
    assert session_token not in standterm.active_sessions


def make_desktop_flask_client():
    client = standterm.app.test_client()
    client.set_cookie(standterm.SESSION_COOKIE_NAME, standterm.create_desktop_session())
    return client


def test_desktop_session_survives_idle_cleanup_and_renewal():
    desktop_client = make_desktop_flask_client()
    desktop_token = flask_session_cookie_value(desktop_client)
    desktop_bridge = add_dummy_bridge(desktop_token)
    browser_client = make_flask_client()
    browser_token = flask_session_cookie_value(browser_client)
    browser_bridge = add_dummy_bridge(browser_token)
    future = standterm.time.time() + 30 * 24 * 60 * 60

    with patch.object(standterm.time, 'time', return_value=future):
        assert standterm.is_valid_session(desktop_token)
        standterm.cleanup_expired_sessions()
        assert standterm.get_bridge(desktop_token, standterm.TERMINAL_ID_MAIN) is desktop_bridge
        assert not desktop_bridge.closing
        assert browser_bridge.closing
        assert browser_token not in standterm.active_sessions
        assert browser_client.post('/session/renew').status_code == 403
        for response in (desktop_client.get('/'), desktop_client.post('/session/renew')):
            assert response.status_code == 200
            cookie = response.headers['Set-Cookie']
            assert 'Max-Age=' not in cookie and 'Expires=' not in cookie
            assert 'HttpOnly' in cookie and 'SameSite=Strict' in cookie
        payload = response.get_json()
        assert payload['session_expires_at'] is None
        assert payload['session_max_age_seconds'] is None
        assert payload['renew_interval_seconds'] == standterm.SESSION_RENEW_INTERVAL_SECONDS
        assert standterm.active_sessions[desktop_token] is None


def test_desktop_session_still_requires_private_cookie_and_live_process():
    client = make_desktop_flask_client()
    token = flask_session_cookie_value(client)
    unknown = standterm.app.test_client()
    assert unknown.get('/?desktop=1').status_code == 401
    assert unknown.post('/session/renew', headers={'X-StandTerm-Desktop': '1'}).status_code == 403
    ordinary_login = unknown.post('/login', data={'token': standterm.ACCESS_TOKEN, 'desktop': '1'})
    assert ordinary_login.status_code == 302
    assert f'Max-Age={standterm.SESSION_COOKIE_MAX_AGE}' in ordinary_login.headers['Set-Cookie']
    assert standterm.active_sessions[flask_session_cookie_value(unknown)] is not None

    standterm.active_sessions.pop(token)
    assert not standterm.is_valid_session(token)
    assert client.post('/session/renew').status_code == 403
    assert client.get('/').status_code == 401
    assert token not in standterm.active_sessions


def test_desktop_session_does_not_bypass_external_agent_mint_or_expiry():
    flask_client = make_desktop_flask_client()
    token = flask_session_cookie_value(flask_client)
    client = make_socket_client(flask_client)
    try:
        add_dummy_bridge(token)
        sid = current_sid_for_session(token)
        external_token, _record, error = standterm.mint_external_agent_attach_token(
            token, standterm.TERMINAL_ID_MAIN, sid)
        assert error is not None and external_token is None
        client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
        external_token, _record, error = standterm.mint_external_agent_attach_token(
            token, standterm.TERMINAL_ID_MAIN, sid, idle_timeout_seconds=-1)
        assert error is None
        result = standterm.process_external_agent_command({
            'op': 'state', 'token': external_token, 'terminal_id': standterm.TERMINAL_ID_MAIN,
        })
        assert result['error_code'] == standterm.AGENT_ERROR_EXTERNAL_AGENT_EXPIRED
        assert standterm.is_valid_session(token)
    finally:
        client.disconnect()


def test_session_recovery_context_requires_hostname_and_secure_origin():
    assert build_webauthn_context('http://localhost:5000/') == {
        'rp_id': 'localhost',
        'origin': 'http://localhost:5000',
    }
    assert build_webauthn_context('https://standterm.example:5443/') == {
        'rp_id': 'standterm.example',
        'origin': 'https://standterm.example:5443',
    }

    for url_root, expected_error in (
        ('https://172.20.1.2:5000/', 'session_recovery_ip_origin_unsupported'),
        ('http://standterm.example:5000/', 'session_recovery_secure_origin_required'),
    ):
        try:
            build_webauthn_context(url_root)
        except SessionRecoveryError as exc:
            assert exc.error_code == expected_error
        else:
            raise AssertionError(f'{url_root} unexpectedly enabled platform recovery')


def test_native_loopback_access_host_uses_localhost_for_webauthn():
    original_is_wsl = standterm.is_wsl
    try:
        standterm.is_wsl = lambda: False
        assert standterm.get_access_host('127.0.0.1') == 'localhost'
        assert standterm.get_access_host('::1') == 'localhost'
        assert standterm.get_access_host('192.0.2.10') == '192.0.2.10'
    finally:
        standterm.is_wsl = original_is_wsl


def test_session_recovery_registration_options_require_live_session_and_hostname():
    flask_client = standterm.app.test_client()
    response = flask_client.post('/session-recovery/register/options', base_url='http://localhost')
    assert response.status_code == 403
    assert response.get_json()['error_code'] == 'session_required'

    flask_client = make_flask_client()
    response = flask_client.post('/session-recovery/register/options', base_url='http://localhost')
    assert response.status_code == 200
    payload = response.get_json()['public_key']
    assert payload['rp']['id'] == 'localhost'
    assert payload['authenticatorSelection']['authenticatorAttachment'] == 'platform'
    assert payload['authenticatorSelection']['residentKey'] == 'required'
    assert payload['authenticatorSelection']['userVerification'] == 'required'
    assert isinstance(payload['ceremony_id'], str)

    ip_client = standterm.app.test_client()
    response = ip_client.get(
        '/?token=' + standterm.ACCESS_TOKEN,
        base_url='https://172.20.1.2:5000',
    )
    assert response.status_code == 200
    response = ip_client.get('/session-recovery/status', base_url='https://172.20.1.2:5000')
    payload = response.get_json()
    assert response.status_code == 200
    assert payload['available'] is False
    assert payload['error_code'] == 'session_recovery_ip_origin_unsupported'


def test_session_recovery_store_excludes_session_and_access_tokens():
    store_path = Path(SESSION_RECOVERY_TEST_DIR.name) / 'isolated_credentials.json'
    store = SessionRecoveryCredentialStore(store_path)
    store.save({
        'credential_id': 'credential-public-id',
        'credential_public_key': 'public-key-material',
        'sign_count': 0,
        'rp_id': 'localhost',
        'created_at': 1,
        'device_type': 'single_device',
        'backed_up': False,
        'transports': ['internal'],
        'session_token': 'must-not-persist',
        'access_token': 'must-not-persist',
    })
    stored_text = store_path.read_text(encoding='utf-8')
    assert 'credential-public-id' in stored_text
    assert 'session_token' not in stored_text
    assert 'access_token' not in stored_text
    assert stat.S_IMODE(store_path.stat().st_mode) & 0o077 == 0


def test_session_recovery_ceremonies_expire_and_are_single_use():
    current_time = [100.0]
    store = SessionRecoveryCeremonyStore(time_func=lambda: current_time[0])
    ceremony_id = store.create('authentication', 'local-client', challenge=b'challenge')
    assert store.consume(ceremony_id, 'authentication')['challenge'] == b'challenge'

    try:
        store.consume(ceremony_id, 'authentication')
    except SessionRecoveryError as exc:
        assert exc.error_code == 'session_recovery_ceremony_invalid'
    else:
        raise AssertionError('a platform recovery ceremony was accepted twice')

    ceremony_id = store.create('authentication', 'local-client', challenge=b'challenge')
    current_time[0] += 121
    try:
        store.consume(ceremony_id, 'authentication')
    except SessionRecoveryError as exc:
        assert exc.error_code == 'session_recovery_ceremony_invalid'
    else:
        raise AssertionError('an expired platform recovery ceremony was accepted')


def test_session_recovery_unauthenticated_options_offer_only_armed_credentials():
    store_path = Path(SESSION_RECOVERY_TEST_DIR.name) / 'armed_credentials.json'
    service = SessionRecoveryService(SessionRecoveryCredentialStore(store_path))
    credential_id = base64.urlsafe_b64encode(b'credential-id').decode('ascii').rstrip('=')
    service.credential_store.save({
        'credential_id': credential_id,
        'credential_public_key': base64.urlsafe_b64encode(b'public-key').decode('ascii').rstrip('='),
        'sign_count': 0,
        'rp_id': 'localhost',
        'created_at': 1,
        'device_type': 'single_device',
        'backed_up': False,
        'transports': ['internal'],
    })
    try:
        service.begin_authentication(
            'http://localhost:5000/',
            '127.0.0.1',
            bound_only=True,
        )
    except SessionRecoveryError as exc:
        assert exc.error_code == 'session_recovery_no_live_session'
    else:
        raise AssertionError('unarmed credential was offered to an unauthenticated recovery page')

    service.bind('localhost', credential_id, 'live-session')
    options = service.begin_authentication(
        'http://localhost:5000/',
        '127.0.0.1',
        bound_only=True,
    )
    assert options['allowCredentials'] == [{'id': credential_id, 'type': 'public-key'}]


def test_session_recovery_complete_restores_bound_live_session_cookie():
    service = standterm.session_recovery_service
    original_finish = service.finish_authentication
    service.finish_authentication = lambda *_args, **_kwargs: {
        'credential_id': 'credential-id',
        'rp_id': 'localhost',
        'backed_up': False,
    }
    try:
        for owner_client in (make_flask_client(), make_desktop_flask_client()):
            owner_session = flask_session_cookie_value(owner_client)
            process_lifetime = standterm.active_sessions[owner_session] is None
            service.bind('localhost', 'credential-id', owner_session)
            recovery_client = standterm.app.test_client()
            response = recovery_client.post(
                '/session-recovery/authenticate/complete',
                base_url='http://localhost',
                json={'ceremony_id': 'test', 'credential': {}},
            )
            assert response.status_code == 200
            assert response.get_json()['result'] == 'recovered'
            assert flask_session_cookie_value(recovery_client) == owner_session
            cookie = response.headers['Set-Cookie']
            if process_lifetime:
                assert standterm.active_sessions[owner_session] is None
                assert 'Max-Age=' not in cookie and 'Expires=' not in cookie
            else:
                assert standterm.active_sessions[owner_session] > standterm.time.time()
                assert f'Max-Age={standterm.SESSION_COOKIE_MAX_AGE}' in cookie
    finally:
        service.finish_authentication = original_finish


def test_expired_session_discards_platform_recovery_binding():
    flask_client = make_flask_client()
    session_token = flask_session_cookie_value(flask_client)
    service = standterm.session_recovery_service
    service.bind('localhost', 'credential-id', session_token)
    standterm.active_sessions[session_token] = standterm.time.time() - 1
    assert standterm.is_valid_session(session_token) is False
    assert service.get_binding('localhost', 'credential-id') is None


def test_access_url_endpoint_requires_session_and_is_no_store():
    flask_client = standterm.app.test_client()
    response = flask_client.get('/access-url')
    assert response.status_code == 403
    assert response.get_json()['error_code'] == 'session_required'

    flask_client = make_flask_client()
    response = flask_client.get('/access-url')
    assert response.status_code == 200
    payload = response.get_json()
    assert payload['status'] == 'ok'
    assert payload['access_url'].endswith('/?token=' + standterm.ACCESS_TOKEN)
    assert payload['localhost_access_url'] is None or payload['localhost_access_url'].endswith('/?token=' + standterm.ACCESS_TOKEN)
    assert 'no-store' in response.headers['Cache-Control']
    assert response.headers['Referrer-Policy'] == 'no-referrer'
    assert response.headers['X-Content-Type-Options'] == 'nosniff'


def current_session_token():
    assert standterm.socket_session_tokens
    return next(reversed(standterm.socket_session_tokens.values()))


def current_sid_for_session(session_token):
    matches = [
        sid for sid, token in standterm.socket_session_tokens.items()
        if token == session_token
    ]
    assert matches
    return matches[-1]


def received_events(client, name):
    return [event for event in client.get_received() if event['name'] == name]


def last_payload(client, name):
    events = received_events(client, name)
    assert events, name
    return events[-1]['args'][0]

def wait_for_event(client, name, timeout=2):
    deadline = time.time() + timeout
    while time.time() < deadline:
        events = received_events(client, name)
        if events:
            return events[-1]
        time.sleep(0.01)
    raise AssertionError(name)


def wait_until(predicate, description, timeout=2):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(description)


def add_dummy_bridge(session_token):
    bridge = DummyBridge(session_token, standterm.TERMINAL_ID_MAIN)
    standterm.set_bridge(session_token, standterm.TERMINAL_ID_MAIN, bridge)
    return bridge


def valid_viewport_snapshot(seq=1, rows=2, cols=4, fill='line', lines=None):
    if lines is not None:
        rows = len(lines)
    return {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'cols': cols,
        'rows': rows,
        'viewport_y': 0,
        'base_y': 0,
        'snapshot_seq': seq,
        'output_seq': 0,
        'captured_at': '2026-05-22T00:00:00.000Z',
        'lines': list(lines) if lines is not None else [fill for _ in range(rows)],
    }


def test_pause_blocks_pending_approval():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    assert last_payload(client, standterm.AGENT_EVENT_STATE)['mode'] == standterm.AGENT_MODE_OBSERVE

    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'approval',
    })
    client.emit(standterm.AGENT_EVENT_SUGGESTION_REQUEST, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mock_input': 'blocked\n',
    })
    action = last_payload(client, standterm.AGENT_EVENT_ACTION_REQUEST)

    client.emit(standterm.AGENT_EVENT_PAUSE, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    assert last_payload(client, standterm.AGENT_EVENT_STATE)['mode'] == standterm.AGENT_MODE_PAUSED

    client.emit(standterm.AGENT_EVENT_ACTION_APPROVE, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'action_id': action['action_id'],
    })
    assert bridge.writes == []
    result = last_payload(client, standterm.AGENT_EVENT_ACTION_RESULT)
    assert result['error_code'] in {standterm.AGENT_ERROR_PAUSED, standterm.AGENT_ERROR_ACTION_NOT_PENDING}

    client.disconnect()


def test_operator_observation_logs_metadata_without_input_preview():
    previous_dir = standterm.OPERATOR_OBSERVATION_DIR
    with tempfile.TemporaryDirectory() as temp_dir:
        standterm.OPERATOR_OBSERVATION_DIR = Path(temp_dir)
        client = make_client()
        session_token = current_session_token()
        bridge = add_dummy_bridge(session_token)

        client.emit(standterm.OPERATOR_OBSERVATION_EVENT_START, {
            'terminal_id': standterm.TERMINAL_ID_MAIN,
        })
        state = last_payload(client, standterm.OPERATOR_OBSERVATION_EVENT_STATE)
        assert state['active'] is True
        assert state['enabled'] is True
        observation_id = state['observation_id']

        client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
        client.emit(standterm.AGENT_EVENT_MODE_SET, {
            'terminal_id': standterm.TERMINAL_ID_MAIN,
            'mode': 'observe',
        })
        client.emit('ssh_input', {
            'terminal_id': standterm.TERMINAL_ID_MAIN,
            'data': 'secret command\n',
        })
        client.emit(standterm.OPERATOR_OBSERVATION_EVENT_MARK, {
            'terminal_id': standterm.TERMINAL_ID_MAIN,
        })
        client.emit(standterm.OPERATOR_OBSERVATION_EVENT_STOP, {
            'terminal_id': standterm.TERMINAL_ID_MAIN,
        })
        state = last_payload(client, standterm.OPERATOR_OBSERVATION_EVENT_STATE)
        assert state['active'] is False

        paths = list(Path(temp_dir).glob(f'*/{observation_id}.jsonl'))
        assert len(paths) == 1
        lines = [json.loads(line) for line in paths[0].read_text(encoding='utf-8').splitlines()]
        kinds = [line.get('kind') for line in lines if line.get('event_type') == 'operator_observation_event']
        assert 'agent_mode_set' in kinds
        assert 'terminal_input' in kinds
        assert 'operator_mark' in kinds
        joined = json.dumps(lines, ensure_ascii=False)
        assert 'secret command' not in joined
        input_event = next(line for line in lines if line.get('kind') == 'terminal_input')
        assert input_event['metadata']['byte_length'] == len('secret command\n')
        assert input_event['metadata']['raw_preview_recorded'] is False
    standterm.OPERATOR_OBSERVATION_DIR = previous_dir


def test_operator_observation_state_syncs_across_viewers():
    previous_dir = standterm.OPERATOR_OBSERVATION_DIR
    with tempfile.TemporaryDirectory() as temp_dir:
        standterm.OPERATOR_OBSERVATION_DIR = Path(temp_dir)
        flask_client = standterm.app.test_client()
        response = flask_client.get('/?token=' + standterm.ACCESS_TOKEN)
        assert response.status_code == 200
        client_a = make_socket_client(flask_client)
        client_b = make_socket_client(flask_client)
        session_token = current_session_token()
        add_dummy_bridge(session_token)

        client_a.emit(standterm.OPERATOR_OBSERVATION_EVENT_START, {
            'terminal_id': standterm.TERMINAL_ID_MAIN,
        })
        state_a = last_payload(client_a, standterm.OPERATOR_OBSERVATION_EVENT_STATE)
        state_b = last_payload(client_b, standterm.OPERATOR_OBSERVATION_EVENT_STATE)
        assert state_a['active'] is True
        assert state_b['active'] is True
        assert state_a['observation_id'] == state_b['observation_id']

        client_b.emit(standterm.OPERATOR_OBSERVATION_EVENT_STOP, {
            'terminal_id': standterm.TERMINAL_ID_MAIN,
        })
        assert last_payload(client_a, standterm.OPERATOR_OBSERVATION_EVENT_STATE)['active'] is False
        assert last_payload(client_b, standterm.OPERATOR_OBSERVATION_EVENT_STATE)['active'] is False
    standterm.OPERATOR_OBSERVATION_DIR = previous_dir


def test_approval_and_direct_writes_use_gate():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'approval',
    })
    state = last_payload(client, standterm.AGENT_EVENT_STATE)
    client.emit(standterm.AGENT_EVENT_SUGGESTION_REQUEST, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mock_input': 'approved\n',
    })
    action = last_payload(client, standterm.AGENT_EVENT_ACTION_REQUEST)
    assert action['requires_approval'] is True
    assert action['session_id'].startswith('ags_')
    assert action['viewer_id'].startswith('agv_')
    assert action['agent_binding_id'].startswith('agb_')
    assert action['proposal_id'].startswith('agp_')
    assert action['mode_version'] == state['mode_version']
    assert action['privacy_state'] == standterm.AGENT_PRIVACY_NORMAL
    assert action['privacy_version'] == state['privacy_version']
    assert action['escaped_preview'] == 'approved\\n'

    client.emit(standterm.AGENT_EVENT_ACTION_APPROVE, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'action_id': action['action_id'],
        'proposal_id': action['proposal_id'],
        'session_id': action['session_id'],
        'viewer_id': action['viewer_id'],
        'agent_binding_id': action['agent_binding_id'],
        'mode_version': action['mode_version'],
        'privacy_version': action['privacy_version'],
    })
    assert ''.join(bridge.writes) == 'approved\n'
    assert last_payload(client, standterm.AGENT_EVENT_ACTION_RESULT)['status'] == standterm.AGENT_STATUS_COMPLETED

    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'direct',
    })
    client.emit(standterm.AGENT_EVENT_SUGGESTION_REQUEST, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mock_input': 'direct\n',
    })
    assert ''.join(bridge.writes) == 'approved\ndirect\n'
    assert last_payload(client, standterm.AGENT_EVENT_ACTION_RESULT)['status'] == standterm.AGENT_STATUS_COMPLETED

    client.disconnect()


def test_provider_run_uses_agent_gate():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit('replay_terminal', {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT, valid_viewport_snapshot())
    assert last_payload(client, standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT_RESULT)['status'] == 'accepted'

    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'approval',
    })
    client.emit(standterm.AGENT_EVENT_PROVIDER_RUN_REQUEST, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
    })
    action = last_payload(client, standterm.AGENT_EVENT_ACTION_REQUEST)
    assert action['requires_approval'] is True
    assert action['escaped_preview'] == 'pwd\\n'
    assert bridge.writes == []

    client.emit(standterm.AGENT_EVENT_ACTION_APPROVE, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'action_id': action['action_id'],
    })
    assert ''.join(bridge.writes) == 'pwd\n'

    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'direct',
    })
    client.emit(standterm.AGENT_EVENT_PROVIDER_RUN_REQUEST, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
    })
    assert ''.join(bridge.writes) == 'pwd\npwd\n'
    assert last_payload(client, standterm.AGENT_EVENT_ACTION_RESULT)['status'] == standterm.AGENT_STATUS_COMPLETED

    client.disconnect()


def test_provider_adapter_receives_context_and_exposes_run_metadata():
    provider = RecordingProvider('adapter\n')
    standterm.set_agent_provider_for_test(provider)
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit('replay_terminal', {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT, valid_viewport_snapshot(fill='screen'))
    assert last_payload(client, standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT_RESULT)['status'] == 'accepted'

    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'approval',
    })
    client.emit(standterm.AGENT_EVENT_PROVIDER_RUN_REQUEST, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
    })
    action = last_payload(client, standterm.AGENT_EVENT_ACTION_REQUEST)

    assert provider.contexts
    assert provider.contexts[-1]['terminal_id'] == standterm.TERMINAL_ID_MAIN
    assert provider.contexts[-1]['active_screen']['lines'] == ['screen', 'screen']
    assert provider.contexts[-1]['terminal_session']['session_id'] == action['session_id']
    assert provider.runs[-1]['run_id'].startswith('agr_')
    assert action['run_id'] == provider.runs[-1]['run_id']
    assert action['provider_name'] == 'recording'
    assert action['provider_version'] == 'test-1'
    assert action['provider_status'] == standterm.AGENT_RUN_STATUS_COMPLETED
    assert action['escaped_preview'] == 'adapter\\n'
    assert bridge.writes == []

    client.emit(standterm.AGENT_EVENT_ACTION_APPROVE, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'action_id': action['action_id'],
        'proposal_id': action['proposal_id'],
        'session_id': action['session_id'],
        'viewer_id': action['viewer_id'],
        'agent_binding_id': action['agent_binding_id'],
        'mode_version': action['mode_version'],
        'privacy_version': action['privacy_version'],
    })
    assert ''.join(bridge.writes) == 'adapter\n'

    audit_events = standterm.agent_audit_store.get_recent(session_token, standterm.TERMINAL_ID_MAIN)
    event_types = [event['event_type'] for event in audit_events]
    assert standterm.AGENT_AUDIT_PROVIDER_RUN_REQUEST in event_types
    assert standterm.AGENT_AUDIT_PROVIDER_RUN_START in event_types
    assert standterm.AGENT_AUDIT_PROVIDER_RUN_COMPLETE in event_types
    provider_events = [
        event for event in audit_events
        if event['event_type'] in {
            standterm.AGENT_AUDIT_PROVIDER_RUN_REQUEST,
            standterm.AGENT_AUDIT_PROVIDER_RUN_START,
            standterm.AGENT_AUDIT_PROVIDER_RUN_COMPLETE,
        }
    ]
    assert provider_events
    for event in provider_events:
        assert event['provider_name'] == 'recording'
        assert event['provider_version'] == 'test-1'
        assert event['run_id'] == action['run_id']

    client.disconnect()


def test_static_env_provider_is_explicit_adapter():
    provider = standterm.StaticEnvAgentProvider('static-adapter\n')
    standterm.set_agent_provider_for_test(provider)
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'direct',
    })
    client.emit(standterm.AGENT_EVENT_PROVIDER_RUN_REQUEST, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
    })

    assert ''.join(bridge.writes) == 'static-adapter\n'
    result = last_payload(client, standterm.AGENT_EVENT_ACTION_RESULT)
    assert result['status'] == standterm.AGENT_STATUS_COMPLETED
    assert result['provider_name'] == 'static_env'

    client.disconnect()


def test_provider_failure_is_typed_and_does_not_write():
    standterm.set_agent_provider_for_test(FailingProvider())
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'approval',
    })
    client.emit(standterm.AGENT_EVENT_PROVIDER_RUN_REQUEST, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
    })

    assert bridge.writes == []
    result = last_payload(client, standterm.AGENT_EVENT_ACTION_RESULT)
    assert result['error_code'] == standterm.AGENT_ERROR_PROVIDER_FAILED
    assert received_events(client, standterm.AGENT_EVENT_ACTION_REQUEST) == []
    audit_events = standterm.agent_audit_store.get_recent(session_token, standterm.TERMINAL_ID_MAIN)
    errors = [
        event for event in audit_events
        if event['event_type'] == standterm.AGENT_AUDIT_PROVIDER_RUN_ERROR
    ]
    assert errors
    assert errors[-1]['error_code'] == standterm.AGENT_ERROR_PROVIDER_FAILED
    assert errors[-1]['status'] == standterm.AGENT_RUN_STATUS_FAILED

    client.disconnect()


def test_invalid_provider_proposal_is_rejected_before_action_creation():
    standterm.set_agent_provider_for_test(InvalidProvider())
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'approval',
    })
    client.emit(standterm.AGENT_EVENT_PROVIDER_RUN_REQUEST, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
    })

    assert bridge.writes == []
    result = last_payload(client, standterm.AGENT_EVENT_ACTION_RESULT)
    assert result['error_code'] == standterm.AGENT_ERROR_PROVIDER_INVALID_PROPOSAL
    assert received_events(client, standterm.AGENT_EVENT_ACTION_REQUEST) == []
    audit_events = standterm.agent_audit_store.get_recent(session_token, standterm.TERMINAL_ID_MAIN)
    assert not [
        event for event in audit_events
        if event['event_type'] == standterm.AGENT_AUDIT_PROPOSAL_CREATED
    ]

    client.disconnect()


def test_external_agent_token_requires_enabled_agent_panel():
    client = make_client()
    session_token = current_session_token()
    add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    token, record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert token is None
    assert record is None
    assert error_code == standterm.AGENT_ERROR_NOT_ATTACHED

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'disabled',
    })
    token, record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert token is None
    assert record is None
    assert error_code == standterm.AGENT_ERROR_EXTERNAL_AGENT_DISABLED

    client.disconnect()


def test_external_agent_can_attach_and_read_authorized_screen():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit('replay_terminal', {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT, valid_viewport_snapshot(fill='screen'))
    assert last_payload(client, standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT_RESULT)['status'] == 'accepted'
    bridge.emit_output({
        'message_type': 'terminal',
        'data': 'terminal-output\n',
    })

    token, record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None
    assert record['idle_timeout_seconds'] == standterm.AGENT_EXTERNAL_ATTACH_TOKEN_IDLE_TIMEOUT_SECONDS
    assert record['expires_at'] > standterm.time.time()
    attach = standterm.process_external_agent_command({
        'op': 'attach',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
    })
    assert attach['status'] == 'ok'
    assert attach['external_agent_id'] == record['external_agent_id']
    assert attach['mode'] == standterm.AGENT_MODE_OBSERVE
    assert attach['terminal_session']['output_seq'] == 1
    assert attach['terminal_session']['last_output_at'] is not None
    assert attach['terminal_session']['terminal_quiet_ms'] >= 0
    assert attach['external_agent_token']['token_lifetime'] == 'idle_timeout'
    assert attach['external_agent_token']['idle_timeout_seconds'] == standterm.AGENT_EXTERNAL_ATTACH_TOKEN_IDLE_TIMEOUT_SECONDS
    assert attach['external_agent_token']['remaining_idle_ms'] > 0

    screen = standterm.process_external_agent_command({
        'op': 'screen',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
    })
    assert screen['status'] == 'ok'
    assert screen['screen']['lines'] == ['screen', 'screen']
    assert screen['state']['session_id'] == attach['session_id']

    tail = standterm.process_external_agent_command({
        'op': 'tail',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'since_output_seq': 0,
    })
    assert tail['status'] == 'ok'
    assert tail['since_output_seq'] == 0
    assert tail['first_available_output_seq'] == 1
    assert tail['dropped_before_output_seq'] == 0
    assert tail['gap']['detected'] is False
    assert tail['events'][-1]['data'] == 'terminal-output\n'

    audit_events = standterm.agent_audit_store.get_recent(session_token, standterm.TERMINAL_ID_MAIN)
    event_types = [event['event_type'] for event in audit_events]
    assert standterm.AGENT_AUDIT_EXTERNAL_AGENT_TOKEN_CREATED in event_types
    assert standterm.AGENT_AUDIT_EXTERNAL_AGENT_ATTACHED in event_types
    assert standterm.AGENT_AUDIT_EXTERNAL_AGENT_SCREEN in event_types
    assert standterm.AGENT_AUDIT_EXTERNAL_AGENT_TAIL in event_types
    for event in audit_events:
        assert 'token' not in event
        assert 'token_hash' not in event

    client.disconnect()


def test_headless_grid_skips_color_parameters_and_keeps_cursor_controls():
    grid = standterm.HeadlessTerminalGrid(12, 4)
    with patch.object(grid, '_csi_numbers', wraps=grid._csi_numbers) as parsed:
        grid.feed('\x1b[2;3H\x1b[38;2;12;34;56;48;2;3;10;24m\u259a\x1b[0m\x1b[1CX')
        assert [call.args[0] for call in parsed.call_args_list] == ['2;3', '1']
    assert grid.snapshot('main')['lines'] == ['', '  \u259a X', '', '']


def test_external_agent_screen_falls_back_to_headless_grid_without_browser_snapshot():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)
    bridge.update_terminal_size(12, 4)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    bridge.emit_output({
        'message_type': 'terminal',
        'data': 'old prompt\r\n',
    })
    bridge.emit_output({
        'message_type': 'terminal',
        'data': '\x1b[?1049hfirst\r\nsecond',
    })
    bridge.emit_output({
        'message_type': 'terminal',
        'data': '\r\x1b[2Kdone',
    })
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None

    screen = standterm.process_external_agent_command({
        'op': 'screen',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
    })
    assert screen['status'] == 'ok'
    assert screen['screen']['source'] == standterm.AGENT_HEADLESS_SCREEN_SOURCE
    assert screen['screen']['provisional'] is True
    assert screen['screen']['cols'] == 12
    assert screen['screen']['rows'] == 4
    assert screen['screen']['output_seq'] == 3
    assert screen['screen']['screen_seq'] == 3
    assert screen['screen']['lines'] == ['first', 'done', '', '']
    assert screen['screen']['cursor_x'] == len('done')
    assert screen['screen']['cursor_y'] == 1

    tail_screen = standterm.process_external_agent_command({
        'op': 'screen',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'tail_lines': 2,
    })
    assert tail_screen['status'] == 'ok'
    assert tail_screen['screen']['lines'] == ['', '']
    assert tail_screen['screen']['original_line_count'] == 4
    assert tail_screen['screen']['region'] == {
        'top': 2,
        'bottom': 4,
        'tail_lines': 2,
    }

    quiet_screen = standterm.process_external_agent_command({
        'op': 'screen',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'wait_ms': 1000,
        'quiet_ms': 20,
    })
    assert quiet_screen['status'] == 'ok'
    assert quiet_screen['screen_wait']['wait_ms'] == 1000
    assert quiet_screen['screen_wait']['quiet_ms'] == 20
    assert quiet_screen['screen_wait']['settled'] is True
    assert quiet_screen['screen_wait']['timed_out'] is False
    assert quiet_screen['screen_wait']['terminal_quiet_ms'] >= 20

    client.disconnect()


def test_connection_profile_limits_agent_permission_and_supplies_notes():
    def parse(**fields):
        return standterm.validate_start_ssh_payload(
            {'connection_type': 'telnet', 'terminal_id': 'main', 'host': '127.0.0.1', 'port': '23', **fields},
            '127.0.0.1',
        )

    for fields, error_code in (
        ({'agent_notes': 'x' * (standterm.AGENT_NOTES_MAX_CHARS + 1)}, 'invalid_agent_notes'),
        ({'agent_notes': 'bell\x07'}, 'invalid_agent_notes'),
        ({'agent_notes': ['note']}, 'invalid_agent_notes'),
        ({'agent_mode_limit': 'disabled'}, 'invalid_agent_mode_limit'),
        ({'agent_mode_limit': ['observe']}, 'invalid_agent_mode_limit'),
    ):
        payload, error = parse(**fields)
        assert payload is None and error['error_code'] == error_code, (fields, error)
    payload, error = parse(agent_notes=' Line 1\r\nLine 2 ', agent_mode_limit='approval_pending')
    assert error is None and payload['agent_notes'] == 'Line 1\nLine 2'
    assert payload['agent_mode_limit'] == standterm.AGENT_MODE_APPROVAL_PENDING
    payload, _error = parse(agent_notes='', agent_mode_limit='direct_active')
    assert 'agent_notes' not in payload and 'agent_mode_limit' not in payload

    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    bridge.agent_notes = 'Do not reload.'
    bridge.agent_mode_limit = standterm.AGENT_MODE_APPROVAL_PENDING
    main = {'terminal_id': standterm.TERMINAL_ID_MAIN}
    mode = lambda: standterm.get_agent_state(session_token, 'main', current_sid_for_session(session_token)).mode
    listed, = standterm.build_terminal_list(session_token)
    assert listed['agent_mode_limit'] == bridge.metadata()['agent_mode_limit'] == 'approval_pending'

    client.emit(standterm.AGENT_EVENT_MODE_SET, {**main, 'mode': 'approval_pending'})
    assert mode() == standterm.AGENT_MODE_APPROVAL_PENDING
    client.get_received()
    client.emit(standterm.AGENT_EVENT_MODE_SET, {**main, 'mode': 'direct_active'})
    assert mode() == standterm.AGENT_MODE_APPROVAL_PENDING
    assert any(event['args'][0].get('error_code') == standterm.AGENT_ERROR_MODE_LIMITED
               for event in client.get_received() if event['args'])
    client.emit(standterm.AGENT_EVENT_PAUSE, main)
    client.emit(standterm.AGENT_EVENT_RESUME, {**main, 'mode': 'direct_active'})
    assert mode() == standterm.AGENT_MODE_PAUSED
    client.emit(standterm.AGENT_EVENT_RESUME, {**main, 'mode': 'approval_pending'})
    assert mode() == standterm.AGENT_MODE_APPROVAL_PENDING

    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token, standterm.TERMINAL_ID_MAIN, current_sid_for_session(session_token))
    assert error_code is None
    hello = standterm.process_external_agent_command({'op': 'hello', 'token': token})
    assert hello['state']['operator_notes'] == 'Do not reload.'
    bridge.agent_notes = ''
    state = standterm.process_external_agent_command({'op': 'state', 'token': token, **main})
    assert 'operator_notes' not in state
    client.disconnect()


def test_external_agent_screen_tail_lines_and_region_reduce_viewport_payload():
    client = make_client()
    session_token = current_session_token()
    add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    lines = ['line-0', 'line-1', 'line-2', 'line-3', 'line-4']
    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit('replay_terminal', {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(
        standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT,
        valid_viewport_snapshot(seq=1, cols=10, lines=lines),
    )
    assert last_payload(client, standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT_RESULT)['status'] == 'accepted'
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None

    tail_screen = standterm.process_external_agent_command({
        'op': 'screen',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'tail_lines': 2,
    })
    assert tail_screen['status'] == 'ok'
    assert tail_screen['screen']['lines'] == ['line-3', 'line-4']
    assert tail_screen['screen']['line_count'] == 2
    assert tail_screen['screen']['original_line_count'] == 5
    assert tail_screen['screen']['truncated'] is True
    assert tail_screen['screen']['region'] == {
        'top': 3,
        'bottom': 5,
        'tail_lines': 2,
    }
    assert tail_screen['screen']['provisional'] is True
    assert tail_screen['screen']['snapshot_seq'] == 1

    region_screen = standterm.process_external_agent_command({
        'op': 'screen',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'region': {
            'top': 1,
            'bottom': 4,
        },
    })
    assert region_screen['status'] == 'ok'
    assert region_screen['screen']['lines'] == ['line-1', 'line-2', 'line-3']
    assert region_screen['screen']['line_count'] == 3
    assert region_screen['screen']['original_line_count'] == 5
    assert region_screen['screen']['region'] == {'top': 1, 'bottom': 4}

    invalid = standterm.process_external_agent_command({
        'op': 'screen',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'tail_lines': 1,
        'region': {
            'top': 0,
            'bottom': 1,
        },
    })
    assert invalid['status'] == standterm.AGENT_STATUS_FAILED
    assert invalid['error_code'] == standterm.AGENT_ERROR_ACTION_INVALID_DATA

    client.disconnect()


def test_external_agent_render_requests_browser_viewport_png():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)
    viewport_png = make_test_png_base64(100, 30)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit('replay_terminal', {'terminal_id': standterm.TERMINAL_ID_MAIN})
    bridge.update_terminal_size(100, 30)
    bridge.emit_output({
        'message_type': 'terminal',
        'data': 'render-source\n',
    })
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None
    hello = standterm.process_external_agent_command({
        'op': 'hello',
        'token': token,
    })
    assert 'render' in hello['capabilities']

    result_box = {}

    def request_render():
        result_box['render'] = standterm.process_external_agent_command({
            'op': 'render',
            'token': token,
            'terminal_id': standterm.TERMINAL_ID_MAIN,
            'render_mode': 'visible_xterm_png',
            'wait_ms': 1000,
        })

    thread = threading.Thread(target=request_render)
    thread.start()
    request_event = wait_for_event(client, standterm.AGENT_EVENT_VIEWPORT_RENDER_REQUEST)
    request_payload = request_event['args'][0]
    assert request_payload['terminal_id'] == standterm.TERMINAL_ID_MAIN
    assert request_payload['render_type'] == 'xterm_viewport'
    assert request_payload['render_mode'] == standterm.AGENT_RENDER_MODE_VISIBLE_XTERM_PNG
    assert request_payload['mime_type'] == 'image/png'
    assert request_payload['cols'] == 100
    assert request_payload['rows'] == 30
    assert request_payload['output_seq'] == bridge.output_seq

    client.emit(standterm.AGENT_EVENT_VIEWPORT_RENDER_RESULT, {
        'request_id': request_payload['request_id'],
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'render_type': 'xterm_viewport',
        'render_mode': standterm.AGENT_RENDER_MODE_VISIBLE_XTERM_PNG,
        'mime_type': 'image/png',
        'image_base64': viewport_png,
        'cols': 100,
        'rows': 30,
        'pixel_width': 100,
        'pixel_height': 30,
        'output_seq': bridge.output_seq,
        'captured_at': '2026-05-22T00:00:00.000Z',
    })
    thread.join(timeout=2)
    assert not thread.is_alive()

    result = result_box['render']
    assert result['status'] == 'ok'
    assert result['render']['request_id'] == request_payload['request_id']
    assert result['render']['render_type'] == 'xterm_viewport'
    assert result['render']['render_mode'] == standterm.AGENT_RENDER_MODE_VISIBLE_XTERM_PNG
    assert result['render']['mime_type'] == 'image/png'
    assert result['render']['image_base64'] == viewport_png
    assert result['render']['image_byte_length'] > 0
    assert result['render']['output_seq'] == bridge.output_seq

    audit_events = standterm.agent_audit_store.get_recent(session_token, standterm.TERMINAL_ID_MAIN)
    render_audit = [
        event for event in audit_events
        if event['event_type'] == standterm.AGENT_AUDIT_EXTERNAL_AGENT_RENDER
    ][-1]
    assert render_audit['request_id'] == request_payload['request_id']
    assert render_audit['image_byte_length'] == result['render']['image_byte_length']
    assert 'image_base64' not in render_audit

    client.disconnect()


def test_external_agent_render_rejects_one_pixel_png_as_not_visible():
    one_pixel_png = (
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8'
        '/x8AAwMCAO+/p9sAAAAASUVORK5CYII='
    )
    expected_request = {
        'request_id': 'agrv_background',
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'render_mode': standterm.AGENT_RENDER_MODE_VISIBLE_XTERM_PNG,
    }
    result, error_code = standterm.validate_agent_viewport_render_result_payload({
        'request_id': expected_request['request_id'],
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'render_type': 'xterm_viewport',
        'render_mode': standterm.AGENT_RENDER_MODE_VISIBLE_XTERM_PNG,
        'mime_type': 'image/png',
        'image_base64': one_pixel_png,
        'cols': 100,
        'rows': 30,
        'pixel_width': 1,
        'pixel_height': 1,
        'output_seq': 1,
    }, expected_request)

    assert result is None
    assert error_code == standterm.AGENT_ERROR_RENDER_NOT_VISIBLE


def test_external_agent_render_mirror_screen_returns_structured_screen_without_png_request():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)
    bridge.emit_output({
        'message_type': 'terminal',
        'data': 'mirror-render\n',
    })

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None

    result = standterm.process_external_agent_command({
        'op': 'render',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'render_mode': 'mirror_screen',
    })
    assert result['status'] == 'ok'
    assert result['output_seq'] == bridge.output_seq
    assert result['render']['render_mode'] == standterm.AGENT_RENDER_MODE_MIRROR_SCREEN
    assert result['render']['render_type'] == 'terminal_screen'
    assert result['render']['data_format'] == 'terminal_screen'
    assert result['render']['mime_type'] == 'application/vnd.standterm.screen+json'
    assert result['render']['source'] == standterm.AGENT_HEADLESS_SCREEN_SOURCE
    assert result['render']['output_seq'] == bridge.output_seq
    assert 'image_base64' not in result['render']

    render_requests = received_events(client, standterm.AGENT_EVENT_VIEWPORT_RENDER_REQUEST)
    assert render_requests == []

    invalid = standterm.process_external_agent_command({
        'op': 'render',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'render_mode': 'unknown',
    })
    assert invalid['status'] == standterm.AGENT_STATUS_FAILED
    assert invalid['error_code'] == standterm.AGENT_ERROR_ACTION_INVALID_DATA

    audit_events = standterm.agent_audit_store.get_recent(session_token, standterm.TERMINAL_ID_MAIN)
    render_audit = [
        event for event in audit_events
        if event['event_type'] == standterm.AGENT_AUDIT_EXTERNAL_AGENT_RENDER
    ][-1]
    assert render_audit['render_mode'] == standterm.AGENT_RENDER_MODE_MIRROR_SCREEN
    assert render_audit['render_type'] == 'terminal_screen'
    assert render_audit['line_count'] == result['render']['line_count']
    assert 'lines' not in render_audit

    client.disconnect()


def test_external_agent_render_auto_uses_mirror_screen_without_png_request():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)
    bridge.emit_output({
        'message_type': 'terminal',
        'data': 'auto-mirror-render\n',
    })

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None

    result = standterm.process_external_agent_command({
        'op': 'render',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
    })
    assert result['status'] == 'ok'
    assert result['render']['render_mode'] == standterm.AGENT_RENDER_MODE_MIRROR_SCREEN
    assert result['render']['render_type'] == 'terminal_screen'
    assert result['render']['data_format'] == 'terminal_screen'
    assert result['render']['mime_type'] == 'application/vnd.standterm.screen+json'
    assert result['render']['output_seq'] == bridge.output_seq
    assert 'image_base64' not in result['render']

    render_requests = received_events(client, standterm.AGENT_EVENT_VIEWPORT_RENDER_REQUEST)
    assert render_requests == []

    audit_events = standterm.agent_audit_store.get_recent(session_token, standterm.TERMINAL_ID_MAIN)
    render_audit = [
        event for event in audit_events
        if event['event_type'] == standterm.AGENT_AUDIT_EXTERNAL_AGENT_RENDER
    ][-1]
    assert render_audit['requested_render_mode'] == standterm.AGENT_RENDER_MODE_AUTO
    assert render_audit['render_mode'] == standterm.AGENT_RENDER_MODE_MIRROR_SCREEN

    client.disconnect()


def test_external_agent_render_timeout_is_typed():
    client = make_client()
    session_token = current_session_token()
    add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit('replay_terminal', {'terminal_id': standterm.TERMINAL_ID_MAIN})
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None

    result = standterm.process_external_agent_command({
        'op': 'render',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'render_mode': 'visible_xterm_png',
        'wait_ms': 10,
    })
    assert result['status'] == standterm.AGENT_STATUS_FAILED
    assert result['error_code'] == standterm.AGENT_ERROR_RENDER_TIMEOUT

    client.disconnect()


def test_external_agent_tail_reports_gap_metadata():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    bridge.output_seq = 5
    bridge.replay_buffer.clear()
    bridge.replay_buffer.append({
        'message_type': 'terminal',
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'data': 'fifth\n',
        'output_seq': 5,
    })
    bridge.replay_buffer_bytes = len('fifth\n')
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None

    tail = standterm.process_external_agent_command({
        'op': 'tail',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'since_output_seq': 1,
        'limit': 10,
    })
    assert tail['status'] == 'ok'
    assert tail['output_seq'] == 5
    assert tail['since_output_seq'] == 1
    assert tail['available_event_count'] == 1
    assert tail['returned_event_count'] == 1
    assert tail['last_returned_output_seq'] == 5
    assert tail['next_since_output_seq'] == 5
    assert tail['more_available'] is False
    assert tail['first_available_output_seq'] == 5
    assert tail['dropped_before_output_seq'] == 4
    assert tail['gap'] == {
        'detected': True,
        'from_output_seq': 2,
        'to_output_seq': 4,
        'missing_count': 3,
    }
    assert tail['events'] == [{
        'message_type': 'terminal',
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'data': 'fifth\n',
        'output_seq': 5,
    }]

    audit_events = standterm.agent_audit_store.get_recent(session_token, standterm.TERMINAL_ID_MAIN)
    tail_audit = [
        event for event in audit_events
        if event['event_type'] == standterm.AGENT_AUDIT_EXTERNAL_AGENT_TAIL
    ][-1]
    assert tail_audit['gap']['detected'] is True

    client.disconnect()


def test_external_agent_tail_strip_ansi_is_explicit_plain_format():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None
    raw_data = '\x1b[31mred\x1b[0m\r\nnext\x1b]0;title\x07\n'
    bridge.emit_output({
        'message_type': 'terminal',
        'data': raw_data,
    })

    raw_tail = standterm.process_external_agent_command({
        'op': 'tail',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'since_output_seq': 0,
    })
    assert raw_tail['status'] == 'ok'
    assert raw_tail['events'][-1]['data'] == raw_data
    assert 'strip_ansi' not in raw_tail

    plain_tail = standterm.process_external_agent_command({
        'op': 'tail',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'since_output_seq': 0,
        'strip_ansi': True,
    })
    assert plain_tail['status'] == 'ok'
    assert plain_tail['strip_ansi'] is True
    assert plain_tail['data_format'] == 'plain'
    assert plain_tail['events'][-1]['data'] == 'red\nnext\n'

    client.disconnect()


def test_external_agent_tail_limit_preserves_cursor_order():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    for index in range(1, 5):
        bridge.emit_output({
            'message_type': 'terminal',
            'data': f'line-{index}\n',
        })
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None

    first_page = standterm.process_external_agent_command({
        'op': 'tail',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'since_output_seq': 0,
        'limit': 2,
    })
    assert first_page['status'] == 'ok'
    assert first_page['gap']['detected'] is False
    assert [event['output_seq'] for event in first_page['events']] == [1, 2]
    assert first_page['output_seq'] == 4
    assert first_page['available_event_count'] == 4
    assert first_page['returned_event_count'] == 2
    assert first_page['last_returned_output_seq'] == 2
    assert first_page['next_since_output_seq'] == 2
    assert first_page['more_available'] is True

    second_page = standterm.process_external_agent_command({
        'op': 'tail',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'since_output_seq': first_page['next_since_output_seq'],
        'limit': 2,
    })
    assert second_page['status'] == 'ok'
    assert second_page['gap']['detected'] is False
    assert [event['output_seq'] for event in second_page['events']] == [3, 4]
    assert second_page['available_event_count'] == 2
    assert second_page['returned_event_count'] == 2
    assert second_page['last_returned_output_seq'] == 4
    assert second_page['next_since_output_seq'] == 4
    assert second_page['more_available'] is False

    client.disconnect()


def test_external_agent_tail_wait_returns_after_new_output():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None

    result_box = {}

    def request_tail():
        result_box['tail'] = standterm.process_external_agent_command({
            'op': 'tail',
            'token': token,
            'terminal_id': standterm.TERMINAL_ID_MAIN,
            'since_output_seq': 0,
            'limit': 10,
            'wait_ms': 1000,
        })

    thread = threading.Thread(target=request_tail)
    thread.start()
    time.sleep(0.05)
    bridge.emit_output({
        'message_type': 'terminal',
        'data': 'waited-line\n',
    })
    thread.join(timeout=2)
    assert not thread.is_alive()
    tail = result_box['tail']
    assert tail['status'] == 'ok'
    assert tail['wait_ms'] == 1000
    assert [event['data'] for event in tail['events']] == ['waited-line\n']

    client.disconnect()


def test_external_agent_tail_wait_times_out_without_output():
    client = make_client()
    session_token = current_session_token()
    add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None

    started = time.monotonic()
    tail = standterm.process_external_agent_command({
        'op': 'tail',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'since_output_seq': 0,
        'limit': 10,
        'wait_ms': 20,
    })
    elapsed = time.monotonic() - started
    assert tail['status'] == 'ok'
    assert tail['wait_ms'] == 20
    assert tail['events'] == []
    assert elapsed < 0.5

    client.disconnect()


def test_external_agent_tail_wait_stops_on_pause():
    client = make_client()
    session_token = current_session_token()
    add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None

    result_box = {}

    def request_tail():
        result_box['tail'] = standterm.process_external_agent_command({
            'op': 'tail',
            'token': token,
            'terminal_id': standterm.TERMINAL_ID_MAIN,
            'since_output_seq': 0,
            'limit': 10,
            'wait_ms': 1000,
        })

    thread = threading.Thread(target=request_tail)
    thread.start()
    time.sleep(0.05)
    client.emit(standterm.AGENT_EVENT_PAUSE, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    thread.join(timeout=2)
    assert not thread.is_alive()
    assert result_box['tail']['status'] == standterm.AGENT_STATUS_FAILED
    assert result_box['tail']['error_code'] == standterm.AGENT_ERROR_PAUSED

    client.disconnect()


def test_external_agent_wait_output_returns_structured_result_without_display_by_default():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None

    result_box = {}

    def request_wait():
        result_box['wait'] = standterm.process_external_agent_command({
            'op': 'wait',
            'condition': 'output',
            'token': token,
            'terminal_id': standterm.TERMINAL_ID_MAIN,
            'since_output_seq': 0,
            'wait_ms': 1000,
        })

    thread = threading.Thread(target=request_wait)
    thread.start()
    time.sleep(0.05)
    bridge.emit_output({
        'message_type': 'terminal',
        'data': 'typed-wait-output\n',
    })
    thread.join(timeout=2)
    assert not thread.is_alive()

    result = result_box['wait']
    assert result['status'] == 'ok'
    assert result['wait']['condition'] == 'output'
    assert result['wait']['status'] == 'changed'
    assert result['wait']['timed_out'] is False
    assert result['wait']['changed'] is True
    assert result['wait']['event_count'] == 1
    assert 'events' not in result['wait']

    with_events = standterm.process_external_agent_command({
        'op': 'wait',
        'condition': 'output',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'since_output_seq': 0,
        'wait_ms': 0,
        'include_events': True,
    })
    assert with_events['wait']['status'] == 'changed'
    assert with_events['wait']['events'][0]['data'] == 'typed-wait-output\n'

    audit_events = standterm.agent_audit_store.get_recent(session_token, standterm.TERMINAL_ID_MAIN)
    wait_audit = [
        event for event in audit_events
        if event['event_type'] == standterm.AGENT_AUDIT_EXTERNAL_AGENT_WAIT
    ][-1]
    assert wait_audit['condition'] == 'output'
    assert wait_audit['status'] == 'changed'

    client.disconnect()


def test_external_agent_wait_output_timeout_and_wait_quiet_are_typed():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None

    output_wait = standterm.process_external_agent_command({
        'op': 'wait',
        'condition': 'output',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'since_output_seq': 0,
        'wait_ms': 20,
    })
    assert output_wait['status'] == 'ok'
    assert output_wait['wait']['condition'] == 'output'
    assert output_wait['wait']['status'] == 'timeout'
    assert output_wait['wait']['timed_out'] is True
    assert output_wait['wait']['event_count'] == 0

    bridge.emit_output({
        'message_type': 'terminal',
        'data': 'quiet-source\n',
    })
    quiet_wait = standterm.process_external_agent_command({
        'op': 'wait',
        'condition': 'quiet',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'wait_ms': 1000,
        'quiet_ms': 20,
    })
    assert quiet_wait['status'] == 'ok'
    assert quiet_wait['wait']['condition'] == 'quiet'
    assert quiet_wait['wait']['status'] == 'settled'
    assert quiet_wait['wait']['settled'] is True
    assert quiet_wait['wait']['timed_out'] is False
    assert quiet_wait['wait']['terminal_quiet_ms'] >= 20

    invalid = standterm.process_external_agent_command({
        'op': 'wait',
        'condition': 'quiet',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'wait_ms': 20,
    })
    assert invalid['status'] == standterm.AGENT_STATUS_FAILED
    assert invalid['error_code'] == standterm.AGENT_ERROR_ACTION_INVALID_DATA

    client.disconnect()

def test_external_agent_sequence_runs_steps_and_stops_on_timeout():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'direct',
    })
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None

    result_box = {}

    def request_sequence():
        result_box['sequence'] = standterm.process_external_agent_command({
            'op': 'sequence',
            'token': token,
            'terminal_id': standterm.TERMINAL_ID_MAIN,
            'steps': [
                {'op': 'send', 'kind': 'text', 'text': 'seq-input\n'},
                {
                    'op': 'wait',
                    'condition': 'output',
                    'since_output_seq': 0,
                    'wait_ms': 1000,
                },
            ],
        })

    thread = threading.Thread(target=request_sequence)
    thread.start()
    wait_until(lambda: ''.join(bridge.writes) == 'seq-input\n', 'sequence did not write input')
    bridge.emit_output({
        'message_type': 'terminal',
        'data': 'seq-output\n',
    })
    thread.join(timeout=2)
    assert not thread.is_alive()

    result = result_box['sequence']
    assert result['status'] == 'ok'
    assert result['sequence']['status'] == standterm.AGENT_STATUS_COMPLETED
    assert result['sequence']['completed'] is True
    assert result['sequence']['stop_reason'] is None
    assert result['sequence']['executed_count'] == 2
    assert result['sequence']['results'][0]['op'] == 'send'
    assert result['sequence']['results'][0]['status'] == standterm.AGENT_STATUS_COMPLETED
    assert result['sequence']['results'][1]['op'] == 'wait'
    assert result['sequence']['results'][1]['result']['wait']['status'] == 'changed'
    assert 'events' not in result['sequence']['results'][1]['result']['wait']

    timeout_result = standterm.process_external_agent_command({
        'op': 'sequence',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'steps': [
            {
                'op': 'wait',
                'condition': 'output',
                'since_output_seq': bridge.output_seq,
                'wait_ms': 10,
            },
            {'op': 'send', 'kind': 'text', 'text': 'should-not-run\n'},
        ],
    })
    assert timeout_result['status'] == 'ok'
    assert timeout_result['sequence']['status'] == 'stopped'
    assert timeout_result['sequence']['completed'] is False
    assert timeout_result['sequence']['stop_reason'] == 'timeout'
    assert timeout_result['sequence']['stopped_step_index'] == 0
    assert timeout_result['sequence']['executed_count'] == 1
    assert ''.join(bridge.writes) == 'seq-input\n'

    invalid = standterm.process_external_agent_command({
        'op': 'sequence',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'steps': [{'op': 'wait', 'terminal_id': standterm.TERMINAL_ID_MAIN}],
    })
    assert invalid['status'] == standterm.AGENT_STATUS_FAILED
    assert invalid['error_code'] == standterm.AGENT_ERROR_ACTION_INVALID_DATA

    audit_events = standterm.agent_audit_store.get_recent(session_token, standterm.TERMINAL_ID_MAIN)
    sequence_audit = [
        event for event in audit_events
        if event['event_type'] == standterm.AGENT_AUDIT_EXTERNAL_AGENT_SEQUENCE
    ][-1]
    assert sequence_audit['stop_reason'] == 'timeout'
    assert sequence_audit['executed_count'] == 1

    client.disconnect()


def test_external_agent_observe_cannot_send():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None

    result = standterm.process_external_agent_command({
        'op': 'send',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'data': 'blocked\n',
    })
    assert result['error_code'] == standterm.AGENT_ERROR_MODE_NOT_WRITABLE
    assert bridge.writes == []

    started_at = time.monotonic()
    captured_result = standterm.process_external_agent_command({
        'op': 'send-wait',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'kind': 'text',
        'text': 'blocked\n',
        'wait_ms': standterm.AGENT_EXTERNAL_TAIL_MAX_WAIT_MS,
    })
    assert captured_result['status'] == standterm.AGENT_STATUS_FAILED
    assert captured_result['error_code'] == standterm.AGENT_ERROR_MODE_NOT_WRITABLE
    assert time.monotonic() - started_at < 0.5
    assert bridge.writes == []

    client.disconnect()


def test_external_agent_approval_send_waits_for_human_approval():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'approval',
    })
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None

    result = standterm.process_external_agent_command({
        'op': 'send',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'data': 'approved-external\n',
    })
    assert result['status'] == standterm.AGENT_STATUS_PENDING_APPROVAL
    assert result['requires_approval'] is True
    assert result['provider_name'] == 'external_agent'
    assert bridge.writes == []
    action = last_payload(client, standterm.AGENT_EVENT_ACTION_REQUEST)
    assert action['proposal_id'] == result['proposal_id']

    client.emit(standterm.AGENT_EVENT_ACTION_APPROVE, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'action_id': action['action_id'],
        'proposal_id': action['proposal_id'],
        'session_id': action['session_id'],
        'viewer_id': action['viewer_id'],
        'agent_binding_id': action['agent_binding_id'],
        'mode_version': action['mode_version'],
        'privacy_version': action['privacy_version'],
    })
    assert ''.join(bridge.writes) == 'approved-external\n'

    client.disconnect()


def test_external_agent_direct_send_uses_agent_gate():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'direct',
    })
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None

    result = standterm.process_external_agent_command({
        'op': 'send',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'data': 'direct-external\n',
    })
    assert result['status'] == standterm.AGENT_STATUS_COMPLETED
    assert result['input_kind'] == 'legacy_data'
    assert result['bytes_written'] == len('direct-external\n')
    assert ''.join(bridge.writes) == 'direct-external\n'
    action_result = last_payload(client, standterm.AGENT_EVENT_ACTION_RESULT)
    assert action_result['proposal_id'] == result['proposal_id']

    client.disconnect()


def test_external_agent_submit_after_writes_discrete_enter():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'direct',
    })
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None

    result = standterm.process_external_agent_command({
        'op': 'send',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'data': 'codex prompt',
        'submit_after': True,
    })
    assert result['status'] == standterm.AGENT_STATUS_COMPLETED
    assert result['input_kind'] == 'legacy_data'
    assert result['submit_after'] is True
    assert result['bytes_written'] == len('codex prompt\r')
    assert bridge.writes == ['codex prompt', '\r']

    client.disconnect()


def test_external_agent_structured_text_and_keys_send_use_backend_input_kind():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'direct',
    })
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None

    text_result = standterm.process_external_agent_command({
        'op': 'send',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'kind': 'text',
        'text': 'typed-text\n',
    })
    assert text_result['status'] == standterm.AGENT_STATUS_COMPLETED
    assert text_result['input_kind'] == 'text'
    assert text_result['key_names'] == []

    key_result = standterm.process_external_agent_command({
        'op': 'send',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'input': {
            'kind': 'keys',
            'keys': ['Down', 'Enter'],
        },
    })
    assert key_result['status'] == standterm.AGENT_STATUS_COMPLETED
    assert key_result['input_kind'] == 'keys'
    assert key_result['key_names'] == ['Down', 'Enter']
    assert key_result['key_count'] == 2
    assert bridge.writes == ['typed-text\n', '\x1b[B\r']

    invalid_key = standterm.process_external_agent_command({
        'op': 'send',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'kind': 'keys',
        'keys': ['NoSuchKey'],
    })
    assert invalid_key['status'] == standterm.AGENT_STATUS_FAILED
    assert invalid_key['error_code'] == standterm.AGENT_ERROR_ACTION_INVALID_DATA

    ambiguous = standterm.process_external_agent_command({
        'op': 'send',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'kind': 'text',
        'text': 'x',
        'data': 'legacy',
    })
    assert ambiguous['status'] == standterm.AGENT_STATUS_FAILED
    assert ambiguous['error_code'] == standterm.AGENT_ERROR_ACTION_INVALID_DATA

    client.disconnect()


def test_external_agent_direct_send_capture_returns_tail_after_write():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'direct',
    })
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None
    bridge.emit_output({
        'message_type': 'terminal',
        'data': 'old-output\n',
    })

    result_box = {}

    def request_send_capture():
        result_box['send'] = standterm.process_external_agent_command({
            'op': 'send',
            'token': token,
            'terminal_id': standterm.TERMINAL_ID_MAIN,
            'data': 'pwd\n',
            'capture': True,
            'wait_ms': 1000,
            'settle_ms': 10,
        })

    thread = threading.Thread(target=request_send_capture)
    thread.start()
    wait_until(lambda: ''.join(bridge.writes) == 'pwd\n', 'send capture did not write input')
    assert ''.join(bridge.writes) == 'pwd\n'
    bridge.emit_output({
        'message_type': 'terminal',
        'data': '/tmp/project\n',
    })
    thread.join(timeout=2)
    assert not thread.is_alive()

    result = result_box['send']
    assert result['status'] == standterm.AGENT_STATUS_COMPLETED
    assert result['bytes_written'] == len('pwd\n')
    assert result['before_output_seq'] == 1
    assert result['after_output_seq'] == 2
    assert result['capture']['requested'] is True
    assert result['capture']['status'] == 'ok'
    assert result['capture']['mode'] == 'tail'
    assert result['capture']['timed_out'] is False
    assert result['capture']['settled'] is True
    assert result['capture']['before_output_seq'] == 1
    assert result['capture']['after_output_seq'] == 2
    assert [event['data'] for event in result['capture']['events']] == ['/tmp/project\n']

    client.disconnect()


def test_external_agent_send_wait_strip_ansi_formats_capture_only_when_requested():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'direct',
    })
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None

    result_box = {}

    def request_send_wait():
        result_box['send'] = standterm.process_external_agent_command({
            'op': 'send-wait',
            'token': token,
            'terminal_id': standterm.TERMINAL_ID_MAIN,
            'data': 'pwd\n',
            'wait_ms': 1000,
            'settle_ms': 10,
            'strip_ansi': True,
        })

    thread = threading.Thread(target=request_send_wait)
    thread.start()
    wait_until(lambda: ''.join(bridge.writes) == 'pwd\n', 'send-wait did not write input')
    bridge.emit_output({
        'message_type': 'terminal',
        'data': '\x1b[32m/tmp/project\x1b[0m\r\n',
    })
    thread.join(timeout=2)
    assert not thread.is_alive()

    result = result_box['send']
    assert result['status'] == standterm.AGENT_STATUS_COMPLETED
    assert result['capture']['requested'] is True
    assert result['capture']['status'] == 'ok'
    assert result['capture']['strip_ansi'] is True
    assert result['capture']['data_format'] == 'plain'
    assert [event['data'] for event in result['capture']['events']] == ['/tmp/project\n']

    client.disconnect()


def test_external_agent_waits_for_the_command_end_reported_by_the_shell():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    main = {'terminal_id': standterm.TERMINAL_ID_MAIN}
    client.emit(standterm.AGENT_EVENT_MODE_SET, {**main, 'mode': 'direct'})
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token, standterm.TERMINAL_ID_MAIN, current_sid_for_session(session_token))
    assert error_code is None
    mark = lambda value: f'\x1b]133;{value}\x1b\\'

    def output(data):
        bridge.emit_output({'message_type': 'terminal', 'data': data})

    def send(outputs, **fields):
        result = {}
        before = len(bridge.writes)
        thread = threading.Thread(target=lambda: result.update(standterm.process_external_agent_command({
            'op': 'send-wait', 'token': token, **main, 'data': 'make\n', 'until': 'command',
            'settle_ms': 10, 'wait_ms': 2000, 'strip_ansi': True, **fields})))
        thread.start()
        wait_until(lambda: len(bridge.writes) > before, 'send-wait did not write input')
        for data in outputs:
            time.sleep(0.05)
            output(data)
        thread.join(timeout=4)
        assert not thread.is_alive()
        return result['capture']

    # Without marks the quiet interval still decides.
    capture = send(['plain\r\n'])
    assert capture['command'] == {'status': 'unsupported', 'exit_code': None}
    assert capture['status'] == 'ok' and capture['timed_out'] is False

    output(mark('D;0') + mark('A') + '$ ')
    capture = send(['make\r\n' + mark('C'), 'step 1\r\n', 'step 2\r\n', mark('D;2') + mark('A') + '$ '])
    assert (capture['command']['status'], capture['command']['exit_code']) == ('completed', 2)
    text = ''.join(event['data'] for event in capture['events'])
    assert 'step 1' in text and 'step 2' in text and capture['timed_out'] is False

    capture = send([mark('C') + 'working'], wait_ms=200)
    assert (capture['command']['status'], capture['command']['exit_code']) == ('running', None)
    assert capture['timed_out'] is True and capture['status'] == 'timeout'
    sent_at = capture['before_output_seq']

    # Input to a program that is still running cannot be matched to a shell command.
    assert send(['answer\r\n'])['command']['status'] == 'unsupported'
    wait = {'op': 'wait', 'token': token, **main, 'condition': 'command', 'wait_ms': 20}
    timeout = standterm.process_external_agent_command({**wait, 'since_output_seq': sent_at})
    assert timeout['wait']['status'] == 'timeout' and timeout['wait']['timed_out'] is True
    output(mark('D;0'))
    done = standterm.process_external_agent_command({**wait, 'since_output_seq': sent_at})
    assert done['wait']['status'] == 'completed' and done['wait']['command']['exit_code'] == 0
    state = standterm.process_external_agent_command({'op': 'state', 'token': token, **main})
    assert state['terminal_session']['shell_command']['completed_count'] == 2
    for invalid in ({**wait}, {**wait, 'since_output_seq': '1'},
                    {'op': 'send', 'token': token, **main, 'data': 'x', 'until': 'command'},
                    {'op': 'send-wait', 'token': token, **main, 'data': 'x', 'until': 'prompt'}):
        assert standterm.process_external_agent_command(invalid)['error_code'] == standterm.AGENT_ERROR_ACTION_INVALID_DATA
    client.disconnect()


def test_agent_history_size_does_not_change_browser_replay():
    client = make_client()
    bridge = add_dummy_bridge(current_session_token())
    bridge.history_scale = standterm.AGENT_HISTORY_SCALES['large']
    for index in range(standterm.MAX_TERMINAL_REPLAY_EVENTS + 500):
        bridge.emit_output({'message_type': 'terminal', 'data': f'{index}\n'})
    tail = standterm.build_external_agent_tail_payload(bridge, since_output_seq=0)
    assert tail['gap']['detected'] is False and tail['events'][0]['data'] == '0\n'
    client.get_received()
    client.emit('replay_terminal', {'terminal_id': standterm.TERMINAL_ID_MAIN})
    replayed = [event['args'][0]['data'] for event in client.get_received()
                if event['name'] == 'ssh_output' and event['args'][0].get('replay')]
    assert len(replayed) == standterm.MAX_TERMINAL_REPLAY_EVENTS
    assert (replayed[0], replayed[-1]) == ('500\n', '1499\n')
    assert standterm.parse_agent_history('huge')[1]['error_code'] == 'invalid_agent_history'
    client.disconnect()


def test_external_agent_send_wait_times_out_without_output():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'direct',
    })
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None

    result = standterm.process_external_agent_command({
        'op': 'send-wait',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'data': 'no-output\n',
        'wait_ms': 10,
        'settle_ms': 0,
    })
    assert result['status'] == standterm.AGENT_STATUS_COMPLETED
    assert result['bytes_written'] == len('no-output\n')
    assert ''.join(bridge.writes) == 'no-output\n'
    assert result['capture']['requested'] is True
    assert result['capture']['status'] == 'timeout'
    assert result['capture']['timed_out'] is True
    assert result['capture']['settled'] is False
    assert result['capture']['events'] == []

    client.disconnect()


def test_external_agent_send_capture_bounds_settle_and_preserves_written_result():
    cases = (
        ('settled', [0.01], False),
        ('continuous', [0.01 + index * 0.02 for index in range(20)], True),
        ('late', [0.09], True),
    )
    for name, output_times, timed_out in cases:
        client = make_client()
        session_token = current_session_token()
        bridge = add_dummy_bridge(session_token)
        sid = current_sid_for_session(session_token)
        client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
        client.emit(standterm.AGENT_EVENT_MODE_SET, {
            'terminal_id': standterm.TERMINAL_ID_MAIN,
            'mode': 'direct',
        })
        token, _record, error_code = standterm.mint_external_agent_attach_token(
            session_token, standterm.TERMINAL_ID_MAIN, sid,
        )
        assert error_code is None
        clock = [0.0]
        pending = list(output_times)
        emitted = []

        def wait_for_output(timeout):
            wake_at = clock[0] + timeout
            if pending and pending[0] <= wake_at:
                clock[0] = pending.pop(0)
                text = f'{name}-{len(emitted)}\n'
                emitted.append(text)
                bridge.emit_output({'message_type': 'terminal', 'data': text})
            else:
                clock[0] = wake_at

        try:
            with patch.object(standterm.time, 'monotonic', side_effect=lambda: clock[0]), \
                    patch.object(bridge.output_condition, 'wait', side_effect=wait_for_output):
                result = standterm.process_external_agent_command({
                    'op': 'send-wait',
                    'token': token,
                    'terminal_id': standterm.TERMINAL_ID_MAIN,
                    'data': 'run-once\n',
                    'wait_ms': 100,
                    'settle_ms': 30,
                })
            assert clock[0] <= 0.1 + 1e-9, name
            assert result['status'] == standterm.AGENT_STATUS_COMPLETED
            assert result['bytes_written'] == len('run-once\n')
            assert bridge.writes == ['run-once\n']
            capture = result['capture']
            assert capture['status'] == ('timeout' if timed_out else 'ok'), name
            assert capture['timed_out'] is timed_out, name
            assert capture['settled'] is not timed_out, name
            assert [event['data'] for event in capture['events']] == emitted
            assert emitted
            if timed_out:
                assert abs(clock[0] - 0.1) < 1e-9, name
        finally:
            client.disconnect()


def test_external_agent_approval_send_capture_is_pending_without_capture():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'approval',
    })
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None

    result = standterm.process_external_agent_command({
        'op': 'send',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'data': 'needs-human\n',
        'capture': True,
    })
    assert result['status'] == standterm.AGENT_STATUS_PENDING_APPROVAL
    assert result['requires_approval'] is True
    assert result['capture'] == {
        'status': 'skipped',
        'reason': 'pending_approval',
        'requested': True,
    }
    assert bridge.writes == []

    client.disconnect()


def test_external_agent_send_capture_reports_pause_as_nested_capture_error():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'direct',
    })
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None

    result_box = {}

    def request_send_capture():
        result_box['send'] = standterm.process_external_agent_command({
            'op': 'send',
            'token': token,
            'terminal_id': standterm.TERMINAL_ID_MAIN,
            'data': 'pause-after-write\n',
            'capture': True,
            'wait_ms': 1000,
            'settle_ms': 0,
        })

    thread = threading.Thread(target=request_send_capture)
    thread.start()
    wait_until(lambda: ''.join(bridge.writes) == 'pause-after-write\n', 'send capture did not write before pause')
    client.emit(standterm.AGENT_EVENT_PAUSE, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    thread.join(timeout=2)
    assert not thread.is_alive()

    result = result_box['send']
    assert result['status'] == standterm.AGENT_STATUS_COMPLETED
    assert result['bytes_written'] == len('pause-after-write\n')
    assert result['capture'] == {
        'status': standterm.AGENT_STATUS_FAILED,
        'error_code': standterm.AGENT_ERROR_PAUSED,
        'requested': True,
    }

    client.disconnect()


def test_human_input_lease_blocks_external_agent_send():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'direct',
    })
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None

    client.emit('ssh_input', {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'data': 'human\n',
    })
    state = last_payload(client, standterm.AGENT_EVENT_STATE)
    assert state['human_activity_seq'] == 1
    assert state['human_input_lease_active'] is True
    assert ''.join(bridge.writes) == 'human\n'

    blocked = standterm.process_external_agent_command({
        'op': 'send',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'data': 'agent\n',
    })
    assert blocked['status'] == standterm.AGENT_STATUS_FAILED
    assert blocked['error_code'] == standterm.AGENT_ERROR_HUMAN_INPUT_ACTIVE
    assert ''.join(bridge.writes) == 'human\n'

    with standterm.agent_lock:
        state = standterm.get_agent_state(session_token, standterm.TERMINAL_ID_MAIN, sid)
        state.human_input_lease_expires_at = standterm.time.time() - 1

    allowed = standterm.process_external_agent_command({
        'op': 'send',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'data': 'agent\n',
    })
    assert allowed['status'] == standterm.AGENT_STATUS_COMPLETED
    assert ''.join(bridge.writes) == 'human\nagent\n'

    client.disconnect()


def test_human_input_lease_is_terminal_scoped_across_viewers():
    flask_client = make_flask_client()
    client_a = make_socket_client(flask_client)
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid_a = current_sid_for_session(session_token)
    client_b = make_socket_client(flask_client)

    client_a.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client_a.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'direct',
    })
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid_a,
    )
    assert error_code is None

    client_b.emit('ssh_input', {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'data': 'viewer-b\n',
    })
    state = last_payload(client_a, standterm.AGENT_EVENT_STATE)
    assert state['human_activity_seq'] == 1
    assert state['human_input_lease_active'] is True
    assert ''.join(bridge.writes) == 'viewer-b\n'

    blocked = standterm.process_external_agent_command({
        'op': 'send',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'data': 'agent\n',
    })
    assert blocked['status'] == standterm.AGENT_STATUS_FAILED
    assert blocked['error_code'] == standterm.AGENT_ERROR_HUMAN_INPUT_ACTIVE
    assert ''.join(bridge.writes) == 'viewer-b\n'

    client_a.disconnect()
    client_b.disconnect()


def test_human_input_lease_blocks_external_approval_proposal():
    client = make_client()
    session_token = current_session_token()
    add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'approval',
    })
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None

    client.emit('ssh_input', {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'data': 'human\n',
    })
    client.get_received()

    blocked = standterm.process_external_agent_command({
        'op': 'send',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'data': 'agent\n',
    })
    assert blocked['status'] == standterm.AGENT_STATUS_FAILED
    assert blocked['error_code'] == standterm.AGENT_ERROR_HUMAN_INPUT_ACTIVE
    assert received_events(client, standterm.AGENT_EVENT_ACTION_REQUEST) == []

    client.disconnect()


def test_human_input_lock_blocks_external_approval_until_lease_recorded():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'approval',
    })
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None
    client.get_received()

    human_started = standterm.threading.Event()
    human_can_record = standterm.threading.Event()
    send_done = standterm.threading.Event()
    result_holder = {}

    def hold_human_input_lock():
        with bridge.input_lock:
            human_started.set()
            assert human_can_record.wait(timeout=2)
            with standterm.agent_lock:
                standterm.note_agent_human_input_for_terminal(session_token, standterm.TERMINAL_ID_MAIN)
            bridge.write('human\n')

    def external_send():
        result_holder['result'] = standterm.process_external_agent_command({
            'op': 'send',
            'token': token,
            'terminal_id': standterm.TERMINAL_ID_MAIN,
            'data': 'agent\n',
        })
        send_done.set()

    human_thread = standterm.threading.Thread(target=hold_human_input_lock)
    send_thread = standterm.threading.Thread(target=external_send)
    human_thread.start()
    assert human_started.wait(timeout=2)
    send_thread.start()
    standterm.time.sleep(0.05)
    assert not send_done.is_set()

    human_can_record.set()
    human_thread.join(timeout=2)
    send_thread.join(timeout=2)
    assert send_done.is_set()
    blocked = result_holder['result']
    assert blocked['status'] == standterm.AGENT_STATUS_FAILED
    assert blocked['error_code'] == standterm.AGENT_ERROR_HUMAN_INPUT_ACTIVE
    assert received_events(client, standterm.AGENT_EVENT_ACTION_REQUEST) == []
    assert ''.join(bridge.writes) == 'human\n'

    client.disconnect()


def test_external_agent_privacy_and_disabled_state_block_visibility_and_send():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'approval',
    })
    client.get_received()
    token, record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None
    token_state = last_payload(client, standterm.AGENT_EVENT_EXTERNAL_TOKEN_STATE)
    assert token_state['terminal_id'] == standterm.TERMINAL_ID_MAIN
    assert token_state['token_status'] == 'active'
    assert token_state['external_agent_id'] == record['external_agent_id']
    assert token_state['external_agent_token']['remaining_idle_ms'] > 0

    stored = standterm.external_agent_attach_store._tokens[record['token_hash']]
    client.emit(standterm.AGENT_EVENT_PRIVACY_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'privacy_state': standterm.AGENT_PRIVACY_PRIVATE_INPUT,
    })
    stored['expires_at'] = standterm.time.time() + 1
    client.get_received()
    heartbeat = standterm.process_external_agent_command({
        'op': 'heartbeat',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
    })
    assert heartbeat['status'] == 'ok'
    assert heartbeat['external_agent_token']['remaining_idle_ms'] > 0
    assert heartbeat['external_agent_token']['expires_at'] == stored['expires_at']
    token_state = last_payload(client, standterm.AGENT_EVENT_EXTERNAL_TOKEN_STATE)
    assert token_state['token_status'] == 'active'
    assert token_state['external_agent_token']['expires_at'] == stored['expires_at']
    assert 'screen' not in heartbeat
    assert 'events' not in heartbeat
    assert 'render' not in heartbeat
    screen = standterm.process_external_agent_command({
        'op': 'screen',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
    })
    render = standterm.process_external_agent_command({
        'op': 'render',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'wait_ms': 10,
    })
    send = standterm.process_external_agent_command({
        'op': 'send',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'data': 'blocked\n',
    })
    assert screen['error_code'] == standterm.AGENT_ERROR_PRIVACY_BLOCKED
    assert render['error_code'] == standterm.AGENT_ERROR_PRIVACY_BLOCKED
    assert send['error_code'] == standterm.AGENT_ERROR_PRIVACY_BLOCKED
    assert bridge.writes == []

    client.emit(standterm.AGENT_EVENT_PRIVACY_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'privacy_state': standterm.AGENT_PRIVACY_NORMAL,
    })
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'disabled',
    })
    disabled_expires_at = standterm.time.time() + 1
    stored['expires_at'] = disabled_expires_at
    result = standterm.process_external_agent_command({
        'op': 'heartbeat',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
    })
    assert result['error_code'] == standterm.AGENT_ERROR_EXTERNAL_AGENT_DISABLED
    assert stored['expires_at'] == disabled_expires_at
    result = standterm.process_external_agent_command({
        'op': 'screen',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
    })
    assert result['error_code'] == standterm.AGENT_ERROR_EXTERNAL_AGENT_DISABLED

    client.disconnect()


def test_external_agent_token_revoke_and_terminal_close_invalidate_access():
    client = make_client()
    session_token = current_session_token()
    add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None
    client.get_received()

    revoked = standterm.process_external_agent_command({
        'op': 'revoke',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
    })
    assert revoked['status'] == 'ok'
    token_state = last_payload(client, standterm.AGENT_EVENT_EXTERNAL_TOKEN_STATE)
    assert token_state['token_status'] == 'revoked'
    assert token_state['revoked'] is True
    result = standterm.process_external_agent_command({
        'op': 'state',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
    })
    assert result['error_code'] == standterm.AGENT_ERROR_EXTERNAL_AGENT_REVOKED

    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None
    client.emit('close_terminal', {'terminal_id': standterm.TERMINAL_ID_MAIN})
    result = standterm.process_external_agent_command({
        'op': 'state',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
    })
    assert result['error_code'] == standterm.AGENT_ERROR_EXTERNAL_AGENT_DISCONNECTED

    client.disconnect()


def test_external_agent_expired_and_wrong_terminal_tokens_are_rejected():
    client = make_client()
    session_token = current_session_token()
    add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
        idle_timeout_seconds=-1,
    )
    assert error_code is None
    result = standterm.process_external_agent_command({
        'op': 'state',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
    })
    assert result['error_code'] == standterm.AGENT_ERROR_EXTERNAL_AGENT_EXPIRED

    token, record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
        idle_timeout_seconds=60,
    )
    assert error_code is None
    first_expires_at = record['expires_at']
    stored = standterm.external_agent_attach_store._tokens[record['token_hash']]
    shortened_expires_at = standterm.time.time() + 1
    stored['expires_at'] = shortened_expires_at
    result = standterm.process_external_agent_command({
        'op': 'state',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
    })
    assert result['status'] == 'ok'
    assert stored['expires_at'] > shortened_expires_at
    assert stored['expires_at'] >= first_expires_at
    assert result['external_agent_token']['expires_at'] == stored['expires_at']
    assert result['external_agent_token']['remaining_idle_ms'] > 0
    stored['expires_at'] = standterm.time.time() + 1
    result = standterm.process_external_agent_command({
        'op': 'heartbeat',
        'token': token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
    })
    assert result['status'] == 'ok'
    assert result['external_agent_token']['expires_at'] == stored['expires_at']
    assert result['external_agent_token']['recommended_keepalive_ms'] == 30000
    assert result['monitoring_policy']['keepalive_op'] == 'heartbeat'
    assert result['monitoring_policy']['display_polling_is_not_required_for_keepalive'] is True
    assert 'state' not in result
    assert 'screen' not in result
    assert 'events' not in result
    assert 'render' not in result

    token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None
    result = standterm.process_external_agent_command({
        'op': 'state',
        'token': token,
        'terminal_id': 'other',
    })
    assert result['error_code'] == standterm.AGENT_ERROR_TERMINAL_MISMATCH

    client.disconnect()


def test_external_agent_http_bridge_mints_token_and_accepts_cli_command():
    flask_client = make_flask_client()
    client = make_socket_client(flask_client)
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'direct',
    })
    state = last_payload(client, standterm.AGENT_EVENT_STATE)

    original_handoff_path = standterm.EXTERNAL_AGENT_HANDOFF_PATH
    with tempfile.TemporaryDirectory(prefix='standterm-agent-smoke-') as handoff_dir:
        standterm.EXTERNAL_AGENT_HANDOFF_PATH = Path(handoff_dir) / 'standterm_external_agent_handoff.json'
        try:
            response = flask_client.post('/agent/external/token', json={
                'terminal_id': standterm.TERMINAL_ID_MAIN,
                'viewer_id': state['viewer_id'],
                'agent_binding_id': state['agent_binding_id'],
                'mode_version': state['mode_version'],
                'privacy_version': state['privacy_version'],
            })
            assert response.status_code == 200
            token_payload = response.get_json()
            assert token_payload['status'] == 'ok'
            assert token_payload['token'].startswith('agt_')
            assert token_payload['handoff_schema'] == 'standterm_external_agent_handoff'
            assert token_payload['schema_version'] == 1
            assert token_payload['protocol_version'] == standterm.EXTERNAL_AGENT_PROTOCOL_VERSION
            assert 'headless_screen' in token_payload['capabilities']
            assert 'screen_wait' in token_payload['capabilities']
            assert 'wait' in token_payload['capabilities']
            assert 'sequence' in token_payload['capabilities']
            assert 'render' in token_payload['capabilities']
            assert 'render_visible_xterm_png' in token_payload['capabilities']
            assert 'render_mirror_screen' in token_payload['capabilities']
            assert 'heartbeat' in token_payload['capabilities']
            assert 'typed_send' in token_payload['capabilities']
            assert 'send_capture' in token_payload['capabilities']
            assert 'submit_after' in token_payload['capabilities']
            assert 'strip_ansi' in token_payload['capabilities']
            assert token_payload['transport']['type'] == 'loopback_http_json'
            assert token_payload['transport']['loopback_only'] is True
            assert token_payload['transport']['command_endpoint'].endswith('/agent/external/command')
            assert token_payload['url'] == token_payload['transport']['command_endpoint'].rsplit('/agent/external/command', 1)[0]
            assert token_payload['browser_url'].startswith('http://')
            assert token_payload['render_policy']['default_mode'] == standterm.AGENT_RENDER_DEFAULT_MODE
            assert token_payload['render_policy']['effective_auto_mode'] == standterm.AGENT_RENDER_EFFECTIVE_AUTO_MODE
            assert standterm.AGENT_RENDER_MODE_VISIBLE_XTERM_PNG in token_payload['render_policy']['supported_modes']
            assert standterm.AGENT_RENDER_MODE_MIRROR_SCREEN in token_payload['render_policy']['supported_modes']
            assert token_payload['render_policy']['visible_xterm_png']['save_supported'] is True
            assert token_payload['render_policy']['mirror_screen']['save_supported'] is False
            assert token_payload['operations']['render'] == {
                'op': 'render',
                'render_mode': standterm.AGENT_RENDER_DEFAULT_MODE,
                'wait_ms': standterm.AGENT_VIEWPORT_RENDER_WAIT_MS,
            }
            assert token_payload['operations']['render_visible_xterm_png']['render_mode'] == 'visible_xterm_png'
            assert token_payload['operations']['render_mirror_screen'] == {
                'op': 'render',
                'render_mode': 'mirror_screen',
            }
            assert token_payload['operations']['heartbeat'] == {'op': 'heartbeat'}
            assert token_payload['monitoring_policy']['keepalive_op'] == 'heartbeat'
            assert token_payload['monitoring_policy']['recommended_keepalive_ms'] == 60000
            assert token_payload['operations']['screen_tail'] == {'op': 'screen', 'tail_lines': 12}
            assert token_payload['operations']['screen_region'] == {
                'op': 'screen',
                'region': {
                    'top': 0,
                    'bottom': 12,
                },
            }
            assert token_payload['operations']['screen_wait'] == {
                'op': 'screen',
                'wait_ms': 3000,
                'quiet_ms': 500,
            }
            assert token_payload['operations']['wait_output'] == {
                'op': 'wait',
                'condition': 'output',
                'since_output_seq': 0,
                'wait_ms': standterm.AGENT_EXTERNAL_TAIL_MAX_WAIT_MS,
            }
            assert token_payload['operations']['wait_quiet'] == {
                'op': 'wait',
                'condition': 'quiet',
                'wait_ms': 3000,
                'quiet_ms': 500,
            }
            assert token_payload['operations']['sequence']['op'] == 'sequence'
            assert token_payload['operations']['sequence']['steps'][0] == {
                'op': 'send',
                'kind': 'text',
                'text': 'pwd\n',
            }
            assert token_payload['operations']['sequence']['steps'][1]['op'] == 'wait'
            assert token_payload['operations']['tail']['wait_ms'] == standterm.AGENT_EXTERNAL_TAIL_MAX_WAIT_MS
            assert token_payload['operations']['tail_plain']['strip_ansi'] is True
            assert token_payload['operations']['send'] == {'op': 'send', 'kind': 'text', 'text': 'pwd\n'}
            assert token_payload['operations']['send_keys'] == {
                'op': 'send',
                'kind': 'keys',
                'keys': ['Down', 'Enter'],
            }
            assert token_payload['operations']['send_submit']['submit_after'] is True
            assert token_payload['operations']['send_wait']['op'] == 'send-wait'
            assert token_payload['operations']['send_wait']['kind'] == 'text'
            assert token_payload['operations']['send_wait_plain']['strip_ansi'] is True
            assert token_payload['expires_at'] > standterm.time.time()
            assert token_payload['security']['token_lifetime'] == 'idle_timeout'
            assert token_payload['security']['idle_timeout_seconds'] == (
                standterm.AGENT_EXTERNAL_ATTACH_TOKEN_IDLE_TIMEOUT_SECONDS
            )
            assert token_payload['external_agent_token']['recommended_keepalive_ms'] == 60000
            assert token_payload['security']['remote_use_requires_loopback_tunnel'] is True
            assert token_payload['cli_command'].endswith("send --text 'pwd\n'")
            assert 'scripts/agent_cli.py' in token_payload['cli_command']
            assert f"--url {token_payload['url']}" in token_payload['cli_command']
            assert token_payload['cli_commands']['hello'].endswith('hello')
            assert token_payload['cli_commands']['heartbeat'].endswith('heartbeat')
            assert token_payload['cli_commands']['render'].endswith('render')
            assert token_payload['cli_commands']['render_visible_xterm_png'].endswith('render --mode visible-xterm-png')
            assert token_payload['cli_commands']['render_mirror_screen'].endswith('render --mode mirror-screen')
            assert token_payload['cli_commands']['screen_tail'].endswith("screen --tail-lines 12")
            assert token_payload['cli_commands']['screen_region'].endswith("screen --region 0:12")
            assert token_payload['cli_commands']['screen_wait'].endswith("screen --wait-ms 3000 --quiet-ms 500")
            assert token_payload['cli_commands']['tail_wait'].endswith(
                f"tail --wait-ms {standterm.AGENT_EXTERNAL_TAIL_MAX_WAIT_MS}"
            )
            assert token_payload['cli_commands']['tail_plain'].endswith('tail --strip-ansi')
            assert token_payload['cli_commands']['send_submit'].endswith("send --text 'codex prompt' --submit")
            assert token_payload['cli_commands']['send_wait_plain_pwd'].endswith("send-wait --text 'pwd\n' --strip-ansi")
            assert 'scripts/agent_repl.py' in token_payload['cli_commands']['repl']
            assert token_payload['cli_commands']['shcmd_pwd'].endswith("scripts/agent_shcmd.py --url http://localhost --token " + token_payload['token'] + " --terminal main pwd")
            assert token_payload['cli_commands']['shcmd_json_pwd'].endswith("scripts/agent_shcmd.py --url http://localhost --token " + token_payload['token'] + " --terminal main --json pwd")
            assert 'scripts/agent_jsonl.py' in token_payload['cli_commands']['jsonl']
            handoff = Path(token_payload['handoff_path'])
            assert handoff == standterm.EXTERNAL_AGENT_HANDOFF_PATH
            assert handoff.parent == Path(handoff_dir)
            assert handoff.is_file()
            handoff_payload = standterm.json.loads(handoff.read_text(encoding='utf-8'))
            assert handoff_payload['token'] == token_payload['token']
            assert handoff_payload['url'] == token_payload['url']
            assert handoff_payload['browser_url'] == token_payload['browser_url']
            assert handoff_payload['cli_command'] == token_payload['cli_command']
            assert handoff_payload['capabilities'] == token_payload['capabilities']
            assert handoff_payload['cli_commands']['render'] == token_payload['cli_commands']['render']
            assert 'legacy_handoff_path' not in token_payload
        finally:
            standterm.EXTERNAL_AGENT_HANDOFF_PATH = original_handoff_path

    response = flask_client.post('/agent/external/command', json={
        'op': 'send',
        'token': token_payload['token'],
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'data': 'http-external\n',
    })
    assert response.status_code == 200
    result = response.get_json()
    assert result['status'] == standterm.AGENT_STATUS_COMPLETED
    assert ''.join(bridge.writes) == 'http-external\n'

    standterm.AGENT_EXTERNAL_DEV_TOKEN_ENABLED = True
    try:
        response = flask_client.post('/agent/external/dev-command', json={
            'op': 'send',
            'terminal_id': standterm.TERMINAL_ID_MAIN,
            'data': 'http-dev-external\n',
        })
    finally:
        standterm.AGENT_EXTERNAL_DEV_TOKEN_ENABLED = False
    assert response.status_code == 200
    result = response.get_json()
    assert result['status'] == standterm.AGENT_STATUS_COMPLETED
    assert result['dev_token'] is True
    assert ''.join(bridge.writes) == 'http-external\nhttp-dev-external\n'

    client.disconnect()


def test_external_agent_per_terminal_handoffs_are_isolated_and_cli_resolvable():
    flask_client = make_flask_client()
    client = make_socket_client(flask_client)
    session_token = current_session_token()
    terminal_ids = ('main', 'term-2', 'term-3')
    bridges_by_terminal = {}
    for terminal_id in terminal_ids:
        bridge = DummyBridge(session_token, terminal_id)
        standterm.set_bridge(session_token, terminal_id, bridge)
        bridges_by_terminal[terminal_id] = bridge
        client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': terminal_id})
        client.emit(standterm.AGENT_EVENT_MODE_SET, {
            'terminal_id': terminal_id,
            'mode': 'direct',
        })

    sid = current_sid_for_session(session_token)
    original_handoff_path = standterm.EXTERNAL_AGENT_HANDOFF_PATH
    with tempfile.TemporaryDirectory(prefix='standterm-multi-agent-smoke-') as handoff_dir:
        standterm.EXTERNAL_AGENT_HANDOFF_PATH = Path(handoff_dir) / 'standterm_external_agent_handoff.json'
        try:
            minted = {}
            for terminal_id in terminal_ids:
                token, record, error_code = standterm.mint_external_agent_attach_token(
                    session_token,
                    terminal_id,
                    sid,
                )
                assert error_code is None
                payload = standterm.build_external_agent_token_payload(
                    token,
                    record,
                    terminal_id,
                    'https://172.17.186.221:5000',
                )
                minted[terminal_id] = payload

            terminal_paths = {
                terminal_id: Path(payload['terminal_handoff_path'])
                for terminal_id, payload in minted.items()
            }
            assert terminal_paths['term-2'] != terminal_paths['term-3']
            assert all(path.is_file() for path in terminal_paths.values())
            assert standterm.EXTERNAL_AGENT_HANDOFF_PATH.is_file()
            legacy_payload = json.loads(standterm.EXTERNAL_AGENT_HANDOFF_PATH.read_text(encoding='utf-8'))
            assert legacy_payload['terminal_id'] == 'term-3'
            assert legacy_payload['token'] == minted['term-3']['token']
            if not sys.platform.startswith('win'):
                assert standterm.EXTERNAL_AGENT_HANDOFF_PATH.stat().st_mode & 0o777 == 0o600

            agentinfo = standterm.build_external_agentinfo_payload(base_url='https://172.17.186.221:5000')
            assert set(agentinfo['terminal_handoffs']) == set(terminal_ids)
            assert 'agt_' not in json.dumps(agentinfo)
            agentinfo_path = Path(handoff_dir) / 'standterm_agentinfo.json'
            standterm.write_json_file_atomic(agentinfo_path, agentinfo)

            resolved = {}
            for terminal_id in terminal_ids:
                args = type('Args', (), {
                    'agentinfo': str(agentinfo_path),
                    'agentinfo_payload': None,
                    'handoff': None,
                    'url': None,
                    'token': None,
                    'terminal': terminal_id,
                    'ca_file': None,
                    'insecure': False,
                })()
                agent_cli.apply_agentinfo(args)
                agent_cli.apply_handoff(args)
                resolved[terminal_id] = args
                assert Path(args.handoff) == terminal_paths[terminal_id]
                assert args.token == minted[terminal_id]['token']
                assert args.terminal == terminal_id
                assert args.url == 'https://127.0.0.1:5000'

            legacy_args = type('Args', (), {
                'handoff': str(standterm.EXTERNAL_AGENT_HANDOFF_PATH),
                'url': None,
                'token': None,
                'terminal': None,
                'ca_file': None,
            })()
            agent_cli.apply_handoff(legacy_args)
            assert legacy_args.token == minted['term-3']['token']
            assert legacy_args.terminal == 'term-3'

            results = {}
            def send_to_terminal(terminal_id):
                results[terminal_id] = standterm.process_external_agent_command({
                    'op': 'send',
                    'token': resolved[terminal_id].token,
                    'terminal_id': terminal_id,
                    'kind': 'text',
                    'text': f'{terminal_id}-input\n',
                })

            threads = [threading.Thread(target=send_to_terminal, args=(terminal_id,)) for terminal_id in terminal_ids]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            assert all(result['status'] == standterm.AGENT_STATUS_COMPLETED for result in results.values())
            assert bridges_by_terminal['main'].writes == ['main-input\n']
            assert bridges_by_terminal['term-2'].writes == ['term-2-input\n']
            assert bridges_by_terminal['term-3'].writes == ['term-3-input\n']

            def post_cli_command(_url, payload, **_kwargs):
                result = standterm.process_external_agent_command(payload)
                return 200, result

            output = io.StringIO()
            with patch.object(sys, 'argv', [
                'agent_cli.py', '--handoff', str(standterm.EXTERNAL_AGENT_HANDOFF_PATH),
                '--terminal', 'main', 'send', '--text', 'wrong-target\n',
            ]), patch.object(agent_cli, 'post_json', side_effect=post_cli_command), \
                    contextlib.redirect_stdout(output):
                assert agent_cli.main() == 1
            assert json.loads(output.getvalue())['error_code'] == standterm.AGENT_ERROR_TERMINAL_MISMATCH
            for terminal_id in terminal_ids:
                assert bridges_by_terminal[terminal_id].writes == [f'{terminal_id}-input\n']

            mismatch = standterm.process_external_agent_command({
                'op': 'screen',
                'token': minted['term-3']['token'],
                'terminal_id': 'term-2',
            })
            assert mismatch['error_code'] == standterm.AGENT_ERROR_TERMINAL_MISMATCH

            revoked = standterm.process_external_agent_command({
                'op': 'revoke',
                'token': minted['term-2']['token'],
                'terminal_id': 'term-2',
            })
            assert revoked['status'] == 'ok'
            assert not terminal_paths['term-2'].exists()
            assert terminal_paths['term-3'].is_file()
            assert standterm.process_external_agent_command({
                'op': 'state',
                'token': minted['term-3']['token'],
                'terminal_id': 'term-3',
            })['status'] == 'ok'

            token, record, error_code = standterm.mint_external_agent_attach_token(
                session_token,
                'term-2',
                sid,
            )
            assert error_code is None
            standterm.build_external_agent_token_payload(
                token,
                record,
                'term-2',
                'https://172.17.186.221:5000',
            )
            assert terminal_paths['term-2'].is_file()
            standterm.close_terminal_bridge(session_token, 'term-2')
            assert not terminal_paths['term-2'].exists()
            assert terminal_paths['term-3'].is_file()
            assert standterm.process_external_agent_command({
                'op': 'state',
                'token': minted['term-3']['token'],
                'terminal_id': 'term-3',
            })['status'] == 'ok'

            if not sys.platform.startswith('win'):
                assert standterm.EXTERNAL_AGENT_HANDOFF_PATH.parent.stat().st_mode & 0o777 == 0o700
                assert standterm.get_external_agent_handoff_directory().stat().st_mode & 0o777 == 0o700
                assert terminal_paths['term-3'].stat().st_mode & 0o777 == 0o600
            assert list(Path(handoff_dir).rglob('.*.tmp')) == []

            token_hash = standterm.hash_external_agent_token(minted['term-3']['token'])
            standterm.external_agent_attach_store._tokens[token_hash]['expires_at'] = standterm.time.time() - 1
            assert 'term-3' not in standterm.build_external_agent_terminal_handoff_index()
            assert not terminal_paths['term-3'].exists()
            standterm.cleanup_external_agent_handoff_artifacts()
            assert not standterm.get_external_agent_handoff_directory().exists()
        finally:
            standterm.EXTERNAL_AGENT_HANDOFF_PATH = original_handoff_path

    client.disconnect()


def test_external_agent_token_route_supports_bounded_three_x_idle_timeout():
    flask_client = make_flask_client()
    client = make_socket_client(flask_client)
    session_token = current_session_token()
    add_dummy_bridge(session_token)
    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'observe',
    })
    state = last_payload(client, standterm.AGENT_EVENT_STATE)

    original_handoff_path = standterm.EXTERNAL_AGENT_HANDOFF_PATH
    with tempfile.TemporaryDirectory(prefix='standterm-agent-3x-smoke-') as handoff_dir:
        standterm.EXTERNAL_AGENT_HANDOFF_PATH = Path(handoff_dir) / 'standterm_external_agent_handoff.json'
        try:
            request_payload = {
                'terminal_id': standterm.TERMINAL_ID_MAIN,
                'viewer_id': state['viewer_id'],
                'agent_binding_id': state['agent_binding_id'],
                'mode_version': state['mode_version'],
                'privacy_version': state['privacy_version'],
                'idle_timeout_multiplier': 3,
            }
            response = flask_client.post('/agent/external/token', json=request_payload)
            assert response.status_code == 200
            payload = response.get_json()
            assert payload['external_agent_token']['idle_timeout_seconds'] == (
                standterm.AGENT_EXTERNAL_ATTACH_TOKEN_IDLE_TIMEOUT_SECONDS * 3
            )
            assert payload['security']['idle_timeout_seconds'] == (
                standterm.AGENT_EXTERNAL_ATTACH_TOKEN_IDLE_TIMEOUT_SECONDS * 3
            )

            session = flask_client.post('/agent/external/token', json={
                **request_payload, 'idle_timeout_multiplier': 1, 'token_lifetime': 'session'}).get_json()
            assert session['external_agent_token']['token_lifetime'] == 'session'
            assert session['external_agent_token']['expires_at'] is None
            for invalid_lifetime in ('forever', None, ['session']):
                rejected = flask_client.post('/agent/external/token', json={
                    **request_payload, 'token_lifetime': invalid_lifetime})
                assert rejected.status_code == 400

            for invalid_multiplier in (0, 2, 4, True, '3'):
                request_payload['idle_timeout_multiplier'] = invalid_multiplier
                rejected = flask_client.post('/agent/external/token', json=request_payload)
                assert rejected.status_code == 400
                assert rejected.get_json()['error_code'] == standterm.AGENT_ERROR_ACTION_INVALID_DATA
        finally:
            standterm.EXTERNAL_AGENT_HANDOFF_PATH = original_handoff_path

    client.disconnect()


def test_external_agent_handoff_uses_loopback_command_url_for_non_loopback_browser_url():
    payload = standterm.build_external_agent_discovery_payload(
        'https://172.17.186.221:5000',
        'agt_unit',
        standterm.TERMINAL_ID_MAIN,
    )
    assert payload['transport']['command_endpoint'] == 'https://127.0.0.1:5000/agent/external/command'
    assert "--url https://127.0.0.1:5000" in payload['cli_commands']['hello']
    assert "--url https://127.0.0.1:5000" in payload['cli_commands']['jsonl']
    assert "--url https://127.0.0.1:5000" in payload['cli_commands']['shcmd_json_pwd']


def test_external_agent_runtime_paths_are_platform_specific():
    runtime_env_name = standterm.get_prefixed_env_name('AGENT_RUNTIME_DIR')
    assert standterm.resolve_external_agent_runtime_root(
        platform_name='linux',
        env={'XDG_RUNTIME_DIR': '/run/user/1234'},
        temp_dir='/tmp',
        uid=1234,
    ) == Path('/run/user/1234/standterm')
    assert standterm.resolve_external_agent_runtime_root(
        platform_name='linux',
        env={},
        temp_dir='/tmp',
        uid=1234,
    ) == Path('/tmp/standterm-1234')
    assert standterm.resolve_external_agent_runtime_root(
        platform_name='win32',
        env={'LOCALAPPDATA': 'C:/Users/test/AppData/Local'},
        temp_dir='C:/Temp',
    ) == Path('C:/Users/test/AppData/Local') / 'StandTerm' / 'runtime'
    assert standterm.resolve_external_agent_runtime_root(
        platform_name='win32',
        env={},
        temp_dir='C:/Temp',
    ) == Path('C:/Temp') / 'StandTerm' / 'runtime'
    assert standterm.resolve_external_agent_runtime_root(
        platform_name='darwin',
        env={},
        home='/Users/test',
    ) == Path('/Users/test/Library/Caches/StandTerm/runtime')
    assert standterm.resolve_external_agent_runtime_root(
        platform_name='linux',
        env={runtime_env_name: '/memory/standterm'},
        temp_dir='/tmp',
        uid=1234,
    ) == Path('/memory/standterm')
    assert standterm.resolve_external_agent_current_info_path(
        runtime_root='/memory/standterm',
        env={},
    ) == Path('/memory/standterm/current_agentinfo.json')
    assert standterm.resolve_external_agent_current_info_path(
        runtime_root='/memory/standterm',
        env={standterm.get_prefixed_env_name('DISABLE_AGENTINFO_CURRENT'): '1'},
    ) is None


def assert_agentinfo_is_tokenless(payload):
    assert payload['schema'] == 'standterm_agentinfo'
    assert payload['schema_version'] == 1
    assert payload['protocol_version'] == standterm.EXTERNAL_AGENT_PROTOCOL_VERSION
    assert payload['loopback_only'] is True
    assert payload['security']['tokenless'] is True
    assert payload['security']['contains_secret'] is False
    assert payload['security']['terminal_display_included'] is False
    assert payload['security']['token_bearing_commands_included'] is False
    assert payload['handoff_contains_secret'] is True
    assert payload['handoff_path'].endswith('standterm_external_agent_handoff.json')
    assert Path(payload['runtime_dir']) == Path(payload['agentinfo_path']).parent
    assert Path(payload['terminal_handoff_directory']).name == 'standterm_external_agent_handoffs'
    assert isinstance(payload['terminal_handoffs'], dict)
    assert payload['transport']['command_endpoint'].endswith('/agent/external/command')
    assert payload['agentinfo_url'].endswith('/agentinfo')
    assert payload['monitoring_policy']['keepalive_op'] == 'heartbeat'
    assert payload['monitoring_policy']['display_polling_is_not_required_for_keepalive'] is True
    assert 'agt_' not in standterm.json.dumps(payload)
    for command in payload['recommended_commands'].values():
        assert '--token' not in command


def test_external_agentinfo_payload_route_and_pointer_are_tokenless():
    flask_client = standterm.app.test_client()

    response = flask_client.get('/agentinfo')
    assert response.status_code == 200
    payload = response.get_json()
    assert_agentinfo_is_tokenless(payload)
    assert payload['base_url'].startswith('http://localhost')
    assert payload['command_endpoint'] == payload['base_url'].rstrip('/') + '/agent/external/command'
    assert '--agentinfo' in payload['recommended_commands']['discover']
    assert payload['agentinfo_url'] in payload['recommended_commands']['discover']
    assert payload['agentinfo_path'] not in payload['recommended_commands']['discover']
    assert '--handoff' in payload['recommended_commands']['hello_after_token_mint']
    assert '--handoff' in payload['recommended_commands']['render_after_token_mint']
    assert '--handoff' in payload['recommended_commands']['shcmd_after_token_mint']
    assert 'scripts/agent_shcmd.py' in payload['scripts']['agent_shcmd']
    assert payload['instance_id'] == standterm.LAUNCHER_INSTANCE_ID
    assert set(payload['skills']) == {
        'standterm-external-agent', 'standterm-file-transfer', 'standterm-privileged-hitl',
    }
    assert payload['skill'] == payload['skills']['standterm-external-agent']
    for skill in payload['skills'].values():
        assert skill['available'] is True
        for key in ('path', 'boot_prompt_path', 'install_prompt_path'):
            assert Path(skill[key]).is_file()
            assert Path(skill[key]).is_relative_to(Path(payload['launch_dir']))
    for helper in payload['scripts'].values():
        assert Path(helper).is_file()
        assert Path(helper).is_relative_to(Path(payload['launch_dir']))

    original_app_dir = standterm.APP_DIR
    with tempfile.TemporaryDirectory(prefix='standterm-missing-skills-') as missing_dir:
        try:
            standterm.APP_DIR = Path(missing_dir)
            missing = standterm.build_external_agentinfo_payload()
            assert all(skill['available'] is False for skill in missing['skills'].values())
        finally:
            standterm.APP_DIR = original_app_dir

    blocked = flask_client.get('/agentinfo', environ_overrides={'REMOTE_ADDR': '203.0.113.10'})
    assert blocked.status_code == 403
    assert blocked.get_json()['error_code'] == standterm.AGENT_ERROR_EXTERNAL_AGENT_ORIGIN_BLOCKED

    original_info_path = standterm.EXTERNAL_AGENT_INFO_PATH
    original_current_path = standterm.EXTERNAL_AGENT_CURRENT_INFO_PATH
    with tempfile.TemporaryDirectory(prefix='standterm-agentinfo-smoke-') as temp_dir:
        info_path = Path(temp_dir) / 'standterm_agentinfo.json'
        current_path = Path(temp_dir) / 'current_agentinfo.json'
        standterm.EXTERNAL_AGENT_INFO_PATH = info_path
        standterm.EXTERNAL_AGENT_CURRENT_INFO_PATH = current_path
        try:
            written = standterm.write_external_agentinfo_files(base_url='https://172.17.186.221:5000')
            assert written == [str(info_path), str(current_path)]
            launch_payload = standterm.json.loads(info_path.read_text(encoding='utf-8'))
            current_payload = standterm.json.loads(current_path.read_text(encoding='utf-8'))
            assert_agentinfo_is_tokenless(launch_payload)
            assert_agentinfo_is_tokenless(current_payload)
            assert launch_payload['base_url'] == 'https://127.0.0.1:5000'
            assert launch_payload['agentinfo_path'] == str(info_path)
            assert current_payload['agentinfo_path'] == str(info_path)
            assert current_payload['current_agentinfo_path'] == str(current_path)
            if not sys.platform.startswith('win'):
                assert info_path.stat().st_mode & 0o777 == 0o600
                assert current_path.stat().st_mode & 0o777 == 0o600
            assert list(Path(temp_dir).glob('.*.tmp')) == []
        finally:
            standterm.EXTERNAL_AGENT_INFO_PATH = original_info_path
            standterm.EXTERNAL_AGENT_CURRENT_INFO_PATH = original_current_path


def test_external_agent_runtime_artifacts_are_removed_on_cleanup():
    original_runtime_root = standterm.EXTERNAL_AGENT_RUNTIME_ROOT
    original_instance_dir = standterm.EXTERNAL_AGENT_INSTANCE_DIR
    original_handoff_path = standterm.EXTERNAL_AGENT_HANDOFF_PATH
    original_info_path = standterm.EXTERNAL_AGENT_INFO_PATH
    original_current_path = standterm.EXTERNAL_AGENT_CURRENT_INFO_PATH
    with tempfile.TemporaryDirectory(prefix='standterm-runtime-cleanup-smoke-') as temp_dir:
        runtime_root = Path(temp_dir) / 'runtime'
        instance_dir = runtime_root / 'instance'
        standterm.EXTERNAL_AGENT_RUNTIME_ROOT = runtime_root
        standterm.EXTERNAL_AGENT_INSTANCE_DIR = instance_dir
        standterm.EXTERNAL_AGENT_HANDOFF_PATH = instance_dir / 'standterm_external_agent_handoff.json'
        standterm.EXTERNAL_AGENT_INFO_PATH = instance_dir / 'standterm_agentinfo.json'
        standterm.EXTERNAL_AGENT_CURRENT_INFO_PATH = runtime_root / 'current_agentinfo.json'
        try:
            standterm.write_external_agentinfo_files(base_url='http://127.0.0.1:5000')
            handoff_dir = standterm.ensure_external_agent_handoff_directory()
            handoff_payload = {'token': 'agt_cleanup', 'terminal_id': 'term-cleanup'}
            standterm.write_json_file_atomic(
                handoff_dir / 'terminal-cleanup.json',
                handoff_payload,
            )
            standterm.write_json_file_atomic(
                standterm.EXTERNAL_AGENT_HANDOFF_PATH,
                handoff_payload,
            )
            standterm.cleanup_external_agent_runtime_artifacts()
            assert not standterm.EXTERNAL_AGENT_CURRENT_INFO_PATH.exists()
            assert not standterm.EXTERNAL_AGENT_INFO_PATH.exists()
            assert not standterm.EXTERNAL_AGENT_HANDOFF_PATH.exists()
            assert not instance_dir.exists()
            assert not runtime_root.exists()
        finally:
            standterm.EXTERNAL_AGENT_RUNTIME_ROOT = original_runtime_root
            standterm.EXTERNAL_AGENT_INSTANCE_DIR = original_instance_dir
            standterm.EXTERNAL_AGENT_HANDOFF_PATH = original_handoff_path
            standterm.EXTERNAL_AGENT_INFO_PATH = original_info_path
            standterm.EXTERNAL_AGENT_CURRENT_INFO_PATH = original_current_path


def test_external_agent_startup_lines_point_to_runtime_handoff():
    original_https_enabled = standterm.HTTPS_ENABLED
    lines = standterm.build_external_agent_startup_lines()
    joined = '\n'.join(lines)
    discover_line = next(line for line in lines if line.startswith('External Agent CLI discover: '))
    hello_line = next(line for line in lines if line.startswith('External Agent CLI hello: '))
    heartbeat_line = next(line for line in lines if line.startswith('External Agent CLI heartbeat: '))
    render_line = next(line for line in lines if line.startswith('External Agent CLI render: '))

    assert standterm.quote_local_command(['C:\\Program Files\\Python\\python.exe'], platform_name='win32') == (
        '"C:\\Program Files\\Python\\python.exe"'
    )
    assert str(standterm.EXTERNAL_AGENT_INFO_PATH) in joined
    assert str(standterm.EXTERNAL_AGENT_HANDOFF_PATH) in joined
    assert str(standterm.get_external_agent_handoff_directory()) in joined
    assert str(standterm.APP_DIR / 'scripts' / 'agent_cli.py') in joined
    assert standterm.sys.executable in joined
    assert '--agentinfo' in discover_line
    assert f'http://127.0.0.1:{standterm.DEFAULT_PORT}/agentinfo' in discover_line
    assert str(standterm.EXTERNAL_AGENT_INFO_PATH) not in discover_line
    assert discover_line.endswith(' discover')
    assert '--handoff' in hello_line
    assert f'--url http://127.0.0.1:{standterm.DEFAULT_PORT}' in hello_line
    assert str(standterm.EXTERNAL_AGENT_HANDOFF_PATH) in hello_line
    assert hello_line.endswith(' hello')
    assert '--handoff' in heartbeat_line
    assert f'--url http://127.0.0.1:{standterm.DEFAULT_PORT}' in heartbeat_line
    assert str(standterm.EXTERNAL_AGENT_HANDOFF_PATH) in heartbeat_line
    assert heartbeat_line.endswith(' heartbeat')
    assert '--handoff' in render_line
    assert f'--url http://127.0.0.1:{standterm.DEFAULT_PORT}' in render_line
    assert str(standterm.EXTERNAL_AGENT_HANDOFF_PATH) in render_line
    assert render_line.endswith(' render')
    assert 'after browser Agent attach and external token mint' in joined
    assert 'explicit --url, --token, and --terminal' in joined
    assert '--agentinfo with explicit --terminal' in joined
    try:
        standterm.HTTPS_ENABLED = True
        tls_lines = standterm.build_external_agent_startup_lines()
    finally:
        standterm.HTTPS_ENABLED = original_https_enabled
    tls_joined = '\n'.join(tls_lines)
    assert f'--url https://127.0.0.1:{standterm.DEFAULT_PORT}' in tls_joined
    if standterm.LOCAL_CA_CERT_PATH.is_file() and not (standterm.CLI_ARGS.certfile or standterm.CLI_ARGS.keyfile):
        assert '--ca-file' in tls_joined
        assert str(standterm.LOCAL_CA_CERT_PATH) in tls_joined


def test_console_clipboard_helpers_select_copy_commands():
    def no_command(_name):
        return None

    def has_command(name):
        return f'/usr/bin/{name}' if name in {'clip.exe', 'wl-copy'} else None

    assert standterm.get_clipboard_command(
        platform_name='linux',
        wsl_runtime=True,
        which=has_command,
    ) == ['clip.exe']
    assert standterm.get_clipboard_command(
        platform_name='linux',
        wsl_runtime=False,
        which=has_command,
    ) == ['wl-copy']
    assert standterm.get_clipboard_command(
        platform_name='darwin',
        wsl_runtime=False,
        which=no_command,
    ) == ['pbcopy']
    assert standterm.get_clipboard_command(
        platform_name='win32',
        wsl_runtime=False,
        which=no_command,
    ) == ['clip.exe']
    assert standterm.get_clipboard_command(
        platform_name='linux',
        wsl_runtime=False,
        which=no_command,
    ) is None


def test_console_clipboard_copy_passes_text_to_command():
    calls = []

    class Result:
        returncode = 0
        stderr = ''

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return Result()

    ok, message = standterm.copy_text_to_clipboard(
        'secret-token',
        command=['copy-tool'],
        run=run,
    )
    assert ok is True
    assert message == 'copied'
    assert calls == [
        (
            ['copy-tool'],
            {
                'input': 'secret-token',
                'text': True,
                'stdout': standterm.subprocess.DEVNULL,
                'stderr': standterm.subprocess.PIPE,
                'timeout': 5,
                'check': False,
            },
        ),
    ]


def test_console_copy_shortcuts_map_token_and_url():
    copied = []

    def copy_func(text):
        copied.append(text)
        return True, 'copied'

    assert standterm.handle_console_copy_shortcut(
        't',
        'http://127.0.0.1:5000/?token=abc',
        'abc',
        copy_func=copy_func,
    ) is True
    assert standterm.handle_console_copy_shortcut(
        'u',
        'http://127.0.0.1:5000/?token=abc',
        'abc',
        copy_func=copy_func,
    ) is True
    assert standterm.handle_console_copy_shortcut(
        'a',
        'http://127.0.0.1:5000/?token=abc',
        'abc',
        authorization_url='http://127.0.0.1:5000/?token=abc&authorize=grant',
        copy_func=copy_func,
    ) is True
    assert standterm.handle_console_copy_shortcut(
        'x',
        'http://127.0.0.1:5000/?token=abc',
        'abc',
        copy_func=copy_func,
    ) is False
    assert copied == [
        'abc',
        'http://127.0.0.1:5000/?token=abc',
        'http://127.0.0.1:5000/?token=abc&authorize=grant',
    ]


def test_access_window_missing_gui_helper_is_nonfatal():
    original_access_window_enabled = standterm.access_window_enabled
    original_get_access_window_python_command = standterm.get_access_window_python_command
    try:
        standterm.access_window_enabled = lambda: True
        standterm.get_access_window_python_command = lambda: []
        assert standterm.start_access_window('https://example.test/?token=abc', 'abc') is False
    finally:
        standterm.access_window_enabled = original_access_window_enabled
        standterm.get_access_window_python_command = original_get_access_window_python_command


def test_windows_proxy_bypass_applies_and_restores_owned_state():
    original_is_wsl = standterm.is_wsl
    original_enabled = standterm.windows_proxy_bypass_enabled
    original_command = standterm.get_windows_proxy_bypass_command
    original_run = standterm.subprocess.run
    original_state = standterm.windows_proxy_bypass_state
    calls = []

    class Result:
        returncode = 0
        stderr = ''

        def __init__(self, stdout):
            self.stdout = stdout

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        if '-Action' in command and command[command.index('-Action') + 1] == 'Restore':
            return Result('{"status":"restored","state_file":""}\n')
        return Result('{"status":"applied","state_file":"C:\\\\Temp\\\\StandTerm\\\\proxy.json"}\n')

    try:
        standterm.is_wsl = lambda: True
        standterm.windows_proxy_bypass_enabled = lambda: True
        standterm.get_windows_proxy_bypass_command = lambda: ['powershell.exe', '-File', 'proxy.ps1']
        standterm.subprocess.run = fake_run
        standterm.windows_proxy_bypass_state = None

        assert standterm.start_windows_proxy_bypass('172.20.1.2') == 'applied'
        assert standterm.cleanup_windows_proxy_bypass() is True
        assert standterm.cleanup_windows_proxy_bypass() is False
    finally:
        standterm.is_wsl = original_is_wsl
        standterm.windows_proxy_bypass_enabled = original_enabled
        standterm.get_windows_proxy_bypass_command = original_command
        standterm.subprocess.run = original_run
        standterm.windows_proxy_bypass_state = original_state

    assert len(calls) == 2
    apply_command, apply_kwargs = calls[0]
    restore_command, restore_kwargs = calls[1]
    assert apply_command[-6:] == [
        '-Action',
        'Apply',
        '-HostAddress',
        '172.20.1.2',
        '-SessionId',
        standterm.LAUNCHER_INSTANCE_ID,
    ]
    assert restore_command[-6:] == [
        '-Action',
        'Restore',
        '-SessionId',
        standterm.LAUNCHER_INSTANCE_ID,
        '-StateFile',
        'C:\\Temp\\StandTerm\\proxy.json',
    ]
    assert apply_kwargs['timeout'] == 10
    assert restore_kwargs['timeout'] == 10


def test_windows_proxy_bypass_skips_non_wsl_and_non_private_hosts():
    original_is_wsl = standterm.is_wsl
    original_enabled = standterm.windows_proxy_bypass_enabled
    original_command = standterm.get_windows_proxy_bypass_command
    try:
        standterm.get_windows_proxy_bypass_command = lambda: (_ for _ in ()).throw(
            AssertionError('proxy helper should not run')
        )
        standterm.windows_proxy_bypass_enabled = lambda: True
        standterm.is_wsl = lambda: False
        assert standterm.start_windows_proxy_bypass('172.20.1.2') == 'skipped'
        standterm.is_wsl = lambda: True
        assert standterm.start_windows_proxy_bypass('127.0.0.1') == 'skipped'
        assert standterm.start_windows_proxy_bypass('example.com') == 'skipped'
    finally:
        standterm.is_wsl = original_is_wsl
        standterm.windows_proxy_bypass_enabled = original_enabled
        standterm.get_windows_proxy_bypass_command = original_command


def test_windows_proxy_helper_result_uses_structured_json_only():
    assert standterm.parse_proxy_helper_result('warning\n{"status":"applied","state_file":"state"}\n') == {
        'status': 'applied',
        'state_file': 'state',
    }
    assert standterm.parse_proxy_helper_result('status=applied') == {}


def test_access_window_handoff_uses_stdin_not_args_or_env():
    original_access_window_enabled = standterm.access_window_enabled
    original_get_access_window_python_command = standterm.get_access_window_python_command
    original_popen = standterm.subprocess.Popen
    calls = []

    class FakeStdin:
        def __init__(self):
            self.text = ''
            self.closed = False

        def write(self, text):
            self.text += text

        def close(self):
            self.closed = True

    class FakeProcess:
        def __init__(self):
            self.stdin = FakeStdin()
            self.returncode = None

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = 0

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            self.returncode = -9

    def fake_popen(command, **kwargs):
        process = FakeProcess()
        calls.append((command, kwargs, process))
        return process

    try:
        standterm.access_window_enabled = lambda: True
        standterm.get_access_window_python_command = lambda: ['pythonw.exe', 'access_window.py']
        standterm.subprocess.Popen = fake_popen
        assert standterm.start_access_window('https://example.test/?token=abc', 'abc') is True
    finally:
        standterm.access_window_enabled = original_access_window_enabled
        standterm.get_access_window_python_command = original_get_access_window_python_command
        standterm.subprocess.Popen = original_popen
        standterm.cleanup_access_window()

    assert len(calls) == 1
    command, kwargs, process = calls[0]
    assert command == ['pythonw.exe', 'access_window.py', '--stdin']
    assert kwargs.get('env') is None
    assert 'abc' not in ' '.join(command)
    assert '"token":"abc"' in process.stdin.text
    assert '"authorization_urls":' in process.stdin.text
    assert '/launcher/browser_authorization_url' in process.stdin.text
    assert '"control":' in process.stdin.text
    assert '"instance_id":' in process.stdin.text
    assert '"status_url":' in process.stdin.text
    assert '"status_urls":' in process.stdin.text
    assert '"shutdown_token":' in process.stdin.text
    assert process.stdin.closed is True


def test_access_window_close_protocol_destroys_window():
    class FakeRoot:
        def __init__(self):
            self.protocols = {}
            self.destroyed = False

        def protocol(self, name, callback):
            self.protocols[name] = callback

        def destroy(self):
            self.destroyed = True

    root = FakeRoot()
    access_window.bind_window_close(root)
    root.protocols['WM_DELETE_WINDOW']()

    assert root.destroyed is True


def test_access_window_launcher_cleanup_is_owned_and_idempotent():
    class FakeProcess:
        def __init__(self):
            self.returncode = None
            self.terminate_calls = 0
            self.kill_calls = 0
            self.wait_calls = 0

        def poll(self):
            return self.returncode

        def terminate(self):
            self.terminate_calls += 1

        def wait(self, timeout=None):
            self.wait_calls += 1
            if self.returncode is None and self.wait_calls == 1:
                raise standterm.subprocess.TimeoutExpired('access-window', timeout)
            return self.returncode

        def kill(self):
            self.kill_calls += 1
            self.returncode = -9

    process = FakeProcess()
    with standterm.access_window_process_lock:
        standterm.access_window_process = process

    assert standterm.cleanup_access_window() is True
    assert standterm.cleanup_access_window() is False
    assert process.terminate_calls == 1
    assert process.kill_calls == 1
    assert process.wait_calls == 2


def test_access_window_launcher_poll_lifecycle_tolerates_transient_offline_state():
    offline_error = access_window.make_launcher_error(
        access_window.ERROR_UNREACHABLE,
        'connection refused',
    )
    stale_error = access_window.make_launcher_error(
        access_window.ERROR_INSTANCE_MISMATCH,
        'instance mismatch',
    )
    state = {'name': access_window.UI_STATE_CURRENT, 'offline_polls': 0}

    for _ in range(access_window.LAUNCHER_OFFLINE_POLL_LIMIT - 1):
        assert access_window.update_launcher_poll_lifecycle(state, offline_error) is False
    assert state['name'] == access_window.UI_STATE_OFFLINE
    assert access_window.update_launcher_poll_lifecycle(state, None) is False
    assert state == {'name': access_window.UI_STATE_CURRENT, 'offline_polls': 0}
    assert access_window.update_launcher_poll_lifecycle(state, stale_error) is True

    state = {'name': access_window.UI_STATE_CURRENT, 'offline_polls': 0}
    for _ in range(access_window.LAUNCHER_OFFLINE_POLL_LIMIT - 1):
        assert access_window.update_launcher_poll_lifecycle(state, offline_error) is False
    assert access_window.update_launcher_poll_lifecycle(state, offline_error) is True


def test_access_window_stdin_handoff_loads_status_url():
    original_stdin = access_window.sys.stdin
    try:
        access_window.sys.stdin = io.StringIO(json.dumps({
            'url': 'https://example.test/?token=abc',
            'token': 'abc',
            'authorization_url_endpoints': [
                'https://127.0.0.1:5000/launcher/browser_authorization_url',
                'https://172.20.1.2:5000/launcher/browser_authorization_url',
            ],
            'control': {
                'instance_id': 'instance-1',
                'status_urls': [
                    'https://127.0.0.1:5000/launcher/status',
                    'https://172.20.1.2:5000/launcher/status',
                ],
                'shutdown_urls': [
                    'https://127.0.0.1:5000/launcher/shutdown',
                    'https://172.20.1.2:5000/launcher/shutdown',
                ],
                'token': 'shutdown-token',
            },
            'title': 'Test Access',
        }))
        args = access_window.parse_args(['--stdin'])
    finally:
        access_window.sys.stdin = original_stdin

    assert args.url == 'https://example.test/?token=abc'
    assert args.token == 'abc'
    assert args.authorization_urls == [
        'https://127.0.0.1:5000/launcher/browser_authorization_url',
        'https://172.20.1.2:5000/launcher/browser_authorization_url',
    ]
    assert args.instance_id == 'instance-1'
    assert args.status_url == 'https://127.0.0.1:5000/launcher/status'
    assert args.status_urls == [
        'https://127.0.0.1:5000/launcher/status',
        'https://172.20.1.2:5000/launcher/status',
    ]
    assert args.shutdown_url == 'https://127.0.0.1:5000/launcher/shutdown'
    assert args.shutdown_urls == [
        'https://127.0.0.1:5000/launcher/shutdown',
        'https://172.20.1.2:5000/launcher/shutdown',
    ]
    assert args.shutdown_token == 'shutdown-token'
    assert 'session    instance-1' in access_window.format_launcher_status({
        'status': 'ok',
        'instance_id': args.instance_id,
    }, state={'name': access_window.UI_STATE_CURRENT})


def test_access_window_fetch_status_falls_back_and_detects_instance_mismatch():
    original_fetch = access_window.fetch_launcher_json
    calls = []
    try:
        def fake_fetch(url, token):
            calls.append((url, token))
            if url.endswith('/first'):
                return None, 'connection refused'
            return {'status': 'ok', 'instance_id': 'new-instance'}, None

        access_window.fetch_launcher_json = fake_fetch
        data, error = access_window.fetch_launcher_json_any(
            ['https://127.0.0.1/first', 'https://127.0.0.1/second'],
            'launcher-token',
            'expected-instance',
        )
    finally:
        access_window.fetch_launcher_json = original_fetch

    assert data is None
    assert access_window.launcher_error_kind(error) == access_window.ERROR_INSTANCE_MISMATCH
    assert access_window.launcher_error_message(error) == 'https://127.0.0.1/second: instance mismatch'
    assert calls == [
        ('https://127.0.0.1/first', 'launcher-token'),
        ('https://127.0.0.1/second', 'launcher-token'),
    ]


def test_access_window_unauthorized_status_is_stale():
    error = access_window.make_launcher_error(
        access_window.ERROR_UNAUTHORIZED,
        'HTTP 403 launcher_status_unauthorized',
        url='https://127.0.0.1/launcher/status',
    )
    assert access_window.launcher_poll_state(error) == access_window.UI_STATE_STALE


def test_access_window_copy_token_requires_current_status():
    class FakeRoot:
        def __init__(self):
            self.copied = ''

        def clipboard_clear(self):
            self.copied = ''

        def clipboard_append(self, text):
            self.copied += text

        def update_idletasks(self):
            pass

    class FakeStatus:
        def __init__(self):
            self.value = ''

        def set(self, value):
            self.value = value

    root = FakeRoot()
    status = FakeStatus()
    access_window.copy_to_clipboard(root, 'old-token', status, 'Access Token', lambda: False)

    assert root.copied == ''
    assert status.value == 'Access Token is unavailable until StandTerm status is current.'


def test_browser_authorization_gate_ui_contract():
    template = (Path(__file__).resolve().parents[1] / 'templates' / 'index.html').read_text(encoding='utf-8')

    assert 'YOU SHALL NOT PASS!!' not in template
    assert 'Browser authorization required' in template
    assert 'Paste a browser authorization URL to continue.' in template
    assert 'Session ID: {{ launcher_instance_id }}' in template
    assert 'id="browser-auth-url-input"' in template
    assert 'Download authorization file' in template
    assert 'id="browser-auth-help-modal"' in template
    assert "authorizationUrl.searchParams.get('authorize')" in template
    assert "const serverUnavailable = serverConnectionState === 'unavailable';" in template
    assert "browserAuthBox.style.display = !serverUnavailable && authorizationRequired ? 'block' : 'none';" in template
    assert "connectionForm.style.display = serverUnavailable || authorizationRequired ? 'none' : 'block';" in template
    assert 'startBrowserPairingAutoCheck();' in template
    assert 'id="checkBrowserAuthBtn"' not in template


def test_browser_authorization_grant_writes_pairing_file_and_is_one_time():
    original_authorized_dir = standterm.AUTHORIZED_DIR
    original_authorized_browsers_path = standterm.AUTHORIZED_BROWSERS_PATH
    original_grant_token = standterm.BROWSER_AUTH_GRANT_TOKEN
    original_grant_expires_at = standterm.BROWSER_AUTH_GRANT_EXPIRES_AT
    original_grant_used = standterm.BROWSER_AUTH_GRANT_USED
    with tempfile.TemporaryDirectory(prefix='standterm-browser-auth-') as temp_dir:
        standterm.AUTHORIZED_DIR = Path(temp_dir) / 'authorized'
        standterm.AUTHORIZED_BROWSERS_PATH = standterm.AUTHORIZED_DIR / 'browsers.json'
        public_key = standterm.base64.b64encode(b'test-public-key').decode('ascii')
        browser_id = standterm.build_browser_id(public_key)
        client = make_client()
        try:
            client.emit('register_browser_identity', {
                'browser_id': browser_id,
                'public_key': public_key,
            })
            authorization_url = standterm.mint_browser_authorization_url('https://example.test/?token=abc')
            query = standterm.urllib.parse.parse_qs(standterm.urllib.parse.urlsplit(authorization_url).query)
            grant_token = query['authorize'][0]

            client.emit('browser_authorization_grant', {'grant_token': grant_token})
            challenge = last_payload(client, 'browser_auth_challenge')
            assert challenge['browser_id'] == browser_id
            assert isinstance(challenge['nonce'], str)
            assert standterm.BROWSER_AUTH_GRANT_TOKEN is None
            assert standterm.BROWSER_AUTH_GRANT_USED is True

            pairing_files = list(standterm.AUTHORIZED_DIR.glob('browser-authorize_*.json'))
            assert len(pairing_files) == 1
            pairing = json.loads(pairing_files[0].read_text(encoding='utf-8'))
            assert pairing['browser_id'] == browser_id
            assert pairing['public_key'] == public_key
            assert standterm.is_browser_authorized(browser_id, public_key) is True

            client.emit('browser_authorization_grant', {'grant_token': grant_token})
            denied = last_payload(client, 'browser_authorization_status')
            assert denied['status'] == 'failed'
            assert denied['error_code'] == 'browser_authorization_grant_used'
        finally:
            client.disconnect()
    standterm.AUTHORIZED_DIR = original_authorized_dir
    standterm.AUTHORIZED_BROWSERS_PATH = original_authorized_browsers_path
    standterm.BROWSER_AUTH_GRANT_TOKEN = original_grant_token
    standterm.BROWSER_AUTH_GRANT_EXPIRES_AT = original_grant_expires_at
    standterm.BROWSER_AUTH_GRANT_USED = original_grant_used


def test_concurrent_browser_authorization_saves_use_distinct_temporary_files():
    with tempfile.TemporaryDirectory(prefix='standterm-browser-auth-') as directory:
        target = Path(directory) / 'browsers.json'
        barrier = threading.Barrier(2)
        original_replace = Path.replace
        temporary_paths = []

        def replace_together(path, destination):
            temporary_paths.append(path)
            barrier.wait(timeout=5)
            return original_replace(path, destination)

        with patch.object(standterm, 'AUTHORIZED_DIR', target.parent), \
                patch.object(standterm, 'AUTHORIZED_BROWSERS_PATH', target), \
                patch.object(Path, 'replace', replace_together):
            with ThreadPoolExecutor(max_workers=2) as pool:
                pending = [pool.submit(standterm.save_authorized_browsers, {'browsers': []}) for _ in range(2)]
                for future in pending:
                    future.result(timeout=10)
        assert len(set(temporary_paths)) == 2
        assert json.loads(target.read_text()) == {'browsers': []}
        assert list(target.parent.iterdir()) == [target]


def test_concurrent_browser_authorization_updates_preserve_grants_and_revocations():
    with tempfile.TemporaryDirectory(prefix='standterm-browser-auth-') as directory:
        target = Path(directory) / 'browsers.json'
        original_load = standterm.load_authorized_browsers
        barrier = threading.Barrier(12)

        def slow_load():
            data = original_load()
            time.sleep(0.005)
            return data

        def update(index):
            barrier.wait(timeout=5)
            if index < 4:
                return standterm.revoke_authorized_browser(f'revoked-{index}')
            return standterm.authorize_browser(f'added-{index}', f'key-{index}')

        with patch.object(standterm, 'AUTHORIZED_DIR', target.parent), \
                patch.object(standterm, 'AUTHORIZED_BROWSERS_PATH', target):
            for index in range(4):
                standterm.authorize_browser(f'revoked-{index}', f'old-{index}')
            with patch.object(standterm, 'load_authorized_browsers', slow_load):
                with ThreadPoolExecutor(max_workers=12) as pool:
                    results = list(pool.map(update, range(12)))
            assert results[:4] == [True] * 4
            browsers = standterm.load_authorized_browsers()['browsers']
            assert {entry['browser_id'] for entry in browsers} == {f'added-{index}' for index in range(4, 12)}
            assert len(browsers) == 8
            assert list(target.parent.iterdir()) == [target]


def test_failed_browser_authorization_save_preserves_store_and_cleans_temporary_file():
    with tempfile.TemporaryDirectory(prefix='standterm-browser-auth-') as directory:
        target = Path(directory) / 'browsers.json'
        with patch.object(standterm, 'AUTHORIZED_DIR', target.parent), \
                patch.object(standterm, 'AUTHORIZED_BROWSERS_PATH', target):
            standterm.authorize_browser('existing', 'existing-key')
            original = target.read_bytes()
            with patch.object(Path, 'replace', side_effect=PermissionError('Replacement denied')):
                try:
                    standterm.authorize_browser('new', 'new-key')
                except PermissionError:
                    pass
                else:
                    raise AssertionError('Failed persistence was reported as successful')
            assert target.read_bytes() == original
            assert list(target.parent.iterdir()) == [target]


def test_launcher_shutdown_requires_local_token():
    original_schedule_launcher_shutdown = standterm.schedule_launcher_shutdown
    calls = []
    try:
        standterm.schedule_launcher_shutdown = lambda: calls.append('shutdown')
        client = standterm.app.test_client()

        denied = client.post('/launcher/shutdown')
        assert denied.status_code == 403
        assert denied.get_json()['error_code'] == 'launcher_shutdown_unauthorized'
        assert calls == []

        status_denied = client.get('/launcher/status')
        assert status_denied.status_code == 403
        assert status_denied.get_json()['error_code'] == 'launcher_status_unauthorized'

        status_ok = client.get(
            '/launcher/status',
            headers={'X-StandTerm-Launcher-Token': standterm.LAUNCHER_SHUTDOWN_TOKEN},
        )
        assert status_ok.status_code == 200
        assert status_ok.get_json()['status'] == 'ok'

        accepted = client.post(
            '/launcher/shutdown',
            headers={'X-StandTerm-Shutdown-Token': standterm.LAUNCHER_SHUTDOWN_TOKEN},
        )
        assert accepted.status_code == 200
        assert accepted.get_json()['status'] == 'ok'
        assert calls == ['shutdown']
    finally:
        standterm.schedule_launcher_shutdown = original_schedule_launcher_shutdown


def test_wsl_local_shell_choice_is_structured_and_wsl_only():
    original_is_wsl = standterm.is_wsl
    plugin = standterm.TERMINAL_BACKEND_REGISTRY.get(standterm.CONNECTION_TYPE_LOCAL_SHELL)
    try:
        standterm.is_wsl = lambda: True
        with standterm.app.test_request_context('/'):
            option = plugin.build_policy_option(browser_authorized=False)
        shell_options = option['shell_options']
        assert [item['kind'] for item in shell_options] == ['bash', 'cmd', 'powershell']
        assert option['default_shell_kind'] == 'bash'

        payload, error = plugin.validate_start_payload(
            {'local_shell_kind': 'cmd'},
            standterm.TERMINAL_ID_MAIN,
            '127.0.0.1',
            browser_authorized=False,
        )
        assert error is None
        assert payload['local_shell_config']['shell_kind'] == 'cmd'
        assert payload['local_shell_config']['terminal_label'] == 'cmd.exe'

        payload, error = plugin.validate_start_payload(
            {},
            standterm.TERMINAL_ID_MAIN,
            '127.0.0.1',
            browser_authorized=False,
        )
        assert error is None
        assert payload['local_shell_config']['shell_kind'] == 'bash'

        _payload, error = plugin.validate_start_payload(
            {'local_shell_kind': 'zsh'},
            standterm.TERMINAL_ID_MAIN,
            '127.0.0.1',
            browser_authorized=False,
        )
        assert error['error_code'] == 'local_shell_invalid_kind'

        standterm.is_wsl = lambda: False
        payload, error = plugin.validate_start_payload(
            {},
            standterm.TERMINAL_ID_MAIN,
            '127.0.0.1',
            browser_authorized=False,
        )
        assert error is None
        assert payload['local_shell_config']['shell_command']

        _payload, error = plugin.validate_start_payload(
            {'local_shell_kind': 'cmd'},
            standterm.TERMINAL_ID_MAIN,
            '127.0.0.1',
            browser_authorized=False,
        )
        assert error['error_code'] == 'local_shell_kind_not_supported'
    finally:
        standterm.is_wsl = original_is_wsl


def test_terminal_policy_creates_authorized_dir_for_fresh_checkout():
    original_authorized_dir = standterm.AUTHORIZED_DIR
    original_authorized_browsers_path = standterm.AUTHORIZED_BROWSERS_PATH
    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            authorized_dir = Path(temp_dir) / 'authorized'
            standterm.AUTHORIZED_DIR = authorized_dir
            standterm.AUTHORIZED_BROWSERS_PATH = authorized_dir / 'browsers.json'
            assert not authorized_dir.exists()

            with standterm.app.test_request_context('/'):
                policy = standterm.build_terminal_policy(browser_authorized=False)

            assert authorized_dir.is_dir()
            assert stat.S_IMODE(authorized_dir.stat().st_mode) == 0o700
            assert policy['authorized_dir'] == str(authorized_dir)
            assert policy['authorized_dir_ready'] is True
            assert policy['localhost_access_url'] is None
    finally:
        standterm.AUTHORIZED_DIR = original_authorized_dir
        standterm.AUTHORIZED_BROWSERS_PATH = original_authorized_browsers_path


def test_wsl_client_ips_require_explicit_trust_for_local_resources():
    original_is_wsl = standterm.is_wsl
    original_get_wsl_host_addresses = standterm.get_wsl_host_addresses
    original_get_wsl_ip = standterm.get_wsl_ip
    original_standterm_env = standterm.os.environ.get('STANDTERM_TRUST_WSL_CLIENT_IPS')
    try:
        standterm.is_wsl = lambda: True
        standterm.get_wsl_host_addresses = lambda: {standterm.ipaddress.ip_address('172.20.0.1')}
        standterm.get_wsl_ip = lambda: '172.20.5.10'
        standterm.os.environ.pop('STANDTERM_TRUST_WSL_CLIENT_IPS', None)

        assert standterm.is_local_client_ip('127.0.0.1') is True
        assert standterm.is_local_client_ip('172.20.0.1') is False
        assert standterm.is_local_client_ip('172.20.5.20') is False
        assert standterm.is_local_shell_allowed_for_client('172.20.0.1', browser_authorized=False) is False
        assert standterm.is_uart_allowed_for_client('172.20.0.1', browser_authorized=False) is False
        assert standterm.is_local_shell_allowed_for_client('172.20.0.1', browser_authorized=True) is True
        assert standterm.is_uart_allowed_for_client('172.20.0.1', browser_authorized=True) is True

        standterm.os.environ['STANDTERM_TRUST_WSL_CLIENT_IPS'] = '1'
        assert standterm.is_local_client_ip('172.20.0.1') is True
        assert standterm.is_local_client_ip('172.20.5.20') is True
    finally:
        standterm.is_wsl = original_is_wsl
        standterm.get_wsl_host_addresses = original_get_wsl_host_addresses
        standterm.get_wsl_ip = original_get_wsl_ip
        if original_standterm_env is None:
            standterm.os.environ.pop('STANDTERM_TRUST_WSL_CLIENT_IPS', None)
        else:
            standterm.os.environ['STANDTERM_TRUST_WSL_CLIENT_IPS'] = original_standterm_env


def test_remote_ssh_requires_browser_authorization_or_explicit_remote_access():
    remote_ip = '172.20.0.1'
    data = {
        'connection_type': standterm.CONNECTION_TYPE_SSH,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'host': 'example.test',
        'port': 22,
        'username': 'operator',
        'profile_name': 'Build Server',
    }
    original_standterm_env = standterm.os.environ.get('STANDTERM_ALLOW_REMOTE_SSH')
    try:
        standterm.os.environ.pop('STANDTERM_ALLOW_REMOTE_SSH', None)
        policy = standterm.build_terminal_policy(browser_authorized=False, client_ip=remote_ip)
        ssh_option = next(
            option
            for option in policy['connection_options']
            if option['connection_type'] == standterm.CONNECTION_TYPE_SSH
        )
        assert ssh_option['allowed'] is False
        assert ssh_option['authorization_available'] is True
        assert standterm.CONNECTION_TYPE_SSH in policy['browser_authorization']['required_for']

        payload, error = standterm.validate_start_ssh_payload(
            data,
            remote_ip,
            browser_authorized=False,
        )
        assert payload is None
        assert error['error_code'] == 'ssh_remote_unauthorized'

        payload, error = standterm.validate_start_ssh_payload(
            data,
            remote_ip,
            browser_authorized=True,
        )
        assert error is None
        assert payload['connection_type'] == standterm.CONNECTION_TYPE_SSH
        assert payload['profile_name'] == 'Build Server'

        invalid_label_data = dict(data, profile_name='x' * 65)
        payload, error = standterm.validate_start_ssh_payload(
            invalid_label_data,
            remote_ip,
            browser_authorized=True,
        )
        assert payload is None
        assert error == 'SSH profile name must be 64 characters or fewer.'

        standterm.os.environ['STANDTERM_ALLOW_REMOTE_SSH'] = '1'
        payload, error = standterm.validate_start_ssh_payload(
            data,
            remote_ip,
            browser_authorized=False,
        )
        assert error is None
        assert payload['host'] == 'example.test'
    finally:
        if original_standterm_env is None:
            standterm.os.environ.pop('STANDTERM_ALLOW_REMOTE_SSH', None)
        else:
            standterm.os.environ['STANDTERM_ALLOW_REMOTE_SSH'] = original_standterm_env


def test_browser_ssh_key_payload_requires_local_or_authorized_https_transport():
    original_https_enabled = standterm.HTTPS_ENABLED
    data = {
        'connection_type': standterm.CONNECTION_TYPE_SSH,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'host': 'example.test',
        'port': 22,
        'username': 'operator',
        'password': '',
        'profile_name': 'Build Server',
        'profile_id': 'profile-123',
        'use_browser_key': True,
        'key_id': 'key-123',
        'browser_public_key': base64.b64encode(b'k' * 32).decode('ascii'),
    }
    try:
        standterm.HTTPS_ENABLED = False
        payload, error = standterm.validate_start_ssh_payload(
            data,
            '127.0.0.1',
            browser_authorized=False,
        )
        assert error is None
        assert payload['browser_key']['profile_id'] == 'profile-123'
        assert payload['browser_key']['key_id'] == 'key-123'
        assert payload['password'] == ''

        payload, error = standterm.validate_start_ssh_payload(
            data,
            '203.0.113.10',
            browser_authorized=True,
        )
        assert payload is None
        assert error['error_code'] == 'ssh_browser_key_insecure_transport'

        standterm.HTTPS_ENABLED = True
        payload, error = standterm.validate_start_ssh_payload(
            data,
            '203.0.113.10',
            browser_authorized=True,
        )
        assert error is None
        assert payload['browser_key']['fingerprint'] == hashlib.sha256(b'k' * 32).hexdigest()

        payload, error = standterm.validate_start_ssh_payload(
            dict(data, password='must-not-fallback'),
            '127.0.0.1',
            browser_authorized=False,
        )
        assert payload is None
        assert error == 'Password must be empty when browser key authentication is selected.'

        for invalid_public_key in (
            base64.b64encode(b'k' * 31).decode('ascii'),
            base64.b64encode(b'k' * 33).decode('ascii'),
            'not-base64',
        ):
            payload, error = standterm.validate_start_ssh_payload(
                dict(data, browser_public_key=invalid_public_key),
                '127.0.0.1',
                browser_authorized=False,
            )
            assert payload is None
            assert error in {
                'Browser SSH public key is invalid.',
                'Browser SSH public key must be 32 bytes.',
            }
    finally:
        standterm.HTTPS_ENABLED = original_https_enabled


def test_browser_ed25519_key_wraps_and_verifies_remote_signature():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    private_key = ed25519.Ed25519PrivateKey.generate()
    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    challenges = []
    signer = BrowserEd25519Key(
        standterm.get_paramiko(),
        public_key,
        lambda data, algorithm: challenges.append((data, algorithm)) or private_key.sign(data),
    )
    challenge = b'structured SSH authentication challenge'
    signature_message = signer.sign_ssh_data(challenge, 'ssh-ed25519')
    verifier = standterm.get_paramiko().Ed25519Key(data=signer.asbytes())

    assert challenges == [(challenge, 'ssh-ed25519')]
    assert verifier.verify_ssh_sig(
        challenge,
        standterm.get_paramiko().Message(signature_message.asbytes()),
    ) is True
    assert signer.get_name() == 'ssh-ed25519'
    assert signer.get_bits() == 256

    wrong_private_key = ed25519.Ed25519PrivateKey.generate()
    wrong_signer = BrowserEd25519Key(
        standterm.get_paramiko(),
        public_key,
        lambda data, _algorithm: wrong_private_key.sign(data),
    )
    try:
        wrong_signer.sign_ssh_data(challenge, 'ssh-ed25519')
        raise AssertionError('wrong browser key signature was accepted')
    except BrowserSSHKeyError as exc:
        assert 'verification failed' in str(exc)


def test_browser_ssh_sign_request_store_is_sid_bound_and_fail_closed():
    store = standterm.BrowserSSHSignRequestStore(timeout_seconds=0.05)
    browser_key = {
        'profile_id': 'profile-1',
        'key_id': 'key-1',
        'fingerprint': 'f' * 64,
    }
    request_payload, error = store.create(
        'session-1',
        'terminal-1',
        'sid-a',
        'browser-a',
        browser_key,
        b'challenge',
        'ssh-ed25519',
    )
    assert error is None
    second_payload, second_error = store.create(
        'session-1',
        'terminal-2',
        'sid-a',
        'browser-a',
        browser_key,
        b'challenge-2',
        'ssh-ed25519',
    )
    assert second_payload is None
    assert second_error == 'ssh_browser_key_sign_busy'

    response = {
        'request_id': request_payload['request_id'],
        'terminal_id': request_payload['terminal_id'],
        'profile_id': request_payload['profile_id'],
        'key_id': request_payload['key_id'],
        'challenge_sha256': request_payload['challenge_sha256'],
        'status': 'ok',
        'signature': base64.b64encode(b's' * 64).decode('ascii'),
    }
    assert store.resolve('session-1', 'sid-b', response) == 'ssh_browser_key_sign_stale'
    assert store.resolve('session-1', 'sid-a', dict(response, key_id='key-2')) == 'ssh_browser_key_sign_stale'
    assert store.resolve('session-1', 'sid-a', response) is None
    assert store.resolve('session-1', 'sid-a', response) == 'ssh_browser_key_sign_stale'
    signature, wait_error, error_message = store.wait(request_payload)
    assert wait_error is None
    assert error_message is None
    assert signature == b's' * 64

    timeout_payload, error = store.create(
        'session-1',
        'terminal-1',
        'sid-a',
        'browser-a',
        browser_key,
        b'timeout',
        'ssh-ed25519',
    )
    assert error is None
    signature, wait_error, error_message = store.wait(timeout_payload)
    assert signature is None
    assert wait_error == 'ssh_browser_key_sign_timeout'
    assert error_message is None

    cancelled_payload, error = store.create(
        'session-1',
        'terminal-1',
        'sid-a',
        'browser-a',
        browser_key,
        b'cancelled',
        'ssh-ed25519',
    )
    assert error is None
    store.discard('session-1', sid='sid-a')
    signature, wait_error, error_message = store.wait(cancelled_payload)
    assert signature is None
    assert wait_error == 'ssh_browser_key_sign_stale'
    assert error_message is None

    failed_payload, error = store.create(
        'session-1',
        'terminal-1',
        'sid-a',
        'browser-a',
        browser_key,
        b'failed',
        'ssh-ed25519',
    )
    assert error is None
    failed_response = {
        'request_id': failed_payload['request_id'],
        'terminal_id': failed_payload['terminal_id'],
        'profile_id': failed_payload['profile_id'],
        'key_id': failed_payload['key_id'],
        'challenge_sha256': failed_payload['challenge_sha256'],
        'status': 'failed',
        'message': '  SSH signing\nkey\x00 unavailable  ',
    }
    assert store.resolve('session-1', 'sid-a', failed_response) == 'ssh_browser_key_sign_failed'
    signature, wait_error, error_message = store.wait(failed_payload)
    assert signature is None
    assert wait_error == 'ssh_browser_key_sign_failed'
    assert error_message == 'SSH signing key unavailable'


def test_browser_ssh_sign_request_store_uses_monotonic_deadlines():
    clock = {'wall': 1000.0, 'monotonic': 50.0}
    store = standterm.BrowserSSHSignRequestStore(
        timeout_seconds=15,
        wall_time_func=lambda: clock['wall'],
        monotonic_func=lambda: clock['monotonic'],
    )
    browser_key = {
        'profile_id': 'profile-1',
        'key_id': 'key-1',
        'fingerprint': 'f' * 64,
    }
    request_payload, error = store.create(
        'session-1',
        'terminal-1',
        'sid-a',
        'browser-a',
        browser_key,
        b'challenge',
        'ssh-ed25519',
    )
    assert error is None
    assert request_payload['timeout_seconds'] == 15
    assert request_payload['expires_at'] == 1015.0

    clock['wall'] = 2000.0
    clock['monotonic'] = 51.0
    response = {
        'request_id': request_payload['request_id'],
        'terminal_id': request_payload['terminal_id'],
        'profile_id': request_payload['profile_id'],
        'key_id': request_payload['key_id'],
        'challenge_sha256': request_payload['challenge_sha256'],
        'status': 'ok',
        'signature': base64.b64encode(b's' * 64).decode('ascii'),
    }
    assert store.resolve('session-1', 'sid-a', response) is None
    signature, wait_error, error_message = store.wait(request_payload)
    assert signature == b's' * 64
    assert wait_error is None
    assert error_message is None


def make_sftp_test_bridge(session_token, terminal_id=standterm.TERMINAL_ID_MAIN):
    bridge = object.__new__(standterm.SSHBridge)
    standterm.TerminalBridge.__init__(bridge, session_token, terminal_id)
    bridge.network_origin = 'core'
    bridge._sftp_endpoint = {
        'user': 'tester',
        'host': 'host.example',
        'port': 22,
        'route': 'direct',
    }
    bridge.auth_method = None
    bridge._sftp_lock = threading.Lock()
    bridge._sftp_file_refs_lock = threading.Lock()
    bridge._sftp_file_refs = {}
    bridge.channel = None
    bridge.ssh = None
    bridge.close = lambda: None
    return bridge


def test_ssh_target_metadata_is_structured_and_access_scoped():
    session = 'target-metadata-test'
    bridge = make_sftp_test_bridge(session)
    bridge._sftp_endpoint.update(password='not-public', route='not-an-endpoint')
    expected = {'host': 'host.example', 'port': 22, 'username': 'tester'}
    assert bridge.metadata()['ssh_target'] == expected
    standterm.bridges[session] = {bridge.terminal_id: bridge}
    try:
        with patch.object(standterm, 'is_terminal_bridge_allowed_for_sid', return_value=True):
            assert standterm.build_terminal_list(session, sid='allowed')[0]['ssh_target'] == expected
        with patch.object(standterm, 'is_terminal_bridge_allowed_for_sid', return_value=False):
            assert standterm.build_terminal_list(session, sid='denied') == []
    finally:
        standterm.bridges.pop(session)


def make_local_file_test_bridge(session_token, terminal_id):
    return standterm.LocalShellBridge(
        session_token,
        terminal_id,
        shell_config={
            'shell_display': 'test-shell',
            'shell_command': ['sh'],
            'terminal_kind': 'local',
            'terminal_label': 'Local Shell',
        },
        ssh_term='xterm-256color',
        get_default_local_shell_config=lambda: (None, None),
    )


def test_external_agent_file_copy_requires_approval_and_streams_between_ssh_bridges():
    client = make_client()
    session_token = current_session_token()
    sid = current_sid_for_session(session_token)
    source_terminal_id = standterm.TERMINAL_ID_MAIN
    destination_terminal_id = 'term-2'
    source_bridge = make_sftp_test_bridge(session_token, source_terminal_id)
    destination_bridge = make_sftp_test_bridge(session_token, destination_terminal_id)
    destination_bridge._sftp_endpoint = {
        'user': 'receiver',
        'host': 'destination.example',
        'port': 2222,
        'route': 'direct',
    }
    source_bridge.attach(sid)
    destination_bridge.attach(sid)
    standterm.set_bridge(session_token, source_terminal_id, source_bridge)
    standterm.set_bridge(session_token, destination_terminal_id, destination_bridge)

    for terminal_id in (source_terminal_id, destination_terminal_id):
        client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': terminal_id})
        client.emit(standterm.AGENT_EVENT_MODE_SET, {
            'terminal_id': terminal_id,
            'mode': 'direct',
        })
    source_token, _source_record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        source_terminal_id,
        sid,
    )
    assert error_code is None
    destination_token, _destination_record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        destination_terminal_id,
        sid,
    )
    assert error_code is None

    source_snapshot = {
        'directory': '/srv/input',
        'filename': 'payload.bin',
        'path': '/srv/input/payload.bin',
        'size': 9,
        'mtime': 25,
        'endpoint': source_bridge.sftp_endpoint(),
    }
    destination_plan = {
        'status': 'ready',
        'directory': '/srv/output',
        'filename': 'payload (1).bin',
        'destination_path': '/srv/output/payload (1).bin',
        'replace': False,
        'existing_size': None,
        'existing_mtime': None,
        'endpoint': destination_bridge.sftp_endpoint(),
    }
    source_bridge.prepare_sftp_file = lambda directory, filename: (
        dict(source_snapshot)
        if (directory, filename) in {('/srv/input/..', 'payload.bin'), ('/srv/input', 'payload.bin')}
        else (_ for _ in ()).throw(AssertionError((directory, filename)))
    )
    source_bridge.download_sftp_chunks = lambda snapshot: iter([b'pay', b'load', b'!!'])
    destination_bridge.prepare_sftp_upload = lambda directory, filename, conflict_mode='ask': (
        dict(destination_plan)
        if (directory, filename, conflict_mode) == ('/srv/output', 'payload.bin', 'keep_both')
        else (_ for _ in ()).throw(AssertionError((directory, filename, conflict_mode)))
    )
    uploaded = []
    copy_started = threading.Event()
    copy_gate = threading.Event()

    def upload_stream(stream, upload, expected_size, before_read_callback=None,
                      progress_callback=None, pre_commit_callback=None,
                      report_publish_outcome_unknown=False):
        assert report_publish_outcome_unknown is True
        copy_started.set()
        assert copy_gate.wait(2), 'file copy test gate was not released'
        data = bytearray()
        while len(data) < expected_size:
            if before_read_callback:
                before_read_callback(len(data), expected_size)
            chunk = stream.read(min(3, expected_size - len(data)))
            assert chunk
            data.extend(chunk)
            if progress_callback:
                progress_callback(len(data), expected_size)
        if pre_commit_callback:
            pre_commit_callback(len(data), expected_size)
        uploaded.append(bytes(data))
        return {
            'destination_path': upload['destination_path'],
            'filename': upload['filename'],
            'bytes_written': len(data),
        }

    destination_bridge.upload_sftp_stream = upload_stream
    pending = standterm.process_external_agent_command({
        'op': 'file-copy',
        'token': source_token,
        'terminal_id': source_terminal_id,
        'source_path': '/srv/input/../payload.bin',
        'destination_token': destination_token,
        'destination_terminal_id': destination_terminal_id,
        'destination_path': '/srv/output/payload.bin',
        'conflict_mode': 'keep_both',
    })
    assert pending['status'] == standterm.AGENT_STATUS_PENDING_APPROVAL
    assert pending['requires_approval'] is True
    assert 'source_path' not in pending
    assert uploaded == []

    action = last_payload(client, standterm.AGENT_EVENT_ACTION_REQUEST)
    assert action['action_type'] == standterm.AGENT_ACTION_FILE_COPY
    assert action['source_path'] == '/srv/input/payload.bin'
    assert action['destination_path'] == '/srv/output/payload (1).bin'
    assert action['source_size'] == 9
    assert action['bytes_copied'] == 0
    assert action['total_bytes'] == 9
    assert action['action_revision'] == 0
    assert action['conflict_mode'] == 'keep_both'
    action_internal = standterm.get_agent_state(
        session_token,
        source_terminal_id,
        sid,
    ).pending_actions[action['action_id']]
    client.emit(standterm.AGENT_EVENT_ACTION_APPROVE, {
        'terminal_id': source_terminal_id,
        'action_id': action['action_id'],
        'proposal_id': action['proposal_id'],
        'session_id': action['session_id'],
        'viewer_id': action['viewer_id'],
        'agent_binding_id': action['agent_binding_id'],
        'mode_version': action['mode_version'],
        'privacy_version': action['privacy_version'],
    })
    assert copy_started.wait(1), 'background file copy did not start'
    assert action_internal['status'] == standterm.AGENT_STATUS_RUNNING
    client.emit(standterm.AGENT_EVENT_ACTION_APPROVE, {
        'terminal_id': source_terminal_id,
        'action_id': action['action_id'],
        'proposal_id': action['proposal_id'],
    })
    duplicate_result = last_payload(client, standterm.AGENT_EVENT_ACTION_RESULT)
    assert duplicate_result['status'] == standterm.AGENT_STATUS_RUNNING
    assert 'error_code' not in duplicate_result
    copy_gate.set()
    wait_until(
        lambda: action_internal['status'] == standterm.AGENT_STATUS_COMPLETED,
        'background file copy did not complete',
    )
    assert uploaded == [b'payload!!']
    action_results = received_events(client, standterm.AGENT_EVENT_ACTION_RESULT)
    result_payloads = [event['args'][0] for event in action_results]
    assert any(payload['status'] == standterm.AGENT_STATUS_RUNNING for payload in result_payloads)
    assert any(
        payload['status'] == standterm.AGENT_STATUS_RUNNING
        and payload['bytes_copied'] == 9
        and payload['total_bytes'] == 9
        for payload in result_payloads
    )
    assert any(payload['status'] == standterm.AGENT_STATUS_COMMITTING for payload in result_payloads)
    assert result_payloads[-1]['status'] == standterm.AGENT_STATUS_COMPLETED

    completed = standterm.process_external_agent_command({
        'op': 'action-status',
        'token': source_token,
        'terminal_id': source_terminal_id,
        'action_id': action['action_id'],
    })
    assert completed['status'] == standterm.AGENT_STATUS_COMPLETED
    assert completed['bytes_copied'] == 9
    assert completed['total_bytes'] == 9
    assert completed['action_revision'] > action['action_revision']
    assert completed['result']['bytes_copied'] == 9
    assert completed['result']['source_preserved'] is True
    assert completed['result']['destination_path'] == '/srv/output/payload (1).bin'

    stop_started = threading.Event()
    stop_gate = threading.Event()
    stop_finished = threading.Event()

    def stopped_upload(stream, _upload, expected_size, before_read_callback=None,
                       progress_callback=None, pre_commit_callback=None,
                       report_publish_outcome_unknown=False):
        assert report_publish_outcome_unknown is True
        stop_started.set()
        assert stop_gate.wait(2), 'stopped file copy gate was not released'
        try:
            before_read_callback(0, expected_size)
        finally:
            stop_finished.set()
        raise AssertionError('operator stop should prevent the next file read')

    destination_bridge.upload_sftp_stream = stopped_upload
    stopped_pending = standterm.process_external_agent_command({
        'op': 'file-copy',
        'token': source_token,
        'terminal_id': source_terminal_id,
        'source_path': '/srv/input/../payload.bin',
        'destination_token': destination_token,
        'destination_terminal_id': destination_terminal_id,
        'destination_path': '/srv/output/payload.bin',
        'conflict_mode': 'keep_both',
    })
    stopped_action = last_payload(client, standterm.AGENT_EVENT_ACTION_REQUEST)
    client.emit(standterm.AGENT_EVENT_ACTION_APPROVE, {
        'terminal_id': source_terminal_id,
        'action_id': stopped_action['action_id'],
        'proposal_id': stopped_action['proposal_id'],
    })
    assert stopped_pending['status'] == standterm.AGENT_STATUS_PENDING_APPROVAL
    assert stop_started.wait(1), 'file copy did not start before operator stop'
    client.emit(standterm.AGENT_EVENT_ACTION_CANCEL, {
        'terminal_id': source_terminal_id,
        'action_id': stopped_action['action_id'],
        'proposal_id': stopped_action['proposal_id'],
    })
    stopped_result = last_payload(client, standterm.AGENT_EVENT_ACTION_RESULT)
    assert stopped_result['status'] == standterm.AGENT_STATUS_FAILED
    assert stopped_result['error_code'] == standterm.AGENT_ERROR_FILE_COPY_CANCELLED
    stop_gate.set()
    assert stop_finished.wait(1), 'stopped file copy worker did not exit'
    stopped = standterm.process_external_agent_command({
        'op': 'action-status',
        'token': source_token,
        'terminal_id': source_terminal_id,
        'action_id': stopped_action['action_id'],
    })
    assert stopped['status'] == standterm.AGENT_STATUS_FAILED
    assert stopped['error_code'] == standterm.AGENT_ERROR_FILE_COPY_CANCELLED

    destination_bridge.upload_sftp_stream = upload_stream
    rejected_pending = standterm.process_external_agent_command({
        'op': 'file-copy',
        'token': source_token,
        'terminal_id': source_terminal_id,
        'source_path': '/srv/input/../payload.bin',
        'destination_token': destination_token,
        'destination_terminal_id': destination_terminal_id,
        'destination_path': '/srv/output/payload.bin',
        'conflict_mode': 'keep_both',
    })
    rejected_action = last_payload(client, standterm.AGENT_EVENT_ACTION_REQUEST)
    client.emit(standterm.AGENT_EVENT_ACTION_REJECT, {
        'terminal_id': source_terminal_id,
        'action_id': rejected_action['action_id'],
        'proposal_id': rejected_action['proposal_id'],
    })
    rejected = standterm.process_external_agent_command({
        'op': 'action-status',
        'token': source_token,
        'terminal_id': source_terminal_id,
        'action_id': rejected_action['action_id'],
    })
    assert rejected_pending['status'] == standterm.AGENT_STATUS_PENDING_APPROVAL
    assert rejected['status'] == standterm.AGENT_STATUS_REJECTED
    for private_key in (
        'source_path',
        'destination_path',
        'source_size',
        'source_endpoint',
        'destination_endpoint',
        'destination_exists',
    ):
        assert private_key not in rejected

    acquired_worker_slots = 0
    try:
        for _index in range(standterm.AGENT_FILE_COPY_MAX_BACKGROUND_WORKERS):
            assert standterm.agent_file_copy_worker_slots.acquire(blocking=False)
            acquired_worker_slots += 1
        busy_pending = standterm.process_external_agent_command({
            'op': 'file-copy',
            'token': source_token,
            'terminal_id': source_terminal_id,
            'source_path': '/srv/input/../payload.bin',
            'destination_token': destination_token,
            'destination_terminal_id': destination_terminal_id,
            'destination_path': '/srv/output/payload.bin',
            'conflict_mode': 'keep_both',
        })
        busy_action = last_payload(client, standterm.AGENT_EVENT_ACTION_REQUEST)
        client.emit(standterm.AGENT_EVENT_ACTION_APPROVE, {
            'terminal_id': source_terminal_id,
            'action_id': busy_action['action_id'],
            'proposal_id': busy_action['proposal_id'],
        })
        busy = standterm.process_external_agent_command({
            'op': 'action-status',
            'token': source_token,
            'terminal_id': source_terminal_id,
            'action_id': busy_action['action_id'],
        })
        assert busy_pending['status'] == standterm.AGENT_STATUS_PENDING_APPROVAL
        assert busy['status'] == standterm.AGENT_STATUS_FAILED
        assert busy['error_code'] == standterm.AGENT_ERROR_FILE_COPY_BUSY
    finally:
        for _index in range(acquired_worker_slots):
            standterm.agent_file_copy_worker_slots.release()

    revoked_pending = standterm.process_external_agent_command({
        'op': 'file-copy',
        'token': source_token,
        'terminal_id': source_terminal_id,
        'source_path': '/srv/input/../payload.bin',
        'destination_token': destination_token,
        'destination_terminal_id': destination_terminal_id,
        'destination_path': '/srv/output/payload.bin',
        'conflict_mode': 'keep_both',
    })
    revoked_action = last_payload(client, standterm.AGENT_EVENT_ACTION_REQUEST)
    revoked_internal = standterm.get_agent_state(
        session_token,
        source_terminal_id,
        sid,
    ).pending_actions[revoked_action['action_id']]
    revoked_result = standterm.process_external_agent_command({
        'op': 'revoke',
        'token': destination_token,
        'terminal_id': destination_terminal_id,
    })
    assert revoked_pending['status'] == standterm.AGENT_STATUS_PENDING_APPROVAL
    assert revoked_result['revoked'] is True
    assert revoked_internal['status'] == standterm.AGENT_STATUS_FAILED
    assert revoked_internal['error_code'] == standterm.AGENT_ERROR_EXTERNAL_AGENT_REVOKED
    destination_token, _destination_record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        destination_terminal_id,
        sid,
    )
    assert error_code is None

    revoked_running_reads = []

    def revoked_running_chunks(_snapshot):
        for chunk in (b'pay', b'load', b'!!'):
            revoked_running_reads.append(chunk)
            yield chunk

    source_bridge.download_sftp_chunks = revoked_running_chunks

    def revoke_during_upload(stream, _upload, expected_size, before_read_callback=None,
                             progress_callback=None, pre_commit_callback=None,
                             report_publish_outcome_unknown=False):
        assert report_publish_outcome_unknown is True
        before_read_callback(0, expected_size)
        chunk = stream.read(3)
        assert chunk == b'pay'
        progress_callback(len(chunk), expected_size)
        revoke_result = standterm.process_external_agent_command({
            'op': 'revoke',
            'token': destination_token,
            'terminal_id': destination_terminal_id,
        })
        assert revoke_result['revoked'] is True
        before_read_callback(len(chunk), expected_size)
        raise AssertionError('explicit revoke should stop the running copy before commit')

    destination_bridge.upload_sftp_stream = revoke_during_upload
    revoked_running_pending = standterm.process_external_agent_command({
        'op': 'file-copy',
        'token': source_token,
        'terminal_id': source_terminal_id,
        'source_path': '/srv/input/../payload.bin',
        'destination_token': destination_token,
        'destination_terminal_id': destination_terminal_id,
        'destination_path': '/srv/output/payload.bin',
        'conflict_mode': 'keep_both',
    })
    revoked_running_action = last_payload(client, standterm.AGENT_EVENT_ACTION_REQUEST)
    assert revoked_running_pending['status'] == standterm.AGENT_STATUS_PENDING_APPROVAL
    client.emit(standterm.AGENT_EVENT_ACTION_APPROVE, {
        'terminal_id': source_terminal_id,
        'action_id': revoked_running_action['action_id'],
        'proposal_id': revoked_running_action['proposal_id'],
    })
    revoked_running_internal = standterm.get_agent_state(
        session_token,
        source_terminal_id,
        sid,
    ).pending_actions[revoked_running_action['action_id']]
    wait_until(
        lambda: revoked_running_internal['status'] == standterm.AGENT_STATUS_FAILED,
        'revoked background file copy did not fail',
    )
    revoked_running = standterm.process_external_agent_command({
        'op': 'action-status',
        'token': source_token,
        'terminal_id': source_terminal_id,
        'action_id': revoked_running_action['action_id'],
    })
    assert revoked_running['status'] == standterm.AGENT_STATUS_FAILED
    assert revoked_running['error_code'] == standterm.AGENT_ERROR_EXTERNAL_AGENT_REVOKED
    assert revoked_running_reads == [b'pay']

    destination_token, _destination_record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        destination_terminal_id,
        sid,
    )
    assert error_code is None

    read_events = []

    def cancelled_chunks(_snapshot):
        for chunk in (b'pay', b'load', b'!!'):
            read_events.append(chunk)
            yield chunk

    source_bridge.download_sftp_chunks = cancelled_chunks

    def cancel_during_upload(stream, _upload, expected_size, before_read_callback=None,
                             progress_callback=None, pre_commit_callback=None,
                             report_publish_outcome_unknown=False):
        assert report_publish_outcome_unknown is True
        before_read_callback(0, expected_size)
        chunk = stream.read(3)
        assert chunk == b'pay'
        progress_callback(len(chunk), expected_size)
        destination_state = standterm.get_agent_state(
            session_token,
            destination_terminal_id,
            sid,
        )
        destination_state.mode = standterm.AGENT_MODE_OBSERVE
        destination_state.mode_version += 1
        before_read_callback(len(chunk), expected_size)
        raise AssertionError('authorization loss should stop before commit')

    destination_bridge.upload_sftp_stream = cancel_during_upload
    cancelled_pending = standterm.process_external_agent_command({
        'op': 'file-copy',
        'token': source_token,
        'terminal_id': source_terminal_id,
        'source_path': '/srv/input/../payload.bin',
        'destination_token': destination_token,
        'destination_terminal_id': destination_terminal_id,
        'destination_path': '/srv/output/payload.bin',
        'conflict_mode': 'keep_both',
    })
    cancelled_action = last_payload(client, standterm.AGENT_EVENT_ACTION_REQUEST)
    assert cancelled_pending['status'] == standterm.AGENT_STATUS_PENDING_APPROVAL
    client.emit(standterm.AGENT_EVENT_ACTION_APPROVE, {
        'terminal_id': source_terminal_id,
        'action_id': cancelled_action['action_id'],
        'proposal_id': cancelled_action['proposal_id'],
    })
    cancelled_internal = standterm.get_agent_state(
        session_token,
        source_terminal_id,
        sid,
    ).pending_actions[cancelled_action['action_id']]
    wait_until(
        lambda: cancelled_internal['status'] == standterm.AGENT_STATUS_FAILED,
        'cancelled background file copy did not fail',
    )
    cancelled = standterm.process_external_agent_command({
        'op': 'action-status',
        'token': source_token,
        'terminal_id': source_terminal_id,
        'action_id': cancelled_action['action_id'],
    })
    assert cancelled['status'] == standterm.AGENT_STATUS_FAILED
    assert cancelled['error_code'] == standterm.AGENT_ERROR_MODE_NOT_WRITABLE
    assert read_events == [b'pay']

    destination_state = standterm.get_agent_state(session_token, destination_terminal_id, sid)
    destination_state.mode = standterm.AGENT_MODE_DIRECT_ACTIVE
    destination_state.mode_version += 1
    source_bridge.download_sftp_chunks = lambda _snapshot: iter([b'pay', b'load', b'!!'])

    def publish_outcome_unknown(stream, _upload, expected_size, before_read_callback=None,
                                progress_callback=None, pre_commit_callback=None,
                                report_publish_outcome_unknown=False):
        assert report_publish_outcome_unknown is True
        transferred = 0
        while transferred < expected_size:
            before_read_callback(transferred, expected_size)
            chunk = stream.read(min(3, expected_size - transferred))
            transferred += len(chunk)
            progress_callback(transferred, expected_size)
        pre_commit_callback(transferred, expected_size)
        raise standterm.SFTPTransferError(
            standterm.AGENT_ERROR_FILE_COPY_PUBLISH_OUTCOME_UNKNOWN,
            'publish outcome unknown',
        )

    destination_bridge.upload_sftp_stream = publish_outcome_unknown
    unknown_pending = standterm.process_external_agent_command({
        'op': 'file-copy',
        'token': source_token,
        'terminal_id': source_terminal_id,
        'source_path': '/srv/input/../payload.bin',
        'destination_token': destination_token,
        'destination_terminal_id': destination_terminal_id,
        'destination_path': '/srv/output/payload.bin',
        'conflict_mode': 'keep_both',
    })
    unknown_action = last_payload(client, standterm.AGENT_EVENT_ACTION_REQUEST)
    assert unknown_pending['status'] == standterm.AGENT_STATUS_PENDING_APPROVAL
    client.emit(standterm.AGENT_EVENT_ACTION_APPROVE, {
        'terminal_id': source_terminal_id,
        'action_id': unknown_action['action_id'],
        'proposal_id': unknown_action['proposal_id'],
    })
    unknown_internal = standterm.get_agent_state(
        session_token,
        source_terminal_id,
        sid,
    ).pending_actions[unknown_action['action_id']]
    wait_until(
        lambda: unknown_internal['status'] == standterm.AGENT_STATUS_FAILED,
        'ambiguous background file copy did not fail',
    )
    unknown = standterm.process_external_agent_command({
        'op': 'action-status',
        'token': source_token,
        'terminal_id': source_terminal_id,
        'action_id': unknown_action['action_id'],
    })
    assert unknown['status'] == standterm.AGENT_STATUS_FAILED
    assert unknown['error_code'] == standterm.AGENT_ERROR_FILE_COPY_PUBLISH_OUTCOME_UNKNOWN

    def commit_then_detach(stream, upload, expected_size, before_read_callback=None,
                           progress_callback=None, pre_commit_callback=None,
                           report_publish_outcome_unknown=False):
        assert report_publish_outcome_unknown is True
        data = bytearray()
        while len(data) < expected_size:
            before_read_callback(len(data), expected_size)
            chunk = stream.read(min(3, expected_size - len(data)))
            data.extend(chunk)
            progress_callback(len(data), expected_size)
        pre_commit_callback(len(data), expected_size)
        standterm.invalidate_agent_states(
            session_token,
            terminal_id=source_terminal_id,
            sid=sid,
        )
        return {
            'destination_path': upload['destination_path'],
            'filename': upload['filename'],
            'bytes_written': len(data),
        }

    destination_bridge.upload_sftp_stream = commit_then_detach
    detached_pending = standterm.process_external_agent_command({
        'op': 'file-copy',
        'token': source_token,
        'terminal_id': source_terminal_id,
        'source_path': '/srv/input/../payload.bin',
        'destination_token': destination_token,
        'destination_terminal_id': destination_terminal_id,
        'destination_path': '/srv/output/payload.bin',
        'conflict_mode': 'keep_both',
    })
    detached_action = last_payload(client, standterm.AGENT_EVENT_ACTION_REQUEST)
    detached_internal = standterm.get_agent_state(
        session_token,
        source_terminal_id,
        sid,
    ).pending_actions[detached_action['action_id']]
    assert detached_pending['status'] == standterm.AGENT_STATUS_PENDING_APPROVAL
    client.emit(standterm.AGENT_EVENT_ACTION_APPROVE, {
        'terminal_id': source_terminal_id,
        'action_id': detached_action['action_id'],
        'proposal_id': detached_action['proposal_id'],
    })
    wait_until(
        lambda: detached_internal['status'] == standterm.AGENT_STATUS_COMPLETED,
        'detached background file copy did not complete after commit',
    )
    assert detached_internal['status'] == standterm.AGENT_STATUS_COMPLETED
    assert detached_internal['result']['bytes_copied'] == 9

    other_token, _other_record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        source_terminal_id,
        sid,
    )
    assert error_code == standterm.AGENT_ERROR_NOT_ATTACHED
    assert other_token is None
    client.disconnect()


def test_agent_action_slot_does_not_evict_committing_file_copy():
    state = SimpleNamespace(pending_actions={})
    state.pending_actions['committing'] = {
        'action_id': 'committing',
        'status': standterm.AGENT_STATUS_COMMITTING,
        'created_at': 0,
    }
    for index in range(standterm.AGENT_ACTION_MAX_RECORDS - 1):
        action_id = f'completed-{index}'
        state.pending_actions[action_id] = {
            'action_id': action_id,
            'status': standterm.AGENT_STATUS_COMPLETED,
            'created_at': index + 1,
        }
    assert standterm.reserve_agent_action_slot(state) is True
    assert 'committing' in state.pending_actions
    assert len(state.pending_actions) == standterm.AGENT_ACTION_MAX_RECORDS - 1


def test_agent_file_copy_transition_machine_preserves_terminal_outcomes():
    action = {
        'action_type': standterm.AGENT_ACTION_FILE_COPY,
        'status': standterm.AGENT_STATUS_PENDING_APPROVAL,
        'approval_granted': False,
    }
    assert standterm.transition_agent_file_copy_action(
        None,
        action,
        standterm.AGENT_FILE_COPY_EVENT_BROWSER_APPROVE,
    ) is True
    assert action['status'] == standterm.AGENT_STATUS_APPROVED
    assert action['approval_granted'] is False
    assert standterm.transition_agent_file_copy_action(
        None,
        action,
        standterm.AGENT_FILE_COPY_EVENT_BEGIN_COMMIT,
    ) is False
    assert standterm.transition_agent_file_copy_action(
        None,
        action,
        standterm.AGENT_FILE_COPY_EVENT_START,
    ) is True
    assert action['status'] == standterm.AGENT_STATUS_RUNNING
    assert action['approval_granted'] is True
    assert standterm.transition_agent_file_copy_action(
        None,
        action,
        standterm.AGENT_FILE_COPY_EVENT_BEGIN_COMMIT,
    ) is True
    assert action['status'] == standterm.AGENT_STATUS_COMMITTING
    assert standterm.transition_agent_file_copy_action(
        None,
        action,
        standterm.AGENT_FILE_COPY_EVENT_CANCEL,
        error_code=standterm.AGENT_ERROR_EXTERNAL_AGENT_REVOKED,
    ) is False
    assert standterm.transition_agent_file_copy_action(
        None,
        action,
        standterm.AGENT_FILE_COPY_EVENT_PUBLISH_UNKNOWN,
        error_code='ignored_error',
    ) is True
    assert action['status'] == standterm.AGENT_STATUS_FAILED
    assert action['error_code'] == standterm.AGENT_ERROR_FILE_COPY_PUBLISH_OUTCOME_UNKNOWN
    assert standterm.transition_agent_file_copy_action(
        None,
        action,
        standterm.AGENT_FILE_COPY_EVENT_PUBLISH_CONFIRMED,
        result={'bytes_copied': 1},
    ) is False
    assert action['error_code'] == standterm.AGENT_ERROR_FILE_COPY_PUBLISH_OUTCOME_UNKNOWN

    cancelled = {
        'action_type': standterm.AGENT_ACTION_FILE_COPY,
        'status': standterm.AGENT_STATUS_RUNNING,
        'approval_granted': True,
    }
    assert standterm.transition_agent_file_copy_action(
        None,
        cancelled,
        standterm.AGENT_FILE_COPY_EVENT_CANCEL,
        error_code=standterm.AGENT_ERROR_PAUSED,
    ) is True
    assert standterm.transition_agent_file_copy_action(
        None,
        cancelled,
        standterm.AGENT_FILE_COPY_EVENT_EXECUTION_FAILED,
        error_code='file_copy_failed',
    ) is False
    assert cancelled['error_code'] == standterm.AGENT_ERROR_PAUSED

    completed = {
        'action_type': standterm.AGENT_ACTION_FILE_COPY,
        'status': standterm.AGENT_STATUS_COMMITTING,
        'approval_granted': True,
    }
    result = {'bytes_copied': 8}
    assert standterm.transition_agent_file_copy_action(
        None,
        completed,
        standterm.AGENT_FILE_COPY_EVENT_PUBLISH_CONFIRMED,
        result=result,
    ) is True
    assert completed['status'] == standterm.AGENT_STATUS_COMPLETED
    assert completed['result'] == result


def test_external_agent_sftp_copy_revalidates_destination_before_approval():
    client = make_client()
    session_token = current_session_token()
    sid = current_sid_for_session(session_token)
    source_bridge = make_sftp_test_bridge(session_token, standterm.TERMINAL_ID_MAIN)
    destination_bridge = make_sftp_test_bridge(session_token, 'term-2')
    source_bridge.attach(sid)
    destination_bridge.attach(sid)
    standterm.set_bridge(session_token, standterm.TERMINAL_ID_MAIN, source_bridge)
    standterm.set_bridge(session_token, 'term-2', destination_bridge)
    for terminal_id in (standterm.TERMINAL_ID_MAIN, 'term-2'):
        client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': terminal_id})
        client.emit(standterm.AGENT_EVENT_MODE_SET, {
            'terminal_id': terminal_id,
            'mode': 'approval',
        })
    source_token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert error_code is None
    destination_token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        'term-2',
        sid,
    )
    assert error_code is None
    source_bridge.prepare_sftp_file = lambda directory, filename: {
        'directory': '/source',
        'filename': 'file.txt',
        'path': '/source/file.txt',
        'size': 4,
        'mtime': 1,
        'endpoint': source_bridge.sftp_endpoint(),
    }
    destination_bridge.prepare_sftp_upload = lambda directory, filename, conflict_mode='ask': {
        'status': 'ready',
        'directory': '/destination',
        'filename': 'file.txt',
        'destination_path': '/destination/file.txt',
        'replace': False,
        'existing_size': None,
        'existing_mtime': None,
        'endpoint': destination_bridge.sftp_endpoint(),
    }
    destination_bridge.upload_sftp_stream = lambda *_args, **_kwargs: (
        (_ for _ in ()).throw(AssertionError('copy should not start'))
    )
    pending = standterm.process_external_agent_command({
        'op': 'file-copy',
        'token': source_token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'source_path': '/source/file.txt',
        'destination_token': destination_token,
        'destination_terminal_id': 'term-2',
        'destination_path': '/destination/file.txt',
    })
    action = last_payload(client, standterm.AGENT_EVENT_ACTION_REQUEST)
    assert pending['status'] == standterm.AGENT_STATUS_PENDING_APPROVAL

    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': 'term-2',
        'mode': 'observe',
    })
    client.emit(standterm.AGENT_EVENT_ACTION_APPROVE, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'action_id': action['action_id'],
        'proposal_id': action['proposal_id'],
    })
    failed = standterm.process_external_agent_command({
        'op': 'action-status',
        'token': source_token,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'action_id': action['action_id'],
    })
    assert failed['status'] == standterm.AGENT_STATUS_FAILED
    assert failed['error_code'] == standterm.AGENT_ERROR_MODE_NOT_WRITABLE
    for private_key in (
        'source_path',
        'destination_path',
        'source_size',
        'source_endpoint',
        'destination_endpoint',
        'destination_exists',
    ):
        assert private_key not in failed
    client.disconnect()


def test_external_agent_file_copy_supports_local_shell_endpoints():
    client = make_client()
    session_token = current_session_token()
    sid = current_sid_for_session(session_token)
    source_terminal_id = 'local-source'
    destination_terminal_id = 'local-destination'
    source_bridge = make_local_file_test_bridge(session_token, source_terminal_id)
    destination_bridge = make_local_file_test_bridge(session_token, destination_terminal_id)
    source_bridge.attach(sid)
    destination_bridge.attach(sid)
    standterm.set_bridge(session_token, source_terminal_id, source_bridge)
    standterm.set_bridge(session_token, destination_terminal_id, destination_bridge)
    for terminal_id in (source_terminal_id, destination_terminal_id):
        client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': terminal_id})
        client.emit(standterm.AGENT_EVENT_MODE_SET, {
            'terminal_id': terminal_id,
            'mode': 'direct',
        })
    source_token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        source_terminal_id,
        sid,
    )
    assert error_code is None
    destination_token, _record, error_code = standterm.mint_external_agent_attach_token(
        session_token,
        destination_terminal_id,
        sid,
    )
    assert error_code is None

    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        source_path = root / 'source.bin'
        destination_path = root / 'destination.bin'
        source_path.write_bytes(b'local-copy')
        destination_path.write_bytes(b'old')
        pending = standterm.process_external_agent_command({
            'op': 'file-copy',
            'token': source_token,
            'terminal_id': source_terminal_id,
            'source_path': str(source_path),
            'destination_token': destination_token,
            'destination_terminal_id': destination_terminal_id,
            'destination_path': str(destination_path),
            'conflict_mode': 'replace',
        })
        assert pending['status'] == standterm.AGENT_STATUS_PENDING_APPROVAL
        assert destination_path.read_bytes() == b'old'
        action = last_payload(client, standterm.AGENT_EVENT_ACTION_REQUEST)
        assert action['action_type'] == standterm.AGENT_ACTION_FILE_COPY
        assert action['source_endpoint']['route'] == 'local'
        assert action['destination_endpoint']['route'] == 'local'
        assert action['destination_exists'] is True
        action_internal = standterm.get_agent_state(
            session_token,
            source_terminal_id,
            sid,
        ).pending_actions[action['action_id']]
        client.emit(standterm.AGENT_EVENT_ACTION_APPROVE, {
            'terminal_id': source_terminal_id,
            'action_id': action['action_id'],
            'proposal_id': action['proposal_id'],
        })
        wait_until(
            lambda: action_internal['status'] == standterm.AGENT_STATUS_COMPLETED,
            'background local file copy did not complete',
        )
        assert destination_path.read_bytes() == b'local-copy'
        assert source_path.read_bytes() == b'local-copy'
        completed = standterm.process_external_agent_command({
            'op': 'action-status',
            'token': source_token,
            'terminal_id': source_terminal_id,
            'action_id': action['action_id'],
        })
        assert completed['status'] == standterm.AGENT_STATUS_COMPLETED
        assert completed['result']['bytes_copied'] == len(b'local-copy')

        source_before = source_path.stat()
        same_path = standterm.process_external_agent_command({
            'op': 'file-copy',
            'token': source_token,
            'terminal_id': source_terminal_id,
            'source_path': str(source_path),
            'destination_token': destination_token,
            'destination_terminal_id': destination_terminal_id,
            'destination_path': str(source_path),
            'conflict_mode': 'replace',
        })
        assert same_path['error_code'] == 'file_copy_preflight_failed'
        source_after = source_path.stat()
        assert source_after.st_ino == source_before.st_ino
        assert stat.S_IMODE(source_after.st_mode) == stat.S_IMODE(source_before.st_mode)
        assert source_path.read_bytes() == b'local-copy'

        approved_directory = root / 'approved'
        moved_directory = root / 'approved-moved'
        alternate_directory = root / 'alternate'
        approved_directory.mkdir()
        alternate_directory.mkdir()
        swapped_pending = standterm.process_external_agent_command({
            'op': 'file-copy',
            'token': source_token,
            'terminal_id': source_terminal_id,
            'source_path': str(source_path),
            'destination_token': destination_token,
            'destination_terminal_id': destination_terminal_id,
            'destination_path': str(approved_directory / 'swapped.bin'),
        })
        swapped_action = last_payload(client, standterm.AGENT_EVENT_ACTION_REQUEST)
        assert swapped_pending['status'] == standterm.AGENT_STATUS_PENDING_APPROVAL
        approved_directory.rename(moved_directory)
        approved_directory.symlink_to(alternate_directory, target_is_directory=True)
        client.emit(standterm.AGENT_EVENT_ACTION_APPROVE, {
            'terminal_id': source_terminal_id,
            'action_id': swapped_action['action_id'],
            'proposal_id': swapped_action['proposal_id'],
        })
        swapped_internal = standterm.get_agent_state(
            session_token,
            source_terminal_id,
            sid,
        ).pending_actions[swapped_action['action_id']]
        wait_until(
            lambda: swapped_internal['status'] == standterm.AGENT_STATUS_FAILED,
            'background local file copy did not reject the changed directory',
        )
        swapped = standterm.process_external_agent_command({
            'op': 'action-status',
            'token': source_token,
            'terminal_id': source_terminal_id,
            'action_id': swapped_action['action_id'],
        })
        assert swapped['status'] == standterm.AGENT_STATUS_FAILED
        assert swapped['error_code'] == 'local_copy_directory_changed'
        assert not (alternate_directory / 'swapped.bin').exists()
        assert not (moved_directory / 'swapped.bin').exists()

        symlink_path = root / 'source-link.bin'
        symlink_path.symlink_to(source_path)
        blocked = standterm.process_external_agent_command({
            'op': 'file-copy',
            'token': source_token,
            'terminal_id': source_terminal_id,
            'source_path': str(symlink_path),
            'destination_token': destination_token,
            'destination_terminal_id': destination_terminal_id,
            'destination_path': str(root / 'blocked.bin'),
        })
        assert blocked['error_code'] == 'file_copy_preflight_failed'
        assert not (root / 'blocked.bin').exists()
    client.disconnect()


def test_local_shell_files_supports_browse_transfer_rename_and_delete():
    bridge = make_local_file_test_bridge('session-local-files', 'local-files')
    assert bridge.files_available() is True
    metadata = bridge.metadata()
    assert metadata['files_available'] is True

    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        (root / 'folder').mkdir()
        source_path = root / 'source.txt'
        source_path.write_bytes(b'local-files')
        symlink_path = root / 'source-link.txt'
        symlink_path.symlink_to(source_path)

        listing = bridge.browse_local_files(str(root))
        assert listing['path'] == str(root.resolve())
        assert listing['directories'][0]['name'] == 'folder'
        assert isinstance(listing['directories'][0]['mtime'], float)
        assert [file['name'] for file in listing['files']] == ['source.txt']
        assert listing['endpoint']['route'] == 'local'
        assert listing['endpoint']['command'] == 'sh'
        source_entry = listing['files'][0]
        assert source_entry['file_id'].startswith('localf_')
        assert 'source.txt' not in source_entry['file_id']

        source = bridge.resolve_local_file_reference(source_entry['file_id'])
        assert b''.join(bridge.download_local_chunks(source, chunk_size=3)) == b'local-files'

        upload = bridge.prepare_local_upload(str(root / 'uploaded.txt'), 'fail')
        result = bridge.upload_local_stream(io.BytesIO(b'uploaded'), upload, len(b'uploaded'))
        assert result['destination_path'] == str(root / 'uploaded.txt')
        assert (root / 'uploaded.txt').read_bytes() == b'uploaded'

        listing = bridge.browse_local_files(str(root))
        uploaded_entry = next(file for file in listing['files'] if file['name'] == 'uploaded.txt')
        uploaded = bridge.resolve_local_file_reference(uploaded_entry['file_id'])
        renamed = bridge.rename_local_file(uploaded, 'renamed.txt')
        assert renamed['destination_path'] == str(root / 'renamed.txt')
        assert not (root / 'uploaded.txt').exists()
        assert (root / 'renamed.txt').read_bytes() == b'uploaded'

        listing = bridge.browse_local_files(str(root))
        renamed_entry = next(file for file in listing['files'] if file['name'] == 'renamed.txt')
        renamed_snapshot = bridge.resolve_local_file_reference(renamed_entry['file_id'])
        deleted = bridge.delete_local_file(renamed_snapshot)
        assert deleted['deleted_path'] == str(root / 'renamed.txt')
        assert not (root / 'renamed.txt').exists()


def test_files_copy_request_runs_human_local_copy_without_agent_approval():
    client = make_client()
    session_token = current_session_token()
    sid = current_sid_for_session(session_token)
    source_terminal_id = 'human-source'
    destination_terminal_id = 'human-destination'
    source_bridge = make_local_file_test_bridge(session_token, source_terminal_id)
    destination_bridge = make_local_file_test_bridge(session_token, destination_terminal_id)
    source_bridge.attach(sid)
    destination_bridge.attach(sid)
    standterm.set_bridge(session_token, source_terminal_id, source_bridge)
    standterm.set_bridge(session_token, destination_terminal_id, destination_bridge)

    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        source_dir = root / 'source'
        destination_dir = root / 'destination'
        source_dir.mkdir()
        destination_dir.mkdir()
        source_path = source_dir / 'reference.bin'
        source_path.write_bytes(b'human-copy')
        source_entry = source_bridge.browse_local_files(str(source_dir))['files'][0]

        client.get_received()
        client.emit(standterm.FILES_COPY_REQUEST_EVENT, {
            'request_id': 'human-copy-1',
            'source_terminal_id': source_terminal_id,
            'source_file_id': source_entry['file_id'],
            'destination_terminal_id': destination_terminal_id,
            'destination_directory': str(destination_dir),
            'destination_filename': 'reference.bin',
            'conflict_mode': 'ask',
        })
        destination_path = destination_dir / 'reference.bin'
        wait_until(destination_path.exists, 'human Files copy did not publish the destination')
        wait_until(
            lambda: any(job.get('status') == 'completed' for job in standterm.files_copy_jobs.values()),
            'human Files copy did not reach a completed transaction state',
        )
        all_events = client.get_received()
        events = [event for event in all_events if event['name'] == standterm.FILES_COPY_RESULT_EVENT]
        payloads = [event['args'][0] for event in events]
        assert payloads[0]['status'] == 'running'
        assert payloads[-1]['status'] == 'completed'
        assert payloads[-1]['source_path'] == str(source_path)
        assert payloads[-1]['destination_path'] == str(destination_path)
        assert payloads[-1]['bytes_copied'] == len(b'human-copy')
        assert destination_path.read_bytes() == b'human-copy'
        assert source_path.read_bytes() == b'human-copy'
        assert not [event for event in all_events if event['name'] == standterm.AGENT_EVENT_ACTION_REQUEST]

        completed_copy_id = payloads[-1]['copy_id']
        completed_job_count = len(standterm.files_copy_jobs)
        client.emit(standterm.FILES_COPY_REQUEST_EVENT, {
            'request_id': 'human-copy-1',
            'source_terminal_id': source_terminal_id,
            'source_file_id': source_entry['file_id'],
            'destination_terminal_id': destination_terminal_id,
            'destination_directory': str(destination_dir),
            'destination_filename': 'reference.bin',
            'conflict_mode': 'ask',
        })
        duplicate = last_payload(client, standterm.FILES_COPY_RESULT_EVENT)
        assert duplicate['status'] == 'completed'
        assert duplicate['copy_id'] == completed_copy_id
        assert len(standterm.files_copy_jobs) == completed_job_count

        client.emit(standterm.FILES_COPY_REQUEST_EVENT, {
            'request_id': 'human-copy-1',
            'source_terminal_id': source_terminal_id,
            'source_file_id': source_entry['file_id'],
            'destination_terminal_id': destination_terminal_id,
            'destination_directory': str(destination_dir),
            'destination_filename': 'another.bin',
            'conflict_mode': 'ask',
        })
        reused = last_payload(client, standterm.FILES_COPY_RESULT_EVENT)
        assert reused['status'] == 'failed'
        assert reused['error_code'] == 'files_copy_request_reused'
        assert not (destination_dir / 'another.bin').exists()
        assert len(standterm.files_copy_jobs) == completed_job_count

        client.get_received()
        client.emit(standterm.FILES_COPY_REQUEST_EVENT, {
            'request_id': 'human-copy-conflict',
            'source_terminal_id': source_terminal_id,
            'source_file_id': source_entry['file_id'],
            'destination_terminal_id': destination_terminal_id,
            'destination_directory': str(destination_dir),
            'destination_filename': 'reference.bin',
            'conflict_mode': 'ask',
        })
        conflict = last_payload(client, standterm.FILES_COPY_RESULT_EVENT)
        assert conflict['status'] == 'conflict'
        assert conflict['destination_path'] == str(destination_path)
        assert destination_path.read_bytes() == b'human-copy'

        source_before = source_path.stat()
        job_count = len(standterm.files_copy_jobs)
        client.get_received()
        client.emit(standterm.FILES_COPY_REQUEST_EVENT, {
            'request_id': 'human-copy-same-path',
            'source_terminal_id': source_terminal_id,
            'source_file_id': source_entry['file_id'],
            'destination_terminal_id': destination_terminal_id,
            'destination_directory': str(source_dir),
            'destination_filename': source_path.name,
            'conflict_mode': 'replace',
        })
        same_path = last_payload(client, standterm.FILES_COPY_RESULT_EVENT)
        assert same_path['status'] == 'failed'
        assert same_path['error_code'] == 'file_copy_same_path'
        source_after = source_path.stat()
        assert source_after.st_ino == source_before.st_ino
        assert stat.S_IMODE(source_after.st_mode) == stat.S_IMODE(source_before.st_mode)
        assert source_path.read_bytes() == b'human-copy'
        assert len(standterm.files_copy_jobs) == job_count

        hardlink_path = destination_dir / 'hardlink.bin'
        os.link(source_path, hardlink_path)
        client.get_received()
        client.emit(standterm.FILES_COPY_REQUEST_EVENT, {
            'request_id': 'human-copy-hardlink',
            'source_terminal_id': source_terminal_id,
            'source_file_id': source_entry['file_id'],
            'destination_terminal_id': destination_terminal_id,
            'destination_directory': str(destination_dir),
            'destination_filename': hardlink_path.name,
            'conflict_mode': 'replace',
        })
        hardlink = last_payload(client, standterm.FILES_COPY_RESULT_EVENT)
        assert hardlink['status'] == 'failed'
        assert hardlink['error_code'] == 'file_copy_same_path'
        assert hardlink_path.stat().st_ino == source_path.stat().st_ino
        assert hardlink_path.read_bytes() == b'human-copy'
        assert len(standterm.files_copy_jobs) == job_count
    client.disconnect()


def test_files_copy_conflict_precedes_reads_and_progress_precedes_completion():
    client = make_client()
    session_token = current_session_token()
    sid = current_sid_for_session(session_token)
    source = make_local_file_test_bridge(session_token, 'copy-source')
    destination = make_local_file_test_bridge(session_token, 'copy-destination')
    for bridge in (source, destination):
        bridge.attach(sid)
        standterm.set_bridge(session_token, bridge.terminal_id, bridge)
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / 'source').mkdir()
        (root / 'destination').mkdir()
        content = bytes(range(256)) * (16 * 1024)
        (root / 'source' / 'large.bin').write_bytes(content)
        existing = root / 'destination' / 'large.bin'
        existing.write_bytes(b'original')
        entry = source.browse_local_files(str(root / 'source'))['files'][0]
        payload = {
            'request_id': 'large-conflict', 'source_terminal_id': source.terminal_id,
            'source_file_id': entry['file_id'], 'destination_terminal_id': destination.terminal_id,
            'destination_directory': str(existing.parent), 'destination_filename': existing.name,
            'conflict_mode': 'ask',
        }
        client.get_received()
        with patch.object(source, 'download_local_chunks', side_effect=AssertionError('Read before conflict choice')) as read:
            client.emit(standterm.FILES_COPY_REQUEST_EVENT, payload)
            assert last_payload(client, standterm.FILES_COPY_RESULT_EVENT)['status'] == 'conflict'
            read.assert_not_called()
        assert not standterm.files_copy_jobs
        assert existing.read_bytes() == b'original'
        original_download = source.download_local_chunks
        for mode in ('keep_both', 'replace'):
            paused, resume = threading.Event(), threading.Event()

            def paced_download(snapshot):
                transferred = 0
                for chunk in original_download(snapshot):
                    yield chunk
                    transferred += len(chunk)
                    if transferred == len(content) // 2:
                        paused.set()
                        assert resume.wait(5), 'Copy test did not release the source stream'

            request_id = f'large-{mode}'
            client.get_received()
            with patch.object(source, 'download_local_chunks', side_effect=paced_download):
                try:
                    client.emit(standterm.FILES_COPY_REQUEST_EVENT, {
                        **payload, 'request_id': request_id, 'conflict_mode': mode,
                    })
                    assert paused.wait(5), 'Copy did not reach the transfer midpoint'
                    events = [event['args'][0] for event in client.get_received()
                              if event['name'] == standterm.FILES_COPY_RESULT_EVENT]
                    assert any(event['status'] == 'running' and 0 < event['bytes_copied'] < len(content)
                               for event in events), 'Progress was not delivered during transfer'
                    assert not any(event['status'] in ('completed', 'conflict') for event in events)
                    assert existing.read_bytes() == b'original'
                finally:
                    resume.set()
                wait_until(lambda: any(job['request_id'] == request_id and job['status'] == 'completed'
                                       for job in standterm.files_copy_jobs.values()), 'Large copy did not complete')
            job = next(job for job in standterm.files_copy_jobs.values() if job['request_id'] == request_id)
            assert Path(job['result']['destination_path']).read_bytes() == content
            assert (job['result']['destination_path'] == str(existing)) == (mode == 'replace')
    client.disconnect()


def test_files_copy_conflict_does_not_wait_for_busy_ssh_source():
    client = make_client()
    session_token = current_session_token()
    sid = current_sid_for_session(session_token)
    source = make_sftp_test_bridge(session_token, 'busy-source')
    destination = make_local_file_test_bridge(session_token, 'conflict-destination')
    for bridge in (source, destination):
        bridge.attach(sid)
        standterm.set_bridge(session_token, bridge.terminal_id, bridge)
    snapshot = {
        'directory': '/source', 'filename': 'large.bin', 'path': '/source/large.bin',
        'size': 4 * 1024 * 1024, 'mtime': 25, 'endpoint': source.sftp_endpoint(),
    }
    file_id = source._register_sftp_file_reference(snapshot)
    source._open_sftp = lambda: SimpleNamespace(
        normalize=lambda path: path,
        stat=lambda path: SimpleNamespace(st_mode=stat.S_IFDIR | 0o755),
        lstat=lambda path: SimpleNamespace(st_mode=stat.S_IFREG | 0o644, st_size=snapshot['size'], st_mtime=25),
        close=lambda: None,
    )
    with tempfile.TemporaryDirectory() as directory:
        existing = Path(directory) / 'large.bin'
        existing.write_bytes(b'original')
        payload = {
            'request_id': 'busy-source-conflict', 'source_terminal_id': source.terminal_id,
            'source_file_id': file_id, 'destination_terminal_id': destination.terminal_id,
            'destination_directory': directory, 'destination_filename': existing.name, 'conflict_mode': 'ask',
        }
        # An ongoing SSH download holds this same lock until its stream closes.
        source._sftp_lock.acquire()
        worker = threading.Thread(target=lambda: client.emit(standterm.FILES_COPY_REQUEST_EVENT, payload), daemon=True)
        client.get_received()
        worker.start()
        try:
            worker.join(1)
            assert not worker.is_alive(), 'Conflict checking waited for the busy SSH source'
            assert last_payload(client, standterm.FILES_COPY_RESULT_EVENT)['status'] == 'conflict'
            assert not standterm.files_copy_jobs
            assert existing.read_bytes() == b'original'
        finally:
            source._sftp_lock.release()
            worker.join(5)
        with patch.object(source, 'prepare_sftp_file', side_effect=standterm.SFTPTransferError(
                'sftp_file_changed', 'Source changed while choosing a conflict action.')):
            client.emit(standterm.FILES_COPY_REQUEST_EVENT, {
                **payload, 'request_id': 'busy-source-replace', 'conflict_mode': 'replace',
            })
            assert last_payload(client, standterm.FILES_COPY_RESULT_EVENT)['error_code'] == 'sftp_file_changed'
            assert existing.read_bytes() == b'original'
            assert not standterm.files_copy_jobs
    client.disconnect()


def test_files_copy_request_rejects_same_ssh_endpoint_path():
    client = make_client()
    session_token = current_session_token()
    sid = current_sid_for_session(session_token)
    source_terminal_id = 'human-ssh-source'
    destination_terminal_id = 'human-ssh-destination'
    source_bridge = make_sftp_test_bridge(session_token, source_terminal_id)
    destination_bridge = make_sftp_test_bridge(session_token, destination_terminal_id)
    source_bridge.attach(sid)
    destination_bridge.attach(sid)
    standterm.set_bridge(session_token, source_terminal_id, source_bridge)
    standterm.set_bridge(session_token, destination_terminal_id, destination_bridge)
    source_snapshot = {
        'directory': '/shared',
        'filename': 'reference.bin',
        'path': '/shared/reference.bin',
        'size': 4,
        'mtime': 10,
        'endpoint': source_bridge.sftp_endpoint(),
    }
    source_file_id = source_bridge._register_sftp_file_reference(source_snapshot)
    source_bridge.prepare_sftp_file = lambda directory, filename: dict(source_snapshot)
    destination_bridge.prepare_sftp_upload = lambda directory, filename, conflict_mode='ask': {
        'status': 'ready',
        'directory': '/shared',
        'filename': 'reference.bin',
        'destination_path': '/shared/reference.bin',
        'replace': True,
        'existing_size': 4,
        'existing_mtime': 10,
        'endpoint': destination_bridge.sftp_endpoint(),
    }

    client.get_received()
    client.emit(standterm.FILES_COPY_REQUEST_EVENT, {
        'request_id': 'human-copy-same-ssh-path',
        'source_terminal_id': source_terminal_id,
        'source_file_id': source_file_id,
        'destination_terminal_id': destination_terminal_id,
        'destination_directory': '/shared',
        'destination_filename': 'reference.bin',
        'conflict_mode': 'replace',
    })
    result = last_payload(client, standterm.FILES_COPY_RESULT_EVENT)
    assert result['status'] == 'failed'
    assert result['error_code'] == 'file_copy_same_path'
    assert not standterm.files_copy_jobs
    client.disconnect()


def test_files_copy_start_failure_keeps_correlated_terminal_result():
    client = make_client()
    session_token = current_session_token()
    sid = current_sid_for_session(session_token)
    source_terminal_id = 'human-start-source'
    destination_terminal_id = 'human-start-destination'
    source_bridge = make_local_file_test_bridge(session_token, source_terminal_id)
    destination_bridge = make_local_file_test_bridge(session_token, destination_terminal_id)
    source_bridge.attach(sid)
    destination_bridge.attach(sid)
    standterm.set_bridge(session_token, source_terminal_id, source_bridge)
    standterm.set_bridge(session_token, destination_terminal_id, destination_bridge)

    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        source_dir = root / 'source'
        destination_dir = root / 'destination'
        source_dir.mkdir()
        destination_dir.mkdir()
        source_path = source_dir / 'reference.bin'
        destination_path = destination_dir / 'reference.bin'
        source_path.write_bytes(b'not-started')
        source_entry = source_bridge.browse_local_files(str(source_dir))['files'][0]
        original_start_background_task = standterm.socketio.start_background_task

        def fail_background_start(*_args, **_kwargs):
            raise RuntimeError('background start failed')

        standterm.socketio.start_background_task = fail_background_start
        try:
            client.get_received()
            client.emit(standterm.FILES_COPY_REQUEST_EVENT, {
                'request_id': 'human-copy-start-failure',
                'source_terminal_id': source_terminal_id,
                'source_file_id': source_entry['file_id'],
                'destination_terminal_id': destination_terminal_id,
                'destination_directory': str(destination_dir),
                'destination_filename': destination_path.name,
                'conflict_mode': 'ask',
            })
        finally:
            standterm.socketio.start_background_task = original_start_background_task

        events = received_events(client, standterm.FILES_COPY_RESULT_EVENT)
        payloads = [event['args'][0] for event in events]
        assert [payload['status'] for payload in payloads] == ['running', 'failed']
        assert payloads[0]['copy_id'] == payloads[1]['copy_id']
        assert payloads[1]['revision'] > payloads[0]['revision']
        assert payloads[1]['error_code'] == 'files_copy_start_failed'
        assert standterm.files_copy_jobs[payloads[1]['copy_id']]['status'] == 'failed'
        assert not destination_path.exists()
    client.disconnect()


def test_files_copy_cancel_request_stops_before_commit_barrier():
    client = make_client()
    session_token = current_session_token()
    sid = current_sid_for_session(session_token)

    def make_job(copy_id, status):
        return {
            'request_id': f'request-{copy_id}',
            'copy_id': copy_id,
            'session_token': session_token,
            'sid': sid,
            'source_terminal_id': 'source',
            'destination_terminal_id': 'destination',
            'source_file': {
                'endpoint': {'route': 'local'},
                'path': '/source/reference.bin',
                'size': 12,
            },
            'destination_upload': {
                'endpoint': {'route': 'local'},
                'destination_path': '/destination/reference.bin',
            },
            'conflict_mode': 'fail',
            'status': status,
            'bytes_copied': 4,
            'revision': 0,
            'created_at': time.monotonic(),
        }

    running_job = make_job('filesc_cancel_running', 'running')
    committing_job = make_job('filesc_cancel_committing', 'committing')
    with standterm.files_copy_jobs_lock:
        standterm.files_copy_jobs[running_job['copy_id']] = running_job
        standterm.files_copy_jobs[committing_job['copy_id']] = committing_job

    client.get_received()
    client.emit(standterm.FILES_COPY_CANCEL_REQUEST_EVENT, {
        'request_id': 'cancel-running',
        'copy_id': running_job['copy_id'],
    })
    cancelled = last_payload(client, standterm.FILES_COPY_RESULT_EVENT)
    assert cancelled['status'] == 'cancelled'
    assert cancelled['revision'] == 1
    assert 'before publishing' in cancelled['message']
    assert running_job['completed_at'] <= running_job['expires_at']
    assert standterm.transition_files_copy_job(
        running_job,
        standterm.FILES_COPY_EVENT_BEGIN_COMMIT,
    ) is False

    client.get_received()
    client.emit(standterm.FILES_COPY_CANCEL_REQUEST_EVENT, {
        'request_id': 'cancel-committing',
        'copy_id': committing_job['copy_id'],
    })
    committing = last_payload(client, standterm.FILES_COPY_RESULT_EVENT)
    assert committing['status'] == 'committing'
    assert committing['revision'] == 0
    assert committing['message'] == 'Publishing has started and can no longer be cancelled.'
    assert committing_job['status'] == 'committing'
    client.disconnect()


def test_files_copy_transition_machine_preserves_terminal_outcomes():
    failed_job = {'status': 'running', 'revision': 0}
    assert standterm.transition_files_copy_job(
        failed_job,
        standterm.FILES_COPY_EVENT_COMPLETE,
        result={'bytes_copied': 1},
    ) is False
    assert standterm.transition_files_copy_job(
        failed_job,
        standterm.FILES_COPY_EVENT_BEGIN_COMMIT,
    ) is True
    assert standterm.transition_files_copy_job(
        failed_job,
        standterm.FILES_COPY_EVENT_FAIL,
        error_code='copy_failed',
        message='Copy failed.',
    ) is True
    assert failed_job['status'] == 'failed'
    failed_revision = failed_job['revision']
    assert standterm.transition_files_copy_job(
        failed_job,
        standterm.FILES_COPY_EVENT_COMPLETE,
        result={'bytes_copied': 1},
    ) is False
    assert failed_job['status'] == 'failed'
    assert failed_job['revision'] == failed_revision

    completed_job = {'status': 'running', 'revision': 0}
    assert standterm.transition_files_copy_job(
        completed_job,
        standterm.FILES_COPY_EVENT_BEGIN_COMMIT,
    ) is True
    assert standterm.transition_files_copy_job(
        completed_job,
        standterm.FILES_COPY_EVENT_COMPLETE,
        result={'bytes_copied': 1},
    ) is True
    assert completed_job['status'] == 'completed'
    completed_revision = completed_job['revision']
    assert standterm.transition_files_copy_job(
        completed_job,
        standterm.FILES_COPY_EVENT_FAIL,
        error_code='late_failure',
        message='Late failure.',
    ) is False
    assert completed_job['status'] == 'completed'
    assert completed_job['revision'] == completed_revision

    cancelled_job = {'status': 'running', 'revision': 0}
    assert standterm.transition_files_copy_job(
        cancelled_job,
        standterm.FILES_COPY_EVENT_CANCEL,
    ) is True
    assert cancelled_job['status'] == 'cancelled'
    cancelled_revision = cancelled_job['revision']
    assert standterm.transition_files_copy_job(
        cancelled_job,
        standterm.FILES_COPY_EVENT_BEGIN_COMMIT,
    ) is False
    assert standterm.transition_files_copy_job(
        cancelled_job,
        standterm.FILES_COPY_EVENT_FAIL,
        error_code='late_failure',
        message='Late failure.',
    ) is False
    assert cancelled_job['status'] == 'cancelled'
    assert cancelled_job['revision'] == cancelled_revision


def test_agent_scp_posts_file_copy_and_waits_for_typed_result():
    args = SimpleNamespace(
        url='https://127.0.0.1:5010',
        token='agt_source',
        terminal='source',
        ca_file=None,
        insecure=True,
        destination_token='agt_destination',
        destination_terminal_id='destination',
        source_path='/source/file.bin',
        destination_path='/destination/file.bin',
        conflict_mode='keep-both',
        no_wait=False,
        wait_seconds=1,
        poll_ms=100,
    )
    posted = []
    status_calls = 0

    def fake_post(_args, payload):
        nonlocal status_calls
        posted.append(dict(payload))
        if payload['op'] == 'file-copy':
            return 200, {
                'status': 'pending_approval',
                'action_id': 'action-1',
            }
        status_calls += 1
        if status_calls == 1:
            return 200, {
                'status': 'running',
                'action_id': 'action-1',
                'bytes_copied': 2,
                'total_bytes': 4,
            }
        return 200, {
            'status': 'completed',
            'action_id': 'action-1',
            'result': {
                'bytes_copied': 4,
                'source_preserved': True,
            },
        }

    original_parse_args = agent_scp.parse_args
    original_post_command = agent_scp.post_command
    output = io.StringIO()
    error_output = io.StringIO()
    try:
        agent_scp.parse_args = lambda: args
        agent_scp.post_command = fake_post
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(error_output):
            assert agent_scp.main() == 0
    finally:
        agent_scp.parse_args = original_parse_args
        agent_scp.post_command = original_post_command
    assert posted[0] == {
        'op': 'file-copy',
        'token': 'agt_source',
        'terminal_id': 'source',
        'source_path': '/source/file.bin',
        'destination_token': 'agt_destination',
        'destination_terminal_id': 'destination',
        'destination_path': '/destination/file.bin',
        'conflict_mode': 'keep_both',
    }
    assert posted[1]['op'] == 'action-status'
    assert posted[1]['action_id'] == 'action-1'
    assert posted[2]['op'] == 'action-status'
    assert 'agt_' not in output.getvalue()
    assert json.loads(output.getvalue())['status'] == 'completed'
    assert 'Copy progress: 2/4 bytes (50%)' in error_output.getvalue()

    timeout_args = SimpleNamespace(**vars(args))
    timeout_args.wait_seconds = 0.01
    original_post_command = agent_scp.post_command
    try:
        agent_scp.post_command = lambda _args, _payload: (200, {
            'status': 'running',
            'action_id': 'action-timeout',
            'bytes_copied': 1,
            'total_bytes': 4,
        })
        timed_out = agent_scp.wait_for_action(timeout_args, {
            'status': 'pending_approval',
            'action_id': 'action-timeout',
        })
    finally:
        agent_scp.post_command = original_post_command
    assert timed_out['status'] == 'running'
    assert timed_out['wait_timed_out'] is True
    assert 'error_code' not in timed_out

    warning_output = io.StringIO()
    warning_error = io.StringIO()
    with contextlib.redirect_stdout(warning_output), contextlib.redirect_stderr(warning_error):
        agent_scp.print_result({
            'status': 'failed',
            'error_code': standterm.AGENT_ERROR_FILE_COPY_PUBLISH_OUTCOME_UNKNOWN,
        })
    assert json.loads(warning_output.getvalue())['error_code'] == (
        standterm.AGENT_ERROR_FILE_COPY_PUBLISH_OUTCOME_UNKNOWN
    )
    assert 'inspect it before retrying' in warning_error.getvalue()


def test_sftp_bridge_browses_direct_endpoint_and_replaces_atomically():
    publish_behavior = {'mode': None, 'block_close_after_publish': False}
    close_started = threading.Event()
    close_gate = threading.Event()

    class Attr:
        def __init__(self, mode, size=0, mtime=1, filename=None):
            self.st_mode = mode
            self.st_size = size
            self.st_mtime = mtime
            self.filename = filename

    class RemoteFile:
        def __init__(self, filesystem, path):
            self.filesystem = filesystem
            self.path = path
            self.buffer = bytearray()

        def __enter__(self):
            return self

        def __exit__(self, exc_type, _exc, _traceback):
            if exc_type is None:
                self.filesystem[self.path] = {'data': bytes(self.buffer), 'mtime': 20}

        def write(self, data):
            self.buffer.extend(data)

        def flush(self):
            pass

    class RemoteReadFile:
        def __init__(self, data):
            self.data = data
            self.offset = 0

        def __enter__(self):
            return self

        def __exit__(self, _exc_type, _exc, _traceback):
            pass

        def read(self, size):
            chunk = self.data[self.offset:self.offset + size]
            self.offset += len(chunk)
            return chunk

    class FakeSFTP:
        def __init__(self, filesystem):
            self.filesystem = filesystem
            self.posix_renames = []
            self.published = False

        def normalize(self, path):
            if path == '.':
                return 'C:/Users/tester'
            if path.endswith('/..'):
                return path.rsplit('/', 2)[0]
            return path

        def stat(self, path):
            if path in {'C:/Users/tester', 'C:/Users/tester/docs'}:
                return Attr(stat.S_IFDIR | 0o755)
            item = self.filesystem[path]
            return Attr(stat.S_IFREG | 0o644, len(item['data']), item['mtime'])

        def lstat(self, path):
            if path not in self.filesystem:
                raise FileNotFoundError(path)
            item = self.filesystem[path]
            return Attr(stat.S_IFREG | 0o644, len(item['data']), item['mtime'])

        def listdir_iter(self, path, read_aheads=10):
            assert read_aheads == 10
            if path == 'C:/Users/tester':
                yield Attr(stat.S_IFDIR | 0o755, filename='docs')
                prefix = path + '/'
                for file_path, item in self.filesystem.items():
                    if file_path.startswith(prefix) and '/' not in file_path[len(prefix):]:
                        yield Attr(
                            stat.S_IFREG | 0o644,
                            size=len(item['data']),
                            mtime=item['mtime'],
                            filename=file_path[len(prefix):],
                        )

        def open(self, path, mode):
            if mode == 'rb':
                return RemoteReadFile(self.filesystem[path]['data'])
            if mode == 'wx':
                if path in self.filesystem:
                    raise FileExistsError(path)
                return RemoteFile(self.filesystem, path)
            raise AssertionError(f'unexpected mode: {mode}')

        def rename(self, source, destination):
            if destination in self.filesystem:
                raise FileExistsError(destination)
            self.filesystem[destination] = self.filesystem.pop(source)
            self.published = True

        def posix_rename(self, source, destination):
            self.posix_renames.append((source, destination))
            if publish_behavior['mode'] == 'before':
                raise OSError('publish rejected')
            self.filesystem[destination] = self.filesystem.pop(source)
            self.published = True
            if publish_behavior['mode'] == 'after':
                raise OSError('publish response lost')

        def remove(self, path):
            self.filesystem.pop(path, None)

        def close(self):
            if self.published and publish_behavior['block_close_after_publish']:
                close_started.set()
                close_gate.wait(2)

    filesystem = {
        'C:/Users/tester/reference.txt': {'data': b'old', 'mtime': 10},
    }
    opened_clients = []
    bridge = make_sftp_test_bridge('session-sftp')

    class FakeChannel:
        def __init__(self):
            self.timeout = None

        def settimeout(self, timeout):
            self.timeout = timeout

    class FakeSSH:
        def __init__(self, sftp):
            self.sftp = sftp

        def get_transport(self):
            return SimpleNamespace(is_active=lambda: True)

        def open_sftp(self):
            return self.sftp

    timeout_client = FakeSFTP(filesystem)
    timeout_client.channel = FakeChannel()
    timeout_client.get_channel = lambda: timeout_client.channel
    bridge.ssh = FakeSSH(timeout_client)
    assert bridge._open_sftp() is timeout_client
    assert timeout_client.channel.timeout == 60

    def open_sftp():
        client = FakeSFTP(filesystem)
        opened_clients.append(client)
        return client

    bridge._open_sftp = open_sftp
    browse = bridge.browse_sftp()
    assert browse['path'] == 'C:/Users/tester'
    assert browse['directories'] == [{'name': 'docs', 'mtime': 1}]
    assert len(browse['files']) == 1
    assert browse['files'][0]['name'] == 'reference.txt'
    assert browse['files'][0]['file_id'].startswith('sftpf_')
    assert 'path' not in browse['files'][0]
    assert browse['endpoint']['route'] == 'direct'

    reference = bridge.resolve_sftp_file_reference(browse['files'][0]['file_id'])
    assert b''.join(bridge.download_sftp_chunks(reference, chunk_size=2)) == b'old'

    conflict = bridge.prepare_sftp_upload('C:/Users/tester', 'reference.txt')
    assert conflict['status'] == 'conflict'
    assert conflict['existing_size'] == 3

    keep_both = bridge.prepare_sftp_upload('C:/Users/tester', 'reference.txt', 'keep_both')
    assert keep_both['destination_path'] == 'C:/Users/tester/reference (1).txt'
    result = bridge.upload_sftp_stream(io.BytesIO(b'new copy'), keep_both, 8)
    assert result['bytes_written'] == 8
    assert filesystem['C:/Users/tester/reference (1).txt']['data'] == b'new copy'
    assert filesystem['C:/Users/tester/reference.txt']['data'] == b'old'

    cleanup_upload = bridge.prepare_sftp_upload('C:/Users/tester', 'cleanup.txt')
    publish_behavior['block_close_after_publish'] = True
    started_at = time.monotonic()
    cleanup_result = bridge.upload_sftp_stream(io.BytesIO(b'cleanup'), cleanup_upload, 7)
    assert time.monotonic() - started_at < 1
    assert cleanup_result['bytes_written'] == 7
    assert close_started.wait(1)
    close_gate.set()
    publish_behavior['block_close_after_publish'] = False

    replace = bridge.prepare_sftp_upload('C:/Users/tester', 'reference.txt', 'replace')
    result = bridge.upload_sftp_stream(io.BytesIO(b'replaced'), replace, 8)
    assert result['destination_path'] == 'C:/Users/tester/reference.txt'
    assert filesystem['C:/Users/tester/reference.txt']['data'] == b'replaced'
    assert opened_clients[-1].posix_renames

    publish_behavior['mode'] = 'before'
    definite_failure = bridge.prepare_sftp_upload(
        'C:/Users/tester',
        'reference.txt',
        'replace',
    )
    try:
        bridge.upload_sftp_stream(
            io.BytesIO(b'not-written'),
            definite_failure,
            11,
            report_publish_outcome_unknown=True,
        )
        raise AssertionError('a rejected atomic publish unexpectedly succeeded')
    except standterm.SFTPTransferError as exc:
        assert exc.error_code == 'sftp_atomic_replace_unavailable'
    assert filesystem['C:/Users/tester/reference.txt']['data'] == b'replaced'

    publish_behavior['mode'] = 'after'
    unknown_outcome = bridge.prepare_sftp_upload(
        'C:/Users/tester',
        'reference.txt',
        'replace',
    )
    try:
        bridge.upload_sftp_stream(
            io.BytesIO(b'uncertain'),
            unknown_outcome,
            9,
            report_publish_outcome_unknown=True,
        )
        raise AssertionError('an ambiguous atomic publish unexpectedly reported success')
    except standterm.SFTPTransferError as exc:
        assert exc.error_code == standterm.AGENT_ERROR_FILE_COPY_PUBLISH_OUTCOME_UNKNOWN
    assert filesystem['C:/Users/tester/reference.txt']['data'] == b'uncertain'
    publish_behavior['mode'] = None

    browse = bridge.browse_sftp()
    reference_entry = next(item for item in browse['files'] if item['name'] == 'reference.txt')
    reference = bridge.resolve_sftp_file_reference(reference_entry['file_id'])
    filesystem['C:/Users/tester/existing.txt'] = {'data': b'existing', 'mtime': 30}
    try:
        bridge.rename_sftp_file(
            reference['directory'],
            reference['filename'],
            'existing.txt',
            reference['size'],
            reference['mtime'],
        )
        raise AssertionError('rename unexpectedly overwrote an existing file')
    except standterm.SFTPTransferError as exc:
        assert exc.error_code == 'sftp_rename_destination_exists'
    renamed = bridge.rename_sftp_file(
        reference['directory'],
        reference['filename'],
        'renamed.txt',
        reference['size'],
        reference['mtime'],
    )
    assert renamed['destination_path'] == 'C:/Users/tester/renamed.txt'
    assert 'C:/Users/tester/reference.txt' not in filesystem

    browse = bridge.browse_sftp()
    renamed_entry = next(item for item in browse['files'] if item['name'] == 'renamed.txt')
    renamed_reference = bridge.resolve_sftp_file_reference(renamed_entry['file_id'])
    assert b''.join(bridge.download_sftp_chunks(renamed_reference, chunk_size=2)) == b'uncertain'
    filesystem['C:/Users/tester/renamed.txt']['mtime'] = 99
    try:
        bridge.delete_sftp_file(
            renamed_reference['directory'],
            renamed_reference['filename'],
            renamed_reference['size'],
            renamed_reference['mtime'],
        )
        raise AssertionError('delete unexpectedly removed a changed file')
    except standterm.SFTPTransferError as exc:
        assert exc.error_code == 'sftp_file_changed'
    assert 'C:/Users/tester/renamed.txt' in filesystem
    filesystem['C:/Users/tester/renamed.txt']['mtime'] = renamed_reference['mtime']
    deleted = bridge.delete_sftp_file(
        renamed_reference['directory'],
        renamed_reference['filename'],
        renamed_reference['size'],
        renamed_reference['mtime'],
    )
    assert deleted['deleted_path'] == 'C:/Users/tester/renamed.txt'
    assert 'C:/Users/tester/renamed.txt' not in filesystem


def test_sftp_socket_ticket_streams_one_file_and_is_single_use():
    flask_client = make_flask_client()
    socket_client = make_socket_client(flask_client)
    session_token = current_session_token()
    sid = current_sid_for_session(session_token)
    bridge = make_sftp_test_bridge(session_token)
    bridge.attach(sid)
    uploads = []
    file_actions = []
    file_snapshot = {
        'directory': '/home/tester',
        'filename': 'reference.txt',
        'path': '/home/tester/reference.txt',
        'size': 9,
        'mtime': 25,
        'endpoint': bridge.sftp_endpoint(),
    }
    bridge.browse_sftp = lambda path=None, child=None, parent=False: {
        'path': '/home/tester',
        'directories': [{'name': 'docs'}],
        'files': [{'file_id': 'sftpf_test', 'name': 'reference.txt', 'size': 9, 'mtime': 25}],
        'truncated': False,
        'endpoint': bridge.sftp_endpoint(),
    }
    bridge.prepare_sftp_upload = lambda directory, filename, conflict_mode='ask': {
        'status': 'ready',
        'directory': directory,
        'filename': filename,
        'destination_path': f'{directory}/{filename}',
        'replace': False,
        'existing_size': None,
        'existing_mtime': None,
        'endpoint': bridge.sftp_endpoint(),
    }
    bridge.resolve_sftp_file_reference = lambda file_id: dict(file_snapshot) if file_id == 'sftpf_test' else None
    bridge.prepare_sftp_file = lambda directory, filename: dict(file_snapshot)
    bridge.download_sftp_chunks = lambda snapshot: iter([b'refer', b'ence'])
    bridge.rename_sftp_file = lambda directory, filename, new_filename, size, mtime: (
        file_actions.append(('rename', directory, filename, new_filename, size, mtime))
        or {
            'status': 'completed',
            'action': 'rename',
            'source_path': f'{directory}/{filename}',
            'destination_path': f'{directory}/{new_filename}',
            'filename': new_filename,
        }
    )
    bridge.delete_sftp_file = lambda directory, filename, size, mtime: (
        file_actions.append(('delete', directory, filename, size, mtime))
        or {
            'status': 'completed',
            'action': 'delete',
            'deleted_path': f'{directory}/{filename}',
            'filename': filename,
        }
    )

    def upload_stream(stream, upload, expected_size, progress_callback=None):
        data = stream.read()
        uploads.append((upload, expected_size, data))
        return {
            'destination_path': upload['destination_path'],
            'filename': upload['filename'],
            'bytes_written': len(data),
        }

    bridge.upload_sftp_stream = upload_stream
    standterm.set_bridge(session_token, standterm.TERMINAL_ID_MAIN, bridge)

    socket_client.emit(standterm.SFTP_BROWSE_REQUEST_EVENT, {
        'request_id': 'browse-1',
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'path': None,
    })
    browse = last_payload(socket_client, standterm.SFTP_BROWSE_RESULT_EVENT)
    assert browse['status'] == 'ready'
    assert browse['endpoint']['host'] == 'host.example'
    assert browse['files'][0]['file_id'] == 'sftpf_test'

    socket_client.emit(standterm.SFTP_UPLOAD_TICKET_REQUEST_EVENT, {
        'request_id': 'upload-1',
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'directory': '/home/tester',
        'filename': 'reference.txt',
        'size': 9,
        'conflict_mode': 'ask',
    })
    ticket = last_payload(socket_client, standterm.SFTP_UPLOAD_TICKET_RESULT_EVENT)
    assert ticket['status'] == 'ready'
    assert ticket['destination_path'] == '/home/tester/reference.txt'

    response = flask_client.post(
        ticket['upload_url'],
        data=b'reference',
        content_type='application/octet-stream',
    )
    assert response.status_code == 200
    assert response.get_json()['status'] == 'completed'
    assert uploads[0][1:] == (9, b'reference')

    response = flask_client.post(
        ticket['upload_url'],
        data=b'reference',
        content_type='application/octet-stream',
    )
    assert response.status_code == 404

    socket_client.emit(standterm.SFTP_DOWNLOAD_TICKET_REQUEST_EVENT, {
        'request_id': 'download-1',
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'file_id': 'sftpf_test',
    })
    download = last_payload(socket_client, standterm.SFTP_DOWNLOAD_TICKET_RESULT_EVENT)
    assert download['status'] == 'ready'
    assert download['download_id'].startswith('sftpd_')
    assert 'reference.txt' not in download['download_url']
    response = flask_client.get(download['download_url'])
    assert response.status_code == 200
    assert response.data == b'reference'
    assert response.headers['Content-Disposition'].startswith('attachment;')
    assert flask_client.get(download['download_url']).status_code == 404

    socket_client.emit(standterm.SFTP_FILE_ACTION_REQUEST_EVENT, {
        'request_id': 'rename-1',
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'action': 'rename',
        'file_id': 'sftpf_test',
        'new_filename': 'renamed.txt',
    })
    renamed = last_payload(socket_client, standterm.SFTP_FILE_ACTION_RESULT_EVENT)
    assert renamed['status'] == 'completed'
    assert file_actions[-1] == ('rename', '/home/tester', 'reference.txt', 'renamed.txt', 9, 25)

    socket_client.emit(standterm.SFTP_FILE_ACTION_REQUEST_EVENT, {
        'request_id': 'delete-unconfirmed',
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'action': 'delete',
        'file_id': 'sftpf_test',
    })
    unconfirmed = last_payload(socket_client, standterm.SFTP_FILE_ACTION_RESULT_EVENT)
    assert unconfirmed['error_code'] == 'sftp_delete_confirmation_required'

    socket_client.emit(standterm.SFTP_FILE_ACTION_REQUEST_EVENT, {
        'request_id': 'delete-confirmed',
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'action': 'delete',
        'file_id': 'sftpf_test',
        'delete_confirmation': 'permanent_delete_confirmed',
    })
    deleted = last_payload(socket_client, standterm.SFTP_FILE_ACTION_RESULT_EVENT)
    assert deleted['status'] == 'completed'
    assert file_actions[-1] == ('delete', '/home/tester', 'reference.txt', 9, 25)

    socket_client.emit(standterm.SFTP_FILE_ACTION_REQUEST_EVENT, {
        'request_id': 'delete-direct-name',
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'action': 'delete',
        'directory': '/home/tester',
        'filename': 'reference.txt',
        'delete_confirmation': 'permanent_delete_confirmed',
    })
    rejected = last_payload(socket_client, standterm.SFTP_FILE_ACTION_RESULT_EVENT)
    assert rejected['error_code'] == 'sftp_invalid_file_request'
    socket_client.disconnect()


def test_terminal_start_tokens_reject_stale_background_connections():
    first = standterm.begin_terminal_start('session-1', 'main')
    assert standterm.is_current_terminal_start('session-1', 'main', first) is True

    replacement = standterm.begin_terminal_start('session-1', 'main')
    assert standterm.is_current_terminal_start('session-1', 'main', first) is False
    assert standterm.finish_terminal_start('session-1', 'main', first) is False
    assert standterm.finish_terminal_start('session-1', 'main', replacement) is True

    cancelled = standterm.begin_terminal_start('session-1', 'secondary')
    standterm.cancel_terminal_starts('session-1', terminal_id='secondary')
    assert standterm.is_current_terminal_start('session-1', 'secondary', cancelled) is False


def test_remote_unauthorized_socket_cannot_attach_existing_ssh_terminal():
    flask_client = standterm.app.test_client()
    response = flask_client.get('/?token=' + standterm.ACCESS_TOKEN)
    assert response.status_code == 200
    local_client = make_socket_client(flask_client)
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    bridge.connection_type = standterm.CONNECTION_TYPE_SSH
    remote_client = make_socket_client(flask_client)
    remote_sid = current_sid_for_session(session_token)
    standterm.socket_client_ips[remote_sid] = '172.20.0.1'
    standterm.socket_browser_authorized[remote_sid] = False

    remote_client.emit('list_terminals')
    terminal_list = last_payload(remote_client, 'terminal_list')
    assert terminal_list['terminals'] == []

    remote_client.emit('ssh_input', {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'data': 'whoami\n',
    })
    assert bridge.writes == []
    denied = last_payload(remote_client, 'ssh_output')
    assert denied['message_type'] == 'connection_error'
    assert denied['error_code'] == 'ssh_remote_unauthorized'

    remote_client.disconnect()
    local_client.disconnect()


def test_browser_authorization_success_refreshes_visible_terminal_list():
    original_verify_browser_signature = standterm.verify_browser_signature
    flask_client = standterm.app.test_client()
    response = flask_client.get('/?token=' + standterm.ACCESS_TOKEN)
    assert response.status_code == 200
    client = make_socket_client(flask_client)
    session_token = current_session_token()
    sid = current_sid_for_session(session_token)
    bridge = add_dummy_bridge(session_token)
    bridge.connection_type = standterm.CONNECTION_TYPE_SSH
    standterm.socket_client_ips[sid] = '172.20.0.1'
    standterm.socket_browser_authorized[sid] = False
    standterm.socket_browser_identities[sid] = {
        'browser_id': 'browser-id',
        'public_key': 'public-key',
    }
    standterm.socket_browser_auth_challenges[sid] = 'nonce'
    standterm.verify_browser_signature = lambda public_key, nonce, signature: True
    client.get_received()
    try:
        client.emit('browser_auth_signature', {'signature': 'signature'})
        events = client.get_received()
        authorization_events = [
            event for event in events
            if event['name'] == 'browser_authorization_status'
        ]
        terminal_list_events = [
            event for event in events
            if event['name'] == 'terminal_list'
        ]
        assert authorization_events[-1]['args'][0]['status'] == 'authorized'
        assert terminal_list_events[-1]['args'][0]['terminals'][0]['terminal_id'] == standterm.TERMINAL_ID_MAIN
        assert standterm.socket_browser_authorized[sid] is True
    finally:
        standterm.verify_browser_signature = original_verify_browser_signature
        client.disconnect()


def test_settings_capabilities_are_separate_from_local_resource_access():
    original_is_wsl = standterm.is_wsl
    original_get_wsl_host_addresses = standterm.get_wsl_host_addresses
    original_get_wsl_ip = standterm.get_wsl_ip
    original_standterm_env = standterm.os.environ.get('STANDTERM_TRUST_WSL_CLIENT_IPS')
    try:
        standterm.is_wsl = lambda: True
        standterm.get_wsl_host_addresses = lambda: {standterm.ipaddress.ip_address('172.20.0.1')}
        standterm.get_wsl_ip = lambda: '172.20.5.10'
        standterm.os.environ.pop('STANDTERM_TRUST_WSL_CLIENT_IPS', None)

        assert standterm.is_settings_view_allowed_for_client('172.20.0.1', browser_authorized=False) is False
        assert standterm.is_settings_view_allowed_for_client('172.20.0.1', browser_authorized=True) is True
        assert standterm.is_settings_update_low_risk_allowed_for_client('172.20.0.1', browser_authorized=True) is False
        assert standterm.is_settings_update_high_risk_allowed_for_client('127.0.0.1', browser_authorized=True) is False
        assert standterm.is_settings_update_low_risk_allowed_for_client('127.0.0.1', browser_authorized=False) is True
    finally:
        standterm.is_wsl = original_is_wsl
        standterm.get_wsl_host_addresses = original_get_wsl_host_addresses
        standterm.get_wsl_ip = original_get_wsl_ip
        if original_standterm_env is None:
            standterm.os.environ.pop('STANDTERM_TRUST_WSL_CLIENT_IPS', None)
        else:
            standterm.os.environ['STANDTERM_TRUST_WSL_CLIENT_IPS'] = original_standterm_env


def test_readonly_settings_snapshot_socket_event_is_typed():
    client = make_client()

    client.emit(standterm.SETTINGS_EVENT_SNAPSHOT_REQUEST)
    snapshot = last_payload(client, standterm.SETTINGS_EVENT_SNAPSHOT)
    assert snapshot['status'] == 'ok'
    assert snapshot['settings_version'] == standterm.SETTINGS_VERSION
    assert snapshot['schema_version'] == standterm.SETTINGS_VERSION
    assert snapshot['settings_schema_version'] == standterm.SETTINGS_VERSION
    assert len(snapshot['settings_schema_digest']) == 64
    assert snapshot['settings_versions']['schema_digest'] == snapshot['settings_schema_digest']
    assert snapshot['read_only'] is False
    assert snapshot['capabilities'][standterm.CAPABILITY_SETTINGS_VIEW]['allowed'] is True
    assert snapshot['capabilities'][standterm.CAPABILITY_SETTINGS_UPDATE_HIGH_RISK]['allowed'] is False
    assert snapshot['capabilities'][standterm.CAPABILITY_SETTINGS_AUTH_MANAGE]['allowed'] is True
    assert snapshot['effective_settings']['default_connection_type'] in {
        standterm.CONNECTION_TYPE_SSH,
        standterm.CONNECTION_TYPE_LOCAL_SHELL,
        standterm.CONNECTION_TYPE_UART,
    }
    assert snapshot['mutable_settings'][standterm.SETTING_DEFAULT_CONNECTION_TYPE]['risk_level'] == 'low'
    assert snapshot['mutable_settings'][standterm.SETTING_UART_DEFAULT_BAUD_RATE]['value'] == standterm.DEFAULT_UART_BAUD_RATE
    assert snapshot['mutable_settings'][standterm.SETTING_UART_DEFAULT_BAUD_RATE]['apply_scope'] == 'next_connection'
    assert snapshot['effective_settings'][standterm.SETTING_UART_DEFAULT_BAUD_RATE] == standterm.DEFAULT_UART_BAUD_RATE
    assert snapshot['settings_schema']['core'][0]['setting_key'] == standterm.SETTING_DEFAULT_CONNECTION_TYPE
    assert snapshot['settings_schema']['core'][0]['mutable'] is True
    assert snapshot['settings_schema']['core'][0]['storage_owner'] == 'core'
    assert [item['connection_type'] for item in snapshot['effective_settings']['connection_types']]
    assert 'authorized_dir' not in snapshot['effective_settings']

    client.disconnect()


def test_backend_settings_schema_is_declared_and_typed():
    original_is_wsl = standterm.is_wsl
    try:
        standterm.is_wsl = lambda: True
        schema = standterm.TERMINAL_BACKEND_REGISTRY.build_settings_schema()
    finally:
        standterm.is_wsl = original_is_wsl

    by_key = {item['setting_key']: item for item in schema}
    assert by_key['ssh.default_host']['connection_type'] == standterm.CONNECTION_TYPE_SSH
    assert by_key['ssh.default_host']['apply_scope'] == 'next_connection'
    assert by_key['ssh.default_host']['mutable'] is True
    assert by_key['ssh.default_port']['value_type'] == 'integer'
    assert by_key['ssh.default_port']['mutable'] is True
    assert by_key['ssh.default_user']['mutable'] is True
    assert by_key['local_shell.default_kind']['allowed_values'] == ['bash', 'cmd', 'powershell']
    assert by_key['local_shell.default_kind']['apply_scope'] == 'next_connection'
    assert by_key['local_shell.default_kind']['mutable'] is True
    assert by_key['local_shell.default_kind']['storage_owner'] == 'core'
    assert by_key['local_shell.remote_access']['risk_level'] == 'high'
    assert by_key['local_shell.remote_access']['apply_scope'] == 'restart'
    assert by_key['uart.default_baud_rate']['allowed_values'] == standterm.UART_BAUD_RATES
    assert by_key['uart.default_baud_rate']['mutable'] is True
    assert by_key['uart.default_baud_rate']['storage_owner'] == 'core'
    assert by_key['uart.manual_port_policy']['required_capability'] == standterm.CAPABILITY_SETTINGS_UPDATE_HIGH_RISK
    assert all('required_capability' in item for item in schema)
    assert all('value' not in item for item in schema)
    assert [item['setting_key'] for item in schema if item['mutable']] == [
        standterm.SETTING_SSH_DEFAULT_HOST,
        standterm.SETTING_SSH_DEFAULT_PORT,
        standterm.SETTING_SSH_DEFAULT_USER,
        standterm.SETTING_LOCAL_SHELL_DEFAULT_KIND,
        standterm.SETTING_UART_DEFAULT_BAUD_RATE,
    ]


def test_backend_settings_schema_rejects_unsafe_capability_mapping():
    class FakePlugin:
        connection_type = 'fake'
        label = 'Fake'

        def get_settings_schema(self):
            return [{
                'setting_key': 'fake.remote_access',
                'value_type': 'boolean',
                'risk_level': 'high',
                'required_capability': standterm.CAPABILITY_SETTINGS_UPDATE_LOW_RISK,
            }]

    registry = standterm.TerminalBackendRegistry(
        [FakePlugin()],
        lambda value: value,
        known_settings_capabilities=standterm.SETTINGS_KNOWN_UPDATE_CAPABILITIES,
        risk_capability_rules=standterm.SETTINGS_RISK_CAPABILITY_RULES,
    )
    try:
        registry.build_settings_schema()
    except ValueError as exc:
        assert 'mismatched setting risk/capability' in str(exc)
    else:
        raise AssertionError('unsafe high-risk capability mapping was accepted')


def get_start_field(option, field_name):
    matches = [
        field for field in option['start_fields']
        if field['name'] == field_name
    ]
    assert len(matches) == 1, field_name
    return matches[0]


def get_policy_option(policy, connection_type):
    matches = [
        option for option in policy['connection_options']
        if option['connection_type'] == connection_type
    ]
    assert len(matches) == 1, connection_type
    return matches[0]


def test_backend_start_form_schema_is_declared_and_typed():
    original_is_wsl = standterm.is_wsl
    try:
        standterm.is_wsl = lambda: True
        context = standterm.BackendPolicyContext(
            client_ip='127.0.0.1',
            browser_authorized=False,
            settings_snapshot={
                standterm.SETTING_SSH_DEFAULT_HOST: 'runtime-host',
                standterm.SETTING_SSH_DEFAULT_PORT: 2200,
                standterm.SETTING_SSH_DEFAULT_USER: 'runtime-user',
                standterm.SETTING_LOCAL_SHELL_DEFAULT_KIND: standterm.LOCAL_SHELL_KIND_POWERSHELL,
                standterm.SETTING_UART_DEFAULT_BAUD_RATE: 230400,
            },
        )
        # Keep the base schema deterministic; optional Windows fields have dedicated coverage.
        with patch('terminal_backends.ssh.windows_network_executable', return_value=None):
            options = standterm.TERMINAL_BACKEND_REGISTRY.build_policy_options(context=context)
    finally:
        standterm.is_wsl = original_is_wsl

    by_connection = {item['connection_type']: item for item in options}
    ssh_fields = by_connection[standterm.CONNECTION_TYPE_SSH]['start_fields']
    assert [field['name'] for field in ssh_fields] == ['host', 'port', 'username', 'password']
    assert get_start_field(by_connection[standterm.CONNECTION_TYPE_SSH], 'host')['value_type'] == 'string'
    assert get_start_field(by_connection[standterm.CONNECTION_TYPE_SSH], 'host')['default_value'] == 'runtime-host'
    assert get_start_field(by_connection[standterm.CONNECTION_TYPE_SSH], 'port')['default_value'] == 2200
    assert get_start_field(by_connection[standterm.CONNECTION_TYPE_SSH], 'username')['default_value'] == 'runtime-user'
    assert get_start_field(by_connection[standterm.CONNECTION_TYPE_SSH], 'port')['min_value'] == 1
    assert get_start_field(by_connection[standterm.CONNECTION_TYPE_SSH], 'port')['max_value'] == 65535
    password_field = get_start_field(by_connection[standterm.CONNECTION_TYPE_SSH], 'password')
    assert password_field['input_type'] == 'password'
    assert password_field['secret'] is True
    assert 'default_value' not in password_field

    local_shell_field = get_start_field(by_connection[standterm.CONNECTION_TYPE_LOCAL_SHELL], 'local_shell_kind')
    assert local_shell_field['value_type'] == 'enum'
    assert local_shell_field['input_type'] == 'select'
    assert local_shell_field['default_value'] == standterm.LOCAL_SHELL_KIND_POWERSHELL
    assert [option['value'] for option in local_shell_field['options']] == ['bash', 'cmd', 'powershell']
    assert all('default' not in option for option in local_shell_field['options'])

    uart_field = get_start_field(by_connection[standterm.CONNECTION_TYPE_UART], 'baud_rate')
    assert uart_field['value_type'] == 'integer'
    assert uart_field['input_type'] == 'select'
    assert uart_field['default_value'] == 230400
    assert [option['value'] for option in uart_field['options']] == standterm.UART_BAUD_RATES
    assert all('default' not in option for option in uart_field['options'])


def test_backend_start_form_schema_rejects_malformed_fields():
    class FakePlugin(standterm.TerminalBackendPlugin):
        connection_type = 'fake'
        label = 'Fake'

        def __init__(self, fields):
            self._fields = fields

        def get_start_form_schema(self, context=None):
            return self._fields

    def build_policy(fields):
        registry = standterm.TerminalBackendRegistry([FakePlugin(fields)], lambda value: value)
        return registry.build_policy_options()

    invalid_cases = [
        ([object()], 'invalid start field schema'),
        ([{
            'name': 'bad-name',
            'value_type': 'string',
            'input_type': 'text',
        }], 'invalid start field name'),
        ([{
            'name': 'field',
            'value_type': 'object',
            'input_type': 'text',
        }], 'invalid start field value type'),
        ([{
            'name': 'field',
            'value_type': 'integer',
            'input_type': 'password',
        }], 'invalid password field type'),
        ([{
            'name': 'field',
            'value_type': 'string',
            'input_type': 'text',
            'required': 'yes',
        }], 'invalid start field flag'),
        ([{
            'name': 'field',
            'value_type': 'string',
            'input_type': 'select',
            'options': [{'value': 'a', 'default': True}],
        }], 'unknown start field option metadata'),
        ([{
            'name': 'field',
            'value_type': 'string',
            'input_type': 'text',
        }, {
            'name': 'field',
            'value_type': 'string',
            'input_type': 'text',
        }], 'duplicate start field'),
    ]
    for fields, expected_error in invalid_cases:
        try:
            build_policy(fields)
        except ValueError as exc:
            assert expected_error in str(exc)
        else:
            raise AssertionError(f'malformed start field was accepted: {expected_error}')

    policy = build_policy([{
        'name': 'token',
        'value_type': 'string',
        'input_type': 'password',
        'default_value': 'leak',
        'secret': True,
    }])
    field = policy[0]['start_fields'][0]
    assert field['secret'] is True
    assert 'default_value' not in field


def test_settings_snapshot_exposes_plugin_schema_without_high_risk_write():
    client = make_client()

    client.emit(standterm.SETTINGS_EVENT_SNAPSHOT_REQUEST)
    snapshot = last_payload(client, standterm.SETTINGS_EVENT_SNAPSHOT)
    plugin_schema = snapshot['settings_schema']['plugins']
    by_key = {item['setting_key']: item for item in plugin_schema}

    assert by_key['uart.remote_access']['risk_level'] == 'high'
    assert by_key['uart.remote_access']['required_capability'] == standterm.CAPABILITY_SETTINGS_UPDATE_HIGH_RISK
    assert snapshot['capabilities'][standterm.CAPABILITY_SETTINGS_UPDATE_HIGH_RISK]['allowed'] is False
    assert standterm.SETTING_DEFAULT_CONNECTION_TYPE in snapshot['mutable_settings']
    assert standterm.SETTING_SSH_DEFAULT_HOST in snapshot['mutable_settings']
    assert standterm.SETTING_SSH_DEFAULT_PORT in snapshot['mutable_settings']
    assert standterm.SETTING_SSH_DEFAULT_USER in snapshot['mutable_settings']
    assert 'uart.remote_access' not in snapshot['mutable_settings']
    assert 'local_shell.remote_access' not in snapshot['mutable_settings']

    client.disconnect()


def test_settings_snapshot_requires_local_or_browser_authorized_client():
    client = make_client()
    session_token = current_session_token()
    sid = current_sid_for_session(session_token)

    standterm.socket_client_ips[sid] = '203.0.113.10'
    standterm.socket_browser_authorized[sid] = False
    client.emit(standterm.SETTINGS_EVENT_SNAPSHOT_REQUEST)
    denied = last_payload(client, standterm.SETTINGS_EVENT_SNAPSHOT)
    assert denied['status'] == 'failed'
    assert denied['error_code'] == 'settings_view_unauthorized'

    standterm.socket_browser_authorized[sid] = True
    client.emit(standterm.SETTINGS_EVENT_SNAPSHOT_REQUEST)
    allowed = last_payload(client, standterm.SETTINGS_EVENT_SNAPSHOT)
    assert allowed['status'] == 'ok'
    assert allowed['capabilities'][standterm.CAPABILITY_SETTINGS_VIEW]['allowed'] is True
    assert allowed['capabilities'][standterm.CAPABILITY_SETTINGS_UPDATE_LOW_RISK]['allowed'] is False

    client.disconnect()


def test_low_risk_settings_update_is_versioned_and_audited():
    client = make_client()

    client.emit(standterm.SETTINGS_EVENT_SNAPSHOT_REQUEST)
    snapshot = last_payload(client, standterm.SETTINGS_EVENT_SNAPSHOT)
    assert snapshot['settings_version'] == 1

    client.emit(standterm.SETTINGS_EVENT_UPDATE_REQUEST, {
        'request_id': 'settings-schema-stale',
        'setting_key': standterm.SETTING_DEFAULT_CONNECTION_TYPE,
        'value': standterm.CONNECTION_TYPE_SSH,
        'expected_version': snapshot['settings_version'],
        'expected_schema_digest': '0' * 64,
    })
    schema_stale = last_payload(client, standterm.SETTINGS_EVENT_UPDATE_RESULT)
    assert schema_stale['status'] == 'failed'
    assert schema_stale['error_code'] == 'settings_schema_conflict'
    assert schema_stale['settings_version'] == 1

    target = standterm.CONNECTION_TYPE_SSH
    client.emit(standterm.SETTINGS_EVENT_UPDATE_REQUEST, {
        'request_id': 'settings-update-ok',
        'setting_key': standterm.SETTING_DEFAULT_CONNECTION_TYPE,
        'value': target,
        'expected_version': snapshot['settings_version'],
        'expected_schema_digest': snapshot['settings_schema_digest'],
    })
    result = last_payload(client, standterm.SETTINGS_EVENT_UPDATE_RESULT)
    assert result['status'] == 'ok'
    assert result['setting_key'] == standterm.SETTING_DEFAULT_CONNECTION_TYPE
    assert result['value'] == target
    assert result['settings_version'] == 2

    client.emit(standterm.SETTINGS_EVENT_UPDATE_REQUEST, {
        'request_id': 'settings-update-stale',
        'setting_key': standterm.SETTING_DEFAULT_CONNECTION_TYPE,
        'value': standterm.CONNECTION_TYPE_LOCAL_SHELL,
        'expected_version': 1,
    })
    stale = last_payload(client, standterm.SETTINGS_EVENT_UPDATE_RESULT)
    assert stale['status'] == 'failed'
    assert stale['error_code'] == 'settings_version_conflict'

    events = standterm.settings_audit_store.get_recent()
    assert any(event['event_type'] == standterm.SETTINGS_AUDIT_UPDATE_SUCCEEDED for event in events)
    assert any(
        event['event_type'] == standterm.SETTINGS_AUDIT_UPDATE_FAILED
        and event.get('error_code') == 'settings_version_conflict'
        for event in events
    )

    client.disconnect()


def test_ssh_defaults_runtime_update_uses_plugin_validation_and_policy_context():
    client = make_client()

    client.emit(standterm.SETTINGS_EVENT_SNAPSHOT_REQUEST)
    snapshot = last_payload(client, standterm.SETTINGS_EVENT_SNAPSHOT)
    assert snapshot['mutable_settings'][standterm.SETTING_SSH_DEFAULT_HOST]['value'] == standterm.SSH_HOST
    assert snapshot['mutable_settings'][standterm.SETTING_SSH_DEFAULT_PORT]['value'] == standterm.SSH_PORT
    assert snapshot['mutable_settings'][standterm.SETTING_SSH_DEFAULT_USER]['value'] == standterm.SSH_USER

    updates = [
        ('ssh-host-ok', standterm.SETTING_SSH_DEFAULT_HOST, 'example.test'),
        ('ssh-port-ok', standterm.SETTING_SSH_DEFAULT_PORT, '2201'),
        ('ssh-user-ok', standterm.SETTING_SSH_DEFAULT_USER, 'operator'),
    ]
    expected_version = snapshot['settings_version']
    schema_digest = snapshot['settings_schema_digest']
    for request_id, setting_key, value in updates:
        client.emit(standterm.SETTINGS_EVENT_UPDATE_REQUEST, {
            'request_id': request_id,
            'setting_key': setting_key,
            'value': value,
            'expected_version': expected_version,
            'expected_schema_digest': schema_digest,
        })
        result = last_payload(client, standterm.SETTINGS_EVENT_UPDATE_RESULT)
        assert result['status'] == 'ok'
        assert result['setting_key'] == setting_key
        expected_version = result['settings_version']
        schema_digest = result['settings_schema_digest']

    client.emit(standterm.SETTINGS_EVENT_SNAPSHOT_REQUEST)
    updated = last_payload(client, standterm.SETTINGS_EVENT_SNAPSHOT)
    assert updated['mutable_settings'][standterm.SETTING_SSH_DEFAULT_HOST]['value'] == 'example.test'
    assert updated['mutable_settings'][standterm.SETTING_SSH_DEFAULT_PORT]['value'] == 2201
    assert updated['mutable_settings'][standterm.SETTING_SSH_DEFAULT_USER]['value'] == 'operator'
    assert updated['effective_settings'][standterm.SETTING_SSH_DEFAULT_HOST] == 'example.test'
    assert updated['effective_settings'][standterm.SETTING_SSH_DEFAULT_PORT] == 2201
    assert updated['effective_settings'][standterm.SETTING_SSH_DEFAULT_USER] == 'operator'

    with standterm.app.test_request_context('/'):
        policy = standterm.build_terminal_policy(browser_authorized=False, client_ip='127.0.0.1')
    ssh_option = next(
        item for item in policy['connection_options']
        if item['connection_type'] == standterm.CONNECTION_TYPE_SSH
    )
    assert get_start_field(ssh_option, 'host')['default_value'] == 'example.test'
    assert get_start_field(ssh_option, 'port')['default_value'] == 2201
    assert get_start_field(ssh_option, 'username')['default_value'] == 'operator'

    payload, error = standterm.validate_start_ssh_payload(
        {
            'connection_type': standterm.CONNECTION_TYPE_SSH,
            'terminal_id': standterm.TERMINAL_ID_MAIN,
            'password': '',
        },
        client_ip='127.0.0.1',
        browser_authorized=False,
    )
    assert error is None
    assert payload['host'] == 'example.test'
    assert payload['port'] == 2201
    assert payload['username'] == 'operator'

    client.emit(standterm.SETTINGS_EVENT_UPDATE_REQUEST, {
        'request_id': 'ssh-port-invalid',
        'setting_key': standterm.SETTING_SSH_DEFAULT_PORT,
        'value': 70000,
        'expected_version': standterm.get_runtime_settings_version(),
        'expected_schema_digest': updated['settings_schema_digest'],
    })
    invalid = last_payload(client, standterm.SETTINGS_EVENT_UPDATE_RESULT)
    assert invalid['status'] == 'failed'
    assert invalid['error_code'] == 'settings_invalid_value'

    events = standterm.settings_audit_store.get_recent()
    assert any(
        event['event_type'] == standterm.SETTINGS_AUDIT_UPDATE_SUCCEEDED
        and event.get('setting_key') == standterm.SETTING_SSH_DEFAULT_HOST
        and event.get('new_value') == 'example.test'
        for event in events
    )

    client.disconnect()


def test_uart_default_baud_rate_runtime_update_uses_plugin_validation():
    client = make_client()

    client.emit(standterm.SETTINGS_EVENT_SNAPSHOT_REQUEST)
    snapshot = last_payload(client, standterm.SETTINGS_EVENT_SNAPSHOT)
    assert snapshot['mutable_settings'][standterm.SETTING_UART_DEFAULT_BAUD_RATE]['value'] == standterm.DEFAULT_UART_BAUD_RATE

    target = 230400
    client.emit(standterm.SETTINGS_EVENT_UPDATE_REQUEST, {
        'request_id': 'uart-baud-ok',
        'setting_key': standterm.SETTING_UART_DEFAULT_BAUD_RATE,
        'value': str(target),
        'expected_version': snapshot['settings_version'],
        'expected_schema_digest': snapshot['settings_schema_digest'],
    })
    result = last_payload(client, standterm.SETTINGS_EVENT_UPDATE_RESULT)
    assert result['status'] == 'ok'
    assert result['setting_key'] == standterm.SETTING_UART_DEFAULT_BAUD_RATE
    assert result['value'] == target
    assert result['settings_version'] == 2

    client.emit(standterm.SETTINGS_EVENT_SNAPSHOT_REQUEST)
    updated = last_payload(client, standterm.SETTINGS_EVENT_SNAPSHOT)
    assert updated['mutable_settings'][standterm.SETTING_UART_DEFAULT_BAUD_RATE]['value'] == target
    assert updated['effective_settings'][standterm.SETTING_UART_DEFAULT_BAUD_RATE] == target

    with standterm.app.test_request_context('/'):
        policy = standterm.build_terminal_policy(browser_authorized=False, client_ip='127.0.0.1')
    uart_option = next(
        item for item in policy['connection_options']
        if item['connection_type'] == standterm.CONNECTION_TYPE_UART
    )
    assert uart_option['default_baud_rate'] == target
    assert get_start_field(uart_option, 'baud_rate')['default_value'] == target

    client.emit(standterm.SETTINGS_EVENT_UPDATE_REQUEST, {
        'request_id': 'uart-baud-invalid',
        'setting_key': standterm.SETTING_UART_DEFAULT_BAUD_RATE,
        'value': 12345,
        'expected_version': standterm.get_runtime_settings_version(),
        'expected_schema_digest': updated['settings_schema_digest'],
    })
    invalid = last_payload(client, standterm.SETTINGS_EVENT_UPDATE_RESULT)
    assert invalid['status'] == 'failed'
    assert invalid['error_code'] == 'settings_invalid_value'

    events = standterm.settings_audit_store.get_recent()
    assert any(
        event['event_type'] == standterm.SETTINGS_AUDIT_UPDATE_SUCCEEDED
        and event.get('setting_key') == standterm.SETTING_UART_DEFAULT_BAUD_RATE
        and event.get('storage_owner') == 'core'
        for event in events
    )

    client.disconnect()


def test_refresh_terminal_policy_can_force_uart_port_rescan():
    original_scan_serial_ports = standterm.scan_serial_ports
    scan_results = [
        [{
            'device': 'COM3',
            'label': 'COM3 (Windows)',
            'description': 'Windows serial port',
            'hwid': '',
            'backend': 'windows',
        }],
        [{
            'device': 'COM4',
            'label': 'COM4 (Windows)',
            'description': 'Windows serial port',
            'hwid': '',
            'backend': 'windows',
        }],
    ]
    scan_calls = []

    def fake_scan_serial_ports():
        index = min(len(scan_calls), len(scan_results) - 1)
        scan_calls.append(index)
        return [dict(port) for port in scan_results[index]]

    try:
        standterm.scan_serial_ports = fake_scan_serial_ports
        standterm.serial_port_cache['expires_at'] = 0
        standterm.serial_port_cache['ports'] = []

        client = make_client()
        client.get_received()

        client.emit('refresh_terminal_policy')
        cached_policy = last_payload(client, 'terminal_policy')
        cached_uart = get_policy_option(cached_policy, standterm.CONNECTION_TYPE_UART)
        assert [port['device'] for port in cached_uart['available_ports']] == ['COM3']
        assert len(scan_calls) == 1

        client.emit('refresh_terminal_policy', {'refresh_serial_ports': True})
        fresh_policy = last_payload(client, 'terminal_policy')
        fresh_uart = get_policy_option(fresh_policy, standterm.CONNECTION_TYPE_UART)
        assert [port['device'] for port in fresh_uart['available_ports']] == ['COM4']
        assert len(scan_calls) == 2

        client.disconnect()
    finally:
        standterm.scan_serial_ports = original_scan_serial_ports


def test_local_shell_default_kind_runtime_update_uses_policy_context():
    original_is_wsl = standterm.is_wsl
    try:
        standterm.is_wsl = lambda: True
        client = make_client()

        client.emit(standterm.SETTINGS_EVENT_SNAPSHOT_REQUEST)
        snapshot = last_payload(client, standterm.SETTINGS_EVENT_SNAPSHOT)
        assert snapshot['mutable_settings'][standterm.SETTING_LOCAL_SHELL_DEFAULT_KIND]['value'] == standterm.LOCAL_SHELL_KIND_BASH

        client.emit(standterm.SETTINGS_EVENT_UPDATE_REQUEST, {
            'request_id': 'local-shell-kind-ok',
            'setting_key': standterm.SETTING_LOCAL_SHELL_DEFAULT_KIND,
            'value': standterm.LOCAL_SHELL_KIND_POWERSHELL,
            'expected_version': snapshot['settings_version'],
            'expected_schema_digest': snapshot['settings_schema_digest'],
        })
        events = client.get_received()
        update_results = [
            event['args'][0] for event in events
            if event['name'] == standterm.SETTINGS_EVENT_UPDATE_RESULT
        ]
        assert update_results[-1]['status'] == 'ok'
        assert update_results[-1]['setting_key'] == standterm.SETTING_LOCAL_SHELL_DEFAULT_KIND
        assert update_results[-1]['value'] == standterm.LOCAL_SHELL_KIND_POWERSHELL

        policies = [
            event['args'][0] for event in events
            if event['name'] == 'terminal_policy'
        ]
        assert policies
        local_shell_option = next(
            item for item in policies[-1]['connection_options']
            if item['connection_type'] == standterm.CONNECTION_TYPE_LOCAL_SHELL
        )
        assert local_shell_option['default_shell_kind'] == standterm.LOCAL_SHELL_KIND_POWERSHELL

        with standterm.app.test_request_context('/'):
            policy = standterm.build_terminal_policy(browser_authorized=False, client_ip='127.0.0.1')
        local_shell_option = next(
            item for item in policy['connection_options']
            if item['connection_type'] == standterm.CONNECTION_TYPE_LOCAL_SHELL
        )
        assert local_shell_option['default_shell_kind'] == standterm.LOCAL_SHELL_KIND_POWERSHELL
        assert get_start_field(local_shell_option, 'local_shell_kind')['default_value'] == standterm.LOCAL_SHELL_KIND_POWERSHELL

        payload, error = standterm.validate_start_ssh_payload(
            {
                'connection_type': standterm.CONNECTION_TYPE_LOCAL_SHELL,
                'terminal_id': standterm.TERMINAL_ID_MAIN,
            },
            client_ip='127.0.0.1',
            browser_authorized=False,
        )
        assert error is None
        assert payload['local_shell_config']['shell_kind'] == standterm.LOCAL_SHELL_KIND_POWERSHELL

        payload, error = standterm.validate_start_ssh_payload(
            {
                'connection_type': standterm.CONNECTION_TYPE_LOCAL_SHELL,
                'terminal_id': standterm.TERMINAL_ID_MAIN,
                'local_shell_kind': standterm.LOCAL_SHELL_KIND_CMD,
            },
            client_ip='127.0.0.1',
            browser_authorized=False,
        )
        assert error is None
        assert payload['local_shell_config']['shell_kind'] == standterm.LOCAL_SHELL_KIND_CMD

        client.emit(standterm.SETTINGS_EVENT_UPDATE_REQUEST, {
            'request_id': 'local-shell-kind-invalid',
            'setting_key': standterm.SETTING_LOCAL_SHELL_DEFAULT_KIND,
            'value': 'zsh',
            'expected_version': standterm.get_runtime_settings_version(),
            'expected_schema_digest': update_results[-1]['settings_schema_digest'],
        })
        invalid = last_payload(client, standterm.SETTINGS_EVENT_UPDATE_RESULT)
        assert invalid['status'] == 'failed'
        assert invalid['error_code'] == 'settings_invalid_value'

        events = standterm.settings_audit_store.get_recent()
        assert any(
            event['event_type'] == standterm.SETTINGS_AUDIT_UPDATE_SUCCEEDED
            and event.get('setting_key') == standterm.SETTING_LOCAL_SHELL_DEFAULT_KIND
            and event.get('new_value') == standterm.LOCAL_SHELL_KIND_POWERSHELL
            for event in events
        )

        client.disconnect()
    finally:
        standterm.is_wsl = original_is_wsl


def test_local_shell_default_kind_is_readonly_outside_wsl():
    original_is_wsl = standterm.is_wsl
    try:
        standterm.is_wsl = lambda: False
        client = make_client()

        client.emit(standterm.SETTINGS_EVENT_SNAPSHOT_REQUEST)
        snapshot = last_payload(client, standterm.SETTINGS_EVENT_SNAPSHOT)
        by_key = {
            item['setting_key']: item
            for item in snapshot['settings_schema']['plugins']
        }
        assert by_key[standterm.SETTING_LOCAL_SHELL_DEFAULT_KIND]['mutable'] is False
        assert standterm.SETTING_LOCAL_SHELL_DEFAULT_KIND not in snapshot['mutable_settings']

        client.emit(standterm.SETTINGS_EVENT_UPDATE_REQUEST, {
            'request_id': 'local-shell-kind-non-wsl',
            'setting_key': standterm.SETTING_LOCAL_SHELL_DEFAULT_KIND,
            'value': standterm.LOCAL_SHELL_KIND_CMD,
            'expected_version': snapshot['settings_version'],
            'expected_schema_digest': snapshot['settings_schema_digest'],
        })
        denied = last_payload(client, standterm.SETTINGS_EVENT_UPDATE_RESULT)
        assert denied['status'] == 'failed'
        assert denied['error_code'] == 'settings_not_mutable'

        client.disconnect()
    finally:
        standterm.is_wsl = original_is_wsl


def test_restart_and_high_risk_settings_are_not_low_risk_mutable():
    client = make_client()

    client.emit(standterm.SETTINGS_EVENT_SNAPSHOT_REQUEST)
    snapshot = last_payload(client, standterm.SETTINGS_EVENT_SNAPSHOT)
    mutable_keys = set(snapshot['mutable_settings'])
    schema_items = snapshot['settings_schema']['core'] + snapshot['settings_schema']['plugins']
    for item in schema_items:
        if item.get('restart_required') or item.get('apply_scope') == 'restart':
            assert item['setting_key'] not in mutable_keys

    for setting_key, value in (
        ('local_shell.remote_access', True),
        ('uart.remote_access', True),
        ('uart.manual_port_policy', 'manual'),
        ('ssh.localhost_key_setup_action', True),
    ):
        client.emit(standterm.SETTINGS_EVENT_UPDATE_REQUEST, {
            'request_id': f'{setting_key}-denied',
            'setting_key': setting_key,
            'value': value,
            'expected_version': standterm.get_runtime_settings_version(),
            'expected_schema_digest': snapshot['settings_schema_digest'],
        })
        denied = last_payload(client, standterm.SETTINGS_EVENT_UPDATE_RESULT)
        assert denied['status'] == 'failed'
        assert denied['error_code'] in {'settings_not_mutable', 'settings_capability_not_supported'}

    client.disconnect()


def test_remote_browser_authorization_alone_cannot_update_settings():
    client = make_client()
    session_token = current_session_token()
    sid = current_sid_for_session(session_token)

    standterm.socket_client_ips[sid] = '203.0.113.10'
    standterm.socket_browser_authorized[sid] = True
    client.emit(standterm.SETTINGS_EVENT_UPDATE_REQUEST, {
        'request_id': 'settings-remote-denied',
        'setting_key': standterm.SETTING_DEFAULT_CONNECTION_TYPE,
        'value': standterm.CONNECTION_TYPE_SSH,
        'expected_version': standterm.get_runtime_settings_version(),
    })
    denied = last_payload(client, standterm.SETTINGS_EVENT_UPDATE_RESULT)
    assert denied['status'] == 'failed'
    assert denied['error_code'] == 'settings_admin_grant_required'

    client.disconnect()


def test_settings_admin_grant_is_scoped_and_revocable():
    client = make_client()
    session_token = current_session_token()
    sid = current_sid_for_session(session_token)
    standterm.socket_browser_identities[sid] = {
        'browser_id': 'a' * 64,
        'public_key': 'public-key',
    }

    client.emit(standterm.SETTINGS_EVENT_ADMIN_GRANT_REQUEST, {
        'capability': standterm.CAPABILITY_SETTINGS_UPDATE_LOW_RISK,
    })
    grant = last_payload(client, standterm.SETTINGS_EVENT_ADMIN_GRANT_RESULT)
    assert grant['status'] == 'ok'
    assert standterm.CAPABILITY_SETTINGS_UPDATE_LOW_RISK in grant['capabilities']

    standterm.socket_client_ips[sid] = '203.0.113.10'
    standterm.socket_browser_authorized[sid] = True
    client.emit(standterm.SETTINGS_EVENT_UPDATE_REQUEST, {
        'request_id': 'settings-grant-client-mismatch',
        'setting_key': standterm.SETTING_DEFAULT_CONNECTION_TYPE,
        'value': standterm.CONNECTION_TYPE_SSH,
        'expected_version': standterm.get_runtime_settings_version(),
        'grant_id': grant['grant_id'],
    })
    denied = last_payload(client, standterm.SETTINGS_EVENT_UPDATE_RESULT)
    assert denied['status'] == 'failed'
    assert denied['error_code'] == 'settings_admin_grant_client_mismatch'

    standterm.socket_client_ips[sid] = '127.0.0.1'
    client.emit(standterm.SETTINGS_EVENT_ADMIN_GRANT_REVOKE, {
        'grant_id': grant['grant_id'],
    })
    revoked = last_payload(client, standterm.SETTINGS_EVENT_ADMIN_GRANT_RESULT)
    assert revoked['status'] == 'ok'
    assert revoked['revoked'] is True

    events = standterm.settings_audit_store.get_recent()
    assert any(event['event_type'] == standterm.SETTINGS_AUDIT_GRANT_CREATED for event in events)
    assert any(event['event_type'] == standterm.SETTINGS_AUDIT_GRANT_REVOKED for event in events)

    client.disconnect()


def test_ssh_backend_action_contract_uses_public_bridge_method():
    action_store = standterm.BackendActionStore(time_func=lambda: 1000)
    calls = []

    class ActionBridge:
        def prepare_backend_action(self, action_type, payload, expires_at, message=None, question=None):
            calls.append((action_type, payload, expires_at, message, question))
            return standterm.BackendAction(
                action_type=action_type,
                terminal_id=payload['terminal_id'],
                metadata={'username': payload['username'], 'key_entry': {'line': 'ssh-ed25519 AAAA test'}},
                expires_at=expires_at,
                message=message,
                question=question,
            )

        def __getattr__(self, name):
            if name.startswith('_'):
                raise AssertionError(f'Backend plugin used private bridge method: {name}')
            raise AttributeError(name)

    plugin = standterm.SSHBackendPlugin(
        bridge_cls=ActionBridge,
        default_host=standterm.SSH_HOST,
        default_port=standterm.SSH_PORT,
        default_user=standterm.SSH_USER,
        max_host_length=standterm.MAX_HOST_LENGTH,
        max_username_length=standterm.MAX_USERNAME_LENGTH,
        max_password_bytes=standterm.MAX_PASSWORD_BYTES,
        has_control_chars=standterm.has_control_chars,
        is_allowed_for_client=lambda _client_ip, browser_authorized=False: True,
        is_browser_key_allowed=lambda _client_ip, browser_authorized=False: True,
        allowed_action_types={'offer_localhost_key_setup'},
        backend_action_store=action_store,
        bridge_kwargs={},
        low_risk_settings_capability=standterm.CAPABILITY_SETTINGS_UPDATE_LOW_RISK,
        high_risk_settings_capability=standterm.CAPABILITY_SETTINGS_UPDATE_HIGH_RISK,
        key_setup_ttl_seconds=120,
        token_urlsafe=lambda _length: 'action-token',
        time_func=lambda: 1000,
    )
    payload = {
        'connection_type': standterm.CONNECTION_TYPE_SSH,
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'host': '127.0.0.1',
        'port': 22,
        'username': standterm.SSH_USER,
    }

    failure = plugin.prepare_connection_failure(
        'sid-1',
        ActionBridge(),
        payload,
        {
            'message': 'key failed',
            'error_code': 'localhost_key_not_authorized',
            'action_type': 'offer_localhost_key_setup',
            'action_message': 'message',
            'action_question': 'question',
        },
    )

    assert failure['action_id'] == 'action-token'
    action, error = action_store.get('sid-1', 'action-token', standterm.secrets.compare_digest)
    assert error is None
    assert action.action_type == 'offer_localhost_key_setup'
    assert action.metadata['username'] == standterm.SSH_USER
    assert calls == [
        ('offer_localhost_key_setup', payload, 1120, 'message', 'question'),
    ]


def test_ssh_bridge_is_provided_by_backend_module():
    assert standterm.SSHBridge.__module__ == 'terminal_backends.ssh'
    plugin = standterm.TERMINAL_BACKEND_REGISTRY.get(standterm.CONNECTION_TYPE_SSH)
    bridge = plugin.create_bridge(
        standterm.ACCESS_TOKEN,
        standterm.TERMINAL_ID_MAIN,
        {'profile_name': 'Build Server'},
    )
    assert isinstance(bridge, standterm.TerminalBridge)
    assert bridge.connection_type == standterm.CONNECTION_TYPE_SSH
    assert bridge.terminal_label == 'SSH - Build Server'
    bridge.close()


def test_ssh_host_key_actions_require_confirmation_and_authorization():
    from unittest.mock import patch
    from terminal_backends.ssh_host_keys import SSHHostKeyStore

    client = make_client()
    session_token = current_session_token()
    sid = current_sid_for_session(session_token)
    plugin = standterm.TERMINAL_BACKEND_REGISTRY.get(standterm.CONNECTION_TYPE_SSH)
    paramiko = standterm.get_paramiko()
    key = paramiko.RSAKey.generate(2048)
    target = {'terminal_id': 'main', 'host': '192.168.167.254', 'port': 22}
    with tempfile.TemporaryDirectory(prefix='standterm-host-key-actions-') as directory:
        path = Path(directory) / 'known_hosts'
        store = SSHHostKeyStore(paramiko, path)
        store.update(store.snapshot(target['host'], 22), key)
        original = path.read_bytes()
        with patch.dict(plugin._bridge_kwargs, {'known_hosts_path': path}):
            client.emit('ssh_host_key_action', dict(target, operation='forget'))
            prompt = last_payload(client, 'ssh_output')
            assert prompt['message_type'] == 'host_key_prompt'
            assert prompt['action_type'] == 'forget_ssh_host_key'
            assert path.read_bytes() == original

            for action_id in (None, [], 'wrong', '\u00e9'):
                client.emit('ssh_host_key_action', dict(target, operation='confirm', action_id=action_id))
                assert last_payload(client, 'ssh_output')['status'] == 'failed'
                assert path.read_bytes() == original

            standterm.socket_client_ips[sid] = '203.0.113.4'
            client.emit('ssh_host_key_action', dict(target, operation='confirm', action_id=prompt['action_id']))
            assert last_payload(client, 'ssh_output')['error_code'] == 'ssh_remote_unauthorized'
            assert path.read_bytes() == original
            standterm.socket_client_ips[sid] = '127.0.0.1'

            client.emit('ssh_host_key_action', dict(target, operation='cancel', action_id=prompt['action_id']))
            client.emit('ssh_host_key_action', dict(target, operation='confirm', action_id=prompt['action_id']))
            assert last_payload(client, 'ssh_output')['status'] == 'failed'
            assert path.read_bytes() == original

            client.emit('ssh_host_key_action', dict(target, operation='forget'))
            prompt = last_payload(client, 'ssh_output')
            client.emit('ssh_host_key_action', dict(target, operation='confirm', action_id=prompt['action_id']))
            assert last_payload(client, 'ssh_output')['status'] == 'success'
            assert store.snapshot(target['host'], 22)['keys'] == []
            client.emit('ssh_host_key_action', dict(target, operation='confirm', action_id=prompt['action_id']))
            assert last_payload(client, 'ssh_output')['status'] == 'failed'

            for damaged in ('|1|bad|hash ssh-rsa AAAA\n', '192.168.167.254 ssh-rsa invalid\n'):
                path.write_text(damaged)
                client.emit('ssh_host_key_action', dict(target, operation='forget'))
                assert last_payload(client, 'ssh_output')['status'] == 'failed'
                assert path.read_text() == damaged
    client.disconnect()


def test_ssh_host_key_confirmation_uses_server_observation():
    from unittest.mock import patch

    client = make_client()
    sid = current_sid_for_session(current_session_token())
    plugin = standterm.TERMINAL_BACKEND_REGISTRY.get(standterm.CONNECTION_TYPE_SSH)
    paramiko = standterm.get_paramiko()
    key = paramiko.RSAKey.generate(2048)
    payload = {'terminal_id': 'main', 'host': '192.168.167.254', 'port': 22}
    with tempfile.TemporaryDirectory(prefix='standterm-host-key-confirm-') as directory:
        path = Path(directory) / 'known_hosts'
        with patch.dict(plugin._bridge_kwargs, {'known_hosts_path': path}):
            bridge = plugin.create_bridge(current_session_token(), 'main', payload)
            bridge._host_key_snapshot = bridge._host_key_store.snapshot(payload['host'], 22)
            failure = plugin.prepare_connection_failure(sid, bridge, payload, bridge._host_key_confirmation_hint(key))
            bridge.close()
            assert failure['action_type'] == 'confirm_ssh_host_key'
            assert not path.exists()
            client.emit('ssh_host_key_action', {
                'terminal_id': 'other', 'operation': 'confirm', 'action_id': failure['action_id'],
            })
            assert last_payload(client, 'ssh_output')['status'] == 'failed'
            assert not path.exists()
            failure = plugin.prepare_connection_failure(sid, bridge, payload, bridge._host_key_confirmation_hint(key))
            client.emit('ssh_host_key_action', {
                'terminal_id': 'main', 'operation': 'confirm', 'action_id': failure['action_id'],
                'host': 'attacker.test', 'key': 'attacker-key',
            })
            assert last_payload(client, 'ssh_output')['status'] == 'success'
            assert bridge._host_key_store.snapshot(payload['host'], 22)['keys'] == [key]
            assert bridge._host_key_store.snapshot('attacker.test', 22)['keys'] == []
    client.disconnect()


def test_local_shell_bridge_is_provided_by_backend_module():
    assert standterm.LocalShellBridge.__module__ == 'terminal_backends.local_shell'
    plugin = standterm.TERMINAL_BACKEND_REGISTRY.get(standterm.CONNECTION_TYPE_LOCAL_SHELL)
    shell_config, error = standterm.get_default_local_shell_config()
    assert error is None
    bridge = plugin.create_bridge(
        standterm.ACCESS_TOKEN,
        standterm.TERMINAL_ID_MAIN,
        {'local_shell_config': shell_config},
    )
    assert isinstance(bridge, standterm.TerminalBridge)
    assert bridge.connection_type == standterm.CONNECTION_TYPE_LOCAL_SHELL
    assert bridge.terminal_label == shell_config['terminal_label']
    bridge.close()


def test_local_shell_environment_advertises_truecolor_without_changing_term():
    bridge = make_local_file_test_bridge(
        standterm.ACCESS_TOKEN,
        standterm.TERMINAL_ID_MAIN,
    )
    environment = bridge._build_process_environment()

    assert environment['TERM'] == 'xterm-256color'
    assert environment['COLORTERM'] == 'truecolor'
    assert environment['TERM_PROGRAM'] == 'StandTerm'


def test_local_shell_output_decode_tolerates_non_utf8_bytes():
    import codecs

    from terminal_backends.local_shell import decode_local_shell_output

    assert decode_local_shell_output(b'\xffhello') == '\ufffdhello'
    assert decode_local_shell_output(b'\xa3hello') == '\ufffdhello'
    assert decode_local_shell_output('already text') == 'already text'
    decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
    split = '詐騙請去'.encode('utf-8')
    assert decode_local_shell_output(split[:2], decoder) == ''
    assert decode_local_shell_output(split[2:], decoder) == '詐騙請去'


def test_local_shell_read_loop_preserves_split_utf8_characters():
    if sys.platform.startswith('win'):
        print('test_local_shell_read_loop_preserves_split_utf8_characters: skipped on Windows')
        return

    from terminal_backends.local_shell import LocalShellBridge

    class FakeRuntime:
        max_replay_events = 10
        max_replay_bytes = 1024
        close_process = None
        update_headless_mirror = None

        def __init__(self):
            self.emitted = []
            self.unregistered = []

        def sleep(self, _seconds):
            return None

        def emit_socket(self, event, payload, room=None):
            self.emitted.append((event, payload, room))

        def build_metadata(self, *_args):
            return {}

        def append_transcript(self, *_args):
            return None

        def unregister_bridge(self, owner_session, terminal_id, bridge):
            self.unregistered.append((owner_session, terminal_id, bridge))

    class FakeProcess:
        fd = 999

        def __init__(self):
            text = '詐騙請去'.encode('utf-8')
            self.chunks = [text[:2], text[2:]]

        def read(self, size=4096):
            if self.chunks:
                return self.chunks.pop(0)
            raise EOFError()

        def isalive(self):
            return True

    runtime = FakeRuntime()
    bridge = LocalShellBridge(
        'session-1',
        standterm.TERMINAL_ID_MAIN,
        {'shell_display': 'fake', 'shell_command': ['fake'], 'terminal_kind': 'local', 'terminal_label': 'fake'},
        ssh_term='xterm-256color',
        get_default_local_shell_config=lambda: (None, None),
        runtime=runtime,
    )
    bridge.attach('sid-1')
    bridge.process = FakeProcess()
    import terminal_backends.local_shell as local_shell_module

    old_select = local_shell_module.select.select
    local_shell_module.select.select = lambda *_args, **_kwargs: ([bridge.process.fd], [], [])
    try:
        bridge.read_loop()
    finally:
        local_shell_module.select.select = old_select

    terminal_payloads = [
        payload for event, payload, _room in runtime.emitted
        if event == 'ssh_output' and payload.get('message_type') == 'terminal'
    ]
    assert [payload['data'] for payload in terminal_payloads] == ['詐騙請去']


def test_local_shell_read_loop_emits_replacement_text_for_non_utf8_bytes():
    if sys.platform.startswith('win'):
        print('test_local_shell_read_loop_emits_replacement_text_for_non_utf8_bytes: skipped on Windows')
        return

    from terminal_backends.local_shell import LocalShellBridge

    class FakeRuntime:
        max_replay_events = 10
        max_replay_bytes = 1024
        close_process = None
        update_headless_mirror = None

        def __init__(self):
            self.emitted = []
            self.unregistered = []
            self.slept = 0

        def sleep(self, _seconds):
            self.slept += 1

        def emit_socket(self, event, payload, room=None):
            self.emitted.append((event, payload, room))

        def build_metadata(self, *_args):
            return {}

        def append_transcript(self, *_args):
            return None

        def unregister_bridge(self, owner_session, terminal_id, bridge):
            self.unregistered.append((owner_session, terminal_id, bridge))

    class FakeProcess:
        fd = 999

        def __init__(self):
            self.reads = 0

        def read(self, size=4096):
            self.reads += 1
            if self.reads == 1:
                return b'\xa3hello'
            raise EOFError()

        def isalive(self):
            return True

    runtime = FakeRuntime()
    bridge = LocalShellBridge(
        'session-1',
        standterm.TERMINAL_ID_MAIN,
        {'shell_display': 'fake', 'shell_command': ['fake'], 'terminal_kind': 'local', 'terminal_label': 'fake'},
        ssh_term='xterm-256color',
        get_default_local_shell_config=lambda: (None, None),
        runtime=runtime,
    )
    bridge.attach('sid-1')
    bridge.process = FakeProcess()
    original_select = standterm.LocalShellBridge.__module__
    import terminal_backends.local_shell as local_shell_module

    old_select = local_shell_module.select.select
    local_shell_module.select.select = lambda *_args, **_kwargs: ([bridge.process.fd], [], [])
    try:
        bridge.read_loop()
    finally:
        local_shell_module.select.select = old_select

    terminal_payloads = [
        payload for event, payload, _room in runtime.emitted
        if event == 'ssh_output' and payload.get('message_type') == 'terminal'
    ]
    close_payloads = [
        payload for event, payload, _room in runtime.emitted
        if event == 'ssh_output' and payload.get('message_type') == 'ssh_closed'
    ]
    assert terminal_payloads[0]['data'] == '\ufffdhello'
    assert close_payloads[0]['message'] == 'Local shell session closed.'
    assert close_payloads[0].get('error_code') != 'local_shell_read_error'
    assert runtime.unregistered
    assert original_select == 'terminal_backends.local_shell'


def test_local_shell_posix_write_encodes_text_as_utf8_bytes():
    if sys.platform.startswith('win'):
        print('test_local_shell_posix_write_encodes_text_as_utf8_bytes: skipped on Windows')
        return

    from terminal_backends.local_shell import LocalShellBridge

    class FakeProcess:
        def __init__(self):
            self.writes = []

        def write(self, data):
            self.writes.append(data)

    bridge = LocalShellBridge(
        'session-1',
        standterm.TERMINAL_ID_MAIN,
        {'shell_display': 'fake', 'shell_command': ['fake'], 'terminal_kind': 'local', 'terminal_label': 'fake'},
        ssh_term='xterm-256color',
        get_default_local_shell_config=lambda: (None, None),
    )
    bridge.process = FakeProcess()
    bridge.write('ab測\r')
    assert bridge.process.writes == ['ab測\r'.encode('utf-8')]


def test_uart_bridge_is_provided_by_backend_module():
    assert standterm.UARTBridge.__module__ == 'terminal_backends.uart'
    plugin = standterm.TERMINAL_BACKEND_REGISTRY.get(standterm.CONNECTION_TYPE_UART)
    bridge = plugin.create_bridge(
        standterm.ACCESS_TOKEN,
        standterm.TERMINAL_ID_MAIN,
        {
            'serial_port_info': {
                'device': '/dev/ttyS0',
                'label': 'COM1 (/dev/ttyS0)',
            },
            'baud_rate': standterm.DEFAULT_UART_BAUD_RATE,
        },
    )
    assert isinstance(bridge, standterm.TerminalBridge)
    assert bridge.connection_type == standterm.CONNECTION_TYPE_UART
    assert bridge.terminal_label == 'UART COM1 (/dev/ttyS0)'
    bridge.close()


def test_wsl_uart_scan_lists_windows_and_wsl_devices():
    if sys.platform.startswith('win'):
        print('test_wsl_uart_scan_lists_windows_and_wsl_devices: skipped on Windows')
        return

    class FakePort:
        def __init__(self, device, description='', hwid=''):
            self.device = device
            self.description = description
            self.hwid = hwid

    class FakeListPorts:
        @staticmethod
        def comports():
            return [
                FakePort('/dev/ttyS0', 'WSL ttyS alias'),
                FakePort('/dev/ttyUSB0', 'USB Serial'),
                FakePort('/dev/ttyACM0', 'CDC ACM'),
            ]

    original_is_wsl = standterm.is_wsl
    original_detect_windows = standterm.detect_windows_serial_ports_for_wsl
    original_get_serial_modules = standterm.get_serial_modules
    original_platform = sys.platform
    try:
        sys.platform = 'linux'
        standterm.is_wsl = lambda: True
        standterm.detect_windows_serial_ports_for_wsl = lambda: [{
            'device': 'COM3',
            'label': 'COM3 (Windows)',
            'description': 'Windows serial port',
            'hwid': '',
            'backend': 'windows',
        }]
        standterm.get_serial_modules = lambda: (object(), FakeListPorts)

        ports = standterm.scan_serial_ports()
    finally:
        standterm.is_wsl = original_is_wsl
        standterm.detect_windows_serial_ports_for_wsl = original_detect_windows
        standterm.get_serial_modules = original_get_serial_modules
        sys.platform = original_platform

    by_device = {port['device']: port for port in ports}
    assert list(by_device) == ['COM3', '/dev/ttyACM0', '/dev/ttyUSB0']
    assert by_device['COM3']['backend'] == 'windows'
    assert by_device['/dev/ttyACM0']['backend'] == 'wsl'
    assert by_device['/dev/ttyUSB0']['backend'] == 'wsl'
    assert '/dev/ttyS0' not in by_device


def test_wsl_manual_uart_port_identifies_windows_or_wsl_source():
    if sys.platform.startswith('win'):
        print('test_wsl_manual_uart_port_identifies_windows_or_wsl_source: skipped on Windows')
        return

    original_is_wsl = standterm.is_wsl
    try:
        standterm.is_wsl = lambda: True
        windows_port = standterm.get_manual_serial_port('com7')
        wsl_port = standterm.get_manual_serial_port('/dev/ttyUSB1')
    finally:
        standterm.is_wsl = original_is_wsl

    assert windows_port['device'] == 'COM7'
    assert windows_port['backend'] == 'windows'
    assert wsl_port['device'] == '/dev/ttyUSB1'
    assert wsl_port['backend'] == 'wsl'
    assert wsl_port['label'] == '/dev/ttyUSB1 (WSL)'


def test_agent_audit_records_typed_events_without_raw_action_data():
    client = make_client()
    session_token = current_session_token()
    add_dummy_bridge(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit('replay_terminal', {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT, valid_viewport_snapshot())
    assert last_payload(client, standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT_RESULT)['status'] == 'accepted'

    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'approval',
    })
    client.emit(standterm.AGENT_EVENT_PROVIDER_RUN_REQUEST, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
    })
    action = last_payload(client, standterm.AGENT_EVENT_ACTION_REQUEST)
    client.emit(standterm.AGENT_EVENT_ACTION_APPROVE, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'action_id': action['action_id'],
        'proposal_id': action['proposal_id'],
        'mode_version': action['mode_version'],
    })
    assert last_payload(client, standterm.AGENT_EVENT_ACTION_RESULT)['status'] == standterm.AGENT_STATUS_COMPLETED

    audit_events = standterm.agent_audit_store.get_recent(session_token, standterm.TERMINAL_ID_MAIN)
    event_types = [event['event_type'] for event in audit_events]
    assert standterm.AGENT_AUDIT_VIEWER_ATTACH in event_types
    assert standterm.AGENT_AUDIT_MODE_SET in event_types
    assert standterm.AGENT_AUDIT_PROVIDER_RUN_REQUEST in event_types
    assert standterm.AGENT_AUDIT_CONTEXT_BUILT in event_types
    assert standterm.AGENT_AUDIT_PROPOSAL_CREATED in event_types
    assert standterm.AGENT_AUDIT_ACTION_APPROVE in event_types
    assert standterm.AGENT_AUDIT_ACTION_RESULT in event_types

    context_events = [
        event for event in audit_events
        if event['event_type'] == standterm.AGENT_AUDIT_CONTEXT_BUILT
    ]
    assert context_events[-1]['context']['active_screen_source'] == 'browser_viewport_snapshot'
    assert context_events[-1]['context']['context_allowed'] is True

    action_events = [
        event for event in audit_events
        if event.get('action')
    ]
    assert action_events
    for event in action_events:
        assert 'data' not in event['action']
        assert 'escaped_preview' not in event['action']

    client.disconnect()


def test_wrong_sid_cannot_approve_action():
    client_a = make_client()
    session_token = current_session_token()
    client_b = make_client()
    bridge = add_dummy_bridge(session_token)

    client_a.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client_a.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'approval',
    })
    client_a.emit(standterm.AGENT_EVENT_SUGGESTION_REQUEST, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mock_input': 'secret\n',
    })
    action = last_payload(client_a, standterm.AGENT_EVENT_ACTION_REQUEST)

    client_b.emit(standterm.AGENT_EVENT_ACTION_APPROVE, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'action_id': action['action_id'],
    })
    assert bridge.writes == []
    assert last_payload(client_b, standterm.AGENT_EVENT_ACTION_RESULT)['error_code'] == standterm.AGENT_ERROR_NOT_ATTACHED

    client_a.disconnect()
    client_b.disconnect()


def test_stale_mode_version_cannot_approve_action():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'approval',
    })
    client.emit(standterm.AGENT_EVENT_SUGGESTION_REQUEST, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mock_input': 'versioned\n',
    })
    action = last_payload(client, standterm.AGENT_EVENT_ACTION_REQUEST)

    client.emit(standterm.AGENT_EVENT_ACTION_APPROVE, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'proposal_id': action['proposal_id'],
        'mode_version': action['mode_version'] + 1,
    })
    assert bridge.writes == []
    assert last_payload(client, standterm.AGENT_EVENT_ACTION_RESULT)['error_code'] == standterm.AGENT_ERROR_STALE_MODE_VERSION

    client.emit(standterm.AGENT_EVENT_ACTION_APPROVE, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'proposal_id': action['proposal_id'],
        'mode_version': action['mode_version'],
    })
    assert bridge.writes == ['versioned\n']

    client.disconnect()


def test_stale_privacy_version_cannot_approve_action():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'approval',
    })
    client.emit(standterm.AGENT_EVENT_SUGGESTION_REQUEST, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mock_input': 'privacy-versioned\n',
    })
    action = last_payload(client, standterm.AGENT_EVENT_ACTION_REQUEST)

    client.emit(standterm.AGENT_EVENT_PRIVACY_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'privacy_state': standterm.AGENT_PRIVACY_PRIVATE_INPUT,
    })
    assert last_payload(client, standterm.AGENT_EVENT_STATE)['privacy_version'] == action['privacy_version'] + 1

    client.emit(standterm.AGENT_EVENT_ACTION_APPROVE, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'proposal_id': action['proposal_id'],
        'mode_version': action['mode_version'],
        'privacy_version': action['privacy_version'],
    })
    assert bridge.writes == []
    authoritative = last_payload(client, standterm.AGENT_EVENT_ACTION_RESULT)
    assert authoritative['status'] == standterm.AGENT_STATUS_FAILED
    assert authoritative['error_code'] == standterm.AGENT_ERROR_PRIVACY_BLOCKED

    client.disconnect()


def test_mode_change_cancels_pending_action():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'approval',
    })
    client.emit(standterm.AGENT_EVENT_SUGGESTION_REQUEST, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mock_input': 'stale\n',
    })
    action = last_payload(client, standterm.AGENT_EVENT_ACTION_REQUEST)

    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'observe',
    })
    assert last_payload(client, standterm.AGENT_EVENT_ACTION_RESULT)['error_code'] == standterm.AGENT_REASON_MODE_CHANGED

    client.emit(standterm.AGENT_EVENT_ACTION_APPROVE, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'action_id': action['action_id'],
    })
    assert bridge.writes == []
    authoritative = last_payload(client, standterm.AGENT_EVENT_ACTION_RESULT)
    assert authoritative['status'] == standterm.AGENT_STATUS_FAILED
    assert authoritative['error_code'] == standterm.AGENT_REASON_MODE_CHANGED

    client.disconnect()


def test_agent_reject_uses_stale_and_pending_checks():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'approval',
    })
    client.emit(standterm.AGENT_EVENT_SUGGESTION_REQUEST, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mock_input': 'reject-stale\n',
    })
    stale_action = last_payload(client, standterm.AGENT_EVENT_ACTION_REQUEST)
    stale_reject = {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'action_id': stale_action['action_id'],
        'proposal_id': stale_action['proposal_id'],
        'session_id': stale_action['session_id'],
        'viewer_id': stale_action['viewer_id'],
        'agent_binding_id': stale_action['agent_binding_id'],
        'mode_version': stale_action['mode_version'],
        'privacy_version': stale_action['privacy_version'],
    }
    client.emit(standterm.AGENT_EVENT_PRIVACY_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'privacy_state': standterm.AGENT_PRIVACY_PRIVATE_INPUT,
    })
    assert last_payload(client, standterm.AGENT_EVENT_STATE)['privacy_version'] == stale_action['privacy_version'] + 1

    client.emit(standterm.AGENT_EVENT_ACTION_REJECT, stale_reject)
    stale_result = last_payload(client, standterm.AGENT_EVENT_ACTION_RESULT)
    assert stale_result['status'] == standterm.AGENT_STATUS_FAILED
    assert stale_result['error_code'] == standterm.AGENT_ERROR_PRIVACY_BLOCKED
    state = standterm.get_agent_state(session_token, standterm.TERMINAL_ID_MAIN, sid)
    assert state.pending_actions[stale_action['action_id']]['status'] == standterm.AGENT_STATUS_FAILED

    client.emit(standterm.AGENT_EVENT_PRIVACY_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'privacy_state': standterm.AGENT_PRIVACY_NORMAL,
    })
    client.emit(standterm.AGENT_EVENT_SUGGESTION_REQUEST, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mock_input': 'reject-completed\n',
    })
    completed_action = last_payload(client, standterm.AGENT_EVENT_ACTION_REQUEST)
    completed_payload = {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'action_id': completed_action['action_id'],
        'proposal_id': completed_action['proposal_id'],
        'session_id': completed_action['session_id'],
        'viewer_id': completed_action['viewer_id'],
        'agent_binding_id': completed_action['agent_binding_id'],
        'mode_version': completed_action['mode_version'],
        'privacy_version': completed_action['privacy_version'],
    }
    client.emit(standterm.AGENT_EVENT_ACTION_APPROVE, completed_payload)
    assert last_payload(client, standterm.AGENT_EVENT_ACTION_RESULT)['status'] == standterm.AGENT_STATUS_COMPLETED
    assert bridge.writes == ['reject-completed\n']

    client.emit(standterm.AGENT_EVENT_ACTION_REJECT, completed_payload)
    not_pending = last_payload(client, standterm.AGENT_EVENT_ACTION_RESULT)
    assert not_pending['status'] == standterm.AGENT_STATUS_COMPLETED
    assert 'error_code' not in not_pending
    assert bridge.writes == ['reject-completed\n']
    assert state.pending_actions[completed_action['action_id']]['status'] == standterm.AGENT_STATUS_COMPLETED

    client.disconnect()


def test_terminal_close_invalidates_pending_action():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'approval',
    })
    client.emit(standterm.AGENT_EVENT_SUGGESTION_REQUEST, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mock_input': 'after-close\n',
    })
    action = last_payload(client, standterm.AGENT_EVENT_ACTION_REQUEST)
    standterm.agent_user_input_metadata_store.append_input(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        'manual-input\n',
    )

    client.emit('close_terminal', {'terminal_id': standterm.TERMINAL_ID_MAIN})
    audit_events = standterm.agent_audit_store.get_recent(session_token, standterm.TERMINAL_ID_MAIN)
    assert any(event['event_type'] == standterm.AGENT_AUDIT_TERMINAL_CLEANUP for event in audit_events)
    client.emit(standterm.AGENT_EVENT_ACTION_APPROVE, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'action_id': action['action_id'],
    })
    assert bridge.writes == []
    assert standterm.agent_user_input_metadata_store.get_recent(session_token, standterm.TERMINAL_ID_MAIN) == []
    assert last_payload(client, standterm.AGENT_EVENT_ACTION_RESULT)['error_code'] == standterm.AGENT_ERROR_NOT_ATTACHED

    client.disconnect()


def test_disconnect_invalidates_agent_state():
    client = make_client()
    session_token = current_session_token()
    add_dummy_bridge(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    assert standterm.agent_states
    client.disconnect()
    assert not standterm.agent_states


def test_stale_epoch_write_is_rejected():
    session_token = 'session-a'
    sid = 'sid-a'
    bridge = add_dummy_bridge(session_token)
    state = standterm.get_or_create_agent_state(session_token, standterm.TERMINAL_ID_MAIN, sid)
    state.mode = standterm.AGENT_MODE_DIRECT_ACTIVE
    action, error_code = standterm.build_agent_action(
        state,
        {
            'action_type': standterm.AGENT_ACTION_TERMINAL_INPUT,
            'terminal_id': standterm.TERMINAL_ID_MAIN,
            'data': 'stale\n',
        },
        requires_approval=False,
    )
    assert error_code is None
    stale_epoch = action['control_epoch']
    state.control_epoch += 1

    ok, result = standterm.write_agent_terminal_input(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
        action['action_id'],
        stale_epoch,
    )
    assert ok is False
    assert result['error_code'] == standterm.AGENT_ERROR_STALE_EPOCH
    assert bridge.writes == []


def test_transcript_retains_batched_terminal_output_and_utf8_boundaries():
    reset_state()
    bridge = DummyBridge('transcript-fixture', standterm.TERMINAL_ID_MAIN)
    text = 'x' * 8192 + '\u4e2d\u6587\U0001f600' * 3000 + 'END_TRANSCRIPT_FIXTURE'
    bridge.emit_output({'message_type': 'terminal', 'data': '\x1b[31m' + text + '\x1b[0m'})
    events = standterm.agent_transcript_store.get_recent('transcript-fixture', standterm.TERMINAL_ID_MAIN)
    assert ''.join(event['data'] for event in events) == text
    assert len(events) > 1
    assert all(event['untrusted'] is True for event in events)
    assert all(event['byte_length'] == len(event['data'].encode('utf-8')) for event in events)
    assert all(event['byte_length'] <= standterm.AGENT_TRANSCRIPT_MAX_EVENT_BYTES for event in events)

    bridge.emit_output({'message_type': 'terminal', 'data': 'y' * (standterm.AGENT_TRANSCRIPT_MAX_BYTES * 2) + 'LATEST_TAIL'})
    events = standterm.agent_transcript_store.get_recent('transcript-fixture', standterm.TERMINAL_ID_MAIN)
    assert ''.join(event['data'] for event in events).endswith('LATEST_TAIL')
    assert sum(event['byte_length'] for event in events) <= standterm.AGENT_TRANSCRIPT_MAX_BYTES
    assert len(events) <= standterm.AGENT_TRANSCRIPT_MAX_EVENTS


def test_transcript_store_sanitizes_terminal_output():
    session_token = 'session-a'
    bridge = add_dummy_bridge(session_token)
    bridge.emit_output({
        'message_type': 'terminal',
        'data': '\x1b[31mred\x1b[0m\r\nnext\x00\x1b]0;title\x07\n',
    })

    transcript = standterm.agent_transcript_store.get_recent(session_token, standterm.TERMINAL_ID_MAIN)
    assert len(transcript) == 1
    assert transcript[0]['data'] == 'red\nnext\n'
    assert transcript[0]['untrusted'] is True


def test_terminal_bridge_tracks_shared_session_metadata():
    session_token = 'session-a'
    bridge = add_dummy_bridge(session_token)
    bridge.update_terminal_size(132, 43)

    bridge.emit_output({
        'message_type': 'terminal',
        'data': 'first\n',
    })
    bridge.emit_output({
        'message_type': 'terminal',
        'data': 'second\n',
    })

    assert bridge.output_seq == 2
    assert bridge.replay_buffer[0]['output_seq'] == 1
    assert bridge.replay_buffer[1]['output_seq'] == 2
    metadata = bridge.session_metadata()
    assert metadata['cols'] == 132
    assert metadata['rows'] == 43
    assert metadata['output_seq'] == 2
    assert metadata['last_output_at'] is not None
    assert metadata['terminal_quiet_ms'] >= 0


def test_capability_queries_are_authorized_and_not_human_input():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)
    bridge.attach(sid)
    bridge.emit_output({'message_type': 'terminal', 'data': '\x1b[>q'})
    query = {'terminal_id': standterm.TERMINAL_ID_MAIN, 'kind': 'version',
             'capability_epoch': bridge.capability_epoch, 'output_seq': 1, 'query_index': 0}
    with patch.object(standterm, 'note_agent_human_input_for_terminal') as human_input:
        client.emit('terminal_capability_query', query)
        client.emit('terminal_capability_query', query)
        human_input.assert_not_called()
    assert len(bridge.writes) == 1
    assert 'StandTerm(' in bridge.writes[0]
    assert not standterm.agent_user_input_metadata_store.get_recent(session_token, standterm.TERMINAL_ID_MAIN)
    client.emit('terminal_capability_query', dict(query, kind='input', names='whoami\n', query_index=1))
    client.emit('terminal_capability_query', dict(query, capability_epoch='old-bridge', query_index=1))
    with patch.object(standterm, 'is_terminal_bridge_allowed_for_sid', return_value=False):
        client.emit('terminal_capability_query', dict(query, query_index=1))
    bridge.detach(sid)
    client.emit('terminal_capability_query', dict(query, query_index=1))
    assert len(bridge.writes) == 1
    client.emit('ssh_input', {'terminal_id': standterm.TERMINAL_ID_MAIN, 'data': 'real input'})
    assert bridge.writes[-1] == 'real input'
    assert len(standterm.agent_user_input_metadata_store.get_recent(session_token, standterm.TERMINAL_ID_MAIN)) == 1
    client.disconnect()


def test_numbered_ssh_input_is_written_in_order():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)

    def send(sequence, data):
        client.emit('ssh_input', {'terminal_id': standterm.TERMINAL_ID_MAIN, 'data': data, 'sequence': sequence})

    for sequence, data in ((2, 'b'), (3, 'c'), (1, 'a'), (4, None), (5, 'd'), (3, 'repeated')):
        send(sequence, data)
    assert bridge.writes == ['a', 'b', 'c', 'd']
    with patch.object(standterm.terminal_input_order, 'MAX_GAP_SECONDS', -1):
        send(8, 'after a gap')
    send(9, 'next')
    assert bridge.writes[4:] == ['after a gap', 'next']
    client.disconnect()
    assert not standterm.terminal_input_order._queues
    # A new connection starts counting again.
    client = make_client()
    bridge = add_dummy_bridge(current_session_token())
    send(1, 'reconnected')
    assert bridge.writes == ['reconnected']
    client.disconnect()


def test_ssh_input_records_agent_metadata_after_validation():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)

    client.emit('ssh_input', {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'data': 'whoami\nnext',
    })

    metadata = standterm.agent_user_input_metadata_store.get_recent(session_token, standterm.TERMINAL_ID_MAIN)
    assert bridge.writes == ['whoami\nnext']
    assert len(metadata) == 1
    assert metadata[0]['terminal_id'] == standterm.TERMINAL_ID_MAIN
    assert metadata[0]['byte_length'] == len('whoami\nnext'.encode('utf-8'))
    assert metadata[0]['line_count'] == 2
    assert metadata[0]['contains_control_chars'] is False
    assert metadata[0]['escaped_preview'] == 'whoami\\nnext'
    assert 'data' not in metadata[0]

    client.disconnect()


def test_agent_input_metadata_bounds_and_sanitized_preview():
    session_token = 'session-a'
    long_input = 'x' * (standterm.AGENT_USER_INPUT_PREVIEW_CHARS + 20)

    standterm.agent_user_input_metadata_store.append_input(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        long_input,
    )
    metadata = standterm.agent_user_input_metadata_store.get_recent(session_token, standterm.TERMINAL_ID_MAIN)
    assert metadata[0]['escaped_preview'].endswith('...')
    assert len(metadata[0]['escaped_preview']) == standterm.AGENT_USER_INPUT_PREVIEW_CHARS + 3

    standterm.agent_user_input_metadata_store.append_input(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        'stop\x03',
    )
    metadata = standterm.agent_user_input_metadata_store.get_recent(session_token, standterm.TERMINAL_ID_MAIN)
    assert metadata[-1]['contains_control_chars'] is True
    assert 'escaped_preview' not in metadata[-1]

    for index in range(standterm.AGENT_USER_INPUT_METADATA_MAX_EVENTS + 1):
        standterm.agent_user_input_metadata_store.append_input(
            session_token,
            standterm.TERMINAL_ID_MAIN,
            f'cmd-{index}\n',
        )
    metadata = standterm.agent_user_input_metadata_store.get_recent(session_token, standterm.TERMINAL_ID_MAIN)
    assert len(metadata) == standterm.AGENT_USER_INPUT_METADATA_MAX_EVENTS
    assert metadata[0]['escaped_preview'] == 'cmd-1\\n'


def test_privacy_state_blocks_agent_context_and_redacts_input_metadata():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)

    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'approval',
    })
    client.emit(standterm.AGENT_EVENT_PRIVACY_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'privacy_state': standterm.AGENT_PRIVACY_PRIVATE_INPUT,
    })
    state = last_payload(client, standterm.AGENT_EVENT_STATE)
    assert state['privacy_state'] == standterm.AGENT_PRIVACY_PRIVATE_INPUT
    assert state['privacy_version'] == 1

    client.emit('ssh_input', {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'data': 'secret value\n',
    })
    metadata = standterm.agent_user_input_metadata_store.get_recent(session_token, standterm.TERMINAL_ID_MAIN)
    assert bridge.writes == ['secret value\n']
    assert metadata[-1]['privacy_state'] == standterm.AGENT_PRIVACY_PRIVATE_INPUT
    assert metadata[-1]['redacted'] is True
    assert 'escaped_preview' not in metadata[-1]

    context = standterm.build_agent_context(session_token, standterm.TERMINAL_ID_MAIN, current_sid_for_session(session_token))
    assert context['privacy']['context_allowed'] is False
    assert context['human_input_metadata'] == []

    client.emit(standterm.AGENT_EVENT_PROVIDER_RUN_REQUEST, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
    })
    result = last_payload(client, standterm.AGENT_EVENT_ACTION_RESULT)
    assert result['error_code'] == standterm.AGENT_ERROR_PRIVACY_BLOCKED
    assert bridge.writes == ['secret value\n']

    client.disconnect()


def test_ssh_input_does_not_record_invalid_or_oversized_metadata():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)

    client.emit('ssh_input', {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'data': 123,
    })
    client.emit('ssh_input', {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'data': 'x' * (standterm.MAX_SSH_INPUT_BYTES + 1),
    })

    metadata = standterm.agent_user_input_metadata_store.get_recent(session_token, standterm.TERMINAL_ID_MAIN)
    assert metadata == []
    assert bridge.writes == []

    client.disconnect()


def test_viewport_snapshot_is_sid_scoped():
    flask_client = make_flask_client()
    client_a = make_socket_client(flask_client)
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    client_b = make_socket_client(flask_client)

    client_a.emit('replay_terminal', {'terminal_id': standterm.TERMINAL_ID_MAIN})
    assert bridge.attached_sids

    client_b.emit(standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT, valid_viewport_snapshot())
    result = last_payload(client_b, standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT_RESULT)
    assert result['error_code'] == standterm.AGENT_ERROR_NOT_ATTACHED
    assert standterm.agent_viewport_snapshot_store._entries == {}

    client_a.disconnect()
    client_b.disconnect()


def test_viewport_snapshot_accepts_attached_sid():
    client = make_client()
    session_token = current_session_token()
    bridge = add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)
    bridge.emit_output({
        'message_type': 'terminal',
        'data': 'screen\n',
    })

    client.emit('replay_terminal', {'terminal_id': standterm.TERMINAL_ID_MAIN})
    snapshot = valid_viewport_snapshot(seq=1)
    snapshot['output_seq'] = bridge.output_seq
    client.emit(standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT, snapshot)
    result = last_payload(client, standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT_RESULT)
    assert result['status'] == 'accepted'
    assert result['snapshot_seq'] == 1
    assert result['line_count'] == 2
    assert result['byte_length'] == len('lineline'.encode('utf-8'))

    stored = standterm.agent_viewport_snapshot_store.get_latest(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert stored is not None
    assert stored['lines'] == ['line', 'line']
    assert stored['untrusted'] is True
    assert stored['output_seq'] == 1

    context = standterm.build_agent_context(session_token, standterm.TERMINAL_ID_MAIN, sid)
    assert context['session_id'].startswith('ags_')
    assert context['viewer_id'].startswith('agv_')
    assert context['terminal_mirror']['source'] == 'browser_viewport_snapshot_with_headless_fallback'
    assert context['terminal_mirror']['sources'] == [
        'browser_viewport_snapshot',
        standterm.AGENT_HEADLESS_SCREEN_SOURCE,
    ]
    assert 'session_token' not in context['terminal_session']
    assert context['terminal_session']['output_seq'] == 1
    assert context['active_screen']['source'] == 'browser_viewport_snapshot'
    assert context['active_screen']['provisional'] is True
    assert context['active_screen']['output_seq'] == 1

    client.disconnect()

def test_viewport_snapshot_policy_blocks_and_clears_private_context():
    client = make_client()
    session_token = current_session_token()
    add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit('replay_terminal', {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_ATTACH, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT, valid_viewport_snapshot(seq=1, fill='visible'))
    assert last_payload(client, standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT_RESULT)['status'] == 'accepted'
    assert standterm.agent_viewport_snapshot_store.get_latest(session_token, standterm.TERMINAL_ID_MAIN, sid)

    client.emit(standterm.AGENT_EVENT_PRIVACY_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'privacy_state': standterm.AGENT_PRIVACY_PRIVATE_INPUT,
    })
    assert standterm.agent_viewport_snapshot_store.get_latest(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    ) is None

    client.emit(standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT, valid_viewport_snapshot(seq=2, fill='private'))
    private_result = last_payload(client, standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT_RESULT)
    assert private_result['status'] == standterm.AGENT_STATUS_FAILED
    assert private_result['error_code'] == standterm.AGENT_ERROR_PRIVACY_BLOCKED
    assert standterm.agent_viewport_snapshot_store.get_latest(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    ) is None

    client.emit(standterm.AGENT_EVENT_PRIVACY_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'privacy_state': standterm.AGENT_PRIVACY_NORMAL,
    })
    client.emit(standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT, valid_viewport_snapshot(seq=3, fill='normal'))
    assert last_payload(client, standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT_RESULT)['status'] == 'accepted'
    assert standterm.agent_viewport_snapshot_store.get_latest(session_token, standterm.TERMINAL_ID_MAIN, sid)

    client.emit(standterm.AGENT_EVENT_PAUSE, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    assert standterm.agent_viewport_snapshot_store.get_latest(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    ) is None
    client.emit(standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT, valid_viewport_snapshot(seq=4, fill='paused'))
    paused_result = last_payload(client, standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT_RESULT)
    assert paused_result['status'] == standterm.AGENT_STATUS_FAILED
    assert paused_result['error_code'] == standterm.AGENT_ERROR_PAUSED

    client.emit(standterm.AGENT_EVENT_RESUME, {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_MODE_SET, {
        'terminal_id': standterm.TERMINAL_ID_MAIN,
        'mode': 'disabled',
    })
    client.emit(standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT, valid_viewport_snapshot(seq=5, fill='disabled'))
    disabled_result = last_payload(client, standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT_RESULT)
    assert disabled_result['status'] == standterm.AGENT_STATUS_FAILED
    assert disabled_result['error_code'] == standterm.AGENT_ERROR_EXTERNAL_AGENT_DISABLED

    client.disconnect()


def test_viewport_snapshot_rejects_oversized_payload():
    client = make_client()
    session_token = current_session_token()
    add_dummy_bridge(session_token)

    client.emit('replay_terminal', {'terminal_id': standterm.TERMINAL_ID_MAIN})
    oversized = valid_viewport_snapshot()
    oversized['lines'][0] = 'x' * (standterm.AGENT_VIEWPORT_SNAPSHOT_MAX_LINE_BYTES + 1)
    client.emit(standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT, oversized)

    result = last_payload(client, standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT_RESULT)
    assert result['error_code'] == standterm.AGENT_ERROR_SNAPSHOT_TOO_LARGE
    assert standterm.agent_viewport_snapshot_store._entries == {}

    client.disconnect()


def test_viewport_snapshot_stale_sequence_is_rejected():
    client = make_client()
    session_token = current_session_token()
    add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit('replay_terminal', {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT, valid_viewport_snapshot(seq=2, fill='new'))
    assert last_payload(client, standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT_RESULT)['status'] == 'accepted'
    client.emit(standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT, valid_viewport_snapshot(seq=1, fill='old'))

    result = last_payload(client, standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT_RESULT)
    assert result['status'] == 'stale'
    assert result['error_code'] == standterm.AGENT_ERROR_SNAPSHOT_STALE
    stored = standterm.agent_viewport_snapshot_store.get_latest(
        session_token,
        standterm.TERMINAL_ID_MAIN,
        sid,
    )
    assert stored['lines'] == ['new', 'new']

    client.disconnect()


def test_viewport_snapshot_context_clears_on_terminal_close_and_disconnect():
    client = make_client()
    session_token = current_session_token()
    add_dummy_bridge(session_token)
    sid = current_sid_for_session(session_token)

    client.emit('replay_terminal', {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT, valid_viewport_snapshot())
    assert standterm.agent_viewport_snapshot_store.get_latest(session_token, standterm.TERMINAL_ID_MAIN, sid)

    client.emit('close_terminal', {'terminal_id': standterm.TERMINAL_ID_MAIN})
    assert standterm.agent_viewport_snapshot_store.get_latest(session_token, standterm.TERMINAL_ID_MAIN, sid) is None

    add_dummy_bridge(session_token)
    client.emit('replay_terminal', {'terminal_id': standterm.TERMINAL_ID_MAIN})
    client.emit(standterm.AGENT_EVENT_VIEWPORT_SNAPSHOT, valid_viewport_snapshot(seq=2))
    assert standterm.agent_viewport_snapshot_store.get_latest(session_token, standterm.TERMINAL_ID_MAIN, sid)

    client.disconnect()
    assert standterm.agent_viewport_snapshot_store.get_latest(session_token, standterm.TERMINAL_ID_MAIN, sid) is None


def main():
    tests = [
        test_runtime_messages_include_local_iso_timestamp,
        test_access_required_page_accepts_login_token,
        test_access_required_page_rejects_invalid_login_token,
        test_session_renew_extends_existing_cookie_session,
        test_session_renew_rejects_missing_or_expired_session,
        test_desktop_session_survives_idle_cleanup_and_renewal,
        test_desktop_session_still_requires_private_cookie_and_live_process,
        test_desktop_session_does_not_bypass_external_agent_mint_or_expiry,
        test_session_recovery_context_requires_hostname_and_secure_origin,
        test_native_loopback_access_host_uses_localhost_for_webauthn,
        test_session_recovery_registration_options_require_live_session_and_hostname,
        test_session_recovery_store_excludes_session_and_access_tokens,
        test_session_recovery_ceremonies_expire_and_are_single_use,
        test_session_recovery_unauthenticated_options_offer_only_armed_credentials,
        test_session_recovery_complete_restores_bound_live_session_cookie,
        test_expired_session_discards_platform_recovery_binding,
        test_access_url_endpoint_requires_session_and_is_no_store,
        test_pause_blocks_pending_approval,
        test_operator_observation_logs_metadata_without_input_preview,
        test_operator_observation_state_syncs_across_viewers,
        test_approval_and_direct_writes_use_gate,
        test_provider_run_uses_agent_gate,
        test_provider_adapter_receives_context_and_exposes_run_metadata,
        test_static_env_provider_is_explicit_adapter,
        test_provider_failure_is_typed_and_does_not_write,
        test_invalid_provider_proposal_is_rejected_before_action_creation,
        test_external_agent_token_requires_enabled_agent_panel,
        test_external_agent_can_attach_and_read_authorized_screen,
        test_headless_grid_skips_color_parameters_and_keeps_cursor_controls,
        test_external_agent_screen_falls_back_to_headless_grid_without_browser_snapshot,
        test_external_agent_screen_tail_lines_and_region_reduce_viewport_payload,
        test_external_agent_render_requests_browser_viewport_png,
        test_external_agent_render_rejects_one_pixel_png_as_not_visible,
        test_external_agent_render_mirror_screen_returns_structured_screen_without_png_request,
        test_external_agent_render_auto_uses_mirror_screen_without_png_request,
        test_external_agent_render_timeout_is_typed,
        test_external_agent_tail_reports_gap_metadata,
        test_external_agent_tail_strip_ansi_is_explicit_plain_format,
        test_external_agent_tail_limit_preserves_cursor_order,
        test_external_agent_tail_wait_returns_after_new_output,
        test_external_agent_tail_wait_times_out_without_output,
        test_external_agent_tail_wait_stops_on_pause,
        test_external_agent_wait_output_returns_structured_result_without_display_by_default,
        test_external_agent_wait_output_timeout_and_wait_quiet_are_typed,
        test_external_agent_sequence_runs_steps_and_stops_on_timeout,
        test_external_agent_observe_cannot_send,
        test_external_agent_approval_send_waits_for_human_approval,
        test_external_agent_direct_send_uses_agent_gate,
        test_external_agent_submit_after_writes_discrete_enter,
        test_external_agent_structured_text_and_keys_send_use_backend_input_kind,
        test_external_agent_direct_send_capture_returns_tail_after_write,
        test_external_agent_send_wait_strip_ansi_formats_capture_only_when_requested,
        test_external_agent_waits_for_the_command_end_reported_by_the_shell,
        test_agent_history_size_does_not_change_browser_replay,
        test_external_agent_send_wait_times_out_without_output,
        test_external_agent_send_capture_bounds_settle_and_preserves_written_result,
        test_external_agent_approval_send_capture_is_pending_without_capture,
        test_external_agent_send_capture_reports_pause_as_nested_capture_error,
        test_human_input_lease_blocks_external_agent_send,
        test_human_input_lease_is_terminal_scoped_across_viewers,
        test_human_input_lease_blocks_external_approval_proposal,
        test_human_input_lock_blocks_external_approval_until_lease_recorded,
        test_external_agent_privacy_and_disabled_state_block_visibility_and_send,
        test_external_agent_token_revoke_and_terminal_close_invalidate_access,
        test_external_agent_expired_and_wrong_terminal_tokens_are_rejected,
        test_external_agent_http_bridge_mints_token_and_accepts_cli_command,
        test_external_agent_per_terminal_handoffs_are_isolated_and_cli_resolvable,
        test_external_agent_token_route_supports_bounded_three_x_idle_timeout,
        test_external_agent_handoff_uses_loopback_command_url_for_non_loopback_browser_url,
        test_external_agent_runtime_paths_are_platform_specific,
        test_external_agentinfo_payload_route_and_pointer_are_tokenless,
        test_external_agent_runtime_artifacts_are_removed_on_cleanup,
        test_external_agent_startup_lines_point_to_runtime_handoff,
        test_console_clipboard_helpers_select_copy_commands,
        test_console_clipboard_copy_passes_text_to_command,
        test_console_copy_shortcuts_map_token_and_url,
        test_access_window_missing_gui_helper_is_nonfatal,
        test_windows_proxy_bypass_applies_and_restores_owned_state,
        test_windows_proxy_bypass_skips_non_wsl_and_non_private_hosts,
        test_windows_proxy_helper_result_uses_structured_json_only,
        test_access_window_handoff_uses_stdin_not_args_or_env,
        test_access_window_close_protocol_destroys_window,
        test_access_window_launcher_cleanup_is_owned_and_idempotent,
        test_access_window_launcher_poll_lifecycle_tolerates_transient_offline_state,
        test_access_window_stdin_handoff_loads_status_url,
        test_access_window_fetch_status_falls_back_and_detects_instance_mismatch,
        test_access_window_unauthorized_status_is_stale,
        test_access_window_copy_token_requires_current_status,
        test_browser_authorization_gate_ui_contract,
        test_browser_authorization_grant_writes_pairing_file_and_is_one_time,
        test_concurrent_browser_authorization_saves_use_distinct_temporary_files,
        test_concurrent_browser_authorization_updates_preserve_grants_and_revocations,
        test_failed_browser_authorization_save_preserves_store_and_cleans_temporary_file,
        test_launcher_shutdown_requires_local_token,
        test_wsl_local_shell_choice_is_structured_and_wsl_only,
        test_terminal_policy_creates_authorized_dir_for_fresh_checkout,
        test_wsl_client_ips_require_explicit_trust_for_local_resources,
        test_remote_ssh_requires_browser_authorization_or_explicit_remote_access,
        test_browser_ssh_key_payload_requires_local_or_authorized_https_transport,
        test_browser_ed25519_key_wraps_and_verifies_remote_signature,
        test_browser_ssh_sign_request_store_is_sid_bound_and_fail_closed,
        test_browser_ssh_sign_request_store_uses_monotonic_deadlines,
        test_external_agent_file_copy_requires_approval_and_streams_between_ssh_bridges,
        test_agent_action_slot_does_not_evict_committing_file_copy,
        test_agent_file_copy_transition_machine_preserves_terminal_outcomes,
        test_external_agent_sftp_copy_revalidates_destination_before_approval,
        test_external_agent_file_copy_supports_local_shell_endpoints,
        test_local_shell_files_supports_browse_transfer_rename_and_delete,
        test_files_copy_request_runs_human_local_copy_without_agent_approval,
        test_files_copy_conflict_precedes_reads_and_progress_precedes_completion,
        test_files_copy_conflict_does_not_wait_for_busy_ssh_source,
        test_files_copy_request_rejects_same_ssh_endpoint_path,
        test_files_copy_start_failure_keeps_correlated_terminal_result,
        test_files_copy_cancel_request_stops_before_commit_barrier,
        test_files_copy_transition_machine_preserves_terminal_outcomes,
        test_agent_scp_posts_file_copy_and_waits_for_typed_result,
        test_sftp_bridge_browses_direct_endpoint_and_replaces_atomically,
        test_sftp_socket_ticket_streams_one_file_and_is_single_use,
        test_terminal_start_tokens_reject_stale_background_connections,
        test_remote_unauthorized_socket_cannot_attach_existing_ssh_terminal,
        test_browser_authorization_success_refreshes_visible_terminal_list,
        test_settings_capabilities_are_separate_from_local_resource_access,
        test_readonly_settings_snapshot_socket_event_is_typed,
        test_backend_settings_schema_is_declared_and_typed,
        test_backend_settings_schema_rejects_unsafe_capability_mapping,
        test_backend_start_form_schema_is_declared_and_typed,
        test_backend_start_form_schema_rejects_malformed_fields,
        test_settings_snapshot_exposes_plugin_schema_without_high_risk_write,
        test_settings_snapshot_requires_local_or_browser_authorized_client,
        test_low_risk_settings_update_is_versioned_and_audited,
        test_ssh_defaults_runtime_update_uses_plugin_validation_and_policy_context,
        test_uart_default_baud_rate_runtime_update_uses_plugin_validation,
        test_refresh_terminal_policy_can_force_uart_port_rescan,
        test_local_shell_default_kind_runtime_update_uses_policy_context,
        test_local_shell_default_kind_is_readonly_outside_wsl,
        test_restart_and_high_risk_settings_are_not_low_risk_mutable,
        test_remote_browser_authorization_alone_cannot_update_settings,
        test_settings_admin_grant_is_scoped_and_revocable,
        test_ssh_backend_action_contract_uses_public_bridge_method,
        test_ssh_bridge_is_provided_by_backend_module,
        test_ssh_host_key_actions_require_confirmation_and_authorization,
        test_ssh_host_key_confirmation_uses_server_observation,
        test_local_shell_bridge_is_provided_by_backend_module,
        test_local_shell_environment_advertises_truecolor_without_changing_term,
        test_local_shell_output_decode_tolerates_non_utf8_bytes,
        test_local_shell_read_loop_preserves_split_utf8_characters,
        test_local_shell_read_loop_emits_replacement_text_for_non_utf8_bytes,
        test_local_shell_posix_write_encodes_text_as_utf8_bytes,
        test_uart_bridge_is_provided_by_backend_module,
        test_wsl_uart_scan_lists_windows_and_wsl_devices,
        test_wsl_manual_uart_port_identifies_windows_or_wsl_source,
        test_agent_audit_records_typed_events_without_raw_action_data,
        test_wrong_sid_cannot_approve_action,
        test_stale_mode_version_cannot_approve_action,
        test_stale_privacy_version_cannot_approve_action,
        test_mode_change_cancels_pending_action,
        test_connection_profile_limits_agent_permission_and_supplies_notes,
        test_agent_reject_uses_stale_and_pending_checks,
        test_terminal_close_invalidates_pending_action,
        test_disconnect_invalidates_agent_state,
        test_stale_epoch_write_is_rejected,
        test_transcript_store_sanitizes_terminal_output,
        test_transcript_retains_batched_terminal_output_and_utf8_boundaries,
        test_terminal_bridge_tracks_shared_session_metadata,
        test_ssh_target_metadata_is_structured_and_access_scoped,
        test_numbered_ssh_input_is_written_in_order,
        test_ssh_input_records_agent_metadata_after_validation,
        test_capability_queries_are_authorized_and_not_human_input,
        test_agent_input_metadata_bounds_and_sanitized_preview,
        test_privacy_state_blocks_agent_context_and_redacts_input_metadata,
        test_ssh_input_does_not_record_invalid_or_oversized_metadata,
        test_viewport_snapshot_is_sid_scoped,
        test_viewport_snapshot_accepts_attached_sid,
        test_viewport_snapshot_policy_blocks_and_clears_private_context,
        test_viewport_snapshot_rejects_oversized_payload,
        test_viewport_snapshot_stale_sequence_is_rejected,
        test_viewport_snapshot_context_clears_on_terminal_close_and_disconnect,
    ]
    for test in tests:
        reset_state()
        test()
        print(f'{test.__name__}: ok')


if __name__ == '__main__':
    main()
