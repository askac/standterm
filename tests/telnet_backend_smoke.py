"""Exercise Telnet negotiation, byte handling and a real local TCP console."""

import socket
import threading
import time
from pathlib import Path
import sys
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from terminal_backends.base import BackendPolicyContext, TerminalBridgeRuntime
from terminal_backends.telnet import (
    BINARY, DO, ECHO, IAC, NAWS, NOP, SB, SE, TTYPE, WILL, WONT,
    TELNET_OPTIONS, TelnetBackendPlugin, TelnetBridge, TelnetProtocol, local_echo_text,
)
from terminal_backends import telnet


def test_protocol():
    protocol = TelnetProtocol(80, 24)
    assert bytes((IAC, WILL, BINARY)) not in protocol.initial_commands()
    assert bytes((IAC, DO, BINARY)) not in protocol.initial_commands()
    assert protocol.feed(bytes((IAC,)))[0] == b''
    output, reply = protocol.feed(bytes((WILL, BINARY, IAC, DO, BINARY, IAC, DO, NAWS)))
    assert output == b''
    assert BINARY in protocol.remote_options and BINARY in protocol.local_options
    assert protocol.encode_input(b'command\r') == b'command\r'
    assert protocol.feed(b'result\n# ')[0] == b'result\n# '
    assert bytes((IAC, SB, NAWS, 0, 80, 0, 24, IAC, SE)) in reply
    assert protocol.feed(bytes((IAC, SB, TTYPE, 1, IAC, SE)))[1] == b''
    _, reply = protocol.feed(bytes((IAC, DO, TTYPE, IAC, SB, TTYPE, 1, IAC, SE)))
    assert b'XTERM-256COLOR' in reply
    output, _ = protocol.feed(bytes((0, 127, 128, IAC)))
    assert output == bytes((0, 127, 128))
    assert protocol.feed(bytes((IAC,)))[0] == bytes((255,))
    assert protocol.encode_input(bytes((0, 255, 128))) == bytes((0, 255, 255, 128))
    assert bytes((0, 255, 255)) in protocol.window_size(255, 24)
    protocol.feed(bytes((IAC, DO, 99)))
    assert 99 not in protocol.local_options
    protocol.feed(bytes((IAC, 252, BINARY, IAC, 254, BINARY)))
    assert protocol.encode_input(b'command\r') == b'command\r\n'
    assert protocol.feed(b'line\r')[0] == b'line'
    assert protocol.feed(b'\x00')[0] == b'\r'
    assert protocol.feed(b'next')[0] == b'next'


def test_text_mode():
    protocol = TelnetProtocol()
    assert protocol.encode_input(b'command\r') == b'command\r\n'
    assert protocol.encode_input(b'command\r\n') == b'command\r\n'
    assert protocol.encode_input(b'command\n') == b'command\r\n'
    for encoding in ('utf-8', 'cp950'):
        text = '中文'.encode(encoding)
        assert protocol.encode_input(text) == text
        assert protocol.feed(text)[0] == text
    assert protocol.feed(b'result\r')[0] == b'result'
    assert protocol.feed(b'\n# ')[0] == b'\r\n# '
    assert protocol.feed(b'progress\r\x00next')[0] == b'progress\rnext'


def test_enter_key_and_terminal_type():
    for value, expected in (('auto', b'\r\n'), ('cr', b'\r'), ('cr-nul', b'\r\0'), ('lf', b'\n')):
        protocol = TelnetProtocol(enter_key=value)
        for newline in (b'\r', b'\n', b'\r\n'):
            assert protocol.encode_input(b'show' + newline) == b'show' + expected, (value, newline)
    # An explicit choice also applies after the device switches to binary mode.
    protocol = TelnetProtocol(enter_key='lf')
    protocol.feed(bytes((IAC, DO, BINARY)))
    assert protocol.encode_input(b'show\r') == b'show\n'
    protocol = TelnetProtocol(terminal_type='vt220')
    reply = protocol.feed(bytes((IAC, DO, TTYPE, IAC, SB, TTYPE, 1, IAC, SE)))[1]
    assert bytes((IAC, SB, TTYPE, 0)) + b'VT220' + bytes((IAC, SE)) in reply


def test_local_echo_text():
    assert local_echo_text('show\r') == 'show\r\n'
    assert local_echo_text('a\r\nb') == 'a\r\nb'
    assert local_echo_text('\x7f') == local_echo_text('\b') == '\b \b'
    assert local_echo_text('中\u3000文') == '中\u3000文'
    for silent in ('\x1b[A', '\x1bOP', '\x1b[?1;2c', '\x1b]10;rgb:ff/ff/ff\x1b\\', '\x1b', '\x03'):
        assert local_echo_text(silent) == '', repr(silent)
    assert local_echo_text('\x1b[200~pasted\x1b[201~') == 'pasted'


def make_bridge(output=None, **options):
    runtime = TerminalBridgeRuntime(
        emit_socket=lambda event, payload, room=None: output is not None and output.append(payload),
        build_metadata=lambda *args: {}, append_transcript=lambda *args: None,
        unregister_bridge=lambda *args: None, sleep=time.sleep, max_replay_events=100, max_replay_bytes=100000,
    )
    bridge = TelnetBridge('session', 'main', 'device.local', 23, 'utf-8', 'windows', runtime, options=options)
    bridge.attach('browser')
    bridge.socket = Mock()
    bridge.socket.send.side_effect = lambda data: len(data)
    return bridge


def sent(bridge):
    return b''.join(call.args[0] for call in bridge.socket.send.call_args_list)


def test_input_options():
    bridge = make_bridge()
    bridge.write('ab\x7f\r')
    assert sent(bridge) == b'ab\x7f\r\n'
    output = []
    bridge = make_bridge(output, backspace='bs', local_echo='auto')
    bridge.write('ab\x7f\r')
    assert sent(bridge) == b'ab\b\r\n'
    assert [item['data'] for item in output] == ['ab\b \b\r\n']
    # A device that takes over echoing, for example at a password prompt, must stay the only echo.
    bridge.protocol.feed(bytes((IAC, WILL, ECHO)))
    bridge.write('secret')
    assert len(output) == 1
    bridge.protocol.feed(bytes((IAC, WONT, ECHO)))
    bridge.write('x')
    assert output[-1]['data'] == 'x'


def test_negotiation_and_keepalive():
    for negotiation, starts in (('active', True), ('passive', False)):
        sock = Mock()
        sock.send.side_effect = lambda data: len(data)
        with patch.object(telnet, 'WindowsNetworkSocket', return_value=sock):
            bridge = make_bridge(negotiation=negotiation)
            assert bridge.connect(80, 24) == (True, None)
            assert bool(sock.send.called) is starts, negotiation
            # Waiting for the device still answers it.
            assert bytes((IAC, WILL, NAWS)) in bridge.protocol.feed(bytes((IAC, DO, NAWS)))[1]
    for keepalive, idle, expected in (('0', 9999, b''), ('30', 29, b''), ('30', 30, bytes((IAC, NOP)))):
        bridge = make_bridge(keepalive=keepalive)
        # A fixed whole second keeps the exact limit free of floating-point rounding.
        bridge.last_sent_at = 1000.0
        with patch.object(telnet.time, 'monotonic', return_value=bridge.last_sent_at + idle):
            bridge._send_keepalive_if_idle()
            bridge._send_keepalive_if_idle()
        assert sent(bridge) == expected, (keepalive, idle)


def test_option_validation():
    plugin = TelnetBackendPlugin(lambda ip, browser_authorized=False: True)
    validate = lambda **data: plugin.validate_start_payload({'host': 'device.local', **data}, 'main', '127.0.0.1')
    payload, error = validate()
    assert error is None
    assert payload['options'] == {name: values[0] for name, values in TELNET_OPTIONS.items()}
    schema = {field.name: field for field in plugin.get_start_form_schema(BackendPolicyContext(client_ip='127.0.0.1'))}
    for name, values in TELNET_OPTIONS.items():
        assert [item['value'] for item in schema[name].options] == list(values)
        for value in values:
            assert validate(**{name: value})[0]['options'][name] == value
        for value in ('unknown', None, 30, []):
            assert validate(**{name: value})[1]['error_code'] == 'telnet_invalid_option', (name, value)
    for name in ('x' * 65, 'bad\n', 5):
        assert validate(profile_name=name)[1]['error_code'] == 'telnet_invalid_profile_name'
    for name, label in ((None, 'Telnet device.local:23'), (' ', 'Telnet device.local:23'), ('Core switch', 'Telnet - Core switch')):
        payload, error = validate(profile_name=name)
        assert error is None
        with patch.object(TelnetBridge, '_default_runtime', Mock()):
            assert plugin.create_bridge('session', 'main', payload).terminal_label == label


def test_validation():
    plugin = TelnetBackendPlugin(lambda ip, browser_authorized=False: ip == '127.0.0.1' or browser_authorized)
    context = BackendPolicyContext(client_ip='127.0.0.1')
    with patch.object(telnet, 'windows_network_executable', return_value=None):
        assert 'network_origin' not in {field.name for field in plugin.get_start_form_schema(context)}
        payload, error = plugin.validate_start_payload({'host': 'device.local', 'port': 23}, 'main', '127.0.0.1')
        assert error is None and payload['network_origin'] == 'core'
        for field, value in [('host', ''), ('port', 0), ('port', True), ('encoding', 'unknown'),
                             ('encoding', []), ('network_origin', 'windows')]:
            invalid = {'host': 'device.local', 'port': 23, field: value}
            assert plugin.validate_start_payload(invalid, 'main', '127.0.0.1')[1]
        assert plugin.validate_start_payload({'host': 'device.local'}, 'main', 'remote')[1]
    with patch.object(telnet, 'windows_network_executable', return_value='powershell.exe'):
        assert 'network_origin' in {field.name for field in plugin.get_start_form_schema(context)}
        payload, error = plugin.validate_start_payload({'host': 'device.local', 'network_origin': 'windows'},
                                                       'main', '127.0.0.1')
        assert error is None and payload['network_origin'] == 'windows'


def test_socket():
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(1)
    responses = []
    ready = threading.Event()

    def device():
        try:
            conn, _ = listener.accept()
            with conn:
                conn.settimeout(2)
                initial = conn.recv(1024)
                assert bytes((IAC, WILL, NAWS)) in initial
                conn.sendall(bytes((IAC, DO, NAWS, IAC, DO, BINARY, IAC, WILL, BINARY)))
                conn.sendall('中文'.encode('cp950')[:1])
                conn.sendall('中文'.encode('cp950')[1:] + b'\r\n')
                ready.set()
                responses.append(conn.recv(1024))
        finally:
            listener.close()

    thread = threading.Thread(target=device, daemon=True)
    thread.start()
    output = []
    runtime = TerminalBridgeRuntime(
        emit_socket=lambda event, payload, room=None: output.append(payload),
        build_metadata=lambda *args: {}, append_transcript=lambda *args: None,
        unregister_bridge=lambda *args: None, sleep=time.sleep,
        max_replay_events=100, max_replay_bytes=100000,
    )
    bridge = TelnetBridge('session', 'main', '127.0.0.1', listener.getsockname()[1], 'big5', 'core', runtime)
    bridge.attach('browser')
    success, error = bridge.connect(80, 24)
    assert success, error
    reader = threading.Thread(target=bridge.read_loop, daemon=True)
    reader.start()
    assert ready.wait(2)
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and not any('中文' in item.get('data', '') for item in output):
        time.sleep(0.01)
    assert any('中文' in item.get('data', '') for item in output), output
    bridge.write('ping\r')
    reader.join(timeout=3)
    thread.join(timeout=3)
    assert any(bytes((IAC, SB, NAWS, 0, 80, 0, 24, IAC, SE)) in response for response in responses), responses
    assert not reader.is_alive() and not thread.is_alive()


def test_windows_transport():
    runtime = TerminalBridgeRuntime(
        emit_socket=lambda *args, **kwargs: None, build_metadata=lambda *args: {},
        append_transcript=lambda *args: None, unregister_bridge=lambda *args: None,
        sleep=time.sleep, max_replay_events=10, max_replay_bytes=1000,
    )
    sock = Mock()
    sock.send.side_effect = lambda data: len(data)
    with patch.object(telnet, 'WindowsNetworkSocket', return_value=sock):
        bridge = TelnetBridge('session', 'main', 'device.local', 23, 'utf-8', 'windows', runtime)
        assert bridge.connect(80, 24) == (True, None)
        sock.connect.assert_called_once_with(('device.local', 23), timeout=telnet.CONNECT_TIMEOUT)
        bridge.close()
        sock.close.assert_called_once()


if __name__ == '__main__':
    test_protocol()
    test_text_mode()
    test_enter_key_and_terminal_type()
    test_local_echo_text()
    test_input_options()
    test_negotiation_and_keepalive()
    test_option_validation()
    test_validation()
    test_socket()
    test_windows_transport()
    print('Telnet backend smoke passed.')
