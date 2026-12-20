"""Right-angle arrow routing around blocks (A* on a sparse grid). No Qt here."""
import heapq
from bisect import bisect_left, bisect_right

GAP = 20            # how far an arrow runs straight out of, or into, a block
LANE = 14           # spacing of the second lane beside a block
CLEAR = 16          # closest an arrow may pass a block; leaves room for exit labels
BEND, CROSS, OVERLAP, SIDE_ENTRY = 30, 25, 80, 50
SMALL = 60          # up to this many blocks every arrow takes its cheapest path
HASTE = 1.5         # in larger charts, how strongly a search prefers heading for its target
PATIENCE = 4000     # in larger charts, grid points tried before a search gets more hurried
STEP = {"bottom": (0, 1), "top": (0, -1), "left": (-1, 0), "right": (1, 0)}


def anchor(rect, side):
    l, t, r, b = rect
    return {"bottom": ((l + r) / 2, b), "top": ((l + r) / 2, t),
            "left": (l, (t + b) / 2), "right": (r, (t + b) / 2)}[side]


def stub(rect, side):
    (x, y), (dx, dy) = anchor(rect, side), STEP[side]
    return x + dx * GAP, y + dy * GAP


def route_all(rects, links, exits=None):
    """Route every link.

    rects: {block: (left, top, right, bottom)}
    links: [(key, source block, side it leaves from, destination block)]
    exits: {block: sides used as exits, which arrows must not enter}
    Returns {key: [(x, y), ...]}.
    """
    exits = exits or {}
    xs, ys = set(), set()
    for l, t, r, b in rects.values():
        xs |= {l - GAP, l - GAP - LANE, (l + r) / 2, r + GAP, r + GAP + LANE}
        ys |= {t - GAP, t - GAP - LANE, (t + b) / 2, b + GAP, b + GAP + LANE}
    xs, ys = sorted(xs), sorted(ys)
    blocked = set()
    for l, t, r, b in rects.values():
        for i in range(bisect_right(xs, l - CLEAR), bisect_left(xs, r + CLEAR)):
            for j in range(bisect_right(ys, t - CLEAR), bisect_left(ys, b + CLEAR)):
                blocked.add((i, j))

    def length(link):
        (ax, ay), (bx, by) = anchor(rects[link[1]], link[2]), anchor(rects[link[3]], "top")
        return abs(ax - bx) + abs(ay - by)

    used_nodes, used_segments, paths = {}, {}, {}
    efforts = [(1, None)] if len(rects) <= SMALL else [(HASTE, PATIENCE), (4 * HASTE, 5 * PATIENCE)]
    for key, src, side, dst in sorted(links, key=length):
        entries = [s for s in ("top", "left", "right") if s == "top" or s not in exits.get(dst, ())]
        for haste, limit in efforts:
            nodes = _search(xs, ys, blocked, rects[src], side, rects[dst], entries, dst,
                            used_nodes, used_segments, haste, limit)
            if nodes:
                break
        start, end_side = anchor(rects[src], side), "top"
        if nodes:
            nodes, end_side = nodes
            for a, b in zip(nodes, nodes[1:]):
                used_segments.setdefault(frozenset((a, b)), set()).add(dst)
            for n in nodes:
                used_nodes.setdefault(n, set()).add(dst)
            middle = [(xs[i], ys[j]) for i, j in nodes]
        else:                       # boxed in: draw something simple rather than nothing
            (ax, ay), (bx, by) = stub(rects[src], side), stub(rects[dst], "top")
            middle = [(ax, ay), (bx, ay), (bx, by)]
        paths[key] = simplify([start, *middle, anchor(rects[dst], end_side)])
    return paths


def _search(xs, ys, blocked, src, side, dst, entries, dst_id, used_nodes, used_segments,
            haste=1, limit=None):
    def index(point):
        return bisect_left(xs, point[0]), bisect_left(ys, point[1])

    start = index(stub(src, side))
    goals = {}
    for e in entries:
        dx, dy = STEP[e]
        goals[index(stub(dst, e))] = (e, (-dx, -dy), 0 if e == "top" else SIDE_ENTRY)
    goal_points = [(xs[i], ys[j]) for i, j in goals]

    def estimate(n):
        x, y = xs[n[0]], ys[n[1]]
        return haste * min(abs(x - gx) + abs(y - gy) for gx, gy in goal_points)

    first = (start, STEP[side])
    best, came, done = {first: 0}, {}, set()
    heap, tick = [(estimate(start), 0, first)], 0
    while heap:
        _, _, here = heapq.heappop(heap)
        if here in done:
            continue
        done.add(here)
        if limit and len(done) > limit:
            return None
        node, heading = here
        if node == "goal":
            path, at = [], came[here]
            while at is not None:
                path.append(at[0])
                at = came.get(at)
            return path[::-1], heading
        cost = best[here]
        moves = []
        if node in goals:
            name, into, extra = goals[node]
            if heading != (-into[0], -into[1]):
                moves.append((("goal", name), cost + extra + BEND * (heading != into), 0))
        for d in STEP.values():
            if d == (-heading[0], -heading[1]):
                continue
            n = (node[0] + d[0], node[1] + d[1])
            if not (0 <= n[0] < len(xs) and 0 <= n[1] < len(ys)) \
                    or (n in blocked and n not in goals):
                continue
            c = cost + abs(xs[n[0]] - xs[node[0]]) + abs(ys[n[1]] - ys[node[1]])
            c += BEND * (d != heading)
            if used_segments.get(frozenset((node, n)), set()) - {dst_id}:
                c += OVERLAP
            elif used_nodes.get(n, set()) - {dst_id}:
                c += CROSS
            moves.append(((n, d), c, estimate(n)))
        for there, c, rest in moves:
            if c < best.get(there, float("inf")):
                best[there], came[there] = c, here
                tick += 1
                heapq.heappush(heap, (c + rest, tick, there))
    return None


def simplify(points):
    """Drop repeated points and points in the middle of a straight run."""
    out = []
    for p in points:
        if out and p == out[-1]:
            continue
        if len(out) > 1 and (out[-2][0] == out[-1][0] == p[0] or out[-2][1] == out[-1][1] == p[1]):
            out[-1] = p
        else:
            out.append(p)
    return out
