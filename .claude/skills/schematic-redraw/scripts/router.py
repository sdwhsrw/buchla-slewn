"""Orthogonal wire router on the 1.27 mm schematic grid.

Hard rules (each would merge two nets in KiCad, so they are never broken):
  * a wire never runs along another net's wire,
  * a wire never touches another net's node (pin end, label point, wire end or corner),
  * a wire only crosses another net's wire straight through, never turning on the crossing.
"""
import heapq

DIRS = [(1, 0), (-1, 0), (0, 1), (0, -1)]
H, V, N = 1, 2, 4  # occupancy flags: horizontal run, vertical run, node

STEP, BEND, CROSS, NEAR, SOFT, RING = 1.0, 4.0, 6.0, 1.5, 8.0, 1.5


class Grid:
    def __init__(self, width, height):
        self.w, self.h = width, height
        self.blocked = set()     # cells nothing may enter
        self.soft = {}           # cell -> extra cost (text, near bodies)
        self.occ = {}            # cell -> {net: flags}
        self.term_dir = {}       # (net, cell) -> outward direction a wire must take from a terminal

    def inside(self, c):
        return 0 <= c[0] <= self.w and 0 <= c[1] <= self.h

    def block_rect(self, x1, y1, x2, y2):
        for x in range(min(x1, x2), max(x1, x2) + 1):
            for y in range(min(y1, y2), max(y1, y2) + 1):
                self.blocked.add((x, y))

    def soft_rect(self, x1, y1, x2, y2, cost=SOFT):
        for x in range(min(x1, x2), max(x1, x2) + 1):
            for y in range(min(y1, y2), max(y1, y2) + 1):
                self.soft[(x, y)] = max(self.soft.get((x, y), 0), cost)

    def mark(self, cell, net, flag):
        d = self.occ.setdefault(cell, {})
        d[net] = d.get(net, 0) | flag

    def add_terminal(self, net, cell, outward):
        self.blocked.discard(cell)
        self.mark(cell, net, N)
        if outward:
            self.term_dir[(net, cell)] = outward

    def others(self, cell, net):
        flags = 0
        for n, f in self.occ.get(cell, {}).items():
            if n != net:
                flags |= f
        return flags

    def near_other(self, cell, net):
        x, y = cell
        for dx, dy in DIRS:
            if self.others((x + dx, y + dy), net) & (H | V):
                return True
        return False

    def add_path(self, net, path):
        """Mark a routed cell path (list of cells) as wires of `net`."""
        for i, c in enumerate(path):
            if i == 0 or i == len(path) - 1:
                self.mark(c, net, N)
            prev = path[i - 1] if i else None
            nxt = path[i + 1] if i + 1 < len(path) else None
            dirs = set()
            for o in (prev, nxt):
                if o is not None:
                    dirs.add(H if o[1] == c[1] else V)
            for f in dirs:
                self.mark(c, net, f)
            if len(dirs) == 2:
                self.mark(c, net, N)  # corner


def route(grid, net, start, targets, limit=None):
    """A* from `start` (a cell, or a set of already-connected cells) to any cell in `targets`.
    Returns the cell path or None."""
    starts = set(start) if isinstance(start, (set, frozenset)) else {start}
    if starts & targets:
        return [next(iter(starts & targets))]
    tx = [t[0] for t in targets]
    ty = [t[1] for t in targets]
    bx1, bx2, by1, by2 = min(tx), max(tx), min(ty), max(ty)

    def h(c):
        dx = 0 if bx1 <= c[0] <= bx2 else min(abs(c[0] - bx1), abs(c[0] - bx2))
        dy = 0 if by1 <= c[1] <= by2 else min(abs(c[1] - by1), abs(c[1] - by2))
        return (dx + dy) * STEP

    if limit:
        lx1, ly1, lx2, ly2 = limit
    first = grid.term_dir.get((net, start)) if len(starts) == 1 else None
    heap = [(h(c), 0.0, c, None) for c in starts]
    heapq.heapify(heap)
    best = {(c, None): 0.0 for c in starts}
    parent = {}
    while heap:
        f, g, c, d = heapq.heappop(heap)
        if best.get((c, d), 1e18) < g:
            continue
        if c in targets and c not in starts:
            path = [c]
            key = (c, d)
            while key in parent:
                key = parent[key]
                path.append(key[0])
            return path[::-1]
        for nd in DIRS:
            if d is None and first and nd != first:
                continue
            if d is not None and nd == (-d[0], -d[1]):
                continue
            n = (c[0] + nd[0], c[1] + nd[1])
            if not grid.inside(n) or (limit and not (lx1 <= n[0] <= lx2 and ly1 <= n[1] <= ly2)):
                continue
            bending = d is not None and nd != d
            if bending:
                # the current cell becomes a corner: it must be free of every other net
                if grid.others(c, net):
                    continue
            horizontal = nd[1] == 0
            o = grid.others(n, net)
            is_target = n in targets
            cost = STEP
            if n in grid.blocked and not is_target:
                continue
            if o & N:
                continue
            if o & (H if horizontal else V):
                continue
            if is_target:
                if o:
                    continue
                td = grid.term_dir.get((net, n))
                if td and (nd[0] != -td[0] or nd[1] != -td[1]):
                    continue  # must arrive at a pin from its outside
            elif o & (V if horizontal else H):
                cost += CROSS
            own = grid.occ.get(n, {}).get(net, 0)
            if own and not is_target:
                continue
            cost += grid.soft.get(n, 0)
            if grid.near_other(n, net):
                cost += NEAR
            if bending:
                cost += BEND
            ng = g + cost
            key = (n, nd)
            if ng < best.get(key, 1e18):
                best[key] = ng
                parent[key] = (c, d)
                heapq.heappush(heap, (ng + h(n), ng, n, nd))
    return None


def simplify(path):
    """Cell path -> list of straight segments ((x1, y1), (x2, y2))."""
    if len(path) < 2:
        return []
    segs = []
    s = path[0]
    for i in range(1, len(path) - 1):
        a, b, c = path[i - 1], path[i], path[i + 1]
        if (b[0] - a[0], b[1] - a[1]) != (c[0] - b[0], c[1] - b[1]):
            segs.append((s, b))
            s = b
    segs.append((s, path[-1]))
    return segs
