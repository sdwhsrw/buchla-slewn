"""Minimal S-expression reader/writer for KiCad files.

Atoms come back as `Sym` (bare word) or `str` (quoted string); lists as Python lists.
"""
import re

_TOKEN = re.compile(r'\s*(?:(\()|(\))|"((?:[^"\\]|\\.)*)"|([^\s()"]+))', re.S)


class Sym(str):
    """A bare (unquoted) atom."""


def parse(text):
    stack, cur = [], []
    pos, n = 0, len(text)
    while pos < n:
        m = _TOKEN.match(text, pos)
        if not m:
            if text[pos:].strip() == '':
                break
            raise ValueError(f'bad s-expression near offset {pos}: {text[pos:pos+40]!r}')
        pos = m.end()
        if m.group(1):
            stack.append(cur)
            cur = []
        elif m.group(2):
            done, cur = cur, stack.pop()
            cur.append(done)
        elif m.group(3) is not None:
            cur.append(re.sub(r'\\(.)', lambda x: {'n': '\n', 't': '\t'}.get(x.group(1), x.group(1)), m.group(3)))
        else:
            cur.append(Sym(m.group(4)))
    if stack:
        raise ValueError('unbalanced parentheses')
    return cur[0] if len(cur) == 1 else cur


def quote(s):
    return '"' + s.replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n') + '"'


def dump(node, indent=0):
    """Serialise in KiCad's own style: one list per line, tab indentation, short lists inline."""
    if not isinstance(node, list):
        return node if isinstance(node, Sym) else quote(node)
    flat = '(' + ' '.join(dump(x) for x in node) + ')'
    if len(flat) < 100 and not any(isinstance(x, list) and any(isinstance(y, list) for y in x) for x in node):
        return flat
    head = []
    for x in node:
        if isinstance(x, list):
            break
        head.append(dump(x))
    rest = node[len(head):]
    tab = '\t' * (indent + 1)
    out = '(' + ' '.join(head)
    for x in rest:
        out += '\n' + tab + dump(x, indent + 1)
    return out + '\n' + '\t' * indent + ')'


def find(node, key):
    """First child list whose head is `key`, or None."""
    for x in node:
        if isinstance(x, list) and x and x[0] == key:
            return x
    return None


def findall(node, key):
    return [x for x in node if isinstance(x, list) and x and x[0] == key]


def val(node, key, default=None):
    f = find(node, key)
    return f[1] if f is not None and len(f) > 1 else default
