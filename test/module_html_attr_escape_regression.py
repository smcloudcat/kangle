"""Guard: admin forms must never write a configured value raw into an attribute.

get_html() builds the admin edit form, so its markup is live. A configured value
placed inside a quoted attribute or a textarea must be escaped, otherwise a
value such as dst="x' onfocus='alert(1)" closes the attribute and adds a new
one: stored XSS in an administrator session, reachable from any config write.

The legacy admin pages build their forms outside get_html(), so they are scanned
too: KAccess::add_chain_form writes the table and file names into hidden inputs
and KAcserverManager writes the server name, program file, command and
environment into the access and command forms.

This is a static guard. It parses each scanned body, tracks the HTML state across
the literals the body emits, and fails when a value reaches an attribute or a
textarea without going through KHtmlAttrValue.
"""
import glob
import io
import re
import sys

# get_html() plus the legacy form builders that interpolate configured values.
TARGETS = [
    r'get_html\s*\(\s*KWStream\s*&\s*\w+\s*\)\s*(?:override\s*)?(?:;|\{)',
    r'add_chain_form\s*\([^)]*KWStream\s*&[^)]*\)\s*\{',
    r'htmlRadioAction\s*\([^)]*KWStream\s*&[^)]*\)\s*\{',
    r'apiList\s*\([^)]*KWStream\s*&[^)]*\)\s*\{',
    r'cmdList\s*\([^)]*KWStream\s*&[^)]*\)\s*\{',
    r'acList\s*\([^)]*KWStream\s*&[^)]*\)\s*\{',
]
TARGET_REGEXES = [re.compile(t) for t in TARGETS]
CALL_WITH_STREAM = re.compile(r'^\s*(?:[A-Za-z_]\w*(?:->|\.))*[A-Za-z_]\w*\s*\([^;]*&?s\s*\)\s*;?\s*$')
WRITE_TO_S = re.compile(r'^\s*s\s*\.\s*write_all\s*\(')


def iter_bodies(src):
    for pattern in TARGET_REGEXES:
        for m in pattern.finditer(src):
            if src[m.end() - 1] == ';':
                continue
            yield find_body(src, m)


def find_body(src, m):
    i = m.end()
    depth = 1
    j = i
    while j < len(src) and depth > 0:
        if src[j] == '{':
            depth += 1
        elif src[j] == '}':
            depth -= 1
        j += 1
    return i, j - 1


def literal_value(text):
    if len(text) < 2 or text[0] != '"' or text[-1] != '"':
        return None
    out = []
    i = 1
    while i < len(text) - 1:
        if text[i] == '\\' and i + 1 < len(text) - 1:
            out.append(text[i + 1])
            i += 2
            continue
        out.append(text[i])
        i += 1
    return ''.join(out)


class HtmlState:
    def __init__(self):
        self.attr = None
        self.in_tag = False
        self.tag_name = ''
        self.textarea = 0

    def feed(self, text):
        i = 0
        while i < len(text):
            c = text[i]
            if self.attr is not None:
                if c == self.attr:
                    self.attr = None
                i += 1
                continue
            if self.textarea:
                if text[i:i + 11].lower() == '</textarea>':
                    self.textarea -= 1
                    i += 11
                    continue
                i += 1
                continue
            if c == '<':
                self.in_tag = True
                self.tag_name = ''
                i += 1
                if text[i:i + 1] == '/':
                    i += 1
                while i < len(text) and (text[i].isalnum() or text[i] in '-_'):
                    self.tag_name += text[i].lower()
                    i += 1
                continue
            if self.in_tag:
                if c == '"' or c == "'":
                    self.attr = c
                    i += 1
                    continue
                if c == '>':
                    self.in_tag = False
                    if self.tag_name == 'textarea':
                        self.textarea += 1
                    i += 1
                    continue
                i += 1
                continue
            i += 1


def operand_of(text):
    """Return the operand text, stopping at a statement end outside literals."""
    i = 0
    depth = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c == '"' or c == "'":
            q = c
            i += 1
            while i < n:
                if text[i] == '\\':
                    i += 2
                    continue
                if text[i] == q:
                    i += 1
                    break
                i += 1
            continue
        if c in '([{':
            depth += 1
        elif c in ')]}':
            if depth:
                depth -= 1
        elif c == ';' and depth == 0:
            return text[:i].strip()
        i += 1
    return text.strip()


def scan(src, path):
    problems = []
    for bstart, bend in iter_bodies(src):
        body = src[bstart:bend]
        line0 = src[:bstart].count('\n') + 1
        state = HtmlState()
        pos = 0
        # walk the statement, alternating between printed text and operands
        for part in body.split('<<'):
            line = line0 + body[:pos].count('\n')
            pos += len(part) + 2
            stripped = part.strip()
            # text printed before this operator
            for lit in re.findall(r'"((?:[^"\\]|\\.)*)"', part):
                state.feed(lit.replace('\\"', '"'))
            if not stripped:
                continue
            operand = operand_of(stripped)
            if not operand or literal_value(operand) is not None:
                continue
            if operand.startswith('KHtmlAttrValue('):
                continue
            if state.attr is not None or state.textarea > 0:
                # a literal-only ternary such as (nc ? "checked" : "") carries no
                # configured value; anything reaching into a member does
                bare = re.sub(r'"(?:[^"\\]|\\.)*"', '', operand)
                if '->' not in bare and 'getModel' not in bare and '.' not in bare:
                    continue
                problems.append('%s:%d unescaped attribute operand: %s'
                                % (path, line, operand[:70]))
        # helper calls that write straight into the attribute
        line = line0
        for raw_line in body.split('\n'):
            stripped = raw_line.strip()
            if stripped and not stripped.startswith('//') and '<<' not in stripped:
                if (CALL_WITH_STREAM.match(stripped) or WRITE_TO_S.match(stripped)):
                    # only a problem when the call sits inside an attribute value
                    state2 = HtmlState()
                    for lit in re.findall(r'"((?:[^"\\]|\\.)*)"', body[:body.find(raw_line)]):
                        state2.feed(lit.replace('\\"', '"'))
                    if state2.attr is not None or state2.textarea > 0:
                        problems.append('%s:%d helper writes raw into attribute: %s'
                                        % (path, line, stripped[:70]))
            line += 1
    return problems


def main():
    files = set()
    for pat in ('src/*.cpp', 'include/*.h', 'module/**/*.cpp', 'module/**/*.h'):
        files.update(glob.glob(pat, recursive=True))
    problems = []
    bodies = 0
    for path in sorted(files):
        src = io.open(path, encoding='utf-8', errors='replace', newline='').read()
        bodies += len(list(iter_bodies(src)))
        problems += scan(src, path)

    checks = 0
    # the wrapper must exist and must escape through the shared escaper
    header = io.open('include/KHtmlEscape.h', encoding='utf-8', newline='').read()
    assert 'class KHtmlAttrValue' in header, 'KHtmlAttrValue missing'
    assert 'khtml_escape_write(buf_, raw.buf()' in header, 'wrapper must escape its value'
    checks += 2

    # KModel::dump must still escape the published display text
    model = io.open('include/KModel.h', encoding='utf-8', newline='').read()
    assert 'khtml_escape_write(escaped, out.buf()' in model, 'display funnel lost its escaping'
    checks += 1

    if problems:
        print('FAIL: %d unescaped value(s) reach an attribute or textarea' % len(problems))
        for p in problems[:25]:
            print('  ' + p)
        return 1
    print('html attribute escape regression: PASS (%d admin form bodies scanned, %d wrapper checks)'
          % (bodies, checks))
    return 0


sys.exit(main())
