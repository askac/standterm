#!/usr/bin/env python3
"""Exchange interface text with a translator through one self-contained JSON file."""

import argparse
import json
from pathlib import Path
import sys

from build_ui_messages import (
    LOCALES, OUTPUTS, REFERENCE_LANGUAGE, SOURCE_LANGUAGE, is_current, load_languages, load_source, load_translation, read_json,
    text_error, write_json)


FORMAT = 'standterm-translation-1'
INSTRUCTIONS = [
    'Fill in "text" for every message. Change nothing else and return the whole file as valid JSON.',
    'Translate the meaning of "en" for a terminal application, using short and natural interface wording.',
    'Keep every {placeholder} exactly as written, the same number of times. You may reorder them.',
    'Keep product and protocol names such as StandTerm, Core, Agent, SSH, Telnet, UART, WSL and OSC, and keep commands, paths and URLs.',
    'Keep line breaks (\\n), and keep "..." or "\u2026" where a menu item or button ends with it.',
    '"context" says where the text appears. "rule" names an entry in "rules" with limits for that message.',
    'Use the same term for the same concept in every message. "reference" is a reviewed translation in another language.',
    'Leave "text" empty if you are unsure. The interface then shows English.',
]


def pending_keys(source, translation):
    return [key for key in source if not is_current(source, translation, key)]


def export_job(locales, language, catalogs, part=(1, 1)):
    languages = load_languages(locales)
    if language not in languages or language == SOURCE_LANGUAGE:
        raise ValueError(f'Add {language} to locales/languages.json first')
    entries = []
    for catalog in catalogs:
        source = load_source(locales, catalog)
        translation = load_translation(locales, catalog, language, source)
        reference = {} if language == REFERENCE_LANGUAGE else load_translation(locales, catalog, REFERENCE_LANGUAGE, source)
        for key in pending_keys(source, translation):
            entries.append((catalog, key, source[key], translation.get(key), reference.get(key)))
    number, count = part
    entries = entries[len(entries) * (number - 1) // count:len(entries) * number // count]
    rules = {}
    messages = {}
    for catalog, key, source, previous, reference in entries:
        message = {'en': source['text'], 'context': source['context']}
        if source.get('constraints'):
            message['rule'] = rules.setdefault(source['constraints'], f'r{len(rules) + 1}')
        if reference:
            message['reference'] = reference['text']
        if previous:
            message['previous'] = previous['text']
        messages.setdefault(catalog, {})[key] = {**message, 'text': ''}
    return {
        'format': FORMAT,
        'language': language,
        'language_name': languages[language]['name'],
        'instructions': INSTRUCTIONS,
        'rules': {name: text for text, name in rules.items()},
        'messages': messages,
    }


def import_job(locales, job):
    """Save a returned file. Nothing is written if any filled-in message is invalid."""
    if not isinstance(job, dict) or job.get('format') != FORMAT or not isinstance(job.get('messages'), dict):
        raise ValueError('This is not an exported translation file')
    language = job.get('language')
    if language not in load_languages(locales) or language == SOURCE_LANGUAGE:
        raise ValueError(f'Unknown language: {language}')
    errors = []
    updates = {}
    saved = empty = 0
    for catalog, messages in job['messages'].items():
        if catalog not in OUTPUTS or not isinstance(messages, dict):
            raise ValueError(f'Unknown catalog: {catalog}')
        source = load_source(locales, catalog)
        translation = load_translation(locales, catalog, language, source)
        for key, message in messages.items():
            text = message.get('text') if isinstance(message, dict) else None
            if text == '':
                empty += 1
                continue
            if key not in source:
                errors.append(f'{key}: unknown key')
            elif message.get('en') != source[key]['text']:
                errors.append(f'{key}: English changed; export again')
            elif text_error(text, source[key]['text']):
                errors.append(f'{key}: {text_error(text, source[key]["text"])}')
            else:
                translation[key] = {'en': source[key]['text'], 'text': text}
                saved += 1
        updates[catalog] = {key: translation[key] for key in source if key in translation}
    if errors:
        raise ValueError('Nothing was imported:\n' + '\n'.join(errors))
    for catalog, translation in updates.items():
        write_json(locales / catalog / f'{language}.json', translation)
    return saved, empty


def status_lines(locales):
    for language, entry in load_languages(locales).items():
        if language == SOURCE_LANGUAGE:
            continue
        cells = []
        for catalog in OUTPUTS:
            source = load_source(locales, catalog)
            translation = load_translation(locales, catalog, language, source)
            done = len(source) - len(pending_keys(source, translation))
            cells.append(f'{catalog} {done}/{len(source)}')
        yield f'{language:6} {"enabled" if entry["enabled"] else "draft":8} {", ".join(cells)}'


def parse_part(value):
    try:
        number, count = (int(item) for item in value.split('/'))
    except ValueError:
        number = count = 0
    if not 1 <= number <= count:
        raise argparse.ArgumentTypeError('use K/N, for example 2/6')
    return number, count


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('status', help='Show how much of each language is translated')
    export = commands.add_parser('export', help='Write the messages that need translation')
    export.add_argument('language')
    export.add_argument('--output', type=Path, required=True)
    export.add_argument('--catalog', choices=tuple(OUTPUTS), help='Default: both catalogs')
    export.add_argument('--part', type=parse_part, default=(1, 1), metavar='K/N', help='Export one of N equal parts')
    receive = commands.add_parser('import', help='Check and save translated files')
    receive.add_argument('files', type=Path, nargs='+')
    args = parser.parse_args(argv)
    try:
        if args.command == 'status':
            print('\n'.join(status_lines(LOCALES)))
        elif args.command == 'export':
            job = export_job(LOCALES, args.language, [args.catalog] if args.catalog else list(OUTPUTS), args.part)
            write_json(args.output, job)
            print(f'{sum(map(len, job["messages"].values()))} messages to translate: {args.output}')
        else:
            for path in args.files:
                saved, empty = import_job(LOCALES, read_json(path))
                print(f'{path}: {saved} saved, {empty} left empty')
            print('Run scripts/build_ui_messages.py to update the interface.')
    except (OSError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
