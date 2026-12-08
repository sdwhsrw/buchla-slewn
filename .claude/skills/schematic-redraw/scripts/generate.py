#!/usr/bin/env python3
"""Generate KiCad schematic files from a schematic source directory.

usage: python3 generate.py <schematic-src dir> [--force] [--report FILE]

Writes one .kicad_sch per module next to the project, <project>.kicad_sch for the root, a hash
manifest (<src>/.generated.json) and the expected netlist (<src>/.expected.json) for verify.py.
Refuses to overwrite a .kicad_sch that changed since the last generation unless --force is given.
"""
import argparse
import hashlib
import json
import os
import sys
import re
import unicodedata

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import router as R  # noqa: E402
import schwriter as W  # noqa: E402
from design import Design  # noqa: E402
from kicadlib import Transform  # noqa: E402
from model import GRID, PAPER, Board, SourceError  # noqa: E402

FIELD_SIZE = 1.27
LABEL_SIZE = 1.27
STUB = 2            # grid cells between a pin and an auto label / sideways power symbol
MARGIN = 8          # cells kept free along the page border


def text_width(s, size):
    w = 0.0
    for ch in str(s):
        w += size * (1.0 if unicodedata.east_asian_width(ch) in ('W', 'F') else 0.72)
    return w


def cells(mm):
    v = mm / GRID
    if abs(v - round(v)) > 0.01:
        return None
    return int(round(v))


def outward_angle(d):
    return {(1, 0): 0, (-1, 0): 180, (0, -1): 90, (0, 1): 270}[d]


class Drawer:
    """Draws one module (one .kicad_sch file) shared by all of its instances."""

    def __init__(self, gen, module, insts):
        self.gen, self.module, self.insts = gen, module, insts
        self.first = insts[0]
        self.design = gen.design
        self.board = gen.board
        pw, ph = PAPER.get(module.paper, PAPER['A3'])
        self.grid = R.Grid(int(pw / GRID), int(ph / GRID))
        for x in range(self.grid.w + 1):
            for y in list(range(MARGIN)) + list(range(self.grid.h - MARGIN, self.grid.h + 1)):
                self.grid.blocked.add((x, y))
        for y in range(self.grid.h + 1):
            for x in list(range(MARGIN)) + list(range(self.grid.w - MARGIN, self.grid.w + 1)):
                self.grid.blocked.add((x, y))
        # the title block in the bottom right corner (about 110 x 36 mm inside the border)
        self.grid.block_rect(int((pw - 122) / GRID), int((ph - 48) / GRID), self.grid.w, self.grid.h)
        self.items = []
        self.lib = {}
        self.terminals = {}   # net id -> [(cell, outward)]
        self.trees = {}       # net id -> set of cells already connected (stubs)
        self.segments = {}    # net id -> [((x1,y1),(x2,y2))]
        self.endpoints = {}   # net id -> {cell: count of pins/labels}
        self.label_kind = {}  # net id -> 'label' | 'hierarchical_label' | 'global_label'
        self.display = {}     # net id -> name shown on labels
        self.shape = {}
        self.power_syms = []  # (lib_id, value, x, y, rot, key)
        self.flag_syms = []
        self.warnings = []
        self.points = {}      # net id -> every connection point drawn (pins, labels, power anchors)
        self.wired = set(module.data.get('wired') or [])  # power nets drawn as wires on this sheet
        self.wired_at = {}
        self.fail_reason = {}
        self.exits = set()    # cells just outside pin ends: power symbols must not sit there
        self.power_texts = set()
        self.routed = set()
        self.where = os.path.relpath(module.path)

    # --- helpers -------------------------------------------------------------------------------
    def net_id(self, name):
        if name in self.board.power:
            return 'P:' + name
        if name in self.board.globals:
            self.label_kind.setdefault('G:' + name, 'global_label')
            self.display['G:' + name] = name
            return 'G:' + name
        nid = 'L:' + name
        self.display[nid] = name
        if name in self.module.ports:
            self.label_kind[nid] = 'hierarchical_label'
            self.shape[nid] = self.module.ports[name].shape
        else:
            self.label_kind.setdefault(nid, 'label')
        return nid

    def add_point(self, nid, cell):
        self.points.setdefault(nid, set()).add(cell)

    def add_terminal(self, nid, cell, outward):
        self.add_point(nid, cell)
        self.terminals.setdefault(nid, []).append((cell, outward))
        self.grid.add_terminal(nid, cell, outward)
        ep = self.endpoints.setdefault(nid, {})
        ep[cell] = ep.get(cell, 0) + 1

    def add_stub(self, nid, a, b):
        path = [a]
        d = ((b[0] > a[0]) - (b[0] < a[0]), (b[1] > a[1]) - (b[1] < a[1]))
        c = a
        while c != b:
            c = (c[0] + d[0], c[1] + d[1])
            path.append(c)
        self.grid.add_path(nid, path)
        self.trees.setdefault(nid, set()).update(path)
        self.segments.setdefault(nid, []).append((a, b))

    def block_text(self, x, y, s, size, angle=0, justify='left', hard=True):
        """Reserve the cells under a text (x, y in mm; anchor at the start of the text)."""
        w = text_width(s, size)
        h = size * 1.2
        if angle in (0, 180):
            x1 = x if (angle == 0) == (justify == 'left') else x - w
            box = (x1, y - h, x1 + w, y + h * 0.3)
        else:
            y1 = y - w if angle == 90 else y
            box = (x - h, y1, x + h * 0.3, y1 + w)
        c = (int(box[0] / GRID), int(box[1] / GRID), int(box[2] / GRID) + 1, int(box[3] / GRID) + 1)
        if hard:
            self.grid.block_rect(*c)
        else:
            self.grid.soft_rect(*c)

    def at_mm(self, v, what):
        if not isinstance(v, (list, tuple)) or len(v) != 2:
            raise SourceError(f'{self.where}: {what}: "at" must be [x, y] in grid units of 1.27 mm')
        return v[0] * GRID, v[1] * GRID

    # --- drawing -------------------------------------------------------------------------------
    def draw(self):
        m = self.module
        placed = list(self.first.placed.items())
        for key, pl in placed:
            if pl.spec.at is None:
                raise SourceError(f'{pl.spec.where}: {key} has no "at" position')
        self.symbol_geometry = {}
        for key, pl in placed:
            self.place_symbol(key, pl)
        self.place_sheets()
        self.place_texts()
        self.place_ports()
        for key, pl in placed:
            self.connect_pins(key, pl)
        self.place_flags()
        self.auto_labels()
        self.route_all()
        self.check_shorts()
        self.emit()

    def place_symbol(self, key, pl):
        x, y = self.at_mm(pl.spec.at, key)
        T = Transform(x, y, pl.spec.rot, pl.spec.mirror)
        lx1, ly1, lx2, ly2 = pl.info.body_bbox(pl.unit)
        corners = [T.point(a, b) for a in (lx1, lx2) for b in (ly1, ly2)]
        bx1, by1 = min(c[0] for c in corners), min(c[1] for c in corners)
        bx2, by2 = max(c[0] for c in corners), max(c[1] for c in corners)
        pins = []
        for p in pl.info.unit_pins(pl.unit):
            if p.hidden:
                continue
            px, py = T.point(p.x, p.y)
            cx, cy = cells(px), cells(py)
            if cx is None or cy is None:
                raise SourceError(f'{pl.spec.where}: {key} pin {p.number} lands off the 1.27 mm grid at '
                                  f'({px}, {py}); move or rotate the part')
            pins.append((p, (cx, cy), T.direction(p.angle)))
        # body cells (exclusive of pin ends) are blocked; a ring around them costs extra so wires keep clear
        bc = (int(bx1 / GRID + 0.01), int(by1 / GRID + 0.01), int(-(-bx2 // GRID)), int(-(-by2 // GRID)))
        self.grid.soft_rect(bc[0] - 1, bc[1] - 1, bc[2] + 1, bc[3] + 1, R.RING)
        self.grid.block_rect(*bc)
        for p, c, d in pins:
            self.grid.blocked.discard(c)
            self.grid.blocked.discard((c[0] - d[0], c[1] - d[1]))
            self.exits.add((c[0] - d[0], c[1] - d[1]))  # the cell a wire leaves this pin through
            # the pin line itself stays blocked
            for i in range(1, int(round(p.length / GRID))):
                self.grid.blocked.add((c[0] + d[0] * i, c[1] + d[1] * i))
        self.symbol_geometry[key] = (T, (bx1, by1, bx2, by2), pins)
        self.lib[pl.info.lib_id] = pl.info.node
        self.place_fields(key, pl, (bx1, by1, bx2, by2))

    def place_fields(self, key, pl, box):
        bx1, by1, bx2, by2 = box
        w, h = bx2 - bx1, by2 - by1
        ref = pl.ref + (chr(64 + pl.unit) if len(pl.info.units) > 1 else '')
        value = pl.row.value
        if w >= h and w < 16:
            cx = (bx1 + bx2) / 2
            spots = [(cx, by1 - 1.0, 'center'), (cx, by2 + 2.2, 'center')]
        elif w < 10:
            cy = (by1 + by2) / 2
            spots = [(bx2 + 1.0, cy - 0.6, 'left'), (bx2 + 1.0, cy + 1.9, 'left')]
        else:
            spots = [(bx1, by1 - 1.0, 'left'), (bx1, by2 + 2.2, 'left')]
        self.fields = getattr(self, 'fields', {})
        self.fields[key] = spots
        for (fx, fy, j), s in zip(spots, (ref, value)):
            wdt = text_width(s, FIELD_SIZE)
            x1 = fx - wdt / 2 if j == 'center' else fx
            self.grid.soft_rect(int(x1 / GRID), int((fy - 1.4) / GRID), int((x1 + wdt) / GRID) + 1,
                                int(fy / GRID) + 1, R.SOFT)

    def connect_pins(self, key, pl):
        T, box, pins = self.symbol_geometry[key]
        seen = set()
        for p, c, d in pins:
            net = pl.pin_nets.get(p.number)
            if c in seen:
                continue
            seen.add(c)
            if net is None:
                if p.type == 'no_connect':
                    continue
                self.grid.add_terminal('NC:%s:%s' % (key, p.number), c, None)
                self.add_point('NC:%s:%s' % (key, p.number), c)
                self.items.append(W.no_connect(c[0] * GRID, c[1] * GRID, (self.module.file, key, p.number)))
                continue
            nid = self.net_id(net)
            if nid.startswith('P:') and net not in self.wired:
                self.place_power(nid, net, c, d, (key, p.number))
            else:
                self.add_terminal(nid, c, (-d[0], -d[1]))

    def power_symbol(self, net):
        lib_id = self.board.power[net] or 'power:VCC'
        info = self.board.libs.symbol_info(lib_id)
        self.lib[lib_id] = info.node
        return lib_id, info

    def place_power(self, nid, net, c, d, key, stub_direct=False):
        out = (-d[0], -d[1])
        lib_id, info = self.power_symbol(net)
        box = info.body_bbox(1)
        ext = (0, 1) if abs(box[1]) > abs(box[3]) else (0, -1)  # screen direction the symbol extends at rot 0
        self.grid.add_terminal(nid, c, None)
        self.add_point(nid, c)
        rot_toward = {(0, 1): 0, (0, -1): 180, (1, 0): 90, (-1, 0): 270} if ext == (0, 1) else \
            {(0, -1): 0, (0, 1): 180, (1, 0): 270, (-1, 0): 90}
        def stub(n):
            return (c[0] + out[0] * n, c[1] + out[1] * n)
        options = []  # (anchor, rotation, stub length)
        if out == ext:
            if stub_direct:
                options.append((stub(STUB), 0, STUB))
            options += [(c, 0, 0), (stub(3), 0, 3), (stub(6), 0, 6)]
        elif out[1] == 0:
            options.append((stub(STUB), 0, STUB))     # short wire, then the symbol upright
        options.append((c, rot_toward[out], 0))       # the symbol turned to point away from the pin
        for at, rot, n in options:
            if n and not self._free_path(nid, c, out, n):
                continue
            if self._power_body_free(nid, info, at, rot) and \
                    not (self._power_text_cells(net, info, at, rot, ext) & self.power_texts):
                break
        else:
            at, rot, n = options[-1]
        stub = n > 0
        if stub:
            self.add_stub(nid, c, at)
        self.grid.add_terminal(nid, at, None)
        self.add_point(nid, at)
        cells_ = self._power_body(info, at, rot)
        for cell in cells_:
            if cell != at:
                self.grid.blocked.add(cell)
        T = Transform(at[0] * GRID, at[1] * GRID, rot)
        corners = [T.point(a, b) for a in (box[0], box[2]) for b in (box[1], box[3])]
        xs, ys = [p[0] for p in corners], [p[1] for p in corners]
        if rot % 180 == 0:
            vy = (min(ys) - 1.0) if (ext == (0, -1)) == (rot == 0) else (max(ys) + 2.0)
            vx = at[0] * GRID
        else:
            vy = at[1] * GRID - 1.0
            vx = (max(xs) + 1.0 + text_width(net, FIELD_SIZE) / 2) if min(xs) >= at[0] * GRID - 0.1 else \
                (min(xs) - 1.0 - text_width(net, FIELD_SIZE) / 2)
        self.block_text(vx - text_width(net, FIELD_SIZE) / 2, vy, net, FIELD_SIZE, hard=False)
        self.power_texts |= self._power_text_cells(net, info, at, rot, ext)
        self.power_syms.append((lib_id, net, at[0] * GRID, at[1] * GRID, rot, key, (vx, vy)))

    def _power_text_cells(self, net, info, at, rot, ext):
        box = info.body_bbox(1)
        T = Transform(at[0] * GRID, at[1] * GRID, rot)
        corners = [T.point(a, b) for a in (box[0], box[2]) for b in (box[1], box[3])]
        xs, ys = [p[0] for p in corners], [p[1] for p in corners]
        w = text_width(net, FIELD_SIZE)
        if rot % 180 == 0:
            vy = (min(ys) - 1.0) if (ext == (0, -1)) == (rot == 0) else (max(ys) + 2.0)
            x1 = at[0] * GRID - w / 2
        else:
            vy = at[1] * GRID - 1.0
            x1 = max(xs) + 1.0 if min(xs) >= at[0] * GRID - 0.1 else min(xs) - 1.0 - w
        return {(x, y) for x in range(int(x1 / GRID), int((x1 + w) / GRID) + 1)
                for y in range(int((vy - 1.3) / GRID), int(vy / GRID) + 1)}

    def _power_body(self, info, at, rot):
        box = info.body_bbox(1)
        T = Transform(at[0] * GRID, at[1] * GRID, rot)
        corners = [T.point(a, b) for a in (box[0], box[2]) for b in (box[1], box[3])]
        xs, ys = [p[0] for p in corners], [p[1] for p in corners]
        x1, y1 = int(round(min(xs) / GRID - 0.3)), int(round(min(ys) / GRID - 0.3))
        x2, y2 = int(round(max(xs) / GRID + 0.3)), int(round(max(ys) / GRID + 0.3))
        return [(x, y) for x in range(x1, x2 + 1) for y in range(y1, y2 + 1)]

    def _power_body_free(self, nid, info, at, rot):
        for cell in self._power_body(info, at, rot):
            if cell == at:
                continue
            if cell in self.grid.blocked or self.grid.others(cell, nid) or cell in self.exits:
                return False
        return True

    def place_flags(self):
        """`flags: [{net: RAW5, at: [x, y]}]`: the net's power symbol at `at`, a PWR_FLAG 4 cells right."""
        for i, f in enumerate(self.module.flags):
            net = f['net']
            x, y = self.at_mm(f['at'], 'flag ' + net)
            c = (cells(x), cells(y))
            fc = (c[0] + 8, c[1])
            nid = self.net_id(net)
            self.lib['power:PWR_FLAG'] = self.board.libs.symbol('power:PWR_FLAG')
            if nid.startswith('P:') and net not in self.wired:
                _, info = self.power_symbol(net)
                lx1, ly1, lx2, ly2 = info.body_bbox(1)
                ext = (0, 1) if abs(ly1) > abs(ly2) else (0, -1)
                self.place_power(nid, net, c, (-ext[0], -ext[1]), ('flag', net))
                self.add_stub(nid, c, fc)
                self.add_point(nid, fc)
                self.grid.mark(fc, nid, R.N)
            else:
                fc = c  # a wired net: the flag is just one more point the router joins
                self.add_terminal(nid, c, None)
            self.grid.block_rect(fc[0] - 1, fc[1] - 5, fc[0] + 1, fc[1] - 1)
            self.block_text(fc[0] * GRID - 5, fc[1] * GRID - 4.5, 'PWR_FLAG', FIELD_SIZE)
            self.flag_syms.append((fc[0] * GRID, fc[1] * GRID, ('flag', net)))

    def place_ports(self):
        self.auto = []  # (nid, kind) needing an auto-placed label
        for name, port in self.module.ports.items():
            nid = self.net_id(name)
            if port.at is None:
                self.auto.append(nid)
                continue
            x, y = self.at_mm(port.at, 'port ' + name)
            side = port.side or ('right' if port.shape == 'output' else 'left')
            angle, out = {'left': (180, (1, 0)), 'right': (0, (-1, 0)), 'top': (90, (0, 1)),
                          'bottom': (270, (0, -1))}[side]
            c = (cells(x), cells(y))
            ex = (c[0] + out[0], c[1] + out[1])
            if ex in self.grid.blocked:
                self.warnings.append(f'{self.where}: port {name} at {port.at} points into a part or text; '
                                     f'wires cannot leave it')
            self.add_terminal(nid, c, out)
            self.items.append(W.label('hierarchical_label', name, x, y, angle, (self.module.file, 'port', name),
                                      shape=port.shape, size=LABEL_SIZE))
            self.block_label(x, y, angle, name)
        for g in sorted(self.board.globals):
            nid = 'G:' + g
            if nid in self.terminals or any(n == nid for n in self.terminals):
                pass
        # global nets used in this module get one global label each
        self.globals_used = set()

    def block_label(self, x, y, angle, name):
        L = text_width(name, LABEL_SIZE) + 2.6
        d = {0: (1, 0), 180: (-1, 0), 90: (0, -1), 270: (0, 1)}[angle]
        x2, y2 = x + d[0] * L, y + d[1] * L
        cx1, cy1 = int(min(x, x2) / GRID), int(min(y, y2) / GRID)
        cx2, cy2 = int(-(-max(x, x2) // GRID)), int(-(-max(y, y2) // GRID))
        if d[1] == 0:
            cy1, cy2 = cells(y) - 1, cells(y) + 1
            cx1, cx2 = (cx1 + 1, cx2) if d[0] > 0 else (cx1, cx2 - 1)
        else:
            cx1, cx2 = cells(x) - 1, cells(x) + 1
            cy1, cy2 = (cy1 + 1, cy2) if d[1] > 0 else (cy1, cy2 - 1)
        self.grid.block_rect(cx1, cy1, cx2, cy2)

    def auto_labels(self):
        """Ports without a position and global nets: one label on a stub off the first terminal."""
        for net in sorted(self.wired):
            terms = self.terminals.get('P:' + net)
            if terms:
                # put the one power symbol where it reads naturally: on a pin facing the way the symbol
                # points (rails up, ground down), else on a sideways pin
                _, info = self.power_symbol(net)
                lx1, ly1, lx2, ly2 = info.body_bbox(1)
                ext = (0, 1) if abs(ly1) > abs(ly2) else (0, -1)
                cands = [t for t in terms if t[1]] or [(terms[0][0], ext)]
                best = sorted(cands, key=lambda t: (t[1] != ext, t[1][1] != 0, t[0][1] * ext[1]))
                cell, out = best[0]
                self.wired_at['P:' + net] = cell
                self.place_power('P:' + net, net, cell, (-out[0], -out[1]), ('wired', net), stub_direct=True)
        todo = list(self.auto) + sorted(n for n in self.terminals if n.startswith('G:'))
        for nid in todo:
            terms = self.terminals.get(nid)
            name = self.display[nid]
            if not terms:
                self.warnings.append(f'{self.where}: port {name} is not connected to anything on this sheet')
                continue
            want = (1, 0) if self.shape.get(nid) == 'output' else (-1, 0)
            cell, out = sorted(terms, key=lambda t: (t[1] is None, t[1] != want, t[1] is None or t[1][1] != 0))[0]
            if out is None:
                out = want
            end = self._free_stub(nid, cell, out)
            if end != cell:
                self.add_stub(nid, cell, end)
            angle = outward_angle(out)
            kind = self.label_kind[nid]
            self.items.append(W.label(kind, name, end[0] * GRID, end[1] * GRID, angle,
                                      (self.module.file, 'auto', nid), shape=self.shape.get(nid, 'passive'),
                                      size=LABEL_SIZE))
            self.grid.mark(end, nid, R.N)
            self.add_point(nid, end)
            self.block_label(end[0] * GRID, end[1] * GRID, angle, name)

    def _free_path(self, nid, cell, out, n):
        for i in range(1, n + 1):
            c = (cell[0] + out[0] * i, cell[1] + out[1] * i)
            if c in self.grid.blocked or self.grid.others(c, nid):
                return False
        return True

    def _free_stub(self, nid, cell, out):
        for n in (STUB, STUB + 2, STUB + 4, 1):
            if self._free_path(nid, cell, out, n):
                return (cell[0] + out[0] * n, cell[1] + out[1] * n)
        self.warnings.append(f'{self.where}: no free room for a label stub at grid {list(cell)}; label put on '
                             f'the pin itself (move parts apart)')
        return cell

    def place_sheets(self):
        self.sheet_nodes = []
        for sr in self.module.children:
            if sr.at is None:
                raise SourceError(f'{sr.where}: sheet "{sr.name}" has no "at" position')
            x, y = self.at_mm(sr.at, 'sheet ' + sr.name)
            ports = list(sr.module.ports.values())
            left = [p for p in ports if (p.side or ('right' if p.shape == 'output' else 'left')) == 'left']
            right = [p for p in ports if p not in left]
            rows = max(len(left), len(right), 1)
            longest = max([text_width(p.name, 1.27) for p in ports] + [0])
            if sr.size:
                w, h = sr.size[0] * GRID, sr.size[1] * GRID
            else:
                w = max(30 * GRID, (2 * longest + 8) // 2.54 * 2.54, (text_width(sr.name, 1.524) + 4) // 2.54 * 2.54)
                h = (rows + 1) * 2 * GRID
            cx1, cy1 = cells(x), cells(y)
            cx2, cy2 = cx1 + int(round(w / GRID)), cy1 + int(round(h / GRID))
            self.grid.soft_rect(cx1 - 3, cy1 - 2, cx2 + 3, cy2 + 2, R.RING)
            self.grid.block_rect(cx1, cy1 - 2, cx2, cy2 + 2)
            pins = []
            for side, plist in (('left', left), ('right', right)):
                for i, p in enumerate(plist):
                    py = cy1 + 2 * (i + 1)
                    px = cx1 if side == 'left' else cx2
                    outer = sr.ports.get(p.name, p.name)
                    nid = self.net_id(outer)
                    out = (-1, 0) if side == 'left' else (1, 0)
                    self.exits.add((px + out[0], py + out[1]))
                    if nid.startswith('P:') and outer not in self.wired:
                        self.place_power(nid, outer, (px, py), (-out[0], -out[1]), ('sheet', sr.name, p.name))
                    else:
                        self.add_terminal(nid, (px, py), out)
                    pins.append((p.name, p.shape, px * GRID, py * GRID, 180 if side == 'left' else 0))
            self.sheet_nodes.append((sr, x, y, w, h, pins))
            if sr.note:
                self.text_block(str(sr.note), x, y + h + 3.0, 1.27, ('sheetnote', sr.name))

    def text_block(self, s, x, y, size, key, bold=False):
        lines = str(s).rstrip('\n').split('\n')
        self.items.append(W.text(str(s).rstrip('\n'), x, y, (self.module.file,) + tuple(key), size=size, bold=bold))
        w = max(text_width(l, size) for l in lines)
        h = len(lines) * size * 1.6
        self.grid.block_rect(int(x / GRID), int(y / GRID), int((x + w) / GRID) + 1, int((y + h) / GRID) + 1)
        return h

    def place_texts(self):
        m = self.module
        for i, f in enumerate(m.frames):
            x1, y1 = self.at_mm(f['from'], 'frame')
            x2, y2 = self.at_mm(f['to'], 'frame')
            self.items.append(W.rectangle(x1, y1, x2, y2, (m.file, 'frame', i)))
            ty = y1 + 1.5
            if f.get('title'):
                self.text_block(f['title'], x1 + 1.5, ty, 2.0, ('frametitle', i), bold=True)
                ty += 3.4
            if f.get('note'):
                self.text_block(f['note'], x1 + 1.5, ty, 1.27, ('framenote', i))
        for i, n in enumerate(m.notes):
            x, y = self.at_mm(n['at'], 'note')
            self.text_block(n['text'], x, y, float(n.get('size', 1.27)), ('note', i), bold=bool(n.get('bold')))
        if m.note:
            self.text_block(m.note, (MARGIN + 2) * GRID, (MARGIN + 2) * GRID, 1.5, ('modnote',))

    # --- routing -------------------------------------------------------------------------------
    def route_all(self):
        nets = [n for n, t in self.terminals.items() if not n.startswith('P:') or n[2:] in self.wired]

        def span(n):
            pts = [c for c, _ in self.terminals[n]]
            return (max(p[0] for p in pts) - min(p[0] for p in pts)) + (max(p[1] for p in pts) - min(p[1] for p in pts))

        self.fallback = []
        for nid in sorted(nets, key=lambda n: (span(n), n)):
            terms = self.terminals[nid]
            name = self.display.get(nid, nid)
            if len(terms) + len(_islands(self.segments.get(nid, []))) < 2:
                if not self.trees.get(nid) and self.label_kind.get(nid) == 'label':
                    self.warnings.append(f'{self.where}: net {name} has only one connection on this sheet')
                continue
            if name in self.module.labels or not self.route_net(nid):
                self.fallback.append(nid)
        for nid in self.fallback:
            self.label_net(nid)
        show = self.module.data.get('show_names') or []
        for nid in sorted(self.routed):
            name = self.display.get(nid)
            if nid.startswith('L:') and name and (show == 'all' or name in show):
                self.name_on_wire(nid, name)

    def name_on_wire(self, nid, name):
        """Put a local label carrying the net name on the longest free horizontal stretch of its wire."""
        need = int(text_width(name, LABEL_SIZE) / GRID) + 2
        segs = sorted(((a, b) for a, b in self.segments.get(nid, []) if a[1] == b[1] and a != b),
                      key=lambda ab: -abs(ab[1][0] - ab[0][0]))
        for a, b in segs:
            x0, x1 = sorted((a[0], b[0]))
            for start in range(x0 + 1, x1 - need + 1):
                text = [(x, a[1] - dy) for x in range(start, start + need) for dy in (1, 2)]
                if all(c not in self.grid.blocked and not self.grid.others(c, nid) for c in text) and \
                        not any(self.grid.occ.get(c, {}).get(nid, 0) for c in text):
                    self.items.append(W.label('label', name, start * GRID, a[1] * GRID, 0,
                                              (self.module.file, 'name', nid), size=LABEL_SIZE))
                    for c in text:
                        self.grid.blocked.add(c)
                    return

    def route_net(self, nid):
        terms = list(self.terminals[nid])
        snapshot = {c: dict(v) for c, v in self.grid.occ.items() if nid in v}
        segs_before = list(self.segments.get(nid, []))
        # pieces already drawn (stubs to labels, power symbols, flags) are separate islands until joined
        islands = _islands(self.segments.get(nid, []))
        for cell, _ in terms:
            if not any(cell in isl for isl in islands):
                islands.append({cell})
        tree = set(islands.pop(0))
        while islands:
            def gap(isl):
                return min(abs(a[0] - b[0]) + abs(a[1] - b[1]) for a in isl for b in tree)
            islands.sort(key=gap)
            isl = islands.pop(0)
            dist = gap(isl)
            start = next(iter(isl)) if len(isl) == 1 else frozenset(isl)
            cells_ = list(isl) + list(tree)
            pad = 12
            limit = (min(c[0] for c in cells_) - pad, min(c[1] for c in cells_) - pad,
                     max(c[0] for c in cells_) + pad, max(c[1] for c in cells_) + pad)
            path = R.route(self.grid, nid, start, tree, limit) or R.route(self.grid, nid, start, tree)
            if path is None or len(path) - 1 > max(3 * dist, dist + 40):
                self._ripup(nid, snapshot, segs_before)
                why = 'no path' if path is None else f'path {len(path) - 1} cells for a gap of {dist}'
                self.fail_reason[nid] = f'{why} to grid {sorted(isl)[0]}'
                return False
            self.grid.add_path(nid, path)
            tree.update(path)
            tree.update(isl)
            self.segments.setdefault(nid, []).extend(R.simplify(path))
        self.trees[nid] = tree
        self.routed.add(nid)
        return True

    def _ripup(self, nid, snapshot, segs_before):
        for c in list(self.grid.occ):
            v = self.grid.occ[c]
            if nid in v:
                if c in snapshot:
                    v[nid] = snapshot[c][nid]
                else:
                    del v[nid]
        self.segments[nid] = segs_before

    def label_net(self, nid):
        if nid.startswith('P:'):
            _, info = self.power_symbol(nid[2:])
            lx1, ly1, lx2, ly2 = info.body_bbox(1)
            ext = (0, 1) if abs(ly1) > abs(ly2) else (0, -1)
            for i, (cell, out) in enumerate(self.terminals[nid]):
                if cell == self.wired_at.get(nid):
                    continue
                out = out or ext
                self.place_power(nid, nid[2:], cell, (-out[0], -out[1]), ('fbpower', i))
            self.warnings.append(f'{self.where}: power net {nid[2:]} could not be wired; power symbols used')
            return
        name = self.display.get(nid, nid[2:])
        kind = self.label_kind.get(nid, 'label')
        for i, (cell, out) in enumerate(self.terminals[nid]):
            if cell in self.trees.get(nid, set()) and self._has_label(nid, cell):
                continue
            end = self._free_stub(nid, cell, out) if out else cell
            if end != cell:
                self.add_stub(nid, cell, end)
            self.add_point(nid, end)
            angle = outward_angle(out) if out else 0
            self.items.append(W.label(kind, name, end[0] * GRID, end[1] * GRID, angle,
                                      (self.module.file, 'fb', nid, i), shape=self.shape.get(nid, 'passive'),
                                      size=LABEL_SIZE))
        reason = self.fail_reason.get(nid, 'listed under labels:' if name in self.module.labels else '')
        if name not in self.module.labels:
            self.warnings.append(f'{self.where}: net {name} drawn with labels (not wired): {reason}')

    def _has_label(self, nid, cell):
        return False

    def check_shorts(self):
        """Fail if any drawn connection point of one net touches another net's wire or point."""
        runs = {}    # cell -> {net: set('H'/'V')}
        pts = {}     # cell -> set(net)
        for nid, segs in self.segments.items():
            for a, b in segs:
                o = 'H' if a[1] == b[1] else 'V'
                for c in _cells_on(a, b):
                    runs.setdefault(c, {}).setdefault(nid, set()).add(o)
                for c in (a, b):
                    pts.setdefault(c, set()).add(nid)
        for nid, ps in self.points.items():
            for c in ps:
                pts.setdefault(c, set()).add(nid)
        bad = set()
        for c, nets in pts.items():
            touching = set(nets) | set(runs.get(c, {}))
            if len(touching) > 1:
                bad.add((c, tuple(sorted(touching))))
        for c, nets in runs.items():
            if len(nets) > 1:
                for o in ('H', 'V'):
                    same = [n for n, os_ in nets.items() if o in os_]
                    if len(same) > 1:
                        bad.add((c, tuple(sorted(same))))
        for nid in self.routed:
            pieces = _islands(self.segments.get(nid, []))
            loose = [c for c, _ in self.terminals.get(nid, []) if not any(c in p for p in pieces)]
            if len(pieces) + len(loose) > 1 and self.segments.get(nid):
                raise SourceError(f'{self.where}: internal error: net {self.display.get(nid, nid)} was drawn in '
                                  f'{len(pieces) + len(loose)} unconnected pieces')
        if bad:
            lines = [f'  at ({c[0] * GRID:.2f}, {c[1] * GRID:.2f}) mm = grid [{c[0]}, {c[1]}]: '
                     f'{" / ".join(self.display.get(n, n) for n in nets)}' for c, nets in sorted(bad)[:40]]
            raise SourceError(f'{self.where}: {len(bad)} places where different nets would touch. Move the '
                              f'parts apart (a pin, stub or power symbol of one net sits on another):\n' +
                              '\n'.join(lines))

    # --- output --------------------------------------------------------------------------------
    def emit(self):
        m = self.module
        f = m.file
        # wires and junctions
        for nid, segs in self.segments.items():
            degree = {}
            for a, b in segs:
                if a == b:
                    continue
                self.items.append(W.wire(a[0] * GRID, a[1] * GRID, b[0] * GRID, b[1] * GRID, (f, nid, a, b)))
                for e in (a, b):
                    degree[e] = degree.get(e, 0) + 1
            for c, n in self.endpoints.get(nid, {}).items():
                degree[c] = degree.get(c, 0) + n
            for a, b in segs:
                for c in degree:
                    if c != a and c != b and _on_segment(c, a, b):
                        degree[c] += 2
            for c, n in degree.items():
                if n >= 3:
                    self.items.append(W.junction(c[0] * GRID, c[1] * GRID, (f, nid, c)))
        # symbols
        for key, pl in self.first.placed.items():
            T, box, pins = self.symbol_geometry[key]
            spots = self.fields[key]
            fa = 90 if pl.spec.rot % 180 == 90 else 0  # KiCad turns field text with the symbol
            props = [W.prop('Reference', pl.ref, spots[0][0], spots[0][1], fa, justify=_just(spots[0][2])),
                     W.prop('Value', pl.row.value, spots[1][0], spots[1][1], fa, justify=_just(spots[1][2])),
                     W.prop('Footprint', pl.row.footprint, T.x, T.y, 0, hide=True),
                     W.prop('Datasheet', pl.row.datasheet, T.x, T.y, 0, hide=True),
                     W.prop('Description', pl.row.description, T.x, T.y, 0, hide=True)]
            for k, v in sorted(pl.row.extra.items()):
                props.append(W.prop(k, v, T.x, T.y, 0, hide=True))
            instances = []
            for inst in self.insts:
                ipl = inst.placed[key]
                instances.append((inst.path, ipl.ref, ipl.unit))
            pin_numbers = [p.number for p in pl.info.unit_pins(pl.unit)]
            self.items.append(W.symbol_instance(
                pl.info.lib_id, T.x, T.y, pl.spec.rot, pl.spec.mirror, pl.unit, W.uid('symbol', f, key), props,
                pin_numbers, instances, self.board.project, in_bom=pl.row.in_bom, on_board=pl.row.on_board,
                dnp=pl.row.dnp))
        # power symbols and flags
        for lib_id, net, x, y, rot, key, (vx, vy) in self.power_syms:
            su = W.uid('power', f, *key)
            instances = [(inst.path, self.gen.next_ref('#PWR'), 1) for inst in self.insts]
            props = [W.prop('Reference', instances[0][1], x, y, 0, hide=True),
                     W.prop('Value', net, vx, vy, 90 if rot % 180 == 90 else 0),
                     W.prop('Footprint', '', x, y, 0, hide=True),
                     W.prop('Datasheet', '', x, y, 0, hide=True),
                     W.prop('Description', '', x, y, 0, hide=True)]
            self.items.append(W.symbol_instance(lib_id, x, y, rot, None, 1, su, props, ['1'], instances,
                                                self.board.project))
        for x, y, key in self.flag_syms:
            su = W.uid('flag', f, *key)
            instances = [(inst.path, self.gen.next_ref('#FLG'), 1) for inst in self.insts]
            props = [W.prop('Reference', instances[0][1], x, y, 0, hide=True),
                     W.prop('Value', 'PWR_FLAG', x, y - 4.2, 0),
                     W.prop('Footprint', '', x, y, 0, hide=True),
                     W.prop('Datasheet', '', x, y, 0, hide=True),
                     W.prop('Description', '', x, y, 0, hide=True)]
            self.items.append(W.symbol_instance('power:PWR_FLAG', x, y, 0, None, 1, su, props, ['1'], instances,
                                                self.board.project))
        # child sheets
        for sr, x, y, w, h, pins in self.sheet_nodes:
            child_insts = [c for inst in self.insts for c in inst.children if c.sheetref is sr]
            su = W.uid('sheet', f, sr.name)
            self.items.append(W.sheet(x, y, w, h, su, sr.name, sr.module.file, pins,
                                      [(c.parent.path, c.page) for c in child_insts], self.board.project))

    def file_text(self):
        m = self.module
        is_root = self.first.parent is None
        file_uuid = self.design.root_uuid if is_root else W.uid('file', m.file)
        comments = []
        return W.schematic(file_uuid, m.paper, m.title, self.board.rev, comments, list(self.lib.values()),
                           self.items, root=is_root)


def _islands(segs):
    """Connected groups of cells covered by a list of segments."""
    groups = []
    for a, b in segs:
        cells_ = set(_cells_on(a, b))
        touching = [g for g in groups if g & cells_]
        for g in touching:
            cells_ |= g
            groups.remove(g)
        groups.append(cells_)
    return groups


def _cells_on(a, b):
    dx = (b[0] > a[0]) - (b[0] < a[0])
    dy = (b[1] > a[1]) - (b[1] < a[1])
    c = a
    out = [a]
    while c != b:
        c = (c[0] + dx, c[1] + dy)
        out.append(c)
    return out


def _on_segment(c, a, b):
    if a[0] == b[0] == c[0]:
        return min(a[1], b[1]) < c[1] < max(a[1], b[1])
    if a[1] == b[1] == c[1]:
        return min(a[0], b[0]) < c[0] < max(a[0], b[0])
    return False


def _just(j):
    return {'center': None, 'left': 'left', 'right': 'right'}[j]


class Generator:
    def __init__(self, src):
        self.board = Board(src)
        self.design = Design(self.board)
        self.counters = {}

    def next_ref(self, prefix):
        self.counters[prefix] = self.counters.get(prefix, 0) + 1
        return '%s%04d' % (prefix, self.counters[prefix])

    def run(self, force=False):
        outputs = {}
        warnings = []
        drawn = set()
        for inst in self.design.instances:
            m = inst.module
            if m.path in drawn:
                continue
            drawn.add(m.path)
            d = Drawer(self, m, self.design.module_instances[m.path])
            d.draw()
            outputs[m.file] = d.file_text()
            warnings += d.warnings
        files = [f for f in outputs]
        if len(set(files)) != len(files):
            raise SourceError('two modules write the same file name')
        self._guard(outputs, force)
        for name, txt in outputs.items():
            with open(os.path.join(self.board.project_dir, name), 'w', encoding='utf-8') as f:
                f.write(txt)
        manifest = {name: hashlib.sha256(txt.encode('utf-8')).hexdigest() for name, txt in outputs.items()}
        with open(os.path.join(self.board.src_dir, '.generated.json'), 'w') as f:
            json.dump(manifest, f, indent=1, sort_keys=True)
        with open(os.path.join(self.board.src_dir, '.expected.json'), 'w') as f:
            json.dump(self.design.expected(), f, indent=0, sort_keys=True, ensure_ascii=False)
        self._register_libraries()
        stale = sorted(f for f in os.listdir(self.board.project_dir)
                       if f.endswith('.kicad_sch') and f not in outputs)
        return outputs, warnings, stale

    def _register_libraries(self):
        """Make the project's sym-lib-table list the libraries board.yaml uses, so KiCad can edit them."""
        libs = self.board.data.get('libraries') or {}
        if not libs:
            return
        path = os.path.join(self.board.project_dir, 'sym-lib-table')
        text = open(path, encoding='utf-8').read() if os.path.exists(path) else '(sym_lib_table\n  (version 7)\n)\n'
        added = False
        for name, rel in libs.items():
            if f'(name "{name}")' in text:
                continue
            entry = f'  (lib (name "{name}")(type "KiCad")(uri "${{KIPRJMOD}}/{rel}")(options "")(descr ""))\n'
            text = text[:text.rstrip().rfind(')')] + entry + ')\n'
            added = True
        text = re.sub(r'\)\s*\(lib ', ')\n  (lib ', text)
        if added:
            with open(path, 'w', encoding='utf-8') as f:
                f.write(text)

    def _guard(self, outputs, force):
        path = os.path.join(self.board.src_dir, '.generated.json')
        manifest = json.load(open(path)) if os.path.exists(path) else {}
        changed = []
        for name in outputs:
            p = os.path.join(self.board.project_dir, name)
            if not os.path.exists(p):
                continue
            h = hashlib.sha256(open(p, 'rb').read()).hexdigest()
            if manifest.get(name) != h:
                changed.append(name)
        if any(os.path.exists(os.path.join(self.board.project_dir, '~' + n + '.lck')) for n in outputs):
            raise SourceError('KiCad has the schematic open (a .lck file exists); close it first')
        if changed and not force:
            raise SourceError('these files changed since they were last generated (hand edits, or a first '
                              'run over an existing schematic):\n  ' + '\n  '.join(changed) +
                              '\nCopy wanted changes into the source files, then rerun with --force.')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('src')
    ap.add_argument('--force', action='store_true', help='overwrite files changed since the last generation')
    a = ap.parse_args()
    try:
        g = Generator(a.src)
        outputs, warnings, stale = g.run(a.force)
    except SourceError as e:
        print('error:\n' + str(e), file=sys.stderr)
        sys.exit(1)
    print('wrote: ' + ', '.join(sorted(outputs)))
    for w in warnings:
        print('note: ' + w)
    if stale:
        print('not generated (old files? remove with git rm if unused): ' + ', '.join(stale))


if __name__ == '__main__':
    main()
