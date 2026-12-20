"""Split a chart into pages for the page view. No Qt here, and the chart itself is not changed.

Each state's decisions and outputs are cut into pieces that fit on a page; pieces are packed onto
pages in order. An arrow whose ends are on different pages gets a named connector at each end.
"""
import math
from dataclasses import dataclass, field

from asm_model import STATE

PAPER = 1760, 1360                      # a landscape letter sheet, in chart units
MARGIN, TITLE = 50, 40
SHEET_GAP, PIECE_GAP, COLUMN_GAP, ROW_GAP = 120, 80, 70, 50
CHAR, TAG_H = 7.4, 26
# connector position: past a side exit; beside the line below a bottom exit; above an entry
REACH, ASIDE, BELOW, ABOVE = 30, 16, 34, 50


@dataclass
class Tag:
    """A connector. `point` is the tip that touches the arrow."""
    text: str
    point: tuple
    faces: str              # side of the box the tip is on
    block: int              # the block on this page
    others: list            # blocks on other pages
    rect: tuple = ()

    def __post_init__(self):
        x, y = self.point
        w = tag_width(self.text)
        left = x if self.faces == "left" else x - w
        self.rect = (left, y - TAG_H / 2, left + w, y + TAG_H / 2)


@dataclass
class Page:
    rect: tuple = ()
    blocks: list = field(default_factory=list)
    states: list = field(default_factory=list)      # names of the states it shows
    entries: list = field(default_factory=list)     # Tag
    exits: dict = field(default_factory=dict)       # (block, port): Tag
    columns: list = field(default_factory=list)     # [x, width, height], while packing


def tag_width(text):
    return 10 * math.ceil((len(text) * CHAR + 34) / 10)


def shaped(ratio):
    """A sheet with the area of PAPER and about this width : height."""
    ratio = min(max(round(ratio * 20) / 20, 0.6), 2.5)
    height = math.sqrt(PAPER[0] * PAPER[1] / ratio)
    return 10 * round(height * ratio / 10), 10 * round(height / 10)


def paginate(chart, sizes, sheet=PAPER):
    """sizes: {block: (width, height)}. Returns the pages and {block: (x, y)}."""
    room = sheet[0] - 2 * MARGIN, sheet[1] - 2 * MARGIN - TITLE
    sources = {}
    for e in chart.edges:
        sources.setdefault(e.dst, []).append(e.src)
    targets = {(e.src, e.port): e.dst for e in chart.edges}
    owner, groups, taken = {}, [], set()
    loose = [b for b in chart.blocks.values() if b.kind != STATE]
    for root in [*chart.ordered_states(), *loose]:
        if root.id not in taken:
            groups.append(_in_order(chart, root.id, targets, taken))
            taken.update(groups[-1])
            owner.update({b: root.name if root.kind == STATE else "loose" for b in groups[-1]})

    pages, spots = [Page()], {}
    for group in groups:
        pieces = [_place(chart, p, targets, sources, sizes, owner)
                  for p in _pieces(chart, group, targets, sources, sizes, owner, room)]
        last = pages[-1]
        before = [c[:] for c in last.columns]
        found = [_pack([last], w, h, room) for _, w, h in pieces]
        if None in found:                       # start the state on a page of its own
            last.columns = before
            first = len(pages) - (not before)
            del pages[first:]
            found = []
            for _, w, h in pieces:
                spot = _pack(pages[first:], w, h, room)
                if spot is None:
                    pages.append(Page())
                    spot = _pack(pages[-1:], w, h, room)
                found.append(spot)
        for (positions, _, _), (page, x, y) in zip(pieces, found):
            for bid, (dx, dy) in positions.items():
                page.blocks.append(bid)
                spots[bid] = x + dx, y + dy
                if owner[bid] not in page.states:
                    page.states.append(owner[bid])

    # A block too big for a sheet stretches the sheets.
    inside_w = max([room[0], *(x + w for p in pages for x, w, _ in p.columns)])
    inside_h = max([room[1], *(h for p in pages for _, _, h in p.columns)])
    w, h = inside_w + 2 * MARGIN, inside_h + 2 * MARGIN + TITLE
    across = math.ceil(math.sqrt(len(pages)))
    where = {}
    for n, page in enumerate(pages):
        left, top = (n % across) * (w + SHEET_GAP), (n // across) * (h + SHEET_GAP)
        page.rect = (left, top, left + w, top + h)
        for bid in page.blocks:
            x, y = spots[bid]
            spots[bid] = 10 * round((left + MARGIN + x) / 10), 10 * round((top + MARGIN + y) / 10)
            where[bid] = n
    _add_tags(chart, pages, targets, sources, sizes, owner, spots, where)
    return pages, spots


def _in_order(chart, root, targets, taken):
    """The blocks a state leads to before the next state, each after all that lead to it."""
    order, seen = [], set()
    stack = [(root, iter(chart.blocks[root].ports))]
    seen.add(root)
    while stack:
        bid, ports = stack[-1]
        for p in ports:
            t = targets.get((bid, p))
            if t is not None and t not in seen and t not in taken and chart.blocks[t].kind != STATE:
                seen.add(t)
                stack.append((t, iter(chart.blocks[t].ports)))
                break
        else:
            order.append(bid)
            stack.pop()
    order.reverse()
    row = _rows(chart, order, targets)
    return sorted(order, key=lambda b: row[b])      # stable, so still after everything before it


def _rows(chart, order, targets):
    at, row = {b: i for i, b in enumerate(order)}, {b: 0 for b in order}
    for b in order:
        for p in chart.blocks[b].ports:
            t = targets.get((b, p))
            if at.get(t, -1) > at[b]:
                row[t] = max(row[t], row[b] + 1)
    return row


def _pieces(chart, group, targets, sources, sizes, owner, room):
    left, pieces = list(group), []
    while left:
        piece = [left[0]]
        for b in left[1:]:
            if any(s in piece for s in sources.get(b, ())):
                _, w, h = _place(chart, [*piece, b], targets, sources, sizes, owner)
                if w <= room[0] and h <= room[1]:
                    piece.append(b)
        pieces.append(piece)
        left = [b for b in left if b not in piece]
    return pieces


def _place(chart, piece, targets, sources, sizes, owner):
    """Lay out one piece: ({block: (x, y)}, width, height), with room for its connectors."""
    members, blocks, row = set(piece), chart.blocks, _rows(chart, piece, targets)

    def inner(bid):
        """(main path, other exits) to blocks in this piece, further down."""
        out = [(blocks[bid].side(p) != "bottom", t) for p in blocks[bid].ports
               if (t := targets.get((bid, p))) in members and row[t] > row[bid]]
        out.sort(key=lambda e: e[0])
        return (out[0][1] if out and not out[0][0] else None), [t for side, t in out if side]

    column, used = {}, set()

    def settle(bid, col):
        chain = []
        while bid is not None and bid not in column and bid not in chain:
            chain.append(bid)
            bid = inner(bid)[0]
        span = range(row[chain[0]], row[chain[-1]] + 1)
        while any((r, col) in used for r in span):
            col += 1
        used.update((r, col) for r in span)
        column.update({b: col for b in chain})
        for b in reversed(chain):
            for t in inner(b)[1]:
                if t not in column:
                    settle(t, col + 1)
    for b in piece:
        if b not in column:
            settle(b, 0)

    states = {b.id for b in chart.states()}
    lefts, rights, ups, downs = {}, {}, {}, {}
    for b in piece:
        l, r, u, d = _extent(blocks[b], states, members, targets, sources, sizes, owner)
        for table, at, v in ((lefts, column[b], l), (rights, column[b], r),
                             (ups, row[b], u), (downs, row[b], d)):
            table[at] = max(table.get(at, 0), v)
    xs, x = {}, 0
    for c in sorted(lefts):
        xs[c] = x + lefts[c]
        x = xs[c] + rights[c] + COLUMN_GAP
    ys, y = {}, 0
    for r in sorted(ups):
        ys[r] = y + ups[r]
        y = ys[r] + downs[r] + ROW_GAP
    return {b: (xs[column[b]], ys[row[b]]) for b in piece}, x - COLUMN_GAP, y - ROW_GAP


def _extent(b, states, members, targets, sources, sizes, owner):
    """Room needed left, right, above and below a block's top centre. Pages are not known yet, so
    this allows for a long connector wherever an arrow leaves the piece."""
    w, h = sizes[b.id]
    l, r, u, d = w / 2, w / 2, 20, h
    for p in b.ports:
        t = targets.get((b.id, p))
        if t is None or t in members:
            continue
        name = owner[t] if t in states else owner[t] + ".99"
        tag, side = tag_width(name + "  p99"), b.side(p)
        if side == "right":
            r = max(r, w / 2 + REACH + tag)
        elif side == "left":
            l = max(l, w / 2 + REACH + tag)
        else:
            r, d = max(r, ASIDE + tag), h + BELOW + TAG_H / 2
    if any(s not in members for s in sources.get(b.id, ())):
        away = min(len({s for s in sources[b.id] if s not in members}), 4)
        name = owner[b.id] if b.kind == STATE else owner[b.id] + ".99"
        text = name + "  p" + ", ".join(["99"] * min(away, 3)) + "…" * (away > 3)
        l, u = max(l, ASIDE + tag_width(text)), ABOVE + TAG_H / 2
    return l, r, u, d


def _pack(pages, w, h, room):
    """Find room for a piece, filling each page in columns: (page, x, y) or None."""
    for page in pages:
        if not page.columns:
            page.columns.append([0, w, h])
            return page, 0, 0
        for i, (x, width, height) in enumerate(page.columns):
            last = i == len(page.columns) - 1
            if height + PIECE_GAP + h <= room[1] and (w <= width or last and x + w <= room[0]):
                page.columns[i] = [x, max(width, w), height + PIECE_GAP + h]
                return page, x, height + PIECE_GAP
        x = page.columns[-1][0] + page.columns[-1][1] + PIECE_GAP
        if x + w <= room[0] and h <= room[1]:
            page.columns.append([x, w, h])
            return page, x, 0
    return None


def _add_tags(chart, pages, targets, sources, sizes, owner, spots, where):
    names, count = {}, {}
    for n, page in enumerate(pages):
        for bid in page.blocks:
            away = [s for s in sources.get(bid, ()) if where[s] != n]
            if not away:
                continue
            if chart.blocks[bid].kind == STATE:
                names[bid] = owner[bid] or "name?"
            else:
                count[owner[bid]] = count.get(owner[bid], 0) + 1
                names[bid] = f"{owner[bid]}.{count[owner[bid]]}"
            numbers = sorted({where[s] + 1 for s in away})
            text = ", ".join(map(str, numbers[:3])) + "…" * (len(numbers) > 3)
            x, y = spots[bid]
            page.entries.append(Tag(f"{names[bid]}  p{text}", (x - ASIDE, y - ABOVE), "right",
                                    bid, away))
    for (src, port), dst in targets.items():
        if where[src] == where[dst]:
            continue
        (x, y), (w, h), side = spots[src], sizes[src], chart.blocks[src].side(port)
        point, faces = {"right": ((x + w / 2 + REACH, y + h / 2), "left"),
                        "left": ((x - w / 2 - REACH, y + h / 2), "right"),
                        "bottom": ((x + ASIDE, y + h + BELOW), "left")}[side]
        pages[where[src]].exits[src, port] = Tag(f"{names[dst]}  p{where[dst] + 1}", point, faces,
                                                 src, [dst])
