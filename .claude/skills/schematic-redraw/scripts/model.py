"""Load and validate the schematic source (board.yaml, module YAML files, parts.csv).

Coordinates in the source are grid units of 1.27 mm (50 mil), so every position is an integer.
"""
import csv
import os
import re

import yaml

from kicadlib import Libraries

GRID = 1.27
PAPER = {'A4': (297, 210), 'A3': (420, 297), 'A2': (594, 420), 'A1': (841, 594), 'A0': (1189, 841)}
PORT_SHAPES = {'input', 'output', 'bidirectional', 'tri_state', 'passive'}
STD_COLUMNS = ['Reference', 'Symbol', 'Value', 'Footprint', 'Datasheet', 'Description', 'DNP',
               'ExcludeFromBOM', 'ExcludeFromBoard']
REF_UNIT = re.compile(r'^(.*?\d)([A-Z])?$')


class SourceError(Exception):
    pass


class Problems:
    """Collects source mistakes so all of them are reported at once, with file and line."""

    def __init__(self):
        self.items = []

    def add(self, where, msg):
        self.items.append(f'{where}: {msg}')

    def raise_if_any(self):
        if self.items:
            raise SourceError('\n'.join(self.items))


class _LineLoader(yaml.SafeLoader):
    pass


def _construct_mapping(loader, node):
    mapping = yaml.SafeLoader.construct_mapping(loader, node, deep=True)
    lines = {}
    for k, v in node.value:
        key = loader.construct_object(k)
        lines[str(key)] = k.start_mark.line + 1
    return _Map(mapping, lines, node.start_mark.line + 1)


class _Map(dict):
    def __init__(self, d, lines, line):
        super().__init__(d)
        self.lines, self.line = lines, line


_LineLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)


def load_yaml(path):
    with open(path, encoding='utf-8') as f:
        data = yaml.load(f, Loader=_LineLoader)
    return data if data is not None else _Map({}, {}, 1)


def where(path, mapping, key=None):
    line = getattr(mapping, 'lines', {}).get(str(key)) if key is not None else getattr(mapping, 'line', None)
    return f'{os.path.relpath(path)}:{line or "?"}'


def split_ref(ref):
    """'U2100B' -> ('U2100', 2); 'R12' -> ('R12', None)."""
    m = REF_UNIT.match(ref)
    if not m:
        return ref, None
    return m.group(1), (ord(m.group(2)) - 64 if m.group(2) else None)


def yes(v):
    return str(v).strip().lower() in ('yes', 'y', 'true', '1', 'x', 'dnp')


class PartRow:
    def __init__(self, row):
        self.ref = row['Reference'].strip()
        self.symbol = row.get('Symbol', '').strip()
        self.value = row.get('Value', '')
        self.footprint = row.get('Footprint', '')
        self.datasheet = row.get('Datasheet', '')
        self.description = row.get('Description', '')
        self.dnp = yes(row.get('DNP', ''))
        self.in_bom = not yes(row.get('ExcludeFromBOM', ''))
        self.on_board = not yes(row.get('ExcludeFromBoard', ''))
        self.extra = {k: v for k, v in row.items() if k not in STD_COLUMNS and k and v not in (None, '')}

    def identity(self):
        """Everything a shared (multi-instance) sheet forces to be equal between instances."""
        return (self.symbol, self.value, self.footprint, self.datasheet, self.description, self.dnp,
                self.in_bom, self.on_board, tuple(sorted(self.extra.items())))


def load_parts(path):
    rows = {}
    with open(path, encoding='utf-8-sig', newline='') as f:
        for i, row in enumerate(csv.DictReader(f), 2):
            p = PartRow(row)
            if p.ref in rows:
                raise SourceError(f'{os.path.relpath(path)}:{i}: reference {p.ref} listed twice')
            p.line = i
            rows[p.ref] = p
    return rows


def write_parts(path, rows):
    extra = sorted({k for r in rows for k in r.extra})
    with open(path, 'w', encoding='utf-8', newline='') as f:
        w = csv.writer(f)
        w.writerow(STD_COLUMNS + extra)
        for r in rows:
            w.writerow([r.ref, r.symbol, r.value, r.footprint, r.datasheet, r.description,
                        'yes' if r.dnp else '', '' if r.in_bom else 'yes', '' if r.on_board else 'yes'] +
                       [r.extra.get(k, '') for k in extra])


class PartSpec:
    """One placed symbol unit inside a module (template; refs resolved per instance)."""

    def __init__(self, key, data, src, where_):
        self.key = key
        self.where = where_
        if isinstance(data, list):
            data = {'pins': data}
        self.pins_raw = data.get('pins', {})
        self.at = data.get('at')
        self.rot_set = 'rot' in data
        self.rot = int(data.get('rot', 0))
        self.mirror = data.get('mirror')
        self.unit = data.get('unit')
        self.src = src


class PortSpec:
    def __init__(self, name, data):
        if isinstance(data, str):
            data = {'dir': data}
        self.name = name
        self.shape = data.get('dir', 'passive')
        self.at = data.get('at')
        self.side = data.get('side')


class SheetRef:
    def __init__(self, data, module, where_):
        self.module = module
        self.name = data['name']
        self.at = data.get('at')
        self.size = data.get('size')
        self.refs = dict(data.get('refs') or {})
        self.ports = dict(data.get('ports') or {})
        self.note = data.get('note')
        self.where = where_


class Module:
    def __init__(self, path, board):
        self.path = path
        d = load_yaml(path)
        self.data = d
        self.title = d.get('title', os.path.splitext(os.path.basename(path))[0])
        self.file = d.get('file') or os.path.splitext(os.path.basename(path))[0] + '.kicad_sch'
        self.paper = d.get('paper', 'A3')
        self.note = d.get('note')
        self.ports = {k: PortSpec(k, v) for k, v in (d.get('ports') or {}).items()}
        self.parts = {}
        parts = d.get('parts') or {}
        for k, v in parts.items():
            self.parts[str(k)] = PartSpec(str(k), v, self, where(path, parts, k))
        for i, arr in enumerate(d.get('arrays') or []):
            # arrays: [{at: [x, y], step: [dx, dy], rot: 90, parts: [R1, R2, ...]}] fills in "at" (and rot)
            x0, y0 = arr['at']
            dx, dy = arr.get('step', [0, 0])
            for j, key in enumerate(arr.get('parts') or []):
                spec = self.parts.get(str(key))
                if spec is None:
                    raise SourceError(f'{where(path, arr)}: array lists {key}, which is not in parts')
                if spec.at is None:
                    spec.at = [x0 + j * dx, y0 + j * dy]
                if 'rot' in arr and not spec.rot_set:
                    spec.rot = int(arr['rot'])
                if 'mirror' in arr and not spec.mirror:
                    spec.mirror = arr['mirror']
        self.frames = d.get('frames') or []
        self.notes = d.get('notes') or []
        self.labels = set(d.get('labels') or [])
        self.flags = d.get('flags') or []
        self.children = []
        for i, s in enumerate(d.get('sheets') or []):
            sub = board.module(os.path.join(os.path.dirname(path), s['module']))
            self.children.append(SheetRef(s, sub, where(path, s)))


class Board:
    def __init__(self, src_dir, load_modules=True):
        self.src_dir = os.path.abspath(src_dir)
        self.board_path = os.path.join(self.src_dir, 'board.yaml')
        b = load_yaml(self.board_path)
        self.data = b
        self.project = b['project']
        self.project_dir = os.path.normpath(os.path.join(self.src_dir, b.get('project_dir', '..')))
        self.rev = str(b.get('rev', ''))
        self.power = dict(b.get('power') or {})           # net -> power symbol lib_id
        self.globals = set(b.get('globals') or [])
        extra_libs = {k: os.path.normpath(os.path.join(self.project_dir, v)) for k, v in (b.get('libraries') or {}).items()}
        self.libs = Libraries(self.project_dir, extra_libs)
        self.parts = load_parts(os.path.join(self.src_dir, b.get('parts', 'parts.csv')))
        self._modules = {}
        if load_modules:
            self.root = self.module(os.path.join(self.src_dir, b.get('root', 'root.yaml')))
            self.root.file = self.project + '.kicad_sch'

    def module(self, path):
        path = os.path.normpath(path)
        if path not in self._modules:
            if not os.path.exists(path):
                raise SourceError(f'module file {os.path.relpath(path)} does not exist')
            self._modules[path] = None
            self._modules[path] = Module(path, self)
        if self._modules[path] is None:
            raise SourceError(f'module {os.path.relpath(path)} includes itself')
        return self._modules[path]

    def modules(self):
        return [m for m in self._modules.values()]
