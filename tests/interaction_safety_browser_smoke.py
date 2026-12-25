"""Guard keyboard focus, connection choice, approval visibility and destructive actions."""

from unittest.mock import patch

import agent_browser_smoke as fixture


def text(page, key, params=None):
    value = page.evaluate("""({key, params}) =>
        StandTermI18n.create(StandTermMessages, document.documentElement.lang).t(key, params)
    """, {'key': key, 'params': params or {}})
    assert value != key, f'Missing reviewed translation: {key}'
    return value


def selected_type(page):
    return page.evaluate("document.querySelector('input[name=connection_type]:checked').value")


def answer_dialog(page, accept):
    """Answer the next dialog and record its message."""
    messages = []

    def handle(dialog):
        messages.append(dialog.message)
        if accept:
            dialog.accept()
        else:
            dialog.dismiss()

    page.once('dialog', handle)
    return messages


def tab(page, terminal_id):
    return page.locator(f'.terminal-tab[data-terminal-id="{terminal_id}"]')


def active_id(page):
    return page.evaluate('window.terminalTest.getTerminalTabsState().activeTerminalId')


def connect_new_tab(page):
    page.click('#new-tab-btn')
    page.click('label[data-mode=local_shell]')
    page.click('#connectBtn')
    page.wait_for_function('window.terminalTest.getActiveAgentState()?.connected === true')
    return active_id(page)


def focus_terminal(page):
    page.locator('.terminal-pane.active .xterm-screen').click()
    page.wait_for_function('window.terminalTest.activeTerminalHasFocus()')


def input_events(page):
    return [item for item in fixture.get_emitted(page) if item['event'] == 'ssh_input']


def test_connection_choice_survives_policy_refresh(browser, url):
    context, page = fixture.new_page(browser, url)
    refreshes = []
    page.on('console', lambda message: refreshes.append(message) if '[standterm policy]' in message.text else None)
    try:
        page.click('#new-tab-btn')
        assert selected_type(page) == 'local_shell'

        # Selecting UART requests a port scan whose reply is a policy refresh.
        page.click('label[data-mode=uart]')
        for _ in range(100):
            if refreshes:
                break
            page.wait_for_timeout(100)
        assert refreshes, 'The UART port scan did not refresh the policy'
        assert selected_type(page) == 'uart', 'A port scan replaced the chosen connection type'
        assert page.locator('#uart-fields').is_visible()

        page.click('label[data-mode=ssh]')
        page.fill('#host', 'chosen.test')
        page.evaluate('window.terminalTest.applyTerminalPolicy(window.terminalTest.getTerminalPolicy())')
        assert selected_type(page) == 'ssh'
        assert page.locator('#host').is_visible() and page.input_value('#host') == 'chosen.test'

        # A choice the policy no longer allows still falls back to the default.
        page.evaluate("""() => {
            const policy = structuredClone(window.terminalTest.getTerminalPolicy());
            policy.connection_options.find(option => option.connection_type === 'ssh').allowed = false;
            window.terminalTest.applyTerminalPolicy(policy);
        }""")
        assert selected_type(page) == 'local_shell'
    finally:
        fixture.close_context(context)


def test_connection_choice_survives_page_startup(browser, url):
    context = browser.new_context(locale='en-US')
    page = context.new_page()
    try:
        # The initial policy refresh arrives after the form is already usable.
        page.goto(fixture.debug_url(url), wait_until='domcontentloaded')
        page.locator('label[data-mode=ssh]').click()
        page.wait_for_function('window.terminalTest.getActiveAgentState() !== null')
        page.wait_for_timeout(3000)
        assert selected_type(page) == 'ssh', 'Page startup replaced the chosen connection type'
    finally:
        fixture.close_context(context)


def test_default_connection_applies_without_a_choice(browser, url):
    context, page = fixture.new_page(browser, url)
    try:
        page.click('#new-tab-btn')
        page.evaluate('window.terminalTest.applyTerminalPolicy(window.terminalTest.getTerminalPolicy())')
        assert selected_type(page) == 'local_shell'
    finally:
        fixture.close_context(context)


def test_connection_prompt_survives_policy_refresh(browser, url):
    context, page = fixture.new_page(browser, url)
    refresh = 'window.terminalTest.applyTerminalPolicy(window.terminalTest.getTerminalPolicy())'
    try:
        page.click('#new-tab-btn')
        page.click('label[data-mode=ssh]')
        page.evaluate("id => window.terminalTest.handleSshOutput(" + """{
            terminal_id: id, message_type: 'connection_error', error_code: 'ssh_host_key_unknown',
            message: 'Host key is unknown', action_type: 'confirm_ssh_host_key', action_id: 'fixture',
            action_message: 'Fingerprint fixture', action_question: 'Trust this key?'})""", active_id(page))
        page.locator('#actionNoBtn').wait_for()
        page.evaluate(refresh)
        assert page.locator('#actionNoBtn').is_visible(), 'A policy refresh hid the host-key prompt'
        assert page.locator('#actionMessage').inner_text() == 'Fingerprint fixture'
        assert page.locator('#errorBox').inner_text() == 'Host key is unknown'

        # Another connection type makes both obsolete.
        page.click('label[data-mode=local_shell]')
        assert page.locator('#actionNoBtn').is_hidden() and page.locator('#errorBox').is_hidden()
    finally:
        fixture.close_context(context)


def test_settings_keeps_typing_out_of_the_terminal(browser, url):
    context, page = fixture.new_page(browser, url)
    try:
        page.click('#agent-toggle-btn')
        focus_terminal(page)
        # Desktop opens Settings through this interface while the terminal has focus.
        page.evaluate("window.standtermUi.run('settings', window.standtermUi.snapshot().terminalId)")
        page.locator('.settings-box').wait_for()
        fixture.clear_emitted(page)
        page.keyboard.type('echo LEAKED\n')
        # Delayed work, such as another connection finishing, may ask xterm for focus.
        page.evaluate("document.querySelector('.terminal-pane.active .xterm-helper-textarea').focus()")
        page.keyboard.type('echo LEAKED\n')
        for _ in range(60):
            page.keyboard.press('Tab')
            assert page.evaluate("""!document.activeElement.closest(
                '#terminal, #terminal-tabs, #controls, #status-bar, #agent-panel')"""), 'Tab reached the page behind Settings'
        assert not input_events(page), 'Typing in Settings reached the terminal'

        # A repeated request must keep the open draft.
        page.click('.settings-nav-item[data-tab="appearance"]')
        page.fill('#pref-fontSize', '21')
        page.evaluate("window.standtermUi.run('settings', window.standtermUi.snapshot().terminalId)")
        assert page.input_value('#pref-fontSize') == '21'
        answer_dialog(page, True)
        page.click('#settings-close')
        page.locator('.settings-box').wait_for(state='hidden')
        page.wait_for_function('window.terminalTest.activeTerminalHasFocus()')
        page.keyboard.type('x')
        assert input_events(page), 'The terminal stayed blocked after Settings closed'

        # Unchanged preferences close without a prompt.
        page.click('#quick-settings')
        unexpected = answer_dialog(page, True)
        page.click('#settings-close')
        page.locator('.settings-box').wait_for(state='hidden')
        assert not unexpected
    finally:
        fixture.close_context(context)


def propose_input(page):
    """Submit through the page's own mock control, whose reply is a real approval action."""
    page.evaluate("""() => {
        document.getElementById('agent-mock-input').value = 'whoami\\\\n';
        document.getElementById('agent-mock-send-btn').click();
    }""")


def test_hidden_approval_is_visible(browser, url, locale):
    context, page = fixture.new_page(browser, url, ui_language=locale)
    try:
        title = page.title()
        first = active_id(page)
        toggle = page.locator('#agent-toggle-btn')
        page.click('#agent-toggle-btn')
        page.click('#agent-access-toggle-btn')
        page.click('button[data-agent-mode="approval_pending"]:not([disabled])')
        page.wait_for_function("window.terminalTest.getActiveAgentState().mode === 'approval_pending'")
        page.click('#agent-panel-close-btn')
        assert toggle.inner_text() == text(page, 'agent.panel.show')
        assert tab(page, first).locator('.tab-agent-approval').is_hidden()

        propose_input(page)
        tab(page, first).locator('.tab-agent-approval').wait_for()
        assert toggle.inner_text() == text(page, 'agent.approval.review')
        assert page.title() == f"{text(page, 'agent.approval.needed')} - {title}"

        # The signal stays with its tab when another terminal is active.
        second = connect_new_tab(page)
        assert tab(page, first).locator('.tab-agent-approval').is_visible()
        assert text(page, 'agent.approval.needed') in tab(page, first).get_attribute('aria-label')
        assert tab(page, second).locator('.tab-agent-approval').is_hidden()
        assert toggle.inner_text() == text(page, 'agent.panel.show')
        assert page.title().startswith(text(page, 'agent.approval.needed'))

        tab(page, first).click()
        fixture.clear_emitted(page)
        toggle.click()
        assert page.locator('#agent-action-box').is_visible()
        assert not fixture.get_emitted(page, 'agent_action_approve'), 'Reviewing approved the proposal'
        page.click('#agent-reject-btn')
        tab(page, first).locator('.tab-agent-approval').wait_for(state='hidden')
        assert page.title() == title

        # Closing the tab that waits must not leave a stale page title.
        propose_input(page)
        tab(page, first).locator('.tab-agent-approval').wait_for()
        tab(page, second).click()
        answer_dialog(page, True)
        tab(page, first).locator('.tab-close').click()
        assert page.title() == title
    finally:
        fixture.close_context(context)


def test_closing_a_connected_tab_asks_first(browser, url):
    context, page = fixture.new_page(browser, url)
    try:
        second = connect_new_tab(page)
        fixture.clear_emitted(page)
        label = tab(page, second).locator('.tab-title').inner_text()
        expected = [text(page, 'browser.chrome.confirm_close_terminal', {'target': label})]
        for close in (lambda: tab(page, second).locator('.tab-close').click(),
                      lambda: page.evaluate("id => window.standtermUi.run('closeTab', id)", second)):
            messages = answer_dialog(page, False)
            close()
            assert messages == expected
            assert tab(page, second).count() == 1
            assert not fixture.get_emitted(page, 'close_terminal')
        answer_dialog(page, True)
        tab(page, second).locator('.tab-close').click()
        tab(page, second).wait_for(state='detached')
        assert fixture.get_emitted(page, 'close_terminal')

        # Nothing is lost by closing a tab that never connected.
        page.click('#new-tab-btn')
        unused = active_id(page)
        messages = answer_dialog(page, False)
        tab(page, unused).locator('.tab-close').click()
        tab(page, unused).wait_for(state='detached')
        assert not messages
    finally:
        fixture.close_context(context)


def test_ended_shell_can_be_reopened(browser, url):
    context, page = fixture.new_page(browser, url)
    try:
        second = connect_new_tab(page)
        focus_terminal(page)
        page.keyboard.type('sleep 1; exit\n')
        tab(page, 'main').click()
        page.wait_for_selector(f'.terminal-tab[data-terminal-id="{second}"]:not(.connected)')
        tab(page, second).click()
        assert page.locator('#errorBox').is_visible() and page.locator('#errorBox').inner_text()
        page.click('#reconnect-btn')
        page.wait_for_function('window.terminalTest.getActiveAgentState()?.connected === true')
        assert page.locator('#errorBox').is_hidden() and page.locator('#reconnect-box').is_hidden()
    finally:
        fixture.close_context(context)


def test_reconnect_repeats_device_settings(browser, url):
    context, page = fixture.new_page(browser, url)
    cases = {
        'telnet': [('#telnet-host', 'switch.test', 'other.test'), ('#telnet-port', '2323', '24'), ('#telnet-encoding', 'big5', 'utf-8')],
        'uart': [('#uart-port', '/dev/ttyFIXTURE', '/dev/ttyOTHER'), ('#uart-baud', '9600', '115200')],
    }

    def fill(fields, column):
        for field in fields:
            control = page.locator(field[0])
            if control.evaluate("element => element.tagName === 'SELECT'"):
                control.select_option(field[column])
            else:
                control.fill(field[column])

    def started():
        start = fixture.get_emitted(page, 'start_ssh')[-1]['args'][0]
        page.evaluate('''({id, type}) => {
            for (const message_type of ['ssh_connected', 'ssh_closed']) window.terminalTest.handleSshOutput(
                {terminal_id: id, connection_type: type, message_type, message: 'Device closed'});
        }''', {'id': start['terminal_id'], 'type': start['connection_type']})
        return start

    try:
        page.click('#new-tab-btn')
        page.evaluate('() => window.terminalTest.captureSshStartsForTest()')
        for kind, fields in cases.items():
            page.click(f'label[data-mode={kind}]')
            if kind == 'uart':
                page.evaluate('''() => {
                    const select = document.getElementById('uart-port-select');
                    if (!select.options.length) return;  // Without detected ports the manual field is already shown.
                    select.value = [...select.options].at(-1).value;
                    select.dispatchEvent(new Event('change'));
                }''')
            fill(fields, 1)
            page.click('#connectBtn')
            first = started()
            assert first['connection_type'] == kind and page.locator('#reconnect-box').is_visible()
            fill(fields, 2)
            page.click('#reconnect-btn')
            assert started() == first, 'Reconnect used the edited form'
            page.click('label[data-mode=local_shell]')
            page.click('#reconnect-edit-btn')
            assert selected_type(page) == kind
            assert [page.input_value(field[0]) for field in fields] == [field[1] for field in fields]
    finally:
        fixture.close_context(context)


def test_desktop_links_and_context_menu(browser, url, desktop):
    context, page = fixture.new_page(browser, url)
    try:
        page.evaluate('() => { window.openedUrls = []; window.open = value => { window.openedUrls.push(value); return null; }; }')
        page.locator('.terminal-pane.active .xterm-screen').click(button='right')
        page.locator('#context-menu').wait_for()
        assert page.locator('#native-menu-option').is_visible() is not desktop
        assert page.locator('#settings-option').is_visible()
        page.evaluate("""() => {
            const option = document.getElementById('open-overlay-option');
            option.dataset.url = 'https://example.invalid/docs';
            option.click();
        }""")
        assert page.locator('#url-overlay').is_visible() is not desktop
        # A stored opt-out would leave Desktop without any context menu.
        page.click('#quick-settings')
        assert page.locator('#pref-useCustomMenu').is_visible() is not desktop
        page.evaluate("document.getElementById('pref-useCustomMenu').checked = false")
        page.click('#settings-save')
        if not desktop:
            page.click('#close-overlay')
        page.locator('.terminal-pane.active .xterm-screen').click(button='right')
        page.wait_for_timeout(300)  # The custom menu opens after a short delay.
        assert page.locator('#context-menu').is_visible() is desktop
        opened = page.evaluate('window.openedUrls')
        assert opened == (['https://example.invalid/docs'] if desktop else []), (desktop, opened)
    finally:
        fixture.close_context(context)


def test_history_picker_keeps_the_connection_panel_still(browser, url, locale, screenshots=None):
    """Opening a long history list must not resize, scroll or wrap the panel behind it."""
    context, page = fixture.new_page(browser, url, ui_language=locale)
    measure = """() => {
        const rect = id => document.getElementById(id).getBoundingClientRect().toJSON();
        const controls = document.getElementById('controls');
        return { controls: rect('controls'), toggle: rect('ssh-session-picker-toggle'),
            scrollHeight: controls.scrollHeight, clientWidth: controls.clientWidth,
            labels: [...document.querySelectorAll('.mode-selector label')].map(item => item.offsetHeight) };
    }"""
    try:
        page.click('#new-tab-btn')
        page.click('label[data-mode=ssh]')
        page.evaluate("""() => window.terminalTest.setSshSessionState({ history: [], profiles:
            Array.from({ length: 24 }, (_, i) => ({ id: `profile-${i}`, sortOrder: i, name: `Server ${i}`,
                host: `host-${i}.example`, port: '22', username: 'user', keyId: null })) })""")
        page.add_style_tag(content='#policy-debug-panel { display: none !important; }')
        panel = page.locator('#ssh-session-picker-panel')

        def reveal_toggle():
            # Scrolling closes the list, so let the scroll event settle before opening it.
            page.locator('#ssh-session-picker-toggle').scroll_into_view_if_needed()
            page.wait_for_timeout(100)

        for height in (1000, 887, 640, 480):
            page.set_viewport_size({'width': 900, 'height': height})
            reveal_toggle()
            before = page.evaluate(measure)
            assert len(set(before['labels'])) == 1 and before['labels'][0] < 45, (locale, height, before['labels'])
            page.click('#ssh-session-picker-toggle')
            assert panel.is_visible(), (locale, height)
            assert page.evaluate(measure) == before, (locale, height, 'the open list changed the panel')
            box = panel.bounding_box()
            assert box['y'] >= 0 and box['y'] + box['height'] <= height, (locale, height, box)
            assert box['height'] >= 120, (locale, height, box)
            assert abs(box['x'] - before['toggle']['x']) < 1, (locale, height, box)
            if screenshots:
                page.screenshot(path=f'{screenshots}/picker-{locale}-{height}.png')
            page.click('#ssh-session-picker-toggle')
            assert not panel.is_visible(), (locale, height, 'the button did not close the list')

        # The last entry is reachable and selecting it fills the form.
        reveal_toggle()
        page.click('#ssh-session-picker-toggle')
        page.click('.ssh-session-picker-entry[data-entry-id=profile-23]')
        assert page.input_value('#host') == 'host-23.example'
        assert not panel.is_visible()

        for dismiss in (lambda: page.mouse.click(5, 300),
                        lambda: page.set_viewport_size({'width': 880, 'height': 480}),
                        lambda: page.evaluate("document.getElementById('controls').scrollTop = 0"),
                        lambda: page.evaluate("window.standtermUi.run('settings')")):
            reveal_toggle()
            page.click('#ssh-session-picker-toggle')
            assert panel.is_visible()
            dismiss()
            page.wait_for_function("!document.getElementById('ssh-session-picker-panel').matches(':popover-open')")
    finally:
        fixture.close_context(context)


def start_server(desktop=False):
    """Start with Local Shell as an unforced default, as a normal launch does."""
    original_popen = fixture.subprocess.Popen

    def launch(args, **kwargs):
        args = ['--default-connection' if value == '--force-connection' else value for value in args]
        return original_popen(args, **kwargs)

    with patch.object(fixture.subprocess, 'Popen', side_effect=launch):
        return fixture.start_server(desktop=desktop)


def main():
    with fixture.load_playwright()[0]() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            for desktop in (False, True):
                process, url = start_server(desktop)
                try:
                    if not desktop:
                        test_connection_choice_survives_page_startup(browser, url)
                        test_connection_choice_survives_policy_refresh(browser, url)
                        test_default_connection_applies_without_a_choice(browser, url)
                        test_connection_prompt_survives_policy_refresh(browser, url)
                        test_settings_keeps_typing_out_of_the_terminal(browser, url)
                        for locale in ('en', 'zh-TW'):
                            test_hidden_approval_is_visible(browser, url, locale)
                            test_history_picker_keeps_the_connection_panel_still(browser, url, locale)
                        test_closing_a_connected_tab_asks_first(browser, url)
                        test_ended_shell_can_be_reopened(browser, url)
                        test_reconnect_repeats_device_settings(browser, url)
                    test_desktop_links_and_context_menu(browser, url, desktop)
                finally:
                    fixture.stop_server(process)
        finally:
            browser.close()
    print('Interaction safety browser smoke passed.')


if __name__ == '__main__':
    main()
