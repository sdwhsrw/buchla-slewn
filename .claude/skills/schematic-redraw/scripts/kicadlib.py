"""Symbol and footprint library access: load symbols, flatten `extends`, place pins, read pads."""
import copy
import math
import os
import re

from sexp import Sym, parse, find, findall, val

KICAD_SHARE = os.environ.get('KICAD_SHARE', '/usr/share/kicad')
SYMBOL_DIR = os.environ.get('KICAD10_SYMBOL_DIR', os.path.join(KICAD_SHARE, 'symbols'))
FOOTPRINT_DIR = os.environ.get('KICAD10_FOOTPRINT_DIR', os.path.join(KICAD_SHARE, 'footprints'))


def _lib_table(path, project_dir):
    """{nickname: uri} from a sym-lib-table / fp-lib-table, with ${KIPRJMOD} expanded."""
    out = {}
    if not os.path.exists(path):
        return out
    for lib in findall(parse(open(path, encoding='utf-8').read()), 'lib'):
        uri = val(lib, 'uri').replace('${KIPRJMOD}', project_dir)
        uri = re.sub(r'\$\{KICAD\d*_SYMBOL_DIR\}', SYMBOL_DIR, uri)
        uri = re.sub(r'\$\{KICAD\d*_FOOTPRINT_DIR\}', FOOTPRINT_DIR, uri)
        out[val(lib, 'name')] = uri
    return out


class Libraries:
    """Resolves `Lib:Name` symbol ids and `Lib:Name` footprint ids for one project."""

    def __init__(self, project_dir, extra_symbol_libs=None):
        self.project_dir = project_dir
        self.sym_tables = _lib_table(os.path.join(project_dir, 'sym-lib-table'), project_dir)
        self.sym_tables.update(extra_symbol_libs or {})
        self.fp_tables = _lib_table(os.path.join(project_dir, 'fp-lib-table'), project_dir)
        self._sym_files = {}
        self._symbols = {}
        self._pads = {}

    # --- symbols -------------------------------------------------------------------------------
    def _sym_file(self, lib):
        if lib not in self._sym_files:
            path = self.sym_tables.get(lib) or os.path.join(SYMBOL_DIR, lib + '.kicad_sym')
            if not os.path.exists(path):
                raise KeyError(f'symbol library "{lib}" not found (looked for {path})')
            tree = parse(open(path, encoding='utf-8').read())
            self._sym_files[lib] = {x[1]: x for x in findall(tree, 'symbol')}
        return self._sym_files[lib]

    def symbol(self, lib_id):
        """Flattened library symbol (a `symbol` s-expression named `lib_id`)."""
        if lib_id not in self._symbols:
            lib, name = lib_id.split(':', 1)
            syms = self._sym_file(lib)
            if name not in syms:
                raise KeyError(f'symbol "{name}" not in library "{lib}"')
            node = copy.deepcopy(syms[name])
            parent = val(node, 'extends')
            if parent:
                base = copy.deepcopy(syms[parent])
                while val(base, 'extends'):
                    base = copy.deepcopy(syms[val(base, 'extends')])
                node = _flatten(node, base, name)
            node[1] = lib_id
            self._symbols[lib_id] = node
        return self._symbols[lib_id]

    def symbol_info(self, lib_id):
        return SymbolInfo(self.symbol(lib_id))

    # --- footprints ----------------------------------------------------------------------------
    def pads(self, fp_id):
        """Set of pad numbers (strings) of a footprint, excluding unnumbered pads."""
        if fp_id not in self._pads:
            lib, name = fp_id.split(':', 1)
            d = self.fp_tables.get(lib) or os.path.join(FOOTPRINT_DIR, lib + '.pretty')
            path = os.path.join(d, name + '.kicad_mod')
            if not os.path.exists(path):
                raise KeyError(f'footprint "{fp_id}" not found (looked for {path})')
            tree = parse(open(path, encoding='utf-8').read())
            self._pads[fp_id] = {str(p[1]) for p in findall(tree, 'pad') if str(p[1])}
        return self._pads[fp_id]


def _flatten(child, base, name):
    """Merge a derived symbol onto its base: child properties win, graphics and pins from base."""
    out = [Sym('symbol'), name]
    child_props = {x[1]: x for x in findall(child, 'property')}
    for x in base[2:]:
        if isinstance(x, list) and x and x[0] == 'property':
            out.append(child_props.pop(x[1], x))
        elif isinstance(x, list) and x and x[0] == 'symbol':
            sub = copy.deepcopy(x)
            sub[1] = re.sub(r'^.*(_\d+_\d+)$', name + r'\1', sub[1])
            out.append(sub)
        elif isinstance(x, list) and x and x[0] == 'extends':
            continue
        else:
            out.append(x)
    insert_at = max(i for i, x in enumerate(out) if isinstance(x, list) and x[0] == 'property') + 1
    for p in child_props.values():
        out.insert(insert_at, p)
        insert_at += 1
    return out


class Pin:
    __slots__ = ('number', 'name', 'type', 'unit', 'x', 'y', 'angle', 'length', 'hidden')

    def __init__(self, node, unit):
        at = find(node, 'at')
        self.number = str(find(node, 'number')[1])
        self.name = str(find(node, 'name')[1])
        self.type = str(node[1])
        self.unit = unit
        self.x, self.y = float(at[1]), float(at[2])
        self.angle = int(float(at[3])) if len(at) > 3 else 0
        self.length = float(val(node, 'length', 0))
        self.hidden = find(node, 'hide') is not None and val(node, 'hide') != 'no' or Sym('hide') in node


class SymbolInfo:
    """Pins and body extents of a library symbol, in library coordinates (Y up)."""

    def __init__(self, node):
        self.node = node
        self.lib_id = node[1]
        self.is_power = find(node, 'power') is not None
        self.pins = []
        self.graphics = {}  # unit -> list of (x, y) points
        units = set()
        for sub in findall(node, 'symbol'):
            m = re.search(r'_(\d+)_(\d+)$', sub[1])
            unit, style = int(m.group(1)), int(m.group(2))
            if style not in (0, 1):
                continue
            if unit:
                units.add(unit)
            pts = self.graphics.setdefault(unit, [])
            for g in sub[2:]:
                if not isinstance(g, list):
                    continue
                if g[0] == 'pin':
                    self.pins.append(Pin(g, unit))
                elif g[0] == 'rectangle':
                    pts += [_xy(find(g, 'start')), _xy(find(g, 'end'))]
                elif g[0] in ('polyline', 'bezier'):
                    pts += [_xy(p) for p in findall(find(g, 'pts'), 'xy')]
                elif g[0] == 'circle':
                    cx, cy = _xy(find(g, 'center'))
                    r = float(val(g, 'radius'))
                    pts += [(cx - r, cy - r), (cx + r, cy + r)]
                elif g[0] == 'arc':
                    pts += [_xy(find(g, k)) for k in ('start', 'mid', 'end')]
        self.units = sorted(units) or [1]
        locked = find(node, 'units_locked')
        self.unit_names = {}
        for sub in findall(node, 'symbol'):
            if find(sub, 'unit_name') is not None:
                m = re.search(r'_(\d+)_\d+$', sub[1])
                self.unit_names[int(m.group(1))] = val(sub, 'unit_name')

    def unit_pins(self, unit):
        return [p for p in self.pins if p.unit in (0, unit)]

    def body_bbox(self, unit):
        """(xmin, ymin, xmax, ymax) of the drawn body of a unit, library coordinates."""
        pts = self.graphics.get(0, []) + self.graphics.get(unit, [])
        for p in self.unit_pins(unit):
            if p.hidden:
                continue
            dx, dy = _dir(p.angle)
            pts.append((p.x + dx * p.length, p.y + dy * p.length))
        if not pts:
            return (-1.27, -1.27, 1.27, 1.27)
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        return (min(xs), min(ys), max(xs), max(ys))

    def property(self, name):
        for p in findall(self.node, 'property'):
            if p[1] == name:
                return p[2]
        return None


def _xy(n):
    return float(n[1]), float(n[2])


def _dir(angle):
    """Unit vector of a library angle (degrees, Y up)."""
    a = math.radians(angle)
    return round(math.cos(a)), round(math.sin(a))


class Transform:
    """Library (Y up) to schematic (Y down) transform for a placed symbol."""

    def __init__(self, x, y, rot=0, mirror=None):
        self.x, self.y, self.rot, self.mirror = x, y, rot % 360, mirror

    def point(self, lx, ly):
        # library -> screen orientation (flip Y), then rotate CCW on screen, then mirror
        sx, sy = lx, -ly
        for _ in range(self.rot // 90):
            sx, sy = sy, -sx
        if self.mirror == 'y':
            sx = -sx
        elif self.mirror == 'x':
            sy = -sy
        return round(self.x + sx, 4), round(self.y + sy, 4)

    def direction(self, lib_angle):
        """Screen unit vector for a library pin angle."""
        dx, dy = _dir(lib_angle)
        x0, y0 = self.point(0, 0)
        x1, y1 = self.point(dx, dy)
        return round(x1 - x0), round(y1 - y0)
