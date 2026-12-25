"""Verify Telnet form policy, bilingual copy and the Windows-origin payload."""

import json
import sys
import socket
import threading
import time
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_browser_smoke as fixture
from terminal_backends.telnet import TELNET_OPTIONS


OPTION_DEFAULTS = {name: values[0] for name, values in TELNET_OPTIONS.items()}


def text(page, key, params=None):
    value = page.evaluate("""({key, params}) =>
        StandTermI18n.create(StandTermMessages, document.documentElement.lang).t(key, params)
    """, {'key': key, 'params': params or {}})
    assert value != key, f'Missing reviewed translation: {key}'
    return value


def stored(page, name):
    return page.evaluate("name => JSON.parse(localStorage.getItem(`standterm.telnet${name}.v1`) || '[]')", name)


def pick(page, name):
    page.click('#telnet-session-picker-toggle')
    page.locator('#telnet-session-picker-panel .ssh-session-picker-entry').filter(has_text=name).first.click()


def test_form(browser, url, locale):
    context, page = fixture.new_page(browser, url, ui_language=locale)
    try:
        page.click('#new-tab-btn')
        page.evaluate("""() => {
            const policy = window.terminalTest.getTerminalPolicy();
            const telnet = policy.connection_options.find(option => option.connection_type === 'telnet');
            telnet.allowed = true;
            telnet.start_fields = telnet.start_fields.filter(field => field.name !== 'network_origin');
            window.terminalTest.applyTerminalPolicy(policy);
            window.terminalTest.setConnectionTypeForTest('telnet');
        }""")
        assert page.locator('#telnet-fields').is_visible()
        assert page.locator('#telnet-network-origin-field').is_hidden()
        assert page.locator('#telnet-network-origin').is_disabled()
        assert page.locator('#telnet-encoding').input_value() == 'utf-8'
        assert page.locator('label[for="telnet-encoding"]').inner_text() == (
            '文字編碼' if locale == 'zh-TW' else 'Encoding')
        page.fill('#telnet-host', 'device.test')
        page.fill('#telnet-port', '2323')
        page.select_option('#telnet-encoding', 'big5')
        form = page.evaluate('() => window.terminalTest.getConnectionFormDataForTest()')
        assert {key: form[key] for key in ('connection_type', 'host', 'port', 'encoding')} == {
            'connection_type': 'telnet', 'host': 'device.test', 'port': '2323', 'encoding': 'big5'}
        assert 'network_origin' not in form
        assert {name: form[name] for name in OPTION_DEFAULTS} == OPTION_DEFAULTS
        page.evaluate("""() => {
            const policy = window.terminalTest.getTerminalPolicy();
            const telnet = policy.connection_options.find(option => option.connection_type === 'telnet');
            telnet.start_fields.push({name:'network_origin',value_type:'string',input_type:'select',
                options:[{value:'core'},{value:'windows'}],default_value:'core'});
            window.terminalTest.applyTerminalPolicy(policy);
            window.terminalTest.setConnectionTypeForTest('telnet');
        }""")
        details = page.locator('#telnet-network-origin-field')
        assert not page.locator('#telnet-advanced').evaluate('(element) => element.open')
        page.click('#telnet-advanced summary')
        assert details.is_visible()
        page.check('#telnet-network-origin')
        form = page.evaluate('() => window.terminalTest.getConnectionFormDataForTest()')
        assert form['network_origin'] == 'windows'
        page.evaluate("""() => {
            const policy = window.terminalTest.getTerminalPolicy();
            const telnet = policy.connection_options.find(option => option.connection_type === 'telnet');
            telnet.start_fields = telnet.start_fields.filter(field => field.name !== 'network_origin');
            window.terminalTest.applyTerminalPolicy(policy);
            window.terminalTest.setConnectionTypeForTest('telnet');
        }""")
        assert details.is_hidden()
        assert 'network_origin' not in page.evaluate('() => window.terminalTest.getConnectionFormDataForTest()')
    finally:
        fixture.close_context(context)


def test_live_connection(browser, url):
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(1)
    received = []
    done = threading.Event()
    input_received = threading.Event()

    def device():
        try:
            conn, _ = listener.accept()
            with conn:
                conn.settimeout(30)
                received.append(conn.recv(1024))
                conn.sendall(b'DEVICE READY\r\n')
                while not done.is_set():
                    chunk = conn.recv(1024)
                    received.append(chunk)
                    if b'id' in b''.join(received):
                        input_received.set()
                        # Device telnetd disables OPOST when the client requests binary output.
                        binary_output = b'\xff\xfd\x00' in b''.join(received)
                        newline = b'\n' if binary_output else b'\r\n'
                        # Let the local echo, which ends its line, arrive before the reply.
                        time.sleep(0.3)
                        conn.sendall(b'ID OK' + newline + b'# ')
                        break
                done.wait(3)
        finally:
            listener.close()

    thread = threading.Thread(target=device, daemon=True)
    thread.start()
    context, page = fixture.new_page(browser, url)
    try:
        page.click('#new-tab-btn')
        page.evaluate("() => window.terminalTest.setConnectionTypeForTest('telnet')")
        page.fill('#telnet-host', '127.0.0.1')
        page.fill('#telnet-port', str(listener.getsockname()[1]))
        port = str(listener.getsockname()[1])
        page.click('#telnet-advanced summary')
        page.select_option('#telnet-options [data-telnet-option=enterKey]', 'cr')
        page.select_option('#telnet-options [data-telnet-option=localEcho]', 'auto')
        page.check('#telnet-save-profile')
        assert stored(page, 'Profiles') == [] and stored(page, 'History') == []
        page.click('#connectBtn')
        try:
            page.wait_for_function("() => window.terminalTest.getActiveAgentState()?.connected === true", timeout=8000)
        except Exception:
            print(page.evaluate("""() => ({active:window.terminalTest.getActiveAgentState(),
                starts:window.terminalTest.getEmitted().filter(item => item.event === 'start_ssh'),
                error:document.getElementById('errorBox').textContent,
                tabs:window.terminalTest.getTerminalTabsState()})"""), flush=True)
            raise
        page.locator('.terminal-pane.active .xterm-screen').click()
        page.keyboard.type('id')
        page.keyboard.press('Enter')
        assert input_received.wait(3), received
        assert b'id' in b''.join(received)
        page.wait_for_function("() => window.terminalTest.getActiveTerminalBufferCellsForTest(1)?.[0]?.chars === 'i'")
        name = f'127.0.0.1:{port}'
        saved, = stored(page, 'Profiles')
        recent, = stored(page, 'History')
        assert saved == {'name': name, **recent, 'agentNotes': '', 'agentModeLimit': 'direct_active'}, (saved, recent)
        assert (saved['host'], saved['port'], saved['enterKey'], saved['localEcho']) == ('127.0.0.1', port, 'cr', 'auto')
        assert f'Telnet - {name}' in page.locator('.terminal-tab.active').inner_text()
        page.wait_for_function("""() => {
            const cells = window.terminalTest.getActiveTerminalBufferCellsForTest(3);
            return cells && cells.some(cell => cell.chars === '#');
        }""")
        cells = page.evaluate('() => window.terminalTest.getActiveTerminalBufferCellsForTest(3)')
        assert cells[0]['chars'] == '#', cells[:10]
        mirror = page.evaluate('() => window.terminalTest.getActiveTerminalBufferCellsForTest(3, true)')
        assert mirror[0]['chars'] == '#', mirror[:10]
    finally:
        done.set()
        fixture.close_context(context)
        thread.join(timeout=3)
    assert not thread.is_alive()


def test_profile_agent_settings(browser, url):
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(4)
    port = listener.getsockname()[1]
    connections = []

    def accept():
        while True:
            try:
                connections.append(listener.accept()[0])
            except OSError:
                return

    threading.Thread(target=accept, daemon=True).start()
    profile = {'name': 'Production', 'host': '127.0.0.1', 'port': str(port), 'encoding': 'utf-8',
               'networkOrigin': 'core', 'agentNotes': 'Do not reload.', 'agentModeLimit': 'approval_pending'}
    store = lambda page, value: page.evaluate(
        "value => localStorage.setItem('standterm.telnetProfiles.v1', JSON.stringify([value]))", value)
    active = "() => window.terminalTest.getActiveAgentState()?.connected === true"
    starts = lambda page: [item['args'][0] for item in fixture.get_emitted(page, 'start_ssh')
                           if item['args'][0]['connection_type'] == 'telnet']
    context, page = fixture.new_page(browser, url)
    try:
        store(page, profile)
        page.click('#new-tab-btn')
        show_telnet(page)
        pick(page, 'Production')
        page.click('#connectBtn')
        page.wait_for_function(active, timeout=8000)
        assert (starts(page)[-1]['agent_notes'], starts(page)[-1]['agent_mode_limit']) == ('Do not reload.', 'approval_pending')

        # The default permission is Direct input; the profile lowers it without asking.
        page.locator('.terminal-tab.active .tab-agent-authorize').click()
        fixture.wait_for_agent(page, "state.mode === 'approval_pending' && state.external_token?.status === 'active'")
        page.click('#agent-toggle-btn')
        assert page.locator('[data-agent-mode=direct_active]').is_disabled()
        assert page.locator('[data-agent-mode=observe]').is_enabled()
        limit = text(page, 'agent.permission.limited', {'limit': text(page, 'agent.permission.approval')})
        assert limit in page.locator('#agent-permission-hint').inner_text()

        # A reconnect uses the settings saved since the last connection.
        store(page, {**profile, 'agentNotes': 'New notes', 'agentModeLimit': 'observe'})
        connections[-1].close()
        page.locator('#reconnect-btn').click(timeout=8000)
        page.wait_for_function(active, timeout=8000)
        assert (starts(page)[-1]['agent_notes'], starts(page)[-1]['agent_mode_limit']) == ('New notes', 'observe')

        # A deleted profile cannot raise the limit of the connection that used it.
        page.evaluate("() => localStorage.setItem('standterm.telnetProfiles.v1', '[]')")
        connections[-1].close()
        page.locator('#reconnect-btn').click(timeout=8000)
        page.wait_for_function(active, timeout=8000)
        assert starts(page)[-1]['agent_mode_limit'] == 'observe'
    finally:
        fixture.close_context(context)
        listener.close()
        for connection in connections:
            connection.close()


def show_telnet(page, windows=False):
    page.evaluate("""windows => {
        window.terminalTest.holdTerminalPolicyForTest();
        const policy = window.terminalTest.getTerminalPolicy();
        const telnet = policy.connection_options.find(option => option.connection_type === 'telnet');
        telnet.allowed = true;
        telnet.start_fields = telnet.start_fields.filter(field => field.name !== 'network_origin');
        if (windows) telnet.start_fields.push({name: 'network_origin',
            options: [{value: 'core'}, {value: 'windows'}]});
        window.terminalTest.applyTerminalPolicy(policy);
        window.terminalTest.setConnectionTypeForTest('telnet');
    }""", windows)
    # The debug log can cover controls when shell output arrives late.
    page.add_style_tag(content='#debug-hud, #payload-log, #policy-debug-panel { display: none !important; }')


def test_saved_profiles(browser, url, locale):
    context, page = fixture.new_page(browser, url, ui_language=locale)
    old = [{'name': '<Device>', 'host': 'device.test', 'port': '2323', 'encoding': 'big5', 'networkOrigin': 'windows'},
           {'name': 'Second', 'host': 'second.test', 'port': '23', 'encoding': 'utf-8', 'networkOrigin': 'core'}]
    status = page.locator('#telnet-profile-status')
    names = page.locator('#telnet-profile-list .ssh-profile-list-name')
    form = lambda: page.evaluate('() => window.terminalTest.getConnectionFormDataForTest()')

    def open_manager():
        page.click('#quick-settings')
        page.click('.settings-nav-item[data-tab="telnet-profiles"]')

    try:
        page.click('#new-tab-btn')
        show_telnet(page)
        page.click('#telnet-session-picker-toggle')
        assert page.locator('#telnet-session-picker-panel').inner_text() == text(page, 'telnet.profiles.empty_history')
        page.click('#telnet-session-picker-toggle')

        # Profiles saved by an earlier version still work and keep an unavailable Windows choice.
        page.evaluate("value => localStorage.setItem('standterm.telnetProfiles.v1', JSON.stringify(value))", old)
        pick(page, '<Device>')
        assert (form()['host'], form()['port'], form()['encoding']) == ('device.test', '2323', 'big5')
        assert form()['profile_name'] == '<Device>' and 'network_origin' not in form()
        indicator = page.locator('#telnet-profile-indicator')
        assert indicator.inner_text() == text(page, 'connection.profile', {'name': '<Device>'})
        page.select_option('#telnet-encoding', 'utf-8')
        assert indicator.inner_text() == text(page, 'connection.profile_modified', {'name': '<Device>'})
        page.fill('#telnet-host', 'other.test')
        assert 'profile_name' not in form(), 'A different host must not use the profile name'
        pick(page, '<Device>')

        # Settings edits, reorders and deletes stored profiles.
        show_telnet(page, windows=True)
        assert form()['network_origin'] == 'windows'
        open_manager()
        assert names.all_inner_texts() == ['<Device>', 'Second']
        names.first.click()
        assert page.locator('#telnet-profile-network').is_checked()
        page.fill('#telnet-profile-port', '65536')
        page.click('#telnet-profile-save')
        assert status.inner_text() == text(page, 'telnet.profiles.invalid')
        page.fill('#telnet-profile-port', '2424')
        page.fill('#telnet-profile-name', 'Second')
        page.click('#telnet-profile-save')
        assert status.inner_text() == text(page, 'telnet.profiles.duplicate')
        page.fill('#telnet-profile-name', 'Renamed')
        page.select_option('#telnet-profile-options [data-telnet-option=backspace]', 'bs')
        page.select_option('#telnet-profile-options [data-telnet-option=keepalive]', '60')
        page.fill('#telnet-profile-agent-notes', 'Line 1\nLine 2')
        page.select_option('#telnet-profile-agent-limit', 'observe')
        page.click('#telnet-profile-save')
        assert status.inner_text() == text(page, 'telnet.profiles.saved', {'name': 'Renamed'})
        page.click('#telnet-profile-down')
        assert names.all_inner_texts() == ['Second', 'Renamed']
        assert page.locator('#telnet-profile-down').is_disabled()
        renamed = stored(page, 'Profiles')[1]
        assert (renamed['port'], renamed['backspace'], renamed['keepalive'], renamed['networkOrigin']) == ('2424', 'bs', '60', 'windows')
        assert (renamed['agentNotes'], renamed['agentModeLimit']) == ('Line 1\nLine 2', 'observe')
        names.first.click()
        assert page.input_value('#telnet-profile-agent-notes') == ''
        names.nth(1).click()
        assert page.input_value('#telnet-profile-agent-notes') == 'Line 1\nLine 2'
        assert page.input_value('#telnet-profile-agent-limit') == 'observe'

        # An edit made in another window is reported and kept.
        page.evaluate("""() => {
            const key = 'standterm.telnetProfiles.v1';
            const profiles = JSON.parse(localStorage.getItem(key));
            profiles[1].host = 'elsewhere.test';
            localStorage.setItem(key, JSON.stringify(profiles));
        }""")
        page.click('#telnet-profile-save')
        assert status.inner_text() == text(page, 'telnet.profiles.changed_elsewhere')
        assert stored(page, 'Profiles')[1]['host'] == 'elsewhere.test'
        names.nth(1).click()
        page.once('dialog', lambda dialog: dialog.dismiss())
        page.click('#telnet-profile-delete')
        assert names.count() == 2
        page.once('dialog', lambda dialog: dialog.accept())
        page.click('#telnet-profile-delete')
        assert names.all_inner_texts() == ['Second']

        page.click('#telnet-profile-create')
        page.fill('#telnet-profile-name', 'Third')
        page.fill('#telnet-profile-host', 'third.test')
        page.click('#telnet-profile-save')
        assert names.all_inner_texts() == ['Second', 'Third']

        page.evaluate("""() => localStorage.setItem('standterm.telnetHistory.v1',
            JSON.stringify([{host: 'recent.test', port: '23', enterKey: 'lf'}]))""")
        page.click('#settings-close')
        pick(page, 'recent.test')
        assert form()['host'] == 'recent.test' and form()['enter_key'] == 'lf'
        open_manager()
        page.once('dialog', lambda dialog: dialog.accept())
        page.click('#telnet-history-clear')
        assert stored(page, 'History') == [] and page.locator('#telnet-history-clear').is_disabled()
        page.click('#settings-close')

        # Damaged storage is reported and never replaced.
        page.evaluate("() => localStorage.setItem('standterm.telnetProfiles.v1', '{broken')")
        page.check('#telnet-save-profile')
        page.click('#connectBtn')
        page.wait_for_function("() => document.getElementById('telnet-session-message').textContent")
        assert page.locator('#telnet-session-message').inner_text() == text(page, 'telnet.profiles.storage_unavailable')
        assert page.evaluate("() => localStorage.getItem('standterm.telnetProfiles.v1')") == '{broken'
        assert '"telnet"' not in json.dumps(fixture.get_emitted(page, 'start_ssh')), 'The connection started without saving'
    finally:
        fixture.close_context(context)


def main():
    original_popen = fixture.subprocess.Popen

    def launch(args, **kwargs):
        args = ['--default-connection' if value == '--force-connection' else value for value in args]
        return original_popen(args, **kwargs)

    with patch.object(fixture.subprocess, 'Popen', side_effect=launch):
        process, url = fixture.start_server()
    try:
        with fixture.load_playwright()[0]() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                for locale in ('en', 'zh-TW'):
                    test_form(browser, url, locale)
                    test_saved_profiles(browser, url, locale)
                test_live_connection(browser, url)
                test_profile_agent_settings(browser, url)
            finally:
                browser.close()
    finally:
        fixture.stop_server(process)
    print('Telnet browser smoke passed.')


if __name__ == '__main__':
    main()
