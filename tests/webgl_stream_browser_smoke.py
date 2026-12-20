"""Check streamed truecolor blocks and shared WebGL atlas changes without private recordings."""

import agent_browser_smoke as fixture


def test_webgl_stream(browser):
    page = browser.new_page()
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.set_content('<div id="main"></div><div id="other"></div>')
    page.add_style_tag(path=fixture.ROOT / 'static/css/xterm.css')
    for bundle in ('xterm.js', 'xterm-addon-webgl.js'):
        page.add_script_tag(path=fixture.ROOT / 'static/js' / bundle)
    page.evaluate(r"""async () => {
        const cols = 32;
        const rows = 10;
        const open = selector => {
            const term = new Terminal({cols, rows, fontSize: 16, fontFamily: 'monospace', allowProposedApi: true});
            term.open(document.querySelector(selector));
            const addon = new WebglAddon.WebglAddon(true);
            term.loadAddon(addon);
            // These tests intentionally exercise the vendored 0.19 renderer and its shared atlas.
            const renderer = addon._renderer;
            const canvas = renderer._canvas;
            const write = data => new Promise(resolve => term.write(data, resolve));
            const render = (start = 0) => renderer.renderRows(start, rows - 1);
            return {term, addon, canvas, write, render, atlas: renderer._charAtlas};
        };
        const main = open('#main');
        const other = open('#other');
        const {atlas, canvas} = main;
        if (atlas !== other.atlas) throw Error('Fixture needs a shared atlas');
        const gl = canvas.getContext('webgl2');
        const w = canvas.width / cols;
        const h = canvas.height / rows;
        const pixels = new Uint8Array(canvas.width * canvas.height * 4);
        const reference = '\x1b[?25l\x1b[2J\x1b[H\x1b[38;2;220;210;200mText \u4e2d\u6587\x1b[0m';
        await other.write(reference);
        other.render();
        const before = other.canvas.toDataURL();
        // Bit order: top left, top right, bottom left, bottom right.
        const masks = ' ▘▝▀▖▌▞▛▗▚▐▜▄▙▟█';
        const rgb = value => [value >> 16 & 255, value >> 8 & 255, value & 255].join(';');
        async function draw(frame, styled) {
            let output = '\x1b[?25l\x1b[?2026h\x1b[?7l';
            for (let y = 0; y < rows; y++) {
                output += '\x1b[' + (y + 1) + ';1H';
                for (let x = 0; x < cols; x++) {
                    const n = (frame * rows + y) * cols + x;
                    const fg = (n * 7919) & 0xffffff;
                    output += '\x1b[' + (styled ? '1;' : '') + '38;2;' + rgb(fg)
                        + ';48;2;' + rgb(fg ^ 0xffffff) + 'm' + (styled ? '█' : masks[n % masks.length]);
                }
            }
            await main.write(output + '\x1b[0m\x1b[?7h\x1b[?2026l');
            // Read the frame containing a merge before a later refresh can hide corruption.
            main.render();
            gl.readPixels(0, 0, canvas.width, canvas.height, gl.RGBA, gl.UNSIGNED_BYTE, pixels);
            if (gl.getError() !== gl.NO_ERROR) throw Error('WebGL readback failed');
            const buffer = main.term.buffer.active;
            for (let row = 0; row < rows; row++) {
                const line = buffer.getLine(buffer.baseY + row);
                for (let col = 0; col < cols; col++) {
                    const cell = line.getCell(col);
                    const mask = masks.indexOf(cell.getChars());
                    if (!cell.getChars() || mask < 0 || !cell.isBgRGB()) throw Error('Missing block');
                    for (let y = 0; y < h; y++) {
                        for (let x = 0; x < w; x++) {
                            const quadrant = (x >= Math.round(w / 2) ? 1 : 0) + (y >= Math.round(h / 2) ? 2 : 0);
                            const expected = mask & (1 << quadrant) ? cell.getFgColor() : cell.getBgColor();
                            const i = ((canvas.height - 1 - row * h - y) * canvas.width + col * w + x) * 4;
                            const actual = (pixels[i] << 16) | (pixels[i + 1] << 8) | pixels[i + 2];
                            if (expected !== actual) throw Error('Pixel mismatch at frame ' + frame
                                + ', cell ' + [col, row] + ', pixel ' + [x, y] + ': ' + actual + ' vs ' + expected);
                        }
                    }
                }
            }
        }

        const pages = atlas.pages.length;
        for (let i = 0; i < 10; i++) await draw(i, false);
        if (atlas.pages.length !== pages) throw Error('Truecolor blocks filled the glyph atlas');
        await main.write('\x1b[?1049h');
        main.render();
        gl.readPixels(0, 0, canvas.width, canvas.height, gl.RGBA, gl.UNSIGNED_BYTE, pixels);
        if (pixels.some((value, i) => i % 4 !== 3 && value)) throw Error('Stale blocks on blank alternate screen');
        await main.write('\x1b[?1049l');

        // A dense page can contain more entries than a single JS call can accept.
        const page = atlas.pages[0];
        const glyphs = Array(page.canvas.width * page.canvas.height).fill(page.glyphs[0]);
        const merged = new page.constructor(document, page.canvas.width, [{glyphs, _usedPixels: glyphs.length}]);
        if (merged.glyphs.length !== glyphs.length) throw Error('Large merge lost glyphs');

        // Use small new pages to trigger an actual mid-frame merge on the styled glyph path.
        atlas.constructor.maxAtlasPages = 8;
        atlas._textureSize = 64;
        let removed = 0;
        main.addon.onRemoveTextureAtlasCanvas(() => removed++);
        for (let i = 0; !removed && i < 12; i++) await draw(i, true);
        if (!removed) throw Error('Fixture did not merge texture pages');
        other.render(rows - 1);
        if (other.canvas.toDataURL() !== before) throw Error('Shared text changed after a merge');
        main.addon.clearTextureAtlas();
        other.render(rows - 1);
        if (other.canvas.toDataURL() !== before) throw Error('Shared text changed after clearing the atlas');
    }""")
    assert not errors, errors
    page.close()


def main():
    with fixture.load_playwright()[0]() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            test_webgl_stream(browser)
            print('test_webgl_stream: PASS', flush=True)
        finally:
            browser.close()


if __name__ == '__main__':
    main()
