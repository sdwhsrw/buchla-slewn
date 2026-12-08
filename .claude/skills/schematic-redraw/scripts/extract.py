#!/usr/bin/env python3
"""Turn an existing KiCad project into a schematic source skeleton (first conversion only).

usage: python3 extract.py <project.kicad_pro> <schematic-src dir>

Writes:
  original.net   the netlist of the schematic as it is now (the reference for verify.py)
  parts.csv      one row per part: symbol, value, footprint and every field, exactly as now
  board.yaml     project settings, power nets (a guess, review it), global nets
  <sheet>.yaml   one module per existing sheet, parts wired by net name, laid out on a plain grid

The skeleton keeps the existing symbols and the existing sheet split, so it can be generated and
verified before anything is redesigned. Then reorganise modules and swap symbols.
"""
import argparse
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from kicadlib import Libraries  # noqa: E402
from model import GRID, PartRow, write_parts  # noqa: E402
from sexp import find, findall, parse, val  # noqa: E402

SKIP_FIELDS = {'Footprint', 'Datasheet', 'Description', 'Sheetname', 'Sheetfile', 'dnp', 'exclude_from_bom',
               'exclude_from_board', 'exclude_from_sim', 'Reference', 'Value'}


def netlist(sch, out):
    subprocess.run(['kicad-cli', 'sch', 'export', 'netlist', '--format', 'kicadsexpr', '-o', out, sch],
                   check=True, capture_output=True)
    return parse(open(out, encoding='utf-8').read())


def read_netlist(tree):
    comps = {}
    for c in findall(find(tree, 'components'), 'comp'):
        ref = val(c, 'ref')
        ls = find(c, 'libsource')
        props = {val(p, 'name'): val(p, 'value', '') for p in findall(c, 'property')}
        fields = {}
        for f in findall(find(c, 'fields') or [], 'field'):
            name = val(f, 'name')
            fields[name] = f[2] if len(f) > 2 and not isinstance(f[2], list) else ''
        comps[ref] = {
            'ref': ref, 'value': val(c, 'value', ''), 'footprint': val(c, 'footprint', ''),
            'datasheet': val(c, 'datasheet', '') or fields.get('Datasheet', ''),
            'description': val(c, 'description', '') or fields.get('Description', ''),
            'lib_id': f'{val(ls, "lib")}:{val(ls, "part")}',
            'sheet': val(find(c, 'sheetpath'), 'names'), 'sheetfile': props.get('Sheetfile'),
            'dnp': 'dnp' in props, 'no_bom': 'exclude_from_bom' in props,
            'no_board': 'exclude_from_board' in props,
            'fields': {k: v for k, v in fields.items() if k not in SKIP_FIELDS},
        }
    nets = []
    for n in findall(find(tree, 'nets'), 'net'):
        nodes = [(val(x, 'ref'), val(x, 'pin'), val(x, 'pinfunction', '')) for x in findall(n, 'node')]
        nets.append((val(n, 'name'), nodes))
    return comps, nets


def local_name(name):
    name = name.split('/')[-1] if name.startswith('/') else name
    name = re.sub(r'[^A-Za-z0-9_+\-.#]', '_', name)
    return name or 'N'


def guess_power(name, netclass_nets):
    if name in netclass_nets or re.fullmatch(r'[AD]?GND\w*|VCC\w*|VDD\w*|[+-]\d+V\d*|[A-Z]*\d+V\d*|[A-Z]+_\d+V\d*', name):
        if 'GND' in name:
            return 'power:GND'
        if '3V3' in name or '3.3' in name:
            return 'power:+3V3'
        if '5V' in name:
            return 'power:+5V'
        return 'power:VCC'
    return None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('project')
    ap.add_argument('src')
    a = ap.parse_args()
    pro = os.path.abspath(a.project)
    pdir = os.path.dirname(pro)
    name = os.path.splitext(os.path.basename(pro))[0]
    src = os.path.abspath(a.src)
    if os.path.exists(os.path.join(src, 'board.yaml')):
        sys.exit(f'{src} already has a board.yaml; extract only runs once')
    os.makedirs(src, exist_ok=True)
    tree = netlist(os.path.join(pdir, name + '.kicad_sch'), os.path.join(src, 'original.net'))
    comps, nets = read_netlist(tree)
    libs = Libraries(pdir)

    netclass_nets = set()
    try:
        pj = json.load(open(pro))
        for p in pj.get('net_settings', {}).get('netclass_patterns') or []:
            netclass_nets.add(p['pattern'])
    except (OSError, ValueError, KeyError):
        pass

    files = {}
    for c in comps.values():
        files.setdefault(c['sheetfile'], set()).add(c['sheet'])
    shared = {f: p for f, p in files.items() if len(p) > 1}
    if shared:
        sys.exit('this schematic already uses one sheet file several times (' +
                 ', '.join(f'{f}: {len(p)} copies' for f, p in shared.items()) +
                 '); extract.py does not handle that. Convert by hand or flatten those sheets first.')

    # nets: power, global (named without a sheet path, or touching several sheets) or local to one sheet
    pin_net = {}
    power, globals_ = {}, set()
    kept = [(full, nodes) for full, nodes in nets
            if not (full.startswith('unconnected-') or len(nodes) < 2 and full.startswith('Net-'))]
    is_global = {}
    for full, nodes in kept:
        sheets_of = {comps[r]['sheet'] for r, _, _ in nodes if r in comps}
        is_global[full] = not full.startswith('/') or full.count('/') == 1 or len(sheets_of) > 1
    taken = set()
    for full, nodes in sorted(kept, key=lambda fn: not is_global[fn[0]]):  # global names first
        n = local_name(full)
        if is_global[full]:
            if n in taken:
                n = local_name(full.strip('/').replace('/', '_'))
            taken.add(n)
            p = guess_power(n, netclass_nets)
            if p:
                power[n] = p
            else:
                globals_.add(n)
        elif n in taken:
            n = local_name(full.strip('/').replace('/', '_'))  # a local name must not shadow a global one
        for ref, pin, _ in nodes:
            pin_net[(ref, pin)] = n

    rows = []
    for ref in sorted(comps, key=_refkey):
        c = comps[ref]
        r = PartRow({'Reference': ref, 'Symbol': c['lib_id'], 'Value': c['value'], 'Footprint': c['footprint'],
                     'Datasheet': c['datasheet'], 'Description': c['description']})
        r.dnp, r.in_bom, r.on_board = c['dnp'], not c['no_bom'], not c['no_board']
        r.extra = dict(c['fields'])
        rows.append(r)
    write_parts(os.path.join(src, 'parts.csv'), rows)

    sheets = {}
    sheet_files = {c['sheet']: c['sheetfile'] for c in comps.values()}
    for ref, c in comps.items():
        sheets.setdefault(c['sheet'], []).append(ref)
    modules = []
    for sheet, refs in sorted(sheets.items()):
        mname = 'root' if sheet == '/' else local_name(sheet.strip('/').replace('/', '_')).lower()
        parts, width = layout(refs, comps, libs, pin_net)
        paper = next(p for p, w in (('A3', 330), ('A2', 468), ('A1', 662), ('A0', 936), ('A0', 10 ** 9)) if width <= w)
        doc = {'title': sheet.strip('/') or name, 'paper': paper}
        if sheet != '/':
            doc['file'] = sheet_files.get(sheet) or sheet.strip('/').split('/')[-1] + '.kicad_sch'
        doc['parts'] = parts
        modules.append((mname, sheet, doc))
    root = next((d for m, s, d in modules if s == '/'), None)
    if root is None:
        root = {'title': name, 'paper': 'A3', 'parts': {}}
        modules.append(('root', '/', root))
    y = 20
    root['sheets'] = []
    for m, s, d in modules:
        if s != '/':
            root['sheets'].append({'name': s.strip('/').split('/')[-1], 'module': m + '.yaml', 'at': [280, y]})
            y += 12
    for m, s, d in modules:
        with open(os.path.join(src, m + '.yaml'), 'w', encoding='utf-8') as f:
            f.write(dump_module(d))
    board = {'project': name, 'rev': '', 'root': 'root.yaml', 'parts': 'parts.csv',
             'power': dict(sorted(power.items())), 'globals': sorted(globals_)}
    with open(os.path.join(src, 'board.yaml'), 'w', encoding='utf-8') as f:
        f.write('# Schematic source. See the schematic-redraw skill for the format.\n')
        f.write(dump_yaml(board))
    print(f'wrote {src}: {len(rows)} parts, {len(modules)} modules, {len(power)} power nets (guessed), '
          f'{len(globals_)} global nets')


def _refkey(ref):
    m = re.match(r'([^\d]*)(\d*)(.*)', ref)
    return (m.group(1), int(m.group(2) or 0), m.group(3))


def layout(refs, comps, libs, pin_net):
    """Shelf-pack parts left to right in grid units, leaving room for wiring."""
    parts = {}
    x, y, row_h = 20, 30, 0
    max_x = 0
    width_limit = 300
    for ref in sorted(refs, key=_refkey):
        c = comps[ref]
        info = libs.symbol_info(c['lib_id'])
        bx1, by1, bx2, by2 = info.body_bbox(1)
        w = int((bx2 - bx1) / GRID) + 20
        h = int((by2 - by1) / GRID) + 16
        if x + w > width_limit and x > 20:
            x, y, row_h = 20, y + row_h, 0
        ox = x - int(bx1 / GRID) + 6
        oy = y + int(by2 / GRID) + 6
        ox += ox % 2
        oy += oy % 2
        units = info.units
        for u in units:
            key = ref + (chr(64 + u) if len(units) > 1 else '')
            pins = {}
            for p in info.unit_pins(u):
                n = pin_net.get((ref, p.number))
                if n:
                    pins[p.number] = n
            parts[key] = {'at': [ox, oy], 'pins': pins}
            ox += w
        x += w * len(units)
        row_h = max(row_h, h)
        max_x = max(max_x, x)
    return parts, max(max_x, y + row_h)


def dump_yaml(d, indent=0):
    import yaml
    return yaml.safe_dump(d, allow_unicode=True, sort_keys=False, default_flow_style=None, width=110)


def dump_module(d):
    """Module YAML with one line per part, which is how people read and edit it."""
    import yaml
    out = []
    for k in ('title', 'paper', 'file', 'note'):
        if k in d:
            out.append(yaml.safe_dump({k: d[k]}, allow_unicode=True).rstrip())
    out.append('parts:')
    for key, p in d['parts'].items():
        pins = ', '.join(f'{_q(k)}: {_q(v)}' for k, v in sorted(p['pins'].items(), key=lambda kv: _refkey(kv[0])))
        out.append(f'  {key}: {{at: [{p["at"][0]}, {p["at"][1]}], pins: {{{pins}}}}}')
    if d.get('sheets'):
        out.append(yaml.safe_dump({'sheets': d['sheets']}, allow_unicode=True, sort_keys=False,
                                  default_flow_style=None).rstrip())
    return '\n'.join(out) + '\n'


def _q(s):
    s = str(s)
    plain = re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.]*|[1-9]\d*|0', s)
    if plain and s.lower() not in YAML_WORDS:
        return s
    return '"' + s.replace('"', '\\"') + '"'


YAML_WORDS = {'y', 'n', 'yes', 'no', 'on', 'off', 'true', 'false', 'null', '~'}


if __name__ == '__main__':
    main()
