# Translating the interface

Interface text lives in `locales/`. Core and Desktop have separate files, so Core
works without Desktop.

| File | Contents |
| --- | --- |
| `locales/languages.json` | Each language's own name and whether the interface offers it. |
| `locales/core/en.json`, `locales/desktop/en.json` | English source: `text`, `context` and optional `constraints` for each key. |
| `locales/<catalog>/<language>.json` | `text` is the translation. `en` is the English it was translated from. |

`static/js/standterm-messages.js` and `desktop/messages.js` are generated. Do not
edit them.

## Translate with an AI

1. See what is missing:

   ```bash
   python scripts/translate_ui.py status
   ```

2. Export the messages that need work. `--part` splits a language into files that
   can be translated at the same time:

   ```bash
   python scripts/translate_ui.py export ja --part 1/6 --output ja-1.json
   ```

3. Give the file to the AI. It contains the instructions, the context of each
   message and the Traditional Chinese text as a reference. Ask for the same file
   back with `text` filled in.

4. Import the returned files, then rebuild:

   ```bash
   python scripts/translate_ui.py import ja-1.json ja-2.json
   python scripts/build_ui_messages.py
   ```

5. Set `enabled` to `true` in `locales/languages.json` and rebuild. The language
   then appears in **Settings > General > Language**. Check long labels in the
   toolbar, menus and connection form.

Each imported file is saved only if every filled-in message keeps its placeholders
and still matches the current English. Empty messages stay untranslated and show
English. These checks do not judge meaning, so have someone who reads the language
review the result.

## Change the text

- **New or changed English**: Edit `en.json`, then update `zh-TW.json`, including its
  `en` field. The build fails while a Traditional Chinese translation is outdated.
  Other languages show English for that message until the next export and import.
- **New language**: Add it to `locales/languages.json` with `enabled` set to `false`.
- **Removed key**: Delete it from every language file.

`python scripts/build_ui_messages.py --check` reports invalid files and generated
catalogs that need rebuilding.
