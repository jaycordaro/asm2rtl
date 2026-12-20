"""The drawing area: blocks, exits, arrows, and the mouse handling that edits them."""
import math

from PyQt6.QtCore import QEvent, QPointF, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (QBrush, QColor, QFont, QFontDatabase, QFontMetricsF, QPainter, QPainterPath,
                         QPainterPathStroker, QPen, QPolygonF)
from PyQt6.QtWidgets import (QGraphicsItem, QGraphicsPathItem, QGraphicsScene, QGraphicsView, QMenu,
                             QToolButton)

from asm_model import DECISION, OUTPUT, STATE, display_lines
from pages import PAPER as PAPER_SIZE, paginate
from router import CLEAR, SMALL, anchor, route_all, simplify

GRID = 10
PAPER, INK, MUTED = QColor("#fbfbfa"), QColor("#24292f"), QColor("#8a9099")
ACCENT, BAD, OPEN = QColor("#1f6feb"), QColor("#cf222e"), QColor("#d9730d")
FILL = {STATE: QColor("#e3edfb"), DECISION: QColor("#fdf1d3"), OUTPUT: QColor("#e0f3e6")}
DESK, TAG = QColor("#d8dbdf"), QColor("#ece6f7")
KIND_NAMES = {STATE: "State", DECISION: "Decision", OUTPUT: "Conditional output"}


def mono(size=12, bold=False):
    font = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
    font.setPixelSize(size)
    font.setBold(bold)
    return font


def snap(v):
    return round(v / GRID) * GRID


def even(v, unit=2 * GRID):
    return math.ceil(v / unit) * unit


class BlockItem(QGraphicsItem):
    """Origin is the top centre, so blocks stay lined up when their text grows."""

    def __init__(self, block):
        super().__init__()
        self.block = block
        self.problem = None
        self.setFlags(QGraphicsItem.GraphicsItemFlag.ItemIsMovable
                      | QGraphicsItem.GraphicsItemFlag.ItemIsSelectable
                      | QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges)
        self.setZValue(2)
        self.ports = {p: PortItem(self, p) for p in block.ports}
        self.refresh()
        self.setPos(block.x, block.y)

    def free(self, on):
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsMovable, on)

    def refresh(self):
        self.prepareGeometryChange()
        b, body = self.block, QFontMetricsF(mono())
        self.lines, self.folded = display_lines(b.actions)
        widest = max((body.horizontalAdvance(s) for s in self.lines), default=0)
        if b.kind == STATE:
            title = QFontMetricsF(mono(13, True)).horizontalAdvance(b.name)
            w = even(max(120, widest + 28, title + 28))
            h = even(30 + (len(self.lines) * 17 + 12 if self.lines else 0))
        elif b.kind == OUTPUT:
            w = even(max(120, widest + 44))
            h = even(max(40, len(self.lines) * 17 + 20))
        else:
            h = 80
            w = even(max(140, body.horizontalAdvance(b.cond.strip()) / (1 - 20 / h) + 24))
        self.rect = QRectF(-w / 2, 0, w, h)
        for port in self.ports.values():
            port.place()
        self.update()

    def scene_rect(self):
        r = self.rect.translated(self.pos())
        return r.left(), r.top(), r.right(), r.bottom()

    def outline(self):
        path, r = QPainterPath(), self.rect
        if self.block.kind == STATE:
            path.addRect(r)
        elif self.block.kind == OUTPUT:
            path.addRoundedRect(r, min(22, r.height() / 2), min(22, r.height() / 2))
        else:
            path.addPolygon(QPolygonF([QPointF(0, r.top()), QPointF(r.right(), r.center().y()),
                                       QPointF(0, r.bottom()), QPointF(r.left(), r.center().y())]))
            path.closeSubpath()
        return path

    def boundingRect(self):
        return self.rect.adjusted(-6, -22, 6, 6)

    def shape(self):
        return self.outline()

    def paint(self, p, option, widget=None):
        b, r = self.block, self.rect
        colour = ACCENT if self.isSelected() else BAD if self.problem == "error" else INK
        p.setPen(QPen(colour, 2.4 if self.isSelected() else 1.5))
        p.setBrush(FILL[b.kind])
        p.drawPath(self.outline())
        centre = Qt.AlignmentFlag.AlignCenter
        if b.kind == DECISION:
            p.setPen(INK if b.cond.strip() else MUTED)
            p.setFont(mono())
            p.drawText(r, centre, b.cond.strip() or "condition?")
            return
        top = r.top()
        if b.kind == STATE:
            head = QRectF(r.left(), top, r.width(), 30 if self.lines else r.height())
            if self.lines:
                p.setPen(QPen(colour, 0.8))
                p.drawLine(head.bottomLeft(), head.bottomRight())
                top = head.bottom()
            p.setPen(INK)
            p.setFont(mono(13, True))
            p.drawText(head, centre, b.name or "name?")
            if self.scene() and self.scene().chart.reset_state == b.id:
                p.setPen(ACCENT)
                p.setFont(mono(11, True))
                p.drawText(QPointF(r.left(), r.top() - 7), "RESET")
        p.setFont(mono())
        p.setPen(INK if self.lines else MUTED)
        text = "\n".join(self.lines) or ("output?" if b.kind == OUTPUT else "")
        if self.folded:         # centred lines would hide which ones belong together
            centre = Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft
        p.drawText(QRectF(r.left() + 14 * self.folded, top, r.width(), r.bottom() - top), centre, text)

    def itemChange(self, change, value):
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionChange:
            return QPointF(snap(value.x()), snap(value.y()))
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionHasChanged and self.scene() \
                and not self.scene().paged:
            self.block.x, self.block.y = value.x(), value.y()
            self.scene().route_soon()
        return super().itemChange(change, value)

    def mouseDoubleClickEvent(self, event):
        self.scene().edit_requested.emit()


class PortItem(QGraphicsItem):
    """An exit. Drag from it to draw the arrow."""

    def __init__(self, owner, port):
        super().__init__(owner)
        self.owner, self.port, self.hover, self.connected = owner, port, False, False
        self.setAcceptHoverEvents(True)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setZValue(3)
        self.setToolTip("Drag to the next block, or drop on empty space to create one")

    def place(self):
        r, side = self.owner.rect, self.owner.block.side(self.port)
        self.setPos({"bottom": QPointF(0, r.bottom()), "left": QPointF(r.left(), r.center().y()),
                     "right": QPointF(r.right(), r.center().y())}[side])

    def boundingRect(self):
        return QRectF(-22, -22, 44, 44)

    def shape(self):
        path = QPainterPath()
        path.addEllipse(QPointF(0, 0), 10, 10)
        return path

    def paint(self, p, option, widget=None):
        if not (self.scene() and self.scene().exporting):
            radius = 6 if self.hover else 4
            p.setPen(QPen(ACCENT if self.hover else OPEN if not self.connected else INK, 1.4))
            p.setBrush(QBrush(PAPER if not self.connected or self.hover else INK))
            p.drawEllipse(QPointF(0, 0), radius, radius)
        if self.owner.block.kind == DECISION:
            side = self.owner.block.side(self.port)
            p.setPen(INK)
            p.setFont(mono(12, True))
            at = {"bottom": QPointF(8, 17), "left": QPointF(-16, -7), "right": QPointF(9, -7)}[side]
            p.drawText(at, "1" if self.port == "true" else "0")

    def hoverEnterEvent(self, event):
        self.hover = True
        self.update()

    def hoverLeaveEvent(self, event):
        self.hover = False
        self.update()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.scene().start_link(self)
            event.accept()
        else:
            event.ignore()

    def mouseMoveEvent(self, event):
        self.scene().drag_link(event.scenePos())

    def mouseReleaseEvent(self, event):
        self.scene().finish_link(event.scenePos(), event.screenPos())


class EdgeItem(QGraphicsPathItem):
    def __init__(self, src, port):
        super().__init__()
        self.key = (src, port)
        self.head = QPolygonF()
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable)
        self.setZValue(1)

    def set_points(self, points):
        pts = [QPointF(*p) for p in points]
        path = QPainterPath(pts[0])
        for a, b, c in zip(pts, pts[1:], pts[2:]):
            path.lineTo(_toward(b, a, 6))
            path.quadTo(b, _toward(b, c, 6))
        path.lineTo(pts[-1])
        tip, back = pts[-1], _toward(pts[-1], pts[-2], 10)
        across = QPointF(tip.y() - back.y(), back.x() - tip.x()) * 0.45
        self.head = QPolygonF([tip, back + across, back - across])
        self.setPath(path)

    def boundingRect(self):
        return super().boundingRect().adjusted(-8, -8, 8, 8)

    def shape(self):
        stroker = QPainterPathStroker()
        stroker.setWidth(12)
        return stroker.createStroke(self.path())

    def paint(self, p, option, widget=None):
        colour = ACCENT if self.isSelected() else INK
        p.setPen(QPen(colour, 2.6 if self.isSelected() else 1.5))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(self.path())
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(colour)
        p.drawPolygon(self.head)


def _toward(start, end, distance):
    """Point `distance` from start toward end, at most halfway."""
    dx, dy = end.x() - start.x(), end.y() - start.y()
    size = math.hypot(dx, dy)
    if size == 0:
        return QPointF(start)
    f = min(distance / size, 0.5)
    return QPointF(start.x() + dx * f, start.y() + dy * f)


class SheetItem(QGraphicsItem):
    """The paper of one page, with its title."""

    def __init__(self, page, title):
        super().__init__()
        l, t, r, b = page.rect
        self.rect, self.title = QRectF(l, t, r - l, b - t), title
        self.setZValue(-1)

    def boundingRect(self):
        return self.rect.adjusted(-2, -2, 2, 2)

    def shape(self):
        return QPainterPath()           # clicks go to the chart, not to the paper

    def paint(self, p, option, widget=None):
        p.setPen(QPen(MUTED, 1.2))
        p.setBrush(PAPER)
        p.drawRect(self.rect)
        p.setPen(INK)
        p.setFont(mono(14))
        p.drawText(self.rect.adjusted(20, 0, -20, -14),
                   Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignLeft, self.title)


class TagItem(QGraphicsItem):
    """A connector: the arrow carries on at the tag with the same name on another page."""

    def __init__(self, tag, incoming):
        super().__init__()
        self.tag, self.incoming, self.hover = tag, incoming, False
        l, t, r, b = tag.rect
        self.rect = QRectF(l, t, r - l, b - t)
        self.setZValue(2)
        self.setAcceptHoverEvents(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("Click to go to where this arrow comes from" if incoming
                        else "Click to follow this arrow")

    def boundingRect(self):
        return self.rect.adjusted(-2, -2, 2, 2)

    def paint(self, p, option, widget=None):
        r, tip = self.rect, 12
        if self.tag.faces == "left":
            points = [(r.left(), r.center().y()), (r.left() + tip, r.top()), (r.right(), r.top()),
                      (r.right(), r.bottom()), (r.left() + tip, r.bottom())]
        else:
            points = [(r.right(), r.center().y()), (r.right() - tip, r.top()), (r.left(), r.top()),
                      (r.left(), r.bottom()), (r.right() - tip, r.bottom())]
        p.setPen(QPen(ACCENT if self.hover else INK, 2.2 if self.hover else 1.3))
        p.setBrush(TAG)
        p.drawPolygon(QPolygonF([QPointF(*q) for q in points]))
        p.setPen(INK)
        p.setFont(mono())
        shift = tip / 2 if self.tag.faces == "left" else -tip / 2
        p.drawText(r.translated(shift, 0), Qt.AlignmentFlag.AlignCenter, self.tag.text)

    def hoverEnterEvent(self, event):
        self.hover = True
        self.update()

    def hoverLeaveEvent(self, event):
        self.hover = False
        self.update()

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            event.ignore()

    def mouseReleaseEvent(self, event):
        if self.contains(event.pos()):
            self.scene().tag_clicked.emit(self.tag, event.screenPos())


class ChartScene(QGraphicsScene):
    moved = pyqtSignal(QPointF)         # the page layout moved the selected block this far
    tag_clicked = pyqtSignal(object, object)
    edited = pyqtSignal()               # the chart changed and should go on the undo stack
    edit_requested = pyqtSignal()       # a block was double-clicked
    placed = pyqtSignal()               # the pending tool was used

    def __init__(self, chart):
        super().__init__(-10000, -10000, 20000, 20000)
        self.setBackgroundBrush(PAPER)
        self.paged, self.pages, self.page_items, self.page_key = False, [], [], None
        self.page_routes, self.sheet = {}, PAPER_SIZE
        self.tool = None
        self.exporting = False
        self.link, self.link_line, self.before_drag = None, None, None
        self.timer = QTimer(self, singleShot=True, interval=0)
        self.timer.timeout.connect(self.route)
        self.load(chart)

    # ---- chart <-> items
    def load(self, chart, selected=()):
        self.timer.stop()
        self.blockSignals(True)         # the caller refreshes the selection once loading is done
        self.clear()
        self.blockSignals(False)
        self.chart, self.blocks, self.arrows = chart, {}, {}
        self.page_items, self.page_key = [], None      # clear() deleted the items
        self.routed = {}                # arrow -> (what its route depended on, points)
        self.link = self.link_line = None
        for b in chart.blocks.values():
            self._add_item(b)
        for bid in selected:
            if bid in self.blocks:
                self.blocks[bid].setSelected(True)
        self.route()

    def _add_item(self, block):
        self.blocks[block.id] = item = BlockItem(block)
        item.free(not self.paged)
        self.addItem(item)
        return item

    def shut_down(self):
        """Stay quiet while Qt destroys the items; a late signal would crash on exit."""
        self.timer.stop()
        self.blockSignals(True)

    def route_soon(self):
        self.timer.start()

    def route(self):
        self.timer.stop()
        wanted = {(e.src, e.port): e.dst for e in self.chart.edges}
        for key in [k for k in self.arrows if k not in wanted]:
            self.removeItem(self.arrows.pop(key))
        added = [key for key in wanted if key not in self.arrows]
        for key in added:
            self.arrows[key] = EdgeItem(*key)
            self.addItem(self.arrows[key])
        for bid, item in self.blocks.items():
            for name, port in item.ports.items():
                port.connected = (bid, name) in wanted
                port.update()
        if self.paged:
            self._lay_out_pages(wanted)
            return
        exits = {b.id: {b.side(p) for p in b.ports} for b in self.chart.blocks.values()}
        links = [(k, k[0], self.chart.blocks[k[0]].side(k[1]), dst) for k, dst in wanted.items()]
        if self.before_drag and not added:      # mid-drag, follow only the arrows that must move
            moving = {b.id for b in self.selected_blocks()}
            links = [k for k in links if moving & {k[1], k[3]}]
        rects = {bid: item.scene_rect() for bid, item in self.blocks.items()}
        ends = {k[0]: (rects[k[1]], k[2], rects[k[3]], exits[k[3]]) for k in links}
        if len(rects) > SMALL:          # in a large chart, leave arrows that are still fine
            links = [k for k in links if not self._still_fits(k[0], ends[k[0]], rects)]
        for key, points in route_all(rects, links, exits).items():
            self.arrows[key].set_points(points)
            self.routed[key] = ends[key], points
        self.routed_rects = rects
        self._grow()

    def _grow(self):
        self.setSceneRect(self.sceneRect().united(self.chart_rect().adjusted(-2000, -2000, 2000, 2000)))

    # ---- page view
    def set_paged(self, on):
        """Show the chart as pages. Blocks keep their own places in the chart meanwhile."""
        if on != self.paged:
            self.paged = on
            self.load(self.chart, [b.id for b in self.selected_blocks()])
            if not on:
                self.pages = []

    def set_sheet(self, sheet):
        if sheet != self.sheet:
            self.sheet = sheet
            if self.paged:
                self.route()

    def _lay_out_pages(self, wanted):
        sizes = {bid: (i.rect.width(), i.rect.height()) for bid, i in self.blocks.items()}
        key = (self.sheet, sizes, dict(wanted), self.chart.module, self.chart.reset_state,
               [(b.name, b.true_side, b.false_side) for b in self.chart.blocks.values()])
        if key == self.page_key:
            return
        chosen = self.selected_blocks()
        before = self.blocks[chosen[0].id].pos() if chosen and self.page_key else None
        self.page_key = key
        for item in self.page_items:
            self.removeItem(item)
        self.pages, spots = paginate(self.chart, sizes, self.sheet)
        for bid, spot in spots.items():
            self.blocks[bid].setPos(*spot)
        rects = {bid: item.scene_rect() for bid, item in self.blocks.items()}
        self.page_items, routes = [], {}        # pages that stay the same keep their arrows
        for n, page in enumerate(self.pages, 1):
            here = set(page.blocks)
            title = f"{self.chart.module}    page {n} of {len(self.pages)}    {', '.join(page.states)}"
            self.page_items.append(SheetItem(page, title))
            solid = {bid: rects[bid] for bid in page.blocks}
            for k, tag in page.exits.items():
                side, (x, y) = self.chart.blocks[k[0]].side(k[1]), tag.point
                start = anchor(rects[k[0]], side)
                self.arrows[k].set_points(simplify([start, (start[0], y), (x, y)]))
                self.page_items.append(TagItem(tag, False))
                solid["exit", k] = tag.rect
            for tag in page.entries:
                (x, y), (bx, by) = tag.point, anchor(rects[tag.block], "top")
                line = EdgeItem(None, None)
                line.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, False)
                line.set_points([(x, y), (bx, y), (bx, by)])
                self.page_items += [TagItem(tag, True), line]
                solid["entry", tag.block] = tag.rect
            exits = {bid: {self.chart.blocks[bid].side(p) for p in self.chart.blocks[bid].ports}
                     for bid in page.blocks}
            links = [(k, k[0], self.chart.blocks[k[0]].side(k[1]), dst)
                     for k, dst in wanted.items() if k[0] in here and dst in here]
            key = str((solid, links, sorted((b, sorted(e)) for b, e in exits.items())))
            routes[key] = self.page_routes.get(key) or route_all(solid, links, exits)
            for k, points in routes[key].items():
                self.arrows[k].set_points(points)
        self.page_routes = routes
        for item in self.page_items:
            self.addItem(item)
        self._grow()
        if before is not None:
            self.moved.emit(self.blocks[chosen[0].id].pos() - before)

    def page_rect(self, n):
        l, t, r, b = self.pages[n].rect
        return QRectF(l, t, r - l, b - t)

    def page_at(self, pos):
        """Number (from 0) of the page nearest a point."""
        def away(n):
            r = self.page_rect(n)
            return (max(r.left() - pos.x(), 0, pos.x() - r.right())
                    + max(r.top() - pos.y(), 0, pos.y() - r.bottom()))
        return min(range(len(self.pages)), key=away, default=0)

    def _still_fits(self, key, ends, rects):
        """Same ends as when it was routed, and no block has moved into its way since."""
        before, points = self.routed.get(key, (None, ()))
        if before != ends or key not in self.arrows:
            return False
        moved = [r for bid, r in rects.items() if self.routed_rects.get(bid) != r]
        return not any(min(ax, bx) < r + CLEAR and max(ax, bx) > l - CLEAR
                       and min(ay, by) < b + CLEAR and max(ay, by) > t - CLEAR
                       for l, t, r, b in moved for (ax, ay), (bx, by) in zip(points, points[1:]))

    def refresh_block(self, bid):
        self.blocks[bid].refresh()
        self.route_soon()

    def show_problems(self, problems):
        bad = {p.block for p in problems if p.severity == "error"}
        for bid, item in self.blocks.items():
            item.problem = "error" if bid in bad else None
            item.update()

    def selected_blocks(self):
        return [i.block for i in self.selectedItems() if isinstance(i, BlockItem)]

    def chart_rect(self):
        rect = QRectF()
        for item in [*self.blocks.values(), *self.arrows.values(), *self.page_items]:
            rect = rect.united(item.sceneBoundingRect())
        return rect

    # ---- editing
    def create(self, kind, pos):
        block = self.chart.add_block(kind, snap(pos.x()), snap(pos.y()))
        if kind == STATE:
            block.name = self._next_state_name(block)
        self.clearSelection()
        self._add_item(block).setSelected(True)
        return block

    def _next_state_name(self, block):
        """Keep the S_ prefix going when the chart already uses it."""
        others = [b.name for b in self.chart.states() if b is not block]
        block.name = ""
        prefixed = others and all(n.startswith("S_") for n in others)
        return self.chart.fresh_state_name("S_0" if prefixed else "S0")

    def delete_selected(self):
        items = self.selectedItems()
        if not items:
            return
        self.clearSelection()
        for item in items:
            if isinstance(item, EdgeItem):
                self.chart.disconnect(*item.key)
        for item in items:
            if isinstance(item, BlockItem):
                self.chart.remove_block(item.block.id)
                del self.blocks[item.block.id]
                self.removeItem(item)
        self.route()
        self.edited.emit()

    def duplicate_selected(self):
        originals = self.selected_blocks()
        if not originals:
            return
        copies = {}
        for b in originals:
            extra = {"name": self.chart.fresh_state_name(b.name)} if b.kind == STATE else {}
            copies[b.id] = self.chart.add_block(
                b.kind, b.x + 4 * GRID, b.y + 4 * GRID, actions=b.actions, cond=b.cond,
                true_side=b.true_side, false_side=b.false_side, **extra)
        for e in list(self.chart.edges):
            if e.src in copies and e.dst in copies:
                self.chart.connect(copies[e.src].id, e.port, copies[e.dst].id)
        self.clearSelection()
        for b in copies.values():
            self._add_item(b).setSelected(True)
        self.route()
        self.edited.emit()

    # ---- drawing arrows
    def start_link(self, port):
        self.link = port
        self.link_line = self.addPath(QPainterPath(), QPen(ACCENT, 2, Qt.PenStyle.DashLine))
        self.link_line.setZValue(5)

    def drag_link(self, pos):
        if self.link:
            path = QPainterPath(self.link.scenePos())
            path.lineTo(pos)
            self.link_line.setPath(path)

    def block_at(self, pos):
        return next((i.block for i in self.items(pos) if isinstance(i, BlockItem)), None)

    def finish_link(self, pos, screen_pos):
        if not self.link:
            return
        port, self.link = self.link, None
        self.removeItem(self.link_line)
        self.link_line = None
        target = self.block_at(pos)
        start = port.scenePos()
        if target is None:
            if math.hypot(pos.x() - start.x(), pos.y() - start.y()) < 15:
                return                  # a click, not a drag
            if self.paged:
                return                  # pages are laid out automatically; nowhere to put it
            menu = QMenu()
            for kind, name in KIND_NAMES.items():
                menu.addAction(name).setData(kind)
            choice = menu.exec(screen_pos)
            if choice is None:
                return
            target = self.create(choice.data(), pos)
        elif target is port.owner.block and (target.kind != STATE
                                             or math.hypot(pos.x() - start.x(), pos.y() - start.y()) < 15):
            return                      # only a state can loop straight back to itself
        self.connect_blocks(port.owner.block.id, port.port, target.id)

    def connect_blocks(self, src, port, dst):
        self.chart.connect(src, port, dst)
        self.route()
        self.edited.emit()

    # ---- mouse
    def mousePressEvent(self, event):
        if self.tool and event.button() == Qt.MouseButton.LeftButton:
            kind, self.tool = self.tool, None
            self.create(kind, event.scenePos())
            self.placed.emit()
            self.edited.emit()
            event.accept()
            return
        self.before_drag = {bid: (i.block.x, i.block.y) for bid, i in self.blocks.items()}
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        before, self.before_drag = self.before_drag, None
        if before and any((i.block.x, i.block.y) != before.get(bid, (i.block.x, i.block.y))
                          for bid, i in self.blocks.items()):
            self.route()
            self.edited.emit()


class ChartView(QGraphicsView):
    zoomed = pyqtSignal(float)
    resized = pyqtSignal()
    turn = pyqtSignal(int)              # an arrow at the edge was clicked: -1 or 1
    MIN_ZOOM, MAX_ZOOM = 0.02, 5

    def __init__(self, scene):
        super().__init__(scene)
        self.hand = self.space = False      # pan tool chosen, space bar held
        self.grabbed = None                 # last mouse position while panning
        self.fitted = False                 # showing a fitted chart or page, not zoomed or moved since
        self.fitted_rect = None             # the page, or None for the whole chart
        self.edge_arrows = []
        for step, text, name in ((-1, "\u2039", "Previous page"), (1, "\u203a", "Next page")):
            button = QToolButton(self, text=text, toolTip=name, visible=False)
            button.setAccessibleName(name)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setStyleSheet(
                "QToolButton { border: none; border-radius: 6px; color: white; font-size: 30px;"
                " padding-bottom: 5px; background: rgba(36, 41, 47, 130); }"
                "QToolButton:hover { background: rgb(31, 111, 235); }")
            button.clicked.connect(lambda _, step=step: self.turn.emit(step))
            self.edge_arrows.append(button)
        self.setSceneRect(-200000, -200000, 400000, 400000)     # room to pan at any zoom
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setDragMode(QGraphicsView.DragMode.RubberBandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.NoAnchor)
        self.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.FullViewportUpdate)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

    def save_place(self):
        return (self.fitted, self.horizontalScrollBar().value(), self.verticalScrollBar().value())

    def restore_place(self, place):
        self.horizontalScrollBar().setValue(place[1])
        self.verticalScrollBar().setValue(place[2])
        self.fitted = place[0]

    def show_edge_arrows(self, before, after):
        for button, on in zip(self.edge_arrows, (before, after)):
            button.setVisible(on)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        area = self.viewport().geometry()
        w, h = 28, min(96, area.height())
        for button, x in zip(self.edge_arrows, (area.left() + 3, area.right() - w - 2)):
            button.setGeometry(x, area.center().y() - h // 2, w, h)
        if self.fitted:
            self.fit(self.fitted_rect)
        self.resized.emit()

    def drawBackground(self, painter, rect):
        if self.scene().paged and self.scene().blocks:
            painter.fillRect(rect, DESK)
            return
        super().drawBackground(painter, rect)
        step = 2 * GRID
        while step * self.transform().m11() < 12:
            step *= 5
        painter.setPen(QPen(QColor("#d5d8dc"), 1.2 / self.transform().m11()))
        x0, y0 = math.floor(rect.left() / step) * step, math.floor(rect.top() / step) * step
        painter.drawPoints(QPolygonF([QPointF(x0 + i * step, y0 + j * step)
                                      for i in range(int(rect.width() / step) + 2)
                                      for j in range(int(rect.height() / step) + 2)]))

    def drawForeground(self, painter, rect):
        if self.scene().blocks:
            return
        painter.resetTransform()
        painter.setPen(MUTED)
        font = QFont(self.font())
        font.setPixelSize(15)
        painter.setFont(font)
        painter.drawText(QRectF(self.viewport().rect()), Qt.AlignmentFlag.AlignCenter,
                         "Press S, then click to place the first state.\n"
                         "Drag from the dot on a block to draw an arrow.")

    def zoom(self, factor, at=None):
        """Scale the view, keeping the chart point under `at` (default: the centre) in place."""
        now = self.transform().m11()
        # a huge chart can be fitted below the minimum; zooming in from there must still work
        new = min(max(now * factor, min(self.MIN_ZOOM, now)), self.MAX_ZOOM)
        at = QPointF(self.viewport().rect().center()) if at is None else at
        fixed = self.viewportTransform().inverted()[0].map(at)
        self.scale(new / now, new / now)
        shift = self.viewportTransform().map(fixed) - at
        self.pan(-shift.x(), -shift.y())
        self.zoomed.emit(new)

    def actual_size(self):
        self.zoom(1 / self.transform().m11())

    def pan(self, dx, dy):
        self.fitted = False
        for bar, d in ((self.horizontalScrollBar(), dx), (self.verticalScrollBar(), dy)):
            bar.setValue(bar.value() - round(d))

    def fit(self, rect=None):
        self.fitted, self.fitted_rect = True, rect
        rect = rect or self.scene().chart_rect()
        if rect.isNull():
            self.resetTransform()
            self.centerOn(0, 200)
            self.zoomed.emit(1.0)
            return
        self.fitInView(rect.adjusted(-30, -30, 30, 30), Qt.AspectRatioMode.KeepAspectRatio)
        if self.transform().m11() > 2:
            self.resetTransform()
            self.scale(2, 2)
            self.centerOn(rect.center())
        self.zoomed.emit(self.transform().m11())

    # ---- panning: the Pan tool, space + drag, or the middle button
    def set_hand(self, on):
        self.hand = on
        self.show_cursor()

    def show_cursor(self):
        if self.grabbed is not None:
            self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
        elif self.hand or self.space:
            self.viewport().setCursor(Qt.CursorShape.OpenHandCursor)
        elif self.scene() and self.scene().tool:
            self.viewport().setCursor(Qt.CursorShape.CrossCursor)
        else:
            self.viewport().unsetCursor()

    def mousePressEvent(self, event):
        left = event.button() == Qt.MouseButton.LeftButton
        if event.buttons() == event.button() and (
                event.button() == Qt.MouseButton.MiddleButton or left and (self.hand or self.space)):
            self.grabbed = event.position()
            self.show_cursor()
        elif self.grabbed is None:
            super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        if self.hand or self.space or event.button() == Qt.MouseButton.MiddleButton:
            self.mousePressEvent(event)
        else:
            super().mouseDoubleClickEvent(event)

    def mouseMoveEvent(self, event):
        if self.grabbed is not None:
            d = event.position() - self.grabbed
            self.grabbed = event.position()
            self.pan(d.x(), d.y())
        elif event.buttons() or not (self.hand or self.space):
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self.grabbed is None:
            super().mouseReleaseEvent(event)
        elif not event.buttons():
            self.grabbed = None
            self.show_cursor()

    def keyPressEvent(self, event):
        if event.key() != Qt.Key.Key_Space:
            bars = self.horizontalScrollBar(), self.verticalScrollBar()
            before = [bar.value() for bar in bars]
            super().keyPressEvent(event)
            if before != [bar.value() for bar in bars]:
                self.fitted = False
        elif not event.isAutoRepeat():
            self.space = True
            self.show_cursor()

    def keyReleaseEvent(self, event):
        if event.key() != Qt.Key.Key_Space:
            super().keyReleaseEvent(event)
        elif not event.isAutoRepeat():
            self.space = False
            self.show_cursor()

    def focusOutEvent(self, event):
        self.space = False
        self.show_cursor()
        super().focusOutEvent(event)

    def wheelEvent(self, event):
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.zoom(1.0015 ** event.angleDelta().y(), event.position())
        else:
            self.fitted = False
            super().wheelEvent(event)

    def viewportEvent(self, event):
        if event.type() == QEvent.Type.NativeGesture \
                and event.gestureType() == Qt.NativeGestureType.ZoomNativeGesture:
            self.zoom(1 + event.value(), event.position())
            return True
        return super().viewportEvent(event)
