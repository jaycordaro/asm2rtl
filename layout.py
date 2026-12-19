"""Automatic placement of chart blocks. No Qt here, so sizes are estimates of what canvas.py draws."""
import math

from asm_model import DECISION, OUTPUT, STATE, display_lines

CHAR, GRID = 7.4, 20
ROW_GAP, COLUMN_GAP, BLOCK_GAP = 50, 70, 80


def size(b):
    """Width and height, matching BlockItem.refresh in canvas.py closely enough for spacing."""
    def up(v):
        return math.ceil(v / GRID) * GRID
    lines, _ = display_lines(b.actions)
    widest = max((len(s) for s in lines), default=0) * CHAR
    if b.kind == STATE:
        return up(max(120, widest + 28, len(b.name) * 8 + 28)), \
            up(30 + (len(lines) * 17 + 12 if lines else 0))
    if b.kind == OUTPUT:
        return up(max(120, widest + 44)), up(max(40, len(lines) * 17 + 20))
    return up(max(140, len(b.cond.strip()) * CHAR / 0.75 + 24)), 80


def arrange(chart):
    """Give every block a position: one group per state, groups stacked in columns."""
    groups, placed = [], set()
    for state in chart.ordered_states():
        groups.append(place_group(chart, state, placed))
    for b in chart.blocks.values():                 # blocks no state leads to
        if b.id not in placed:
            placed.add(b.id)
            groups.append(({b.id: (0, 0)}, *size(b), size(b)[0] / 2))

    # Fill columns to about the height that makes the whole chart a little wider than tall.
    area = sum((w + COLUMN_GAP) * (h + BLOCK_GAP) for _, w, h, _ in groups)
    limit = max(max((h for _, _, h, _ in groups), default=0), math.sqrt(area / 1.3))
    columns, height = [[]], 0
    for g in groups:
        if columns[-1] and height + g[2] > limit:
            columns.append([])
            height = 0
        columns[-1].append(g)
        height += g[2] + BLOCK_GAP
    x = 0
    for column in columns:
        left = max((g[3] for g in column), default=0)
        right = max((g[1] - g[3] for g in column), default=0)
        y = 0
        for positions, _, h, _ in column:
            for bid, (dx, dy) in positions.items():
                b = chart.blocks[bid]
                b.x, b.y = 10 * round((x + left + dx) / 10), 10 * round((y + dy) / 10)
            y += h + BLOCK_GAP
        x += left + right + COLUMN_GAP * 1.6


def place_group(chart, state, placed):
    """Positions of a state and its decisions and outputs: ({id: (x, y)}, width, height, left)."""
    blocks = chart.blocks

    def inner(bid):
        out = []
        for p in blocks[bid].ports:
            t = chart.target(bid, p)
            if t is not None and blocks[t].kind != STATE and t not in placed:
                out.append((p, t))
        return out

    # Row: longest path from the state, so that arrows inside the group always go down.
    order, seen = [], set()

    def visit(bid):
        seen.add(bid)
        for _, t in inner(bid):
            if t not in seen:
                visit(t)
        order.append(bid)
    visit(state.id)
    row = {state.id: 0}
    for bid in reversed(order):
        for _, t in inner(bid):
            if t in seen and order.index(t) < order.index(bid):
                row[t] = max(row.get(t, 0), row.get(bid, 0) + 1)

    # Column: the main path goes straight down; the other exit starts a new column to the right.
    column, used = {}, {}

    def settle(bid, col):
        while used.get((row[bid], col)):
            col += 1
        column[bid] = col
        used[row[bid], col] = True
        b, nxt = blocks[bid], inner(bid)
        if b.kind == DECISION:
            inside = [p for p, _ in nxt]
            main = "false" if inside == ["false"] else "true"
            other = "false" if main == "true" else "true"
            back = col == 0 and chart.target(bid, other) == state.id
            b.true_side, b.false_side = ("bottom", "left" if back else "right") if main == "true" \
                else ("left" if back else "right", "bottom")
            nxt.sort(key=lambda e: e[0] != main)
            for p, t in nxt:
                if t not in column:
                    settle(t, col if p == main else max(column.values()) + 1)
        else:
            for _, t in nxt:
                if t not in column:
                    settle(t, col)
    settle(state.id, 0)
    placed |= set(column)

    widths, heights = {}, {}
    for bid, col in column.items():
        w, h = size(blocks[bid])
        widths[col] = max(widths.get(col, 0), w)
        heights[row[bid]] = max(heights.get(row[bid], 0), h)
    centre, x = {}, 0
    for col in sorted(widths):
        centre[col] = x + (widths[col] / 2 if col else 0)
        x = centre[col] + widths[col] / 2 + COLUMN_GAP
    top, y = {}, 0
    for r in sorted(heights):
        top[r] = y
        y += heights[r] + ROW_GAP
    left = widths[0] / 2
    positions = {bid: (centre[col], top[row[bid]]) for bid, col in column.items()}
    return positions, left + x - COLUMN_GAP, y - ROW_GAP, left
