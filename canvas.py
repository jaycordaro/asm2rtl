"""The drawing area: blocks, exits, arrows, and the mouse handling that edits them."""
import math

from PyQt6.QtCore import QEvent, QPointF, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (QBrush, QColor, QFont, QFontDatabase, QFontMetricsF, QPainter, QPainterPath,
                         QPainterPathStroker, QPen, QPolygonF)
from PyQt6.QtWidgets import (QGraphicsItem, QGraphicsPathItem, QGraphicsScene, QGraphicsView, QMenu)

from asm_model import DECISION, OUTPUT, STATE, display_lines
from router import route_all

GRID = 10
PAPER, INK, MUTED = QColor("#fbfbfa"), QColor("#24292f"), QColor("#8a9099")
ACCENT, BAD, OPEN = QColor("#1f6feb"), QColor("#cf222e"), QColor("#d9730d")
FILL = {STATE: QColor("#e3edfb"), DECISION: QColor("#fdf1d3"), OUTPUT: QColor("#e0f3e6")}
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
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionHasChanged and self.scene():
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


class ChartScene(QGraphicsScene):
    edited = pyqtSignal()               # the chart changed and should go on the undo stack
    edit_requested = pyqtSignal()       # a block was double-clicked
    placed = pyqtSignal()               # the pending tool was used

    def __init__(self, chart):
        super().__init__(-10000, -10000, 20000, 20000)
        self.setBackgroundBrush(PAPER)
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
        self.link = self.link_line = None
        for b in chart.blocks.values():
            self._add_item(b)
        for bid in selected:
            if bid in self.blocks:
                self.blocks[bid].setSelected(True)
        self.route()

    def _add_item(self, block):
        self.blocks[block.id] = item = BlockItem(block)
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
        exits = {b.id: {b.side(p) for p in b.ports} for b in self.chart.blocks.values()}
        links = [(k, k[0], self.chart.blocks[k[0]].side(k[1]), dst) for k, dst in wanted.items()]
        if self.before_drag and not added:      # mid-drag, follow only the arrows that must move
            moving = {b.id for b in self.selected_blocks()}
            links = [k for k in links if moving & {k[1], k[3]}]
        rects = {bid: item.scene_rect() for bid, item in self.blocks.items()}
        for key, points in route_all(rects, links, exits).items():
            self.arrows[key].set_points(points)
        for bid, item in self.blocks.items():
            for name, port in item.ports.items():
                port.connected = (bid, name) in wanted
                port.update()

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
        for item in [*self.blocks.values(), *self.arrows.values()]:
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
    def __init__(self, scene):
        super().__init__(scene)
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setDragMode(QGraphicsView.DragMode.RubberBandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.FullViewportUpdate)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

    def drawBackground(self, painter, rect):
        super().drawBackground(painter, rect)
        step = GRID * (2 if self.transform().m11() > 0.6 else 10)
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

    def zoom(self, factor):
        scale = self.transform().m11() * factor
        if 0.15 < scale < 5:
            self.scale(factor, factor)

    def fit(self):
        rect = self.scene().chart_rect()
        if rect.isNull():
            self.resetTransform()
            self.centerOn(0, 200)
            return
        self.fitInView(rect.adjusted(-30, -30, 30, 30), Qt.AspectRatioMode.KeepAspectRatio)
        if self.transform().m11() > 1.2:
            self.resetTransform()
            self.scale(1.2, 1.2)
            self.centerOn(rect.center())

    def wheelEvent(self, event):
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.zoom(1.0015 ** event.angleDelta().y())
        else:
            super().wheelEvent(event)

    def viewportEvent(self, event):
        if event.type() == QEvent.Type.NativeGesture \
                and event.gestureType() == Qt.NativeGestureType.ZoomNativeGesture:
            self.zoom(1 + event.value())
            return True
        return super().viewportEvent(event)
