#!/usr/bin/env python3
"""Static guard for the native management form CSRF token.

Run: python test/manage_csrf_static_regression.py

The management port used to token-bind only the console JSON/WHM path. Now every
browser-originated POST needs a token: the console sends X-CSRF-Token, native
forms append the same token to their action URL. Four source facts make that
work and each is easy to undo by accident:

  1. the write check applies to every POST, not just /core.whm
  2. the gate accepts the query field as a second carrier
  3. the page helper is injected by the shared sendHttp funnel
  4. the dispatch strips the field so it can never be stored as configuration

Behaviour is covered by manage_form_csrf_regression.py and
csrf_service_regression.py against a real server.
"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(path):
    with open(os.path.join(ROOT, path), encoding='utf-8', errors='replace') as handle:
        return handle.read()


def function_body(text, signature):
    start = text.index(signature)
    depth = 0
    for pos in range(start, len(text)):
        if text[pos] == '{':
            depth += 1
        elif text[pos] == '}':
            depth -= 1
            if depth == 0:
                return text[start:pos + 1]
    raise AssertionError('unterminated function: ' + signature)


def main():
    errors = 0
    work = read('src/work.cpp')
    manage = read('src/KHttpManage.cpp')

    needs = function_body(work, 'static bool manage_api_write_needs_csrf(')
    if 'METH_POST' not in needs:
        print('FAIL: the write check no longer requires POST')
        errors += 1
    if '/core.whm' in needs:
        print('FAIL: the write check is limited to one path again')
        errors += 1

    ok = function_body(work, 'static bool manage_csrf_token_ok(')
    if 'X-CSRF-Token' not in ok:
        print('FAIL: header carrier removed')
        errors += 1
    if '"_csrf"' not in ok:
        print('FAIL: the gate no longer accepts the form field')
        errors += 1
    if 'csrf_token_validate' not in ok:
        print('FAIL: the gate no longer validates the token')
        errors += 1

    token = function_body(work, 'std::string manage_csrf_token(')
    ttl = re.search(r'csrf_token_issue_ttl\(token, sizeof\(token\),\s*([0-9*\s]+),', token)
    if ttl is None:
        print('FAIL: page tokens must be issued through the ttl variant')
        errors += 1
    else:
        value = 1
        for part in ttl.group(1).replace(' ', '').split('*'):
            value *= int(part)
        # Validation refuses expiries more than twice the API ttl (30 min) ahead.
        if value <= 0 or value > 3600:
            print('FAIL: page token ttl %r is outside the accepted window' % (value,))
            errors += 1

    helper = manage[manage.index('static bool inject_manage_csrf_helper'):]
    helper = helper[:helper.index('\nbool KHttpManage::sendHttp(const KString&')]
    for needle in ("_csrf=", 'HTMLFormElement', 'action'):
        if needle not in helper:
            print('FAIL: page helper lost %r' % needle)
            errors += 1
    # Parser-time submit must see the prototype patch: installing just before
    # </body> is too late even though every helper keyword is still present.
    if '"<body"' not in helper or 'body = end + 1;' not in helper:
        print('FAIL: helper is not installed after the opening body tag')
        errors += 1
    if '"</body>"' in helper:
        print('FAIL: end-of-body installation races parser-time submissions')
        errors += 1
    if 'page.insert(body, helper)' not in helper:
        print('FAIL: helper insertion point no longer uses the body boundary')
        errors += 1
    send = function_body(manage, 'bool KHttpManage::sendHttp(const KString& msg)')
    if 'inject_manage_csrf_helper' not in send:
        print('FAIL: the shared funnel no longer injects the helper')
        errors += 1

    start = function_body(manage, 'bool KHttpManage::start(bool& hit)')
    strip = 'removeUrlValue("_csrf")'
    if strip not in start:
        print('FAIL: the token field is not stripped before dispatch')
        errors += 1
    else:
        first_route = start.index('if (strcmp(rq->sink->data.url->path')
        if start.index(strip) > first_route:
            print('FAIL: the token field is stripped after the first route')
            errors += 1

    service = read('test/manage_form_csrf_regression.py')
    if 'x-kangle-csrf-rejected' not in service:
        print('FAIL: the service test no longer checks the replay marker')
        errors += 1

    if errors:
        return 1
    print('manage csrf static regression: OK')
    return 0


if __name__ == '__main__':
    sys.exit(main())
