#!/usr/bin/env python3
"""Check that the generated schematic is the circuit the source describes (and, on the first
conversion, the circuit the project had before).

usage: python3 verify.py <schematic-src dir> [--against original.net]

Exports the netlist of <project>.kicad_sch with kicad-cli and compares, pin by pin:
  * connectivity: which pins share a net (net names are ignored; one-pin nets are ignored),
  * per part: value, footprint, datasheet, description, DNP / BOM / board flags and every other field.
Exit status 0 only when nothing differs.
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from extract import read_netlist  # noqa: E402
from model import load_yaml  # noqa: E402
from sexp import parse  # noqa: E402


def from_netlist(path):
    comps, nets = read_netlist(parse(open(path, encoding='utf-8').read()))
    groups = []
    names = {}
    for name, nodes in nets:
        pins = sorted({f'{r}:{p}' for r, p, _ in nodes})
        if len(pins) > 1:
            groups.append(pins)
            for p in pins:
                names[p] = name
    parts = {}
    for ref, c in comps.items():
        parts[ref] = {'value': c['value'], 'footprint': c['footprint'], 'dnp': c['dnp'],
                      'in_bom': not c['no_bom'], 'on_board': not c['no_board'],
                      'fields': dict(sorted(c['fields'].items())),
                      'datasheet': c['datasheet'], 'description': c['description']}
    return {'nets': sorted(groups), 'parts': parts, 'names': names}


def compare(want, have, label):
    problems = []
    wp, hp = want['parts'], have['parts']
    for ref in sorted(set(wp) | set(hp)):
        if ref not in hp:
            problems.append(f'{ref}: missing from the new schematic')
            continue
        if ref not in wp:
            problems.append(f'{ref}: in the new schematic but not in {label}')
            continue
        for k in ('value', 'footprint', 'datasheet', 'description', 'dnp', 'in_bom', 'on_board', 'fields'):
            if wp[ref].get(k) != hp[ref].get(k):
                problems.append(f'{ref}: {k} differs: {label} {wp[ref].get(k)!r}, new {hp[ref].get(k)!r}')
    w_of = {p: frozenset(g) for g in want['nets'] for p in g}
    h_of = {p: frozenset(g) for g in have['nets'] for p in g}
    reported = set()
    for pin in sorted(set(w_of) | set(h_of)):
        a, b = w_of.get(pin, frozenset([pin])), h_of.get(pin, frozenset([pin]))
        if a != b and (a, b) not in reported:
            reported.add((a, b))
            missing = sorted(a - b)
            extra = sorted(b - a)
            name = want.get('names', {}).get(pin) or have.get('names', {}).get(pin, '')
            msg = f'{pin} ({name})' if name else pin
            if missing:
                msg += f': no longer connected to {", ".join(missing)}'
            if extra:
                msg += f'{";" if missing else ":"} newly connected to {", ".join(extra)}'
            problems.append(msg)
    return problems


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('src')
    ap.add_argument('--against', help='also compare with this netlist (the original, on the first conversion)')
    a = ap.parse_args()
    src = os.path.abspath(a.src)
    board = load_yaml(os.path.join(src, 'board.yaml'))
    pdir = os.path.normpath(os.path.join(src, board.get('project_dir', '..')))
    sch = os.path.join(pdir, board['project'] + '.kicad_sch')
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, 'new.net')
        r = subprocess.run(['kicad-cli', 'sch', 'export', 'netlist', '--format', 'kicadsexpr', '-o', out, sch],
                           capture_output=True, text=True)
        if r.returncode:
            sys.exit('kicad-cli could not export the netlist:\n' + r.stdout + r.stderr)
        have = from_netlist(out)
    ok = True
    want = json.load(open(os.path.join(src, '.expected.json'), encoding='utf-8'))
    probs = compare(want, have, 'source')
    print(f'source vs generated schematic: {"OK" if not probs else f"{len(probs)} differences"}')
    for p in probs:
        print('  ' + p)
    ok &= not probs
    if a.against:
        orig = from_netlist(a.against)
        probs = compare(orig, have, 'original')
        print(f'original vs generated schematic: {"OK" if not probs else f"{len(probs)} differences"}')
        for p in probs:
            print('  ' + p)
        ok &= not probs
    sys.exit(0 if ok else 1)


if __name__ == '__main__':
    main()
