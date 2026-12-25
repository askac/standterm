#!/usr/bin/env python3
"""Exercise locale validation, the generated catalogs and the translation exchange in isolation."""

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

import build_ui_messages as builder
import translate_ui as exchange


LANGUAGES = {
    'en': {'name': 'English', 'enabled': True},
    'zh-TW': {'name': 'Chinese', 'enabled': True},
    'ja': {'name': 'Japanese', 'enabled': False},
}


class UiMessagesSmoke(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='standterm-ui-messages-')
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.locales = self.root / 'locales'
        self.write('languages', LANGUAGES)
        self.source({'test.ready': 'Ready', 'test.route': '{host} to {host} on {port}'})
        self.write('desktop/en', {'test.menu': {'text': 'Menu', 'context': 'Menu title.'}})

    def write(self, name, value):
        path = self.locales / f'{name}.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value if isinstance(value, str) else json.dumps(value), encoding='utf-8')

    def read(self, name):
        return json.loads((self.locales / f'{name}.json').read_text(encoding='utf-8'))

    def source(self, texts):
        self.write('core/en', {key: {'text': text, 'context': 'Test.', 'constraints': 'Keep it short.'}
                               for key, text in texts.items()})

    def catalog(self):
        return builder.build_catalog(self.locales, 'core')

    def test_enabled_languages_ship_and_missing_text_is_left_out(self):
        self.write('core/zh-TW', {'test.ready': {'en': 'Ready', 'text': 'Done'}})
        self.write('core/ja', {'test.ready': {'en': 'Ready', 'text': 'Draft'}})
        self.assertEqual(self.catalog(), {
            'en': {'test.ready': 'Ready', 'test.route': '{host} to {host} on {port}', 'language.name': 'English'},
            'zh-TW': {'test.ready': 'Done', 'language.name': 'Chinese'},
        })
        self.write('languages', {**LANGUAGES, 'ja': {'name': 'Japanese', 'enabled': True}})
        self.assertEqual(self.catalog()['ja']['test.ready'], 'Draft')

    def test_changed_english_blocks_only_the_reference_language(self):
        self.write('languages', {**LANGUAGES, 'ja': {'name': 'Japanese', 'enabled': True}})
        self.write('core/ja', {'test.ready': {'en': 'Old', 'text': 'Outdated'}})
        self.assertEqual(self.catalog()['ja'], {'language.name': 'Japanese'})
        self.write('core/zh-TW', {'test.ready': {'en': 'Old', 'text': 'Outdated'}})
        with self.assertRaisesRegex(ValueError, 'English changed'):
            self.catalog()

    def test_invalid_files_fail_instead_of_silently_shipping(self):
        good = self.read('core/en')
        cases = [
            ('core/en', {'Invalid.Key': good['test.ready']}, 'Invalid key'),
            ('core/en', {'test.ready': {'text': 'Ready'}}, 'Invalid fields'),
            ('core/en', {'test.ready': {'text': ' ', 'context': ''}}, 'Missing text'),
            ('core/en', {'test.ready': {'text': 'a\tb', 'context': ''}}, 'Control character'),
            ('core/en', '{"test.ready": 1, "test.ready": 2}', 'Duplicate key'),
            ('core/en', '{', 'Invalid JSON'),
            ('core/ja', {'test.unknown': {'en': 'x', 'text': 'y'}}, 'Unknown key'),
            ('core/ja', {'test.ready': {'text': 'y'}}, 'Invalid fields'),
            ('core/ja', {'test.route': {'en': '{host} to {host} on {port}', 'text': '{host} {port}'}}, 'Placeholder mismatch'),
            ('languages', {'zh-TW': LANGUAGES['zh-TW']}, 'English must be enabled'),
            ('languages', {**LANGUAGES, '../x': LANGUAGES['ja']}, 'Invalid language'),
            ('languages', {**LANGUAGES, 'ja': {'name': 'Japanese', 'enabled': 'yes'}}, 'Invalid language'),
        ]
        for name, value, error in cases:
            path = self.locales / f'{name}.json'
            before = path.read_bytes() if path.exists() else None
            with self.subTest(name=name, error=error):
                self.write(name, value)
                with self.assertRaisesRegex(ValueError, error):
                    self.catalog()
            path.unlink()
            if before is not None:
                path.write_bytes(before)

    def test_exported_messages_return_translated(self):
        self.write('core/zh-TW', {'test.ready': {'en': 'Ready', 'text': 'Reference'}})
        self.write('core/ja', {'test.route': {'en': 'Old {host}', 'text': 'Previous {host}'}})
        job = exchange.export_job(self.locales, 'ja', ['core', 'desktop'])
        self.assertEqual(job['messages'], {
            'core': {
                'test.ready': {'en': 'Ready', 'context': 'Test.', 'rule': 'r1', 'reference': 'Reference', 'text': ''},
                'test.route': {'en': '{host} to {host} on {port}', 'context': 'Test.', 'rule': 'r1',
                               'previous': 'Previous {host}', 'text': ''},
            },
            'desktop': {'test.menu': {'en': 'Menu', 'context': 'Menu title.', 'text': ''}},
        })
        self.assertEqual(job['rules'], {'r1': 'Keep it short.'})
        job['messages']['core']['test.route']['text'] = '{port}: {host} -> {host}'
        job['messages']['desktop']['test.menu']['text'] = 'Translated'
        self.assertEqual(exchange.import_job(self.locales, job), (2, 1))
        self.assertEqual(self.read('core/ja'), {
            'test.route': {'en': '{host} to {host} on {port}', 'text': '{port}: {host} -> {host}'}})
        remaining = exchange.export_job(self.locales, 'ja', ['core', 'desktop'])
        self.assertEqual(remaining['messages'], {'core': {'test.ready': job['messages']['core']['test.ready']}})

    def test_parts_cover_every_message_once(self):
        self.source({f'test.item_{index}': f'Item {index}' for index in range(10)})
        for count in (1, 3, 11, 20):
            keys = []
            for number in range(1, count + 1):
                job = exchange.export_job(self.locales, 'ja', ['core', 'desktop'], (number, count))
                keys += [key for messages in job['messages'].values() for key in messages]
            self.assertEqual(sorted(keys), sorted([f'test.item_{index}' for index in range(10)] + ['test.menu']))

    def test_one_invalid_message_rejects_the_whole_file(self):
        original = exchange.export_job(self.locales, 'ja', ['core', 'desktop'])
        original['messages']['desktop']['test.menu']['text'] = 'Translated'
        changes = [
            ('test.route', {'text': '{host} on {port}'}, 'Placeholder mismatch'),
            ('test.ready', {'en': 'Edited', 'text': 'x'}, 'English changed'),
            ('test.ready', {'text': None}, 'Missing text'),
            ('test.extra', {'en': 'Extra', 'text': 'x'}, 'unknown key'),
        ]
        for key, change, error in changes:
            job = json.loads(json.dumps(original))
            job['messages']['core'].setdefault(key, {}).update(change)
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                exchange.import_job(self.locales, job)
            self.assertFalse((self.locales / 'desktop' / 'ja.json').exists())
        for job in (None, {}, {**original, 'format': 'other'}, {**original, 'language': 'en'},
                    {**original, 'language': '../ja'}, {**original, 'messages': {'other': {}}}):
            with self.assertRaises(ValueError):
                exchange.import_job(self.locales, job)

    def test_cli_check_detects_missing_and_stale_output_without_writing(self):
        for name in ('build_ui_messages.py', 'translate_ui.py'):
            (self.root / 'scripts').mkdir(exist_ok=True)
            shutil.copyfile(ROOT / 'scripts' / name, self.root / 'scripts' / name)
        outputs = [self.root / 'static' / 'js' / 'standterm-messages.js', self.root / 'desktop' / 'messages.js']
        for output in outputs:
            output.parent.mkdir(parents=True, exist_ok=True)

        def invoke(*args, script='build_ui_messages.py'):
            return subprocess.run([sys.executable, str(self.root / 'scripts' / script), *args],
                                  capture_output=True, text=True, timeout=10, check=False)

        self.assertIn('catalog is stale', invoke('--check').stderr)
        self.assertFalse(any(output.exists() for output in outputs))
        self.assertEqual(invoke('--desktop').returncode, 0)
        self.assertEqual([output.exists() for output in outputs], [False, True])
        self.assertEqual(invoke().returncode, 0)
        self.assertEqual(invoke('--check').returncode, 0)
        original = [output.read_bytes() for output in outputs]
        self.source({'test.ready': 'Updated'})
        self.assertEqual(invoke('--check').returncode, 1)
        self.assertEqual([output.read_bytes() for output in outputs], original)
        self.assertIn('core 0/1, desktop 0/1', invoke('status', script='translate_ui.py').stdout)
        job = self.root / 'ja.json'
        self.assertEqual(invoke('export', 'ja', '--output', str(job), script='translate_ui.py').returncode, 0)
        self.assertEqual(invoke('import', str(job), script='translate_ui.py').returncode, 0)
        self.assertEqual(invoke('export', 'fr', '--output', str(job), script='translate_ui.py').returncode, 1)
        self.assertNotEqual(invoke('export', 'ja', '--part', '3/2', '--output', str(job), script='translate_ui.py').returncode, 0)

    def test_committed_reference_translation_is_complete(self):
        for catalog in builder.OUTPUTS:
            source = builder.load_source(builder.LOCALES, catalog)
            translation = builder.load_translation(builder.LOCALES, catalog, builder.REFERENCE_LANGUAGE, source)
            self.assertEqual(exchange.pending_keys(source, translation), [])


if __name__ == '__main__':
    unittest.main()
