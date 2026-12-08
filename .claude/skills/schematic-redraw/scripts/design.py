"""Expand the source into sheet instances, resolve every part to symbol/unit/pins, and compute the
netlist the source describes (used by verify.py)."""
import os

from model import Problems, SourceError, split_ref
from schwriter import uid


class Placed:
    """A part spec resolved for one instance."""

    def __init__(self, spec, ref, unit, row, info):
        self.spec, self.ref, self.unit, self.row, self.info = spec, ref, unit, row, info
        self.pin_nets = {}  # pin number -> local net name


class Instance:
    def __init__(self, module, path, name, parent, sheetref, page):
        self.module, self.path, self.name, self.parent, self.sheetref, self.page = (
            module, path, name, parent, sheetref, page)
        self.placed = {}      # part key -> Placed
        self.children = []


def resolve_pin(info, unit, key):
    """Pin number for `key` (a pin number, a unique pin name, or a unit-A pin number mapped by position)."""
    key = str(key)
    pins = [p for p in info.unit_pins(unit)]
    for p in pins:
        if p.number == key:
            return p.number
    named = [p for p in pins if p.name == key and p.name not in ('', '~')]
    if len(named) == 1:
        return named[0].number
    if len(named) > 1:
        # stacked pins sharing a name (e.g. several GND): all at one point, take the visible one
        visible = [p for p in named if not p.hidden]
        if len(visible) == 1:
            return visible[0].number
        raise KeyError(f'pin name "{key}" is not unique on {info.lib_id}; use the pin number')
    for p in info.pins:
        if p.number == key:
            for q in pins:
                if (q.x, q.y) == (p.x, p.y):
                    return q.number
    names = ', '.join(f'{p.number}={p.name or "~"}' for p in pins)
    raise KeyError(f'{info.lib_id} unit {unit} has no pin "{key}" (pins: {names})')


class Design:
    def __init__(self, board):
        self.board = board
        self.problems = Problems()
        self.root_uuid = uid('root', board.project)
        self.instances = []
        self.page = 0
        self.root = self._expand(board.root, '/' + self.root_uuid, board.project, None, None, {})
        self.problems.raise_if_any()
        self._check_shared()
        self._check_units()
        self.problems.raise_if_any()

    # --- expansion -----------------------------------------------------------------------------
    def _expand(self, module, path, name, parent, sheetref, refmap):
        self.page += 1
        inst = Instance(module, path, name, parent, sheetref, self.page)
        self.instances.append(inst)
        for key, spec in module.parts.items():
            full = refmap.get(key, key)
            ref, unit = split_ref(full)
            if spec.unit:
                unit = int(spec.unit) if str(spec.unit).isdigit() else ord(str(spec.unit)) - 64
            row = self.board.parts.get(ref)
            if row is None:
                self.problems.add(spec.where, f'{full}: reference {ref} is not in parts.csv')
                continue
            if not row.symbol:
                self.problems.add(spec.where, f'{ref}: parts.csv has no Symbol for it')
                continue
            try:
                info = self.board.libs.symbol_info(row.symbol)
            except KeyError as e:
                self.problems.add(spec.where, f'{ref}: {e}')
                continue
            if unit is None:
                if len(info.units) > 1:
                    self.problems.add(spec.where, f'{ref}: {row.symbol} has {len(info.units)} units; '
                                      f'name the unit, e.g. {ref}A')
                    continue
                unit = 1
            if unit not in info.units:
                self.problems.add(spec.where, f'{full}: {row.symbol} has no unit {chr(64 + unit)}')
                continue
            pl = Placed(spec, ref, unit, row, info)
            raw = spec.pins_raw
            if isinstance(raw, list):
                nums = sorted((p.number for p in info.unit_pins(unit)), key=lambda n: (len(n), n))
                if len(raw) > len(nums):
                    self.problems.add(spec.where, f'{ref}: {len(raw)} nets listed but the symbol unit has '
                                      f'{len(nums)} pins')
                    continue
                raw = {nums[i]: n for i, n in enumerate(raw) if n not in (None, '', '~')}
            for k, net in (raw or {}).items():
                if net in (None, '', '~'):
                    continue
                if isinstance(net, bool):
                    self.problems.add(spec.where, f'{ref} pin {k}: a net named yes/no/on/off must be quoted')
                    continue
                try:
                    num = resolve_pin(info, unit, k)
                except KeyError as e:
                    self.problems.add(spec.where, f'{ref}: {e}')
                    continue
                if num in pl.pin_nets and pl.pin_nets[num] != str(net):
                    self.problems.add(spec.where, f'{ref} pin {num} given two nets')
                pl.pin_nets[num] = str(net)
            self._stack_hidden(pl)
            inst.placed[key] = pl
        for sr in module.children:
            sheet_uuid = uid('sheet', module.file, sr.name)
            child = self._expand(sr.module, path + '/' + sheet_uuid, sr.name, inst, sr, sr.refs)
            inst.children.append(child)
            for port in sr.module.ports:
                pass
            for p in sr.ports:
                if p not in sr.module.ports:
                    self.problems.add(sr.where, f'sheet "{sr.name}": {os.path.basename(sr.module.path)} '
                                      f'has no port {p}')
        return inst

    def _stack_hidden(self, pl):
        """Hidden pins stacked under a visible pin share its net (KiCad connects them)."""
        pins = pl.info.unit_pins(pl.unit)
        for p in pins:
            if p.hidden and p.type != 'no_connect':
                for q in pins:
                    if not q.hidden and (q.x, q.y) == (p.x, p.y) and q.number in pl.pin_nets:
                        have = pl.pin_nets.get(p.number)
                        if have and have != pl.pin_nets[q.number]:
                            self.problems.add(pl.spec.where, f'{pl.ref} pins {p.number} and {q.number} are '
                                              f'stacked, so they cannot be on different nets')
                        pl.pin_nets[p.number] = pl.pin_nets[q.number]

    def _check_shared(self):
        """Instances of one module share one drawing: parts must be identical except ref and unit."""
        by_module = {}
        for inst in self.instances:
            by_module.setdefault(inst.module.path, []).append(inst)
        self.module_instances = by_module
        for path, insts in by_module.items():
            if len(insts) < 2:
                continue
            first = insts[0]
            for key, pl in first.placed.items():
                for other in insts[1:]:
                    o = other.placed.get(key)
                    if o is None:
                        continue
                    if o.row.identity() != pl.row.identity():
                        diff = [n for n, a, b in zip(
                            ['symbol', 'value', 'footprint', 'datasheet', 'description', 'DNP', 'in BOM',
                             'on board', 'fields'], pl.row.identity(), o.row.identity()) if a != b]
                        self.problems.add(pl.spec.where, f'{key}: {pl.ref} and {o.ref} share one drawing but '
                                          f'differ in {", ".join(diff)}. Make them identical in parts.csv '
                                          f'or draw separate modules.')
                    a = sorted((self._pin_pos(pl, n), net) for n, net in pl.pin_nets.items())
                    b = sorted((self._pin_pos(o, n), net) for n, net in o.pin_nets.items())
                    if a != b:
                        self.problems.add(pl.spec.where, f'{key}: units {pl.ref}{chr(64 + pl.unit)} and '
                                          f'{o.ref}{chr(64 + o.unit)} are not drawn alike, so one drawing '
                                          f'cannot serve both')
            refs = {}
            for inst in insts:
                for key, pl in inst.placed.items():
                    k = (pl.ref, pl.unit)
                    if k in refs:
                        self.problems.add(pl.spec.where, f'{key}: {pl.ref}{chr(64 + pl.unit)} is used twice '
                                          f'(give every instance its own refs in the sheet entry)')
                    refs[k] = key

    def _pin_pos(self, pl, num):
        for p in pl.info.unit_pins(pl.unit):
            if p.number == num:
                return (p.x, p.y)
        return None

    def _check_units(self):
        """Every ref used exactly once per unit; every unit of a multi-unit part placed."""
        used = {}
        for inst in self.instances:
            for key, pl in inst.placed.items():
                k = (pl.ref, pl.unit)
                if k in used:
                    self.problems.add(pl.spec.where, f'{pl.ref}{chr(64 + pl.unit) if len(pl.info.units) > 1 else ""}'
                                      f' placed twice (also at {used[k].spec.where})')
                used[k] = pl
        refs = {}
        for (ref, unit), pl in used.items():
            refs.setdefault(ref, (pl, set()))[1].add(unit)
        for ref, (pl, units) in refs.items():
            missing = [u for u in pl.info.units if u not in units]
            if missing:
                self.problems.add(pl.spec.where, f'{ref}: unit(s) {", ".join(chr(64 + u) for u in missing)} '
                                  f'not placed anywhere')
        for ref, row in self.board.parts.items():
            if ref not in refs:
                self.problems.add(f'parts.csv:{row.line}', f'{ref} is not placed in any module')

    # --- connectivity --------------------------------------------------------------------------
    def net_key(self, inst, net):
        if net in self.board.power or net in self.board.globals:
            return ('G', net)
        return ('L', inst.path, net)

    def expected(self):
        """{'nets': [[ref:pin, ...]], 'parts': {ref: fields}} for verify.py."""
        parent = {}

        def find(k):
            while parent.get(k, k) != k:
                parent[k] = parent.get(parent[k], parent[k])
                k = parent[k]
            return k

        def union(a, b):
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[ra] = rb

        nodes = {}
        for inst in self.instances:
            for pl in inst.placed.values():
                for num, net in pl.pin_nets.items():
                    nodes[(pl.ref, num)] = self.net_key(inst, net)
            if inst.parent is not None:
                for port in inst.module.ports:
                    outer = inst.sheetref.ports.get(port, port)
                    union(self.net_key(inst, port), self.net_key(inst.parent, outer))
        groups = {}
        for node, k in nodes.items():
            groups.setdefault(find(k), []).append(f'{node[0]}:{node[1]}')
        nets = sorted(sorted(g) for g in groups.values() if len(g) > 1)
        parts = {}
        for ref, row in self.board.parts.items():
            parts[ref] = {'value': row.value, 'footprint': row.footprint, 'dnp': row.dnp,
                          'in_bom': row.in_bom, 'on_board': row.on_board,
                          'fields': {k: v for k, v in sorted(row.extra.items())},
                          'datasheet': row.datasheet, 'description': row.description}
        return {'nets': nets, 'parts': parts}
