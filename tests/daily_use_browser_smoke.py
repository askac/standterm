"""Check find, copy, scrollback, keyboard control and the compact Agent button."""

import tempfile
import time
from pathlib import Path

import agent_browser_smoke as fixture
from interaction_safety_browser_smoke import (
    active_id, answer_dialog, connect_new_tab, focus_terminal, input_events, start_server, tab, text)


def run_command(page, command, marker):
    """Run a command, then wait for a marker that the typed text does not contain."""
    focus_terminal(page)
    page.keyboard.type(f"{command}; echo {marker[0]}''{marker[1:]}\n")
    page.wait_for_function("""marker => {
        const { tabs, activeTerminalId } = window.terminalTest.getTerminalTabsState();
        const rows = tabs.find(tab => tab.id === activeTerminalId).rows;
        for (let row = 0; row < rows; row++) {
            const cells = window.terminalTest.getActiveTerminalBufferCellsForTest(row);
            if (cells?.map(cell => cell?.chars || ' ').join('').trim() === marker) return true;
        }
        return false;
    }""", arg=marker)


def wait_status(page, expected):
    page.wait_for_function(
        "expected => document.getElementById('terminal-search-status').textContent === expected", arg=expected)


def copy_from_menu(page):
    page.evaluate("navigator.clipboard.writeText('')")
    box = page.locator('.terminal-pane.active .xterm-screen').bounding_box()
    page.mouse.click(box['x'] + 5, box['y'] + 5, button='right')
    page.locator('#copy-option').click()
    page.wait_for_function('window.terminalTest.activeTerminalHasFocus()')
    return page.evaluate('navigator.clipboard.readText()')


def test_find_and_copy(browser, url, locale):
    context, page = fixture.new_page(browser, url, ui_language=locale)
    context.grant_permissions(['clipboard-read', 'clipboard-write'])
    try:
        first = active_id(page)
        connect_new_tab(page)
        # The command text itself must not contain the searched words.
        run_command(page, "for i in $(seq 1 120); do printf 'row-%s nee''dle \\344\\270\\255\\346\\226\\207-%s\\n' $i $i; done", 'printed')
        fixture.clear_emitted(page)

        page.keyboard.press('Control+Shift+F')
        assert page.evaluate('document.activeElement.id') == 'terminal-search-input'
        page.keyboard.type('needle')
        wait_status(page, text(page, 'browser.search.position', {'current': 120, 'total': 120}))
        page.keyboard.press('Enter')
        wait_status(page, text(page, 'browser.search.position', {'current': 119, 'total': 120}))
        page.keyboard.press('Shift+Enter')
        wait_status(page, text(page, 'browser.search.position', {'current': 120, 'total': 120}))

        # Wide characters and lines above the screen are found; the match itself is selected.
        page.fill('#terminal-search-input', '\u4e2d\u6587-7')
        page.click('#terminal-search-older')
        page.fill('#terminal-search-input', 'row-3 ')
        wait_status(page, text(page, 'browser.search.position', {'current': 1, 'total': 1}))
        page.fill('#terminal-search-input', 'absent-text')
        wait_status(page, text(page, 'browser.search.none'))
        page.fill('#terminal-search-input', '\u4e2d\u6587-42')
        wait_status(page, text(page, 'browser.search.position', {'current': 1, 'total': 1}))
        page.keyboard.press('Escape')
        assert page.locator('#terminal-search').is_hidden()
        page.wait_for_function('window.terminalTest.activeTerminalHasFocus()')
        assert input_events(page) == [], 'Searching typed into the terminal'
        assert copy_from_menu(page) == '\u4e2d\u6587-42'

        # The menu opens search with the selection, and switching tabs closes it.
        page.locator('.terminal-pane.active .xterm-screen').click(button='right')
        page.locator('#search-terminal-option').click()
        assert page.input_value('#terminal-search-input') == '\u4e2d\u6587-42'
        tab(page, first).click()
        assert page.locator('#terminal-search').is_hidden()
    finally:
        fixture.close_context(context)


def test_copy_shortcut_and_mouse_programs(browser, url):
    context, page = fixture.new_page(browser, url)
    context.grant_permissions(['clipboard-read', 'clipboard-write'])
    mac = page.evaluate("navigator.platform.startsWith('Mac')")
    modifier = 'Alt' if mac else 'Shift'

    def select(mode, force):
        page.evaluate('''text => window.terminalTest.writeTerminalOutput(text)''',
                      '\x1b[?1000l\x1b[?1003l\x1b[2J\x1b[Halpha bravo charlie\r\n' + mode)
        page.wait_for_timeout(150)
        box = page.locator('.terminal-pane.active .xterm-screen').bounding_box()
        if force:
            page.keyboard.down(modifier)
        page.mouse.move(box['x'] + 2, box['y'] + 8)
        page.mouse.down()
        page.mouse.move(box['x'] + 100, box['y'] + 8, steps=5)
        page.mouse.up()
        if force:
            page.keyboard.up(modifier)
        page.mouse.move(box['x'] + 150, box['y'] + 80, steps=5)
    try:
        for mode in ('', '\x1b[?1000h\x1b[?1006h', '\x1b[?1003h\x1b[?1006h'):
            select(mode, bool(mode))
            assert copy_from_menu(page).startswith('alpha'), f'Menu copy lost the selection with {mode!r}'
            select(mode, bool(mode))
            page.evaluate("navigator.clipboard.writeText('')")
            fixture.clear_emitted(page)
            page.keyboard.press('Control+Shift+C')
            page.wait_for_function("async () => (await navigator.clipboard.readText()).startsWith('alpha')")
            assert input_events(page) == [], 'Copying typed into the terminal'
        select('\x1b[?1003h\x1b[?1006h', True)
        page.evaluate("navigator.clipboard.writeText('')")
        fixture.clear_emitted(page)
        if mac:
            # Inspect xterm's native copy event without writing to the system clipboard.
            page.evaluate("""document.addEventListener('copy', event => {
                window.copied = event.clipboardData.getData('text/plain');
                event.preventDefault();
            }, { once: true })""")
            page.keyboard.press('Meta+c')
            assert page.evaluate("window.copied?.startsWith('alpha')")
            assert input_events(page) == [], 'Cmd+C interrupted the program'
            select('\x1b[?1003h\x1b[?1006h', True)
            fixture.clear_emitted(page)
            page.keyboard.press('Control+c')
        else:
            # Ctrl+C copies once; holding it does nothing more and the next press interrupts.
            page.keyboard.down('Control')
            page.keyboard.down('c')
            page.wait_for_function("async () => (await navigator.clipboard.readText()).startsWith('alpha')")
            page.wait_for_timeout(100)
            page.keyboard.down('c')
            page.keyboard.up('c')
            assert input_events(page) == [], 'Copying with Ctrl+C interrupted the program'
            page.keyboard.press('c')
            page.keyboard.up('Control')
        page.wait_for_function("window.terminalTest.getEmitted().some(item => item.event === 'ssh_input' && item.args[0].data === '\\x03')")
        assert sum(item['args'][0]['data'] == '\x03' for item in input_events(page)) == 1
        # Without a selection the program still gets the pointer and the right button.
        fixture.clear_emitted(page)
        page.locator('.terminal-pane.active .xterm-screen').click(button='right', position={'x': 40, 'y': 40})
        page.wait_for_function("window.terminalTest.getEmitted().some(item => item.event === 'ssh_input' && item.args[0].data.startsWith('\\x1b[<2;'))")
        page.keyboard.press('Escape')
        if mac:
            # Leaving mouse tracking must restore rectangular Option-drag.
            page.evaluate('window.terminalTest.captureTerminalIoForTest()')
            page.evaluate('text => window.terminalTest.writeTerminalOutput(text)',
                          '\x1b[?1003l\x1b[?1006l\x1b[2J\x1b[Habcdef\r\n123456\r\n')
            page.wait_for_timeout(150)
            box = page.locator('.terminal-pane.active .xterm-screen').bounding_box()
            cols, rows = page.evaluate("""() => {
                const tab = window.terminalTest.getTerminalTabsState().tabs.find(tab => tab.active);
                return [tab.cols, tab.rows];
            }""")
            width, height = box['width'] / cols, box['height'] / rows
            page.keyboard.down('Alt')
            page.mouse.move(box['x'] + 0.1 * width, box['y'] + 0.5 * height)
            page.mouse.down()
            page.mouse.move(box['x'] + 3.1 * width, box['y'] + 1.5 * height, steps=5)
            page.mouse.up()
            page.keyboard.up('Alt')
            assert copy_from_menu(page).splitlines() == ['abc', '123']
        # A failed automatic copy leaves the text selected.
        page.evaluate('''() => { const prefs = JSON.parse(localStorage.getItem('terminal.pref.v1') || '{}');
            localStorage.setItem('terminal.pref.v1', JSON.stringify({ ...prefs, copyOnSelect: true })); }''')
        page.reload(wait_until='domcontentloaded')
        page.wait_for_function('() => window.terminalTest?.getActiveAgentState()?.connected === true')
        page.add_style_tag(content='#debug-hud, #payload-log { display: none !important; }')
        page.evaluate('''() => { navigator.clipboard.writeText = () => Promise.reject(new Error('fixture'));
            document.execCommand = () => false; }''')
        select('', False)
        page.wait_for_timeout(200)
        page.locator('.terminal-pane.active .xterm-screen').click(button='right', position={'x': 40, 'y': 40})
        page.locator('#copy-option').wait_for()
    finally:
        fixture.close_context(context)


def test_find_keeps_matches_with_copy_on_select(browser, url):
    context, page = fixture.new_page(browser, url)
    context.grant_permissions(['clipboard-read', 'clipboard-write'])
    try:
        page.click('#quick-settings')
        page.check('#pref-copyOnSelect')
        page.click('#settings-save')
        connect_new_tab(page)
        run_command(page, "echo fi''nd-me; echo fi''nd-me", 'printed')
        page.evaluate("navigator.clipboard.writeText('unchanged')")
        page.keyboard.press('Control+Shift+F')
        page.keyboard.type('find-me')
        wait_status(page, '2 of 2')
        page.click('#terminal-search-older')
        wait_status(page, '1 of 2')
        page.click('#terminal-search-older')
        wait_status(page, '2 of 2')
        page.wait_for_timeout(120)  # The automatic copy runs 50 ms after mouse release.
        assert page.evaluate('navigator.clipboard.readText()') == 'unchanged'
    finally:
        fixture.close_context(context)


def test_scrollback_setting(browser, url):
    context, page = fixture.new_page(browser, url)
    try:
        connect_new_tab(page)
        find = "for i in $(seq 1 3000); do echo li''ne-$i-; done"

        def oldest_is_kept(query):
            page.keyboard.press('Control+Shift+F')
            page.fill('#terminal-search-input', query)
            page.wait_for_function("document.getElementById('terminal-search-status').textContent !== ''")
            found = page.locator('#terminal-search-status').inner_text() != text(page, 'browser.search.none')
            page.keyboard.press('Escape')
            return found

        run_command(page, find, 'printed')
        assert not oldest_is_kept('line-5-'), 'The default history kept more than expected'
        page.click('#quick-settings')
        assert page.input_value('#pref-scrollback') == '1000'
        page.select_option('#pref-scrollback', '5000')
        page.click('#settings-save')
        run_command(page, find.replace('ne-', 'ne2-'), 'again')
        assert oldest_is_kept('line2-5-'), 'The open terminal ignored the new history size'
        page.reload(wait_until='domcontentloaded')
        page.wait_for_function('window.terminalTest?.getSocketState().connected')
        page.click('#quick-settings')
        assert page.input_value('#pref-scrollback') == '5000'
    finally:
        fixture.close_context(context)


def test_keyboard_control(browser, url, desktop):
    context, page = fixture.new_page(browser, url)
    try:
        main = active_id(page)
        second = connect_new_tab(page)
        third = connect_new_tab(page)
        tab(page, third).locator('.tab-title').focus()
        page.wait_for_timeout(150)  # The connection success handler requests focus after 100 ms.
        assert page.evaluate("document.activeElement.matches('.tab-title')"), 'Connection stole tab focus'
        focus_terminal(page)
        fixture.clear_emitted(page)

        def expect_tab(expected):
            page.wait_for_function('id => window.terminalTest.getTerminalTabsState().activeTerminalId === id', arg=expected)

        # Move to a tab title before the pending terminal switch has painted.
        # A stale animation frame must not redirect the next navigation key to the shell.
        assert page.evaluate("""async ([second, third]) => {
            window.terminalTest.switchTerminalForTest(second);
            window.terminalTest.switchTerminalForTest(third);
            const title = document.querySelector('.terminal-tab.active .tab-title');
            title.focus();
            await new Promise(requestAnimationFrame);
            return document.activeElement === title;
        }""", [second, third]), 'A delayed terminal switch stole focus from the tab title'
        focus_terminal(page)

        for keys, expected in (('Control+Alt+PageUp', second), ('Control+Alt+PageUp', main),
                               ('Control+Alt+PageUp', third), ('Control+Alt+PageDown', main), ('Control+Alt+PageUp', third)):
            page.keyboard.press(keys)
            expect_tab(expected)
        page.wait_for_function('window.terminalTest.activeTerminalHasFocus()')
        if desktop:
            page.keyboard.press('Control+Tab')
            expect_tab(main)
            page.keyboard.press('Control+Shift+Tab')
            expect_tab(third)
            page.wait_for_function('window.terminalTest.activeTerminalHasFocus()')
        assert input_events(page) == [], 'A tab shortcut typed into the terminal'

        # Tab titles: arrows move and select, Enter returns to the terminal, Delete asks before closing.
        tab(page, third).locator('.tab-title').focus()
        page.keyboard.press('ArrowLeft')
        expect_tab(second)
        assert page.evaluate("document.activeElement.closest('.terminal-tab')?.dataset.terminalId") == second
        page.keyboard.press('Home')
        expect_tab(main)
        page.keyboard.press('End')
        expect_tab(third)
        messages = answer_dialog(page, accept=False)
        page.keyboard.press('Delete')
        assert len(messages) == 1 and tab(page, third).count() == 1
        page.keyboard.press('Enter')
        page.wait_for_function('window.terminalTest.activeTerminalHasFocus()')
        tab(page, third).click()
        page.wait_for_function('window.terminalTest.activeTerminalHasFocus()')

        # The menu key opens a menu that can be used and dismissed without the mouse.
        page.keyboard.press('ContextMenu')
        page.wait_for_function("document.activeElement.closest('#context-menu')")
        first = page.evaluate('document.activeElement.id')
        page.keyboard.press('ArrowDown')
        assert page.evaluate('document.activeElement.id') != first
        page.keyboard.press('Home')
        assert page.evaluate('document.activeElement.id') == first
        page.keyboard.press('Escape')
        assert page.locator('#context-menu').is_hidden()
        page.wait_for_function('window.terminalTest.activeTerminalHasFocus()')
        page.keyboard.press('ContextMenu')
        page.wait_for_function("document.activeElement.closest('#context-menu')")
        while page.evaluate('document.activeElement.id') != 'settings-option':
            page.keyboard.press('ArrowDown')
        page.keyboard.press('Enter')
        page.locator('#settings-modal.open').wait_for()

        page.locator('.settings-nav-item.active').focus()
        page.keyboard.press('ArrowDown')
        assert page.locator('#tab-appearance').is_visible() and page.locator('#tab-general').is_hidden()
        assert page.locator('.settings-nav-item[aria-selected=true]').get_attribute('data-tab') == 'appearance'
        page.keyboard.press('Control+Alt+PageUp')
        assert active_id(page) == third, 'A tab shortcut changed the page behind Settings'
        page.fill('#pref-fontSize', '17')
        messages = answer_dialog(page, accept=False)
        page.keyboard.press('Escape')
        assert len(messages) == 1 and page.locator('#settings-modal.open').count() == 1
        messages = answer_dialog(page, accept=True)
        page.keyboard.press('Escape')
        assert len(messages) == 1 and page.locator('#settings-modal.open').count() == 0

        # Right-click with the mouse: Escape closes the menu instead of reaching the program.
        fixture.clear_emitted(page)
        page.locator('.terminal-pane.active .xterm-screen').click(button='right')
        page.locator('#context-menu').wait_for()
        page.keyboard.press('Escape')
        assert page.locator('#context-menu').is_hidden() and input_events(page) == []
        page.locator('.terminal-pane.active .xterm-screen').click(button='right')
        page.locator('#context-menu').wait_for()
        page.keyboard.type('x')
        assert page.locator('#context-menu').is_hidden()
        page.wait_for_function("window.terminalTest.getEmitted().some(item => item.event === 'ssh_input')")

        # A long menu stays inside a short window.
        page.set_viewport_size({'width': 900, 'height': 360})
        page.mouse.click(300, 250, button='right')
        page.wait_for_function('''() => { const rect = document.getElementById('context-menu').getBoundingClientRect();
            return rect.height > 100 && rect.top >= 0 && rect.bottom <= innerHeight; }''')
        page.keyboard.press('Escape')

        page.click('#new-tab-btn')
        page.locator('input[name=connection_type]:checked').focus()
        page.keyboard.press('ArrowRight')
        chosen = page.evaluate("document.querySelector('input[name=connection_type]:checked').value")
        assert chosen != 'local_shell' and page.locator(f'label[data-mode={chosen}]').evaluate("element => element.classList.contains('active')")
    finally:
        fixture.close_context(context)


def test_compact_agent_button(browser, url, locale):
    context, page = fixture.new_page(browser, url, ui_language=locale)
    try:
        terminal = connect_new_tab(page)
        button = tab(page, terminal).locator('.tab-agent-authorize')
        close = tab(page, terminal).locator('.tab-close')
        assert close.bounding_box()['x'] - button.bounding_box()['x'] - button.bounding_box()['width'] >= 10
        requests = lambda: fixture.get_emitted(page, 'agent_mode_set')
        fixture.clear_emitted(page)
        unexpected = answer_dialog(page, accept=False)
        focus_terminal(page)
        button.click()
        fixture.wait_for_agent(page, "state.mode === 'direct_active' && state.external_token?.status === 'active'")
        assert unexpected == [] and len(requests()) == 1

        # The terminal keeps the keyboard, so typing and input methods continue to work.
        for click in (button.click, page.locator('#agent-pause-btn').click, page.locator('#agent-access-mint-btn').click):
            click()
            assert page.evaluate('window.terminalTest.activeTerminalHasFocus()')
            page.wait_for_timeout(300)
            assert page.evaluate('window.terminalTest.activeTerminalHasFocus()')
        run_command(page, 'true', 'typed')

        # A token that lasts until the tab closes is marked instead of counting down.
        page.click('#quick-settings')
        page.select_option('#pref-agentTokenLifetime', 'session')
        page.select_option('#pref-agentHistory', 'maximum')
        page.check('#pref-agentCommandResults')
        page.click('#settings-save')
        button.click()
        countdown = tab(page, terminal).locator('.tab-agent-countdown')
        page.wait_for_function("element => element.textContent === '(\u221e)'", arg=countdown.element_handle())
        assert text(page, 'agent.token.tab_session', {'permission': text(page, 'agent.permission.direct')}) \
            in tab(page, terminal).get_attribute('title')

        # New Local Shell connections report command results.
        fixture.clear_emitted(page)
        connect_new_tab(page)
        started = fixture.get_emitted(page, 'start_ssh')[-1]['args'][0]
        assert started['shell_integration'] is True and started['agent_history'] == 'maximum'
        run_command(page, 'false', 'integrated')
    finally:
        fixture.close_context(context)


def test_fast_typing_keeps_its_order(browser, url):
    context, page = fixture.new_page(browser, url)
    text_sent = 'abcdefghijklmnopqrstuvwxyz0123456789\n' * 60
    with tempfile.TemporaryDirectory() as folder:
        received = Path(folder, 'typed.txt')
        try:
            connect_new_tab(page)
            run_command(page, 'stty -echo', 'quiet')
            page.keyboard.type(f"cat > '{received}'\n", delay=15)
            deadline = time.monotonic() + 10
            while not received.exists() and time.monotonic() < deadline:
                page.wait_for_timeout(50)
            page.evaluate("""text => {
                const input = document.querySelector('.terminal-pane.active .xterm-helper-textarea');
                for (const char of text) {
                    const enter = char === '\\n';
                    input.dispatchEvent(new KeyboardEvent('keydown', { key: enter ? 'Enter' : char,
                        keyCode: enter ? 13 : char.toUpperCase().charCodeAt(0), bubbles: true, cancelable: true }));
                }
            }""", text_sent)
            deadline = time.monotonic() + 20
            while received.stat().st_size < len(text_sent) and time.monotonic() < deadline:
                page.wait_for_timeout(50)
            assert received.read_text() == text_sent, 'Typed characters changed their order'
        finally:
            fixture.close_context(context)


def test_agent_tunnel_workflow_keeps_the_keyboard(browser, url):
    context, page = fixture.new_page(browser, url)
    terminal_focused = 'window.terminalTest.activeTerminalHasFocus()'
    try:
        fixture.attach_agent(page)
        page.evaluate("""() => {
            window.terminalTest.captureTerminalIoForTest();
            window.terminalTest.applyTerminalListForTest({terminals: [
                {terminal_id: 'main', connected: true, connection_type: 'ssh', terminal_label: 'Agent host'},
                {terminal_id: 'second', connected: true, connection_type: 'ssh', terminal_label: 'Target host'}
            ]});
        }""")

        def typed_after(*selectors, key=None):
            for selector in selectors:
                page.click(selector)
            if key:
                page.keyboard.press(key)
            page.wait_for_function(terminal_focused, timeout=3000)
            page.evaluate('() => window.terminalTest.clearEmitted()')
            page.keyboard.type('z')
            page.wait_for_function("""() => window.terminalTest.getEmitted()
                .some(item => item.event === 'ssh_input' && item.args[0]?.data === 'z')""", timeout=3000)

        # Grant access in the panel, set up the tunnel, copy its details, then type again.
        typed_after('#agent-toggle-btn')
        typed_after('#agent-panel [data-agent-mode="observe"]')
        typed_after('#agent-panel-close-btn')
        for button, dialog in [('#agent-tunnel-btn', '#agent-tunnel'), ('#ssh-tunnels-btn', '#ssh-tunnels')]:
            typed_after(button, dialog + '-close')
            typed_after(button, key='Escape')
        # Controls inside an open dialog keep the keyboard.
        page.click('#agent-tunnel-btn')
        page.wait_for_selector('#agent-tunnel-apply:not([disabled])')
        page.click('#agent-tunnel-refresh')
        page.wait_for_timeout(100)
        assert not page.evaluate(terminal_focused)
        page.keyboard.press('Escape')
        page.wait_for_function(terminal_focused)
        # Keyboard users keep their place among the controls.
        page.focus('#agent-toggle-btn')
        page.keyboard.press('Enter')
        page.wait_for_timeout(100)
        assert page.evaluate('document.activeElement.id') == 'agent-toggle-btn'
    finally:
        fixture.close_context(context)


def main():
    with fixture.load_playwright()[0]() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            for desktop in (False, True):
                process, url = start_server(desktop)
                try:
                    if not desktop:
                        for locale in ('en', 'zh-TW'):
                            test_find_and_copy(browser, url, locale)
                            test_compact_agent_button(browser, url, locale)
                        test_find_keeps_matches_with_copy_on_select(browser, url)
                        test_scrollback_setting(browser, url)
                        test_copy_shortcut_and_mouse_programs(browser, url)
                        test_agent_tunnel_workflow_keeps_the_keyboard(browser, url)
                        test_fast_typing_keeps_its_order(browser, url)
                    test_keyboard_control(browser, url, desktop)
                finally:
                    fixture.stop_server(process)
        finally:
            browser.close()
    print('Daily use browser smoke passed.')


if __name__ == '__main__':
    main()
