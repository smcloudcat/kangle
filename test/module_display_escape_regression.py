#!/usr/bin/env python3
"""Static guard for module display output escaping.

Run: python test/module_display_escape_regression.py

The console renders each module's display text with v-html, and that text embeds
administrator supplied configuration values (a redirect target, a realm, a file
path). Two rules keep it safe, and both are easy to break silently:

  1. Every funnel that publishes display text escapes it first.
  2. get_display() itself must not emit HTML, because the funnel escapes the
     whole string; markup there would only be shown literally and would signal
     that someone expected raw rendering again.

The runtime behaviour of the escaper is covered by html_escape_regression.
"""
import glob
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(path):
    with open(os.path.join(ROOT, path), encoding='utf-8', errors='replace') as handle:
        return handle.read()


def fail(message):
    print('FAIL: ' + message)
    return 1


def check_funnels():
    errors = 0
    model = read('include/KModel.h')
    dump = model[model.index('void dump(kgl::serializable* m, bool is_short)'):]
    dump = dump[:dump.index('\n\t}')]
    if 'khtml_escape_write' not in dump:
        errors += fail('KModel::dump must escape the display text before publishing it')
    if re.search(r'get_html\(out\);\s*\n\s*KStringBuf escaped', dump):
        errors += fail('KModel::dump must not escape get_html output (it is an edit form)')
    access = read('src/KAccess.cpp')
    if access.count('khtml_escape_write') != 2:
        errors += fail('KAccess::dump_named_module must escape both acl and mark display text')
    chain = read('src/KChain.cpp')
    short_html = chain[chain.index('get_acl_short_html'):]
    if short_html.count('khtml_escape_write') < 2:
        errors += fail('KChain short html must escape both acl and mark display text')
    return errors


def check_get_display_has_no_markup():
    files = (glob.glob(os.path.join(ROOT, 'src', '*.cpp')) +
             glob.glob(os.path.join(ROOT, 'include', '*.h')) +
             glob.glob(os.path.join(ROOT, 'module', 'access', '*.h')) +
             glob.glob(os.path.join(ROOT, 'module', '**', '*.cpp'), recursive=True))
    pattern = re.compile(r'get_display\s*\(KWStream\s*&?\s*\w*\)\s*(?:override\s*)?\{')
    errors = 0
    found = 0
    for path in files:
        source = read(os.path.relpath(path, ROOT))
        for match in pattern.finditer(source):
            found += 1
            depth = 1
            index = match.end()
            while index < len(source) and depth > 0:
                if source[index] == '{':
                    depth += 1
                elif source[index] == '}':
                    depth -= 1
                index += 1
            body = source[match.end():index]
            if '<< "<' in body or "<< '<" in body:
                errors += fail('%s emits HTML from get_display; the funnel escapes it'
                               % os.path.relpath(path, ROOT))
    if found < 20:
        errors += fail('expected to scan the whole get_display surface, only found %d' % found)
    return errors, found


def main():
    errors = check_funnels()
    more, found = check_get_display_has_no_markup()
    errors += more
    if errors:
        return 1
    print('PASS: display escaping guard (%d get_display implementations scanned)' % found)
    return 0


if __name__ == '__main__':
    sys.exit(main())
