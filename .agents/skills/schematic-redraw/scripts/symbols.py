#!/usr/bin/env python3
"""Find, fetch and check the symbols named in parts.csv.

usage:
  python3 symbols.py check   <schematic-src dir> [--original original.net]
  python3 symbols.py suggest <schematic-src dir>
  python3 symbols.py fetch   <schematic-src dir> <LCSC id> [<LCSC id> ...]
  python3 symbols.py connector <schematic-src dir> <ref> <symbol name>

check    For every part: each symbol pin number must be a pad of the footprint, and every pad
         that is connected in the original netlist must be a symbol pin. Lists, per part type,
         where the new pin names differ from the original ones so a person can confirm that the
         function of each pad is drawn right (e.g. op-amp + and - not swapped).
suggest  For each distinct part, official KiCad symbols whose name matches the MPN or value.
fetch    Download LCSC/EasyEDA symbols with easyeda2kicad into <project>_lcsc.kicad_sym in the
         project folder and register that library in board.yaml.
connector  Last resort for a connector no library has (e.g. a custom card edge): draw a plain
         KLC-style box symbol with one pin per footprint pad, pin names taken from the original
         netlist, into <project>_custom.kicad_sym. Report every symbol made this way.
"""
import argparse
import collections
import os
import re
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from kicadlib import SYMBOL_DIR  # noqa: E402
from model import Board, load_yaml  # noqa: E402
from sexp import Sym, dump, find, findall, parse  # noqa: E402


def norm(name):
    """Pin-name comparison key: drop overbar markup, '#' and case."""
    n = re.sub(r'~\{([^}]*)\}', r'\1', name or '')
    return re.sub(r'[^A-Z0-9+\-]', '', n.upper().replace('#', ''))


def original_pins(path):
    from extract import read_netlist
    comps, nets = read_netlist(parse(open(path, encoding='utf-8').read()))
    pins = collections.defaultdict(dict)  # ref -> pin -> (function, connected)
    for name, nodes in nets:
        for ref, pin, fn in nodes:
            fn = fn[:-len(pin) - 1] if fn and fn.endswith('_' + pin) else (fn or '')
            pins[ref][pin] = (fn, not name.startswith('unconnected-'))
    return pins


def check(args):
    board = Board(args.src, load_modules=False)
    orig_path = args.original or os.path.join(board.src_dir, 'original.net')
    orig = original_pins(orig_path) if os.path.exists(orig_path) else {}
    errors, renames = [], collections.defaultdict(set)
    for ref, row in sorted(board.parts.items()):
        try:
            info = board.libs.symbol_info(row.symbol)
        except KeyError as e:
            errors.append(f'{ref}: {e}')
            continue
        pins = {p.number for p in info.pins}
        try:
            pads = board.libs.pads(row.footprint)
        except KeyError as e:
            errors.append(f'{ref}: {e}')
            continue
        extra = sorted(pins - pads, key=_k)
        if extra:
            errors.append(f'{ref} ({row.symbol} on {row.footprint}): symbol pins {", ".join(extra)} are not pads')
        connected = {p for p, (fn, c) in orig.get(ref, {}).items() if c}
        missing = sorted(connected - pins, key=_k)
        if missing:
            errors.append(f'{ref} ({row.symbol}): pads {", ".join(missing)} are connected in the original but '
                          f'the symbol has no such pin')
        for p in info.pins:
            old = orig.get(ref, {}).get(p.number, ('', False))[0]
            if old and p.name and p.name != '~' and norm(old) != norm(p.name):
                renames[(row.symbol, row.footprint)].add((p.number, old, p.name))
    print(f'checked {len(board.parts)} parts: {"OK" if not errors else f"{len(errors)} problems"}')
    for e in errors:
        print('  ' + e)
    if renames:
        print('\npin names that changed (confirm each pad still does what the new name says):')
        for (sym, fp), rows in sorted(renames.items()):
            print(f'  {sym} on {fp}:')
            for num, old, new in sorted(rows, key=lambda r: _k(r[0])):
                print(f'    pad {num}: was "{old}", now "{new}"')
    sys.exit(1 if errors else 0)


GENERIC = {'R': 'Device:R', 'C': 'Device:C', 'Cp': 'Device:C_Polarized', 'L': 'Device:L', 'LED': 'Device:LED'}


def suggest(args):
    board = Board(args.src, load_modules=False)
    index = {}
    for f in sorted(os.listdir(SYMBOL_DIR)):
        if f.endswith('.kicad_sym'):
            lib = f[:-10]
            for m in re.finditer(r'^\t\(symbol "([^"]+)"', open(os.path.join(SYMBOL_DIR, f), encoding='utf-8').read(), re.M):
                index.setdefault(m.group(1).upper(), []).append(f'{lib}:{m.group(1)}')
    seen = set()
    for ref, row in sorted(board.parts.items()):
        mpn = row.extra.get('MPN') or row.value
        key = (row.symbol, mpn)
        if key in seen:
            continue
        seen.add(key)
        hits = []
        kind = row.symbol.split(':')[-1]
        if kind in GENERIC:
            hits = [GENERIC[kind]]
        for cand in (mpn, re.sub(r'^(SN|MC|NC|LM)(?=\d)', '', mpn.upper())):
            m = re.sub(r'[^A-Z0-9]', '', cand.upper())
            for n in range(len(m), 3, -1):
                pre = m[:n]
                if n < len(m) and m[n].isdigit() and pre[-1].isdigit():
                    continue  # BAV19 is not BAV199
                hits = hits or [s for name, ids in index.items() if re.sub(r'[^A-Z0-9]', '', name) == pre for s in ids]
                if hits:
                    break
            if hits:
                break
        lcsc = row.extra.get('LCSC', '')
        print(f'{ref:8} {row.symbol:28} {mpn:24} -> {", ".join(hits[:4]) or "(none: fetch " + (lcsc or "LCSC id?") + ")"}')


def fetch(args):
    b = load_yaml(os.path.join(args.src, 'board.yaml'))
    pdir = os.path.normpath(os.path.join(args.src, b.get('project_dir', '..')))
    lib = b['project'] + '_lcsc'
    target = os.path.join(pdir, lib + '.kicad_sym')
    have = {}
    if os.path.exists(target):
        tree = parse(open(target, encoding='utf-8').read())
        have = {x[1]: x for x in findall(tree, 'symbol')}
    for lcsc in args.ids:
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, 'lib')
            r = subprocess.run(['easyeda2kicad', '--symbol', f'--lcsc_id={lcsc}', '--output', out],
                               capture_output=True, text=True)
            path = out + '.kicad_sym'
            if r.returncode or not os.path.exists(path):
                print(f'{lcsc}: download failed\n{r.stdout}{r.stderr}')
                continue
            for s in findall(parse(open(path, encoding='utf-8').read()), 'symbol'):
                for p in findall(s, 'property'):
                    if p[1] == 'LCSC Part' or p[1] == 'LCSC':
                        p[2] = lcsc
                have[s[1]] = s
                print(f'{lcsc}: {lib}:{s[1]}')
    for s in have.values():
        save_symbol(target, s)
    register(args.src, lib)
    print(f'library: {target} (registered in board.yaml as {lib})')


def register(src, lib):
    text = open(os.path.join(src, 'board.yaml'), encoding='utf-8').read()
    if re.search(rf'^\s+{re.escape(lib)}:', text, re.M):
        return
    if re.search(r'^libraries:', text, re.M):
        text = re.sub(r'^libraries:.*\n', lambda m: m.group(0) + f'  {lib}: {lib}.kicad_sym\n', text, count=1, flags=re.M)
    else:
        text += f'\nlibraries:\n  {lib}: {lib}.kicad_sym\n'
    open(os.path.join(src, 'board.yaml'), 'w', encoding='utf-8').write(text)


def save_symbol(path, sym):
    have = {}
    if os.path.exists(path):
        have = {x[1]: x for x in findall(parse(open(path, encoding='utf-8').read()), 'symbol')}
    have[sym[1]] = sym
    tree = [Sym('kicad_symbol_lib'), [Sym('version'), Sym('20241209')], [Sym('generator'), 'schematic-redraw']]
    open(path, 'w', encoding='utf-8').write(dump(tree + list(have.values())) + '\n')


def connector(args):
    from schwriter import num, effects
    board = Board(args.src, load_modules=False)
    row = board.parts[args.ref]
    pads = sorted(board.libs.pads(row.footprint), key=_k)
    orig_path = os.path.join(board.src_dir, 'original.net')
    names = {p: fn for p, (fn, c) in original_pins(orig_path).get(args.ref, {}).items()} if os.path.exists(orig_path) else {}
    rows = collections.OrderedDict()
    for p in pads:
        m = re.fullmatch(r'(\d+)([A-Za-z])', p)
        side = m.group(2).lower() if m else ('o' if _k(p)[0] % 2 else 'e')
        rows.setdefault(side, []).append(p)
    cols = list(rows.values())
    if len(cols) > 2:
        cols = [pads]
    longest = max([len(names.get(p, p)) for p in pads] + [4])
    half = max(5.08, round((longest * 1.27 * 0.75 + 2.54) / 2.54) * 2.54)
    height = max(len(c) for c in cols)
    top = round(height / 2) * 2.54
    S = Sym
    body = [S('symbol'), f'{args.name}_0_1',
            [S('rectangle'), [S('start'), num(-half), num(top + 2.54)], [S('end'), num(half), num(top - height * 2.54)],
             [S('stroke'), [S('width'), num(0.254)], [S('type'), S('default')]], [S('fill'), [S('type'), S('background')]]]]
    pins = [S('symbol'), f'{args.name}_1_1']
    for ci, col in enumerate(cols):
        x, angle = (-half - 2.54, 0) if ci == 0 else (half + 2.54, 180)
        for i, p in enumerate(col):
            y = top - i * 2.54
            pins.append([S('pin'), S('passive'), S('line'), [S('at'), num(x), num(y), num(angle)], [S('length'), num(2.54)],
                         [S('name'), names.get(p) or p, effects(1.27)], [S('number'), p, effects(1.27)]])
    sym = [S('symbol'), args.name, [S('pin_names'), [S('offset'), num(1.016)]], [S('exclude_from_sim'), S('no')],
           [S('in_bom'), S('yes')], [S('on_board'), S('yes')]]
    for k, v, y, hide in (('Reference', row.ref.rstrip('0123456789'), top + 5.08, False),
                          ('Value', args.name, top - height * 2.54 - 2.54, False),
                          ('Footprint', row.footprint, 0, True), ('Datasheet', '', 0, True),
                          ('Description', f'Drawn by schematic-redraw from {row.footprint} pads; check against the '
                                          f'connector documentation', 0, True)):
        node = [S('property'), k, v, [S('at'), num(0), num(y), num(0)], effects(1.27)]
        if hide:
            node[-1].append([S('hide'), S('yes')])
        sym.append(node)
    sym += [body, pins]
    lib = board.project + '_custom'
    path = os.path.join(board.project_dir, lib + '.kicad_sym')
    save_symbol(path, sym)
    register(args.src, lib)
    print(f'{lib}:{args.name} drawn with {len(pads)} pins in {path}; list it in the report as a drawn symbol')


def _k(s):
    m = re.match(r'(\d*)(.*)', s)
    return (int(m.group(1) or 0), m.group(2))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    c = sub.add_parser('check')
    c.add_argument('src')
    c.add_argument('--original')
    s = sub.add_parser('suggest')
    s.add_argument('src')
    f = sub.add_parser('fetch')
    f.add_argument('src')
    f.add_argument('ids', nargs='+')
    n = sub.add_parser('connector')
    n.add_argument('src')
    n.add_argument('ref')
    n.add_argument('name')
    a = ap.parse_args()
    {'check': check, 'suggest': suggest, 'fetch': fetch, 'connector': connector}[a.cmd](a)


if __name__ == '__main__':
    main()
