"""Builders for KiCad 10 schematic s-expressions. Every element gets a deterministic UUID."""
import copy
import uuid as _uuid

from sexp import Sym, dump

S = Sym
FILE_VERSION = '20250114'
NAMESPACE = _uuid.UUID('6f1c9b2e-3a57-4d1e-9b0a-5c2f7e8d4a11')


def uid(*key):
    return str(_uuid.uuid5(NAMESPACE, '/'.join(str(k) for k in key)))


def num(v):
    v = round(float(v), 4)
    return S(('%f' % v).rstrip('0').rstrip('.') if v != int(v) else str(int(v)))


def at(x, y, a=None):
    return [S('at'), num(x), num(y)] + ([num(a)] if a is not None else [])


def font(size=1.27, bold=False):
    f = [S('font'), [S('size'), num(size), num(size)]]
    if bold:
        f.append([S('bold'), S('yes')])
    return f


def effects(size=1.27, justify=None, hide=False, bold=False):
    e = [S('effects'), font(size, bold)]
    if justify:
        e.append([S('justify')] + [S(j) for j in justify.split()])
    if hide:
        e.append([S('hide'), S('yes')])
    return e


def prop(name, value, x, y, a=0, hide=False, size=1.27, justify=None):
    return [S('property'), name, value, at(x, y, a), effects(size, justify, hide)]


def wire(x1, y1, x2, y2, key):
    return [S('wire'), [S('pts'), [S('xy'), num(x1), num(y1)], [S('xy'), num(x2), num(y2)]],
            [S('stroke'), [S('width'), S('0')], [S('type'), S('default')]], [S('uuid'), uid('wire', *key)]]


def junction(x, y, key):
    return [S('junction'), at(x, y), [S('diameter'), S('0')], [S('color'), S('0'), S('0'), S('0'), S('0')],
            [S('uuid'), uid('junction', *key)]]


def no_connect(x, y, key):
    return [S('no_connect'), at(x, y), [S('uuid'), uid('nc', *key)]]


# Label angle: 0 = text to the right of the connection point, 180 = to the left, 90 = up, 270 = down.
_LABEL_JUSTIFY = {0: 'left bottom', 180: 'right bottom', 90: 'left bottom', 270: 'right bottom'}
_HLABEL_JUSTIFY = {0: 'left', 180: 'right', 90: 'left', 270: 'right'}


def label(kind, name, x, y, angle, key, shape='passive', size=1.27):
    if kind == 'label':
        return [S('label'), name, at(x, y, angle), effects(size, _LABEL_JUSTIFY[angle]), [S('uuid'), uid('label', *key)]]
    node = [S(kind), name, [S('shape'), S(shape)], at(x, y, angle), effects(size, _HLABEL_JUSTIFY[angle]),
            [S('uuid'), uid(kind, *key)]]
    if kind == 'global_label':
        node.append(prop('Intersheetrefs', '${INTERSHEET_REFS}', x, y, 0, hide=True))
    return node


def text(s, x, y, key, size=1.27, bold=False, justify='left top'):
    return [S('text'), s, [S('exclude_from_sim'), S('no')], at(x, y, 0), effects(size, justify, bold=bold),
            [S('uuid'), uid('text', *key)]]


def rectangle(x1, y1, x2, y2, key, dashed=True):
    return [S('rectangle'), [S('start'), num(x1), num(y1)], [S('end'), num(x2), num(y2)],
            [S('stroke'), [S('width'), S('0')], [S('type'), S('dash' if dashed else 'default')]],
            [S('fill'), [S('type'), S('none')]], [S('uuid'), uid('rect', *key)]]


def symbol_instance(lib_id, x, y, rot, mirror, unit, symbol_uuid, props, pins, instances, project,
                    in_bom=True, on_board=True, dnp=False):
    """props: list of property nodes. pins: pin numbers. instances: [(path, reference, unit)]."""
    node = [S('symbol'), [S('lib_id'), lib_id], at(x, y, rot)]
    if mirror:
        node.append([S('mirror'), S(mirror)])
    node += [[S('unit'), S(str(unit))], [S('exclude_from_sim'), S('no')],
             [S('in_bom'), S('yes' if in_bom else 'no')], [S('on_board'), S('yes' if on_board else 'no')],
             [S('dnp'), S('yes' if dnp else 'no')], [S('uuid'), symbol_uuid]]
    node += props
    node += [[S('pin'), p, [S('uuid'), uid('pin', symbol_uuid, p)]] for p in pins]
    paths = [[S('path'), path, [S('reference'), ref], [S('unit'), S(str(u))]] for path, ref, u in instances]
    node.append([S('instances'), [S('project'), project] + paths])
    return node


def sheet(x, y, w, h, sheet_uuid, name, file, pins, instances, project):
    """pins: [(name, shape, x, y, angle)]. instances: [(parent_path, page)]."""
    node = [S('sheet'), at(x, y), [S('size'), num(w), num(h)],
            [S('exclude_from_sim'), S('no')], [S('in_bom'), S('yes')], [S('on_board'), S('yes')], [S('dnp'), S('no')],
            [S('fields_autoplaced'), S('yes')],
            [S('stroke'), [S('width'), num(0.1524)], [S('type'), S('solid')]],
            [S('fill'), [S('color'), S('0'), S('0'), S('0'), S('0.0000')]],
            [S('uuid'), sheet_uuid],
            prop('Sheetname', name, x, y - 0.7, 0, size=1.524, justify='left bottom'),
            prop('Sheetfile', file, x, y + h + 0.6, 0, size=1.27, justify='left top')]
    for pname, shape, px, py, pa in pins:
        node.append([S('pin'), pname, S(shape), at(px, py, pa), [S('uuid'), uid('sheetpin', sheet_uuid, pname)],
                     effects(1.27, 'left' if pa == 180 else 'right')])
    node.append([S('instances'), [S('project'), project] +
                 [[S('path'), p, [S('page'), str(pg)]] for p, pg in instances]])
    return node


def schematic(file_uuid, paper, title, rev, comments, lib_symbols, items, root=False):
    tb = [S('title_block'), [S('title'), title]]
    if rev:
        tb.append([S('rev'), rev])
    for i, c in enumerate(comments, 1):
        tb.append([S('comment'), S(str(i)), c])
    node = [S('kicad_sch'), [S('version'), S(FILE_VERSION)], [S('generator'), 'eeschema'],
            [S('generator_version'), '10.0'], [S('uuid'), file_uuid], [S('paper'), paper], tb,
            [S('lib_symbols')] + [copy.deepcopy(s) for s in lib_symbols]]
    node += items
    if root:
        node.append([S('sheet_instances'), [S('path'), '/', [S('page'), '1']]])
    node.append([S('embedded_fonts'), S('no')])
    return dump(node) + '\n'
