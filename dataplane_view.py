"""The Data plane tab: a Simulink-style block diagram, a block library and a parameter form."""
import math

from PyQt6.QtCore import QLineF, QMimeData, QPointF, QRectF, Qt, pyqtSignal
from PyQt6.QtGui import (QBrush, QColor, QDrag, QFont, QFontMetricsF, QPainter, QPainterPath, QPen,
                         QPolygonF)
from PyQt6.QtWidgets import (QCheckBox, QComboBox, QFormLayout, QGraphicsItem, QGraphicsPathItem,
                             QGraphicsScene, QGraphicsView, QHBoxLayout, QLabel, QLineEdit, QListWidget,
                             QListWidgetItem, QSplitter, QVBoxLayout, QWidget)

import dataplane as dp
from asm_model import DataPlane

INK, PAPER, SELECTED, BAD = QColor("#1a1a1a"), QColor("#ffffff"), QColor("#1f6feb"), QColor("#d1242f")
TYPE_INK = QColor("#8a8a8a")
GRID = 10
MIME = "application/x-asm2rtl-block"

LIBRARY = [
    ("Sources", ["inport", "constant"]),
    ("Math", ["gain", "sum", "product", "shift"]),
    ("Discrete", ["delay"]),
    ("Logic and routing", ["compare", "logic", "switch"]),
    ("Ranges", ["saturation", "convert"]),
    ("Sinks", ["outport"]),
]

# kind: list of (parameter, label, choices or None for text, or bool)
FIELDS = {
    "inport": [("type", "Type", None)],
    "constant": [("value", "Value", None), ("type", "Type", None)],
    "gain": [("gain", "Gain", None)],
    "sum": [("signs", "Signs", None)],
    "product": [],
    "delay": [("initial", "Initial value", None), ("type", "Type", None),
              ("enable", "Enable input", bool), ("reset", "Reset input", bool)],
    "switch": [],
    "compare": [("op", "Operator", dp.OPS)],
    "convert": [("type", "Type", None), ("overflow", "On overflow", ("wrap", "saturate"))],
    "saturation": [("lower", "Lower limit", None), ("upper", "Upper limit", None)],
    "shift": [("direction", "Direction", ("left", "right")), ("bits", "Bits", None)],
    "logic": [("op", "Operator", dp.LOGIC), ("inputs", "Inputs", None)],
    "outport": [],
}

HELP = {
    "inport": "A module input, or a signal of the control plane if one has this name.",
    "outport": "A module output, or drives a signal of the control plane if one has this name.",
    "constant": "Type may be left blank: it is then as small as the value needs.",
    "gain": "Multiplies by a whole number. The output grows so nothing overflows.",
    "sum": "One sign per input, such as ++ or +-+. The output grows so nothing overflows.",
    "product": "The output grows so nothing overflows.",
    "delay": "z⁻¹: the input of the last clock cycle. Inside a feedback loop it needs a type.",
    "switch": "Passes input 1 while the middle input is not 0, otherwise input 3.",
    "compare": "1 if the comparison holds, otherwise 0.",
    "logic": "Inputs are true when not 0.",
    "convert": "Cuts the value to a type: wrap keeps the low bits, saturate clamps.",
    "saturation": "Clamps the value between the limits.",
    "shift": "Right shifts round down (toward minus infinity).",
}


def size(kind):
    return {"inport": (36, 20), "outport": (36, 20), "sum": (34, 34), "constant": (50, 30),
            "gain": (44, 40), "logic": (50, 44), "switch": (50, 60)}.get(kind, (50, 44))


class BlockItem(QGraphicsItem):
    def __init__(self, block, scene):
        super().__init__()
        self.block, self.data_scene, self.problem = block, scene, None
        self.type_text = ""
        self.setFlags(QGraphicsItem.GraphicsItemFlag.ItemIsMovable
                      | QGraphicsItem.GraphicsItemFlag.ItemIsSelectable
                      | QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges)
        self.setPos(block.x, block.y)
        self.setZValue(1)

    # ---- geometry
    def half(self):
        w, h = size(self.block.kind)
        n = len(dp.inputs(self.block))
        if self.block.kind == "sum":
            d = max(w, 16 * n)
            return d / 2, d / 2
        return w / 2, max(h, 20 * n) / 2

    def body(self):
        w, h = self.half()
        return QRectF(-w, -h, 2 * w, 2 * h)

    def boundingRect(self):
        r = self.body().adjusted(-10, -6, 10, 6)
        return r.united(QRectF(-80, r.bottom(), 160, 18))

    def shape(self):
        path = QPainterPath()
        path.addRect(self.body().adjusted(-8, -4, 8, 4))
        return path

    def input_point(self, port):
        w, h = self.half()
        n = len(dp.inputs(self.block))
        y = -h + (2 * h) * (port + 0.5) / n
        if self.block.kind == "sum":                # on the circle
            return self.mapToScene(QPointF(-math.sqrt(max(w * w - y * y, 0)), y))
        return self.mapToScene(QPointF(-w, y))

    def input_side(self, port):
        """Direction a wire comes in from: left, top or bottom."""
        return "left"

    def output_point(self):
        return self.mapToScene(QPointF(self.half()[0], 0))

    def port_at(self, scene_pos):
        """('out', 0) or ('in', port) near a point, else None."""
        if QLineF(self.output_point(), scene_pos).length() < 9 and self.block.kind != "outport":
            return ("out", 0)
        for port in range(len(dp.inputs(self.block))):
            if QLineF(self.input_point(port), scene_pos).length() < 9:
                return ("in", port)
        return None

    # ---- drawing
    def paint(self, painter, option, widget=None):
        b, k = self.block, self.block.kind
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        colour = BAD if self.problem else SELECTED if self.isSelected() else INK
        pen = QPen(colour, 2 if self.isSelected() or self.problem else 1.2)
        painter.setPen(pen)
        painter.setBrush(QBrush(PAPER))
        r = self.body()
        if k == "sum":
            painter.drawEllipse(r)
        elif k == "gain":
            painter.drawPolygon(QPolygonF([r.topLeft(), QPointF(r.right(), 0), r.bottomLeft()]))
        elif k in ("inport", "outport"):
            painter.drawRoundedRect(r, 7, 7)
        else:
            painter.drawRect(r)
        font = QFont(painter.font())
        font.setPointSizeF(9)
        painter.setFont(font)
        painter.setPen(QPen(INK))
        self.draw_symbol(painter, r)
        # chevrons on the ports, as Simulink draws them
        painter.setPen(QPen(colour, 1.2))
        for port in range(len(dp.inputs(b))):
            self.chevron(painter, self.mapFromScene(self.input_point(port)), self.input_side(port), True)
        if k != "outport":
            self.chevron(painter, QPointF(r.right(), 0), "right", False)
        # name below
        small = QFont(font)
        small.setPointSizeF(8.5)
        painter.setFont(small)
        painter.setPen(QPen(BAD if self.problem else INK))
        painter.drawText(QRectF(-80, r.bottom() + 3, 160, 14), Qt.AlignmentFlag.AlignHCenter, b.name)

    def chevron(self, painter, at, side, inward):
        """The small arrowhead Simulink draws on a port that has no wire yet."""
        d = 4
        if inward and self.data_scene.plane.source(self.block.id, self.port_index(at)) is not None:
            return
        if not inward and any(w.src == self.block.id for w in self.data_scene.plane.wires):
            return
        tip = {"left": at, "right": at + QPointF(6, 0), "top": at, "bottom": at}[side]
        back = {"left": QPointF(-5, 0), "right": QPointF(-5, 0), "top": QPointF(0, -5),
                "bottom": QPointF(0, 5)}[side]
        across = QPointF(back.y(), back.x()) * (d / 5)
        painter.drawPolyline(QPolygonF([tip + back + across, tip, tip + back - across]))

    def port_index(self, at):
        for port in range(len(dp.inputs(self.block))):
            if QLineF(self.mapFromScene(self.input_point(port)), at).length() < 1:
                return port
        return -1

    def draw_symbol(self, painter, r):
        b, k, p = self.block, self.block.kind, self.block.params
        centre = Qt.AlignmentFlag.AlignCenter
        if k in ("inport", "outport"):
            ports = [o for o in self.data_scene.plane.blocks.values() if o.kind == k]
            number = sorted(ports, key=lambda o: o.id).index(b) + 1 if b in ports else 1
            painter.drawText(r, centre, str(number))
        elif k == "sum":
            for port, s in enumerate(dp.signs(b)):
                at = self.mapFromScene(self.input_point(port))
                painter.drawText(QRectF(at.x() + 3, at.y() - 7, 12, 14), centre, s)
        elif k == "gain":
            painter.drawText(r.adjusted(2, 0, -14, 0), centre, p.get("gain", ""))
        elif k == "constant":
            text = p.get("value", "")
            painter.drawText(r, centre, text + (f"\n{p['type']}" if p.get("type") else ""))
        elif k == "product":
            painter.drawText(r, centre, "×")
        elif k == "delay":
            painter.drawText(QRectF(r.left(), r.top(), r.width(), r.height() / 2 + 2),
                             Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignBottom, "1")
            painter.drawLine(QPointF(r.center().x() - 8, 0), QPointF(r.center().x() + 8, 0))
            painter.drawText(QRectF(r.left(), 0, r.width(), r.height() / 2),
                             Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, "z")
            labels = dp.inputs(b)
            for port, label in enumerate(labels):
                if label:
                    at = self.mapFromScene(self.input_point(port))
                    painter.drawText(QRectF(at.x() + 3, at.y() - 6, 30, 12), Qt.AlignmentFlag.AlignLeft,
                                     label[0])
        elif k == "switch":
            top, mid, bottom = (self.mapFromScene(self.input_point(i)) for i in range(3))
            out = QPointF(r.right(), 0)
            pivot = QPointF(r.center().x() + 6, 0)
            painter.drawLine(QPointF(r.left() + 8, top.y()), QPointF(r.center().x() - 8, top.y()))
            painter.drawLine(QPointF(r.left() + 8, bottom.y()), QPointF(r.center().x() - 8, bottom.y()))
            painter.drawLine(QPointF(r.center().x() - 8, top.y()), pivot)
            painter.drawLine(pivot, out)
            painter.drawText(QRectF(r.left() + 7, mid.y() - 7, 30, 14), Qt.AlignmentFlag.AlignLeft, "≠0")
        elif k == "compare":
            painter.drawText(r, centre, p.get("op", ""))
        elif k == "logic":
            painter.drawText(r, centre, p.get("op", ""))
        elif k == "convert":
            painter.drawText(r, centre, f"{p.get('type', '')}\n{'sat' if p.get('overflow') == 'saturate' else 'wrap'}")
        elif k == "shift":
            arrow = "<<" if p.get("direction") == "left" else ">>"
            painter.drawText(r, centre, f"{arrow} {p.get('bits', '')}")
        elif k == "saturation":
            c = r.center()
            w = r.width() * 0.32
            painter.drawPolyline(QPolygonF([c + QPointF(-w, w * 0.6), c + QPointF(-w * 0.4, w * 0.6),
                                            c + QPointF(w * 0.4, -w * 0.6), c + QPointF(w, -w * 0.6)]))
            painter.setPen(QPen(TYPE_INK, 0.8))
            painter.drawLine(c + QPointF(-w, 0), c + QPointF(w, 0))
            painter.drawLine(c + QPointF(0, -w * 0.8), c + QPointF(0, w * 0.8))

    def itemChange(self, change, value):
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionChange:
            return QPointF(round(value.x() / GRID) * GRID, round(value.y() / GRID) * GRID)
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionHasChanged:
            self.block.x, self.block.y = self.pos().x(), self.pos().y()
            self.data_scene.reroute(self.block.id)
        return super().itemChange(change, value)


class WireItem(QGraphicsPathItem):
    def __init__(self, wire):
        super().__init__()
        self.wire = wire
        self.label = ""
        self.setFlags(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable)
        self.setZValue(0)

    def route(self, src, dst, lane=0):
        a = src.output_point()
        b = dst.input_point(self.wire.port)
        side = dst.input_side(self.wire.port)
        path = QPainterPath(a)
        if side != "left":
            path.lineTo(b.x(), a.y()) if a.x() < b.x() - 4 else None
            if a.x() >= b.x() - 4:
                path.lineTo(a.x() + 12, a.y())
                y = b.y() - 20 if side == "top" else b.y() + 20
                path.lineTo(a.x() + 12, y)
                path.lineTo(b.x(), y)
            path.lineTo(b)
            end = QPointF(0, 1 if side == "top" else -1)
        elif b.x() - a.x() >= 20:
            mid = b.x() - 16 - 8 * lane
            mid = min(max(mid, a.x() + 10), b.x() - 10)
            path.lineTo(mid, a.y())
            path.lineTo(mid, b.y())
            path.lineTo(b)
            end = QPointF(1, 0)
        else:   # feedback: out to the right, under both blocks, back in from the left
            low = max(src.sceneBoundingRect().bottom(), dst.sceneBoundingRect().bottom()) + 12
            path.lineTo(a.x() + 15, a.y())
            path.lineTo(a.x() + 15, low)
            path.lineTo(b.x() - 15, low)
            path.lineTo(b.x() - 15, b.y())
            path.lineTo(b)
            end = QPointF(1, 0)
        self.end, self.direction, self.start = b, end, a
        self.setPath(path)

    def boundingRect(self):
        return super().boundingRect().adjusted(-8, -16, 40, 8)

    def shape(self):
        from PyQt6.QtGui import QPainterPathStroker
        stroker = QPainterPathStroker()
        stroker.setWidth(8)
        return stroker.createStroke(self.path())

    def paint(self, painter, option, widget=None):
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        colour = SELECTED if self.isSelected() else INK
        painter.setPen(QPen(colour, 2 if self.isSelected() else 1.1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(self.path())
        d, e = self.direction, self.end
        normal = QPointF(-d.y(), d.x())
        painter.setBrush(QBrush(colour))
        painter.drawPolygon(QPolygonF([e, e - d * 8 + normal * 3.5, e - d * 8 - normal * 3.5]))
        if self.label:
            font = QFont(painter.font())
            font.setPointSizeF(7.5)
            painter.setFont(font)
            painter.setPen(QPen(TYPE_INK))
            painter.drawText(QPointF(self.start.x() + 6, self.start.y() - 3), self.label)


class DataScene(QGraphicsScene):
    edited = pyqtSignal(object)         # key for undo grouping, or None
    selection = pyqtSignal(object)      # the one selected block, or None

    def __init__(self):
        super().__init__()
        self.plane, self.items_by_id, self.wire_items = DataPlane(), {}, []
        self.dragging_wire, self.temp = None, None
        self.moved = False
        self.selectionChanged.connect(self._selection)
        self.setBackgroundBrush(QBrush(PAPER))

    def load(self, plane, selected=()):
        self.blockSignals(True)
        self.clear()
        self.blockSignals(False)
        self.plane = plane
        self.items_by_id, self.wire_items = {}, []
        for b in plane.blocks.values():
            item = BlockItem(b, self)
            self.addItem(item)
            self.items_by_id[b.id] = item
            item.setSelected(b.id in selected)
        for w in plane.wires:
            item = WireItem(w)
            self.addItem(item)
            self.wire_items.append(item)
        self.reroute()
        self.setSceneRect(self.itemsBoundingRect().adjusted(-400, -300, 400, 300))

    def reroute(self, bid=None):
        """Wires that come into the same column take separate lanes, one per source, so the vertical
        runs of different signals do not lie on top of each other; a signal's branches share one."""
        items = self.items_by_id
        channels = {}
        for item in self.wire_items:
            w = item.wire
            if w.src in items and w.dst in items:
                key = round(items[w.dst].input_point(w.port).x())
                channels.setdefault(key, set()).add(w.src)
        lanes = {}
        for key, sources in channels.items():
            for i, src in enumerate(sorted(sources, key=lambda s: -items[s].output_point().y())):
                lanes[key, src] = i
        for item in self.wire_items:
            w = item.wire
            if bid is None or bid in (w.src, w.dst) or True:
                if w.src in items and w.dst in items:
                    key = round(items[w.dst].input_point(w.port).x())
                    item.route(items[w.src], items[w.dst], lanes.get((key, w.src), 0))

    def show_analysis(self, analysis, problems):
        bad = {p.block[1] for p in problems if p.severity == "error" and isinstance(p.block, tuple)}
        for bid, item in self.items_by_id.items():
            item.problem = bid in bad
            item.update()
        for item in self.wire_items:
            t = analysis.types.get(item.wire.src) if analysis else None
            text = str(t) if t else ""
            if text != item.label:
                item.label = text
                item.update()

    def _selection(self):
        blocks = self.selected_blocks()
        self.selection.emit(blocks[0] if len(blocks) == 1 else None)

    def selected_blocks(self):
        return [i.block for i in self.selectedItems() if isinstance(i, BlockItem)]

    def add_block(self, kind, at):
        b = dp.new_block(self.plane, kind, round(at.x() / GRID) * GRID, round(at.y() / GRID) * GRID)
        self.load(self.plane, {b.id})
        self.edited.emit(None)
        return b

    def delete_selected(self):
        chosen = self.selectedItems()
        if not chosen:
            return
        for item in chosen:
            if isinstance(item, WireItem) and item.wire in self.plane.wires:
                self.plane.wires.remove(item.wire)
        for item in chosen:
            if isinstance(item, BlockItem) and item.block.id in self.plane.blocks:
                dp.remove(self.plane, item.block.id)
        self.load(self.plane)
        self.edited.emit(None)

    def block_at(self, pos):
        for item in self.items(pos):
            if isinstance(item, BlockItem):
                return item
        for item in self.items_by_id.values():
            if item.port_at(pos):
                return item
        return None

    # ---- drawing wires
    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.scenePos()
            for item in self.items_by_id.values():
                port = item.port_at(pos)
                if port and port[0] == "out":
                    self.dragging_wire = item
                    self.temp = self.addPath(QPainterPath(), QPen(SELECTED, 1.2, Qt.PenStyle.DashLine))
                    event.accept()
                    return
        self.moved = False
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.dragging_wire is not None:
            a = self.dragging_wire.output_point()
            path = QPainterPath(a)
            path.lineTo(event.scenePos())
            self.temp.setPath(path)
            return
        if event.buttons() & Qt.MouseButton.LeftButton:
            self.moved = True
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self.dragging_wire is not None:
            src = self.dragging_wire
            self.removeItem(self.temp)
            self.dragging_wire = self.temp = None
            target = self.block_at(event.scenePos())
            if target is not None and target is not src:
                port = target.port_at(event.scenePos())
                ports = range(len(dp.inputs(target.block)))
                if port and port[0] == "in":
                    chosen = port[1]
                else:
                    free = [p for p in ports if self.plane.source(target.block.id, p) is None]
                    chosen = free[0] if free else None
                if chosen is not None:
                    dp.connect(self.plane, src.block.id, target.block.id, chosen)
                    self.load(self.plane, {target.block.id})
                    self.edited.emit(None)
            return
        super().mouseReleaseEvent(event)
        if self.moved and self.selected_blocks():
            self.moved = False
            self.setSceneRect(self.sceneRect().united(self.itemsBoundingRect().adjusted(-200, -200, 200, 200)))
            self.edited.emit("move")


class DataView(QGraphicsView):
    MIN_ZOOM, MAX_ZOOM = 0.2, 4.0
    zoomed = pyqtSignal(float)

    def __init__(self, scene):
        super().__init__(scene)
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setDragMode(QGraphicsView.DragMode.RubberBandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setAcceptDrops(True)
        self.panning = None

    def zoom(self, factor):
        now = self.transform().m11()
        factor = min(max(now * factor, self.MIN_ZOOM), self.MAX_ZOOM) / now
        self.scale(factor, factor)
        self.zoomed.emit(self.transform().m11())

    def actual_size(self):
        self.zoom(1 / self.transform().m11())

    def fit(self):
        rect = self.scene().itemsBoundingRect()
        if rect.isEmpty():
            self.resetTransform()
            self.zoomed.emit(1.0)
            return
        self.fitInView(rect.adjusted(-40, -40, 40, 40), Qt.AspectRatioMode.KeepAspectRatio)
        if self.transform().m11() > 1.5:
            self.resetTransform()
            self.scale(1.5, 1.5)
            self.centerOn(rect.center())
        self.zoomed.emit(self.transform().m11())

    def wheelEvent(self, event):
        if event.modifiers() & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier):
            self.zoom(1.0015 ** event.angleDelta().y())
        else:
            super().wheelEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.MiddleButton:
            self.panning = event.position()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.panning is not None:
            d = event.position() - self.panning
            self.panning = event.position()
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() - int(d.x()))
            self.verticalScrollBar().setValue(self.verticalScrollBar().value() - int(d.y()))
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self.panning is not None:
            self.panning = None
            self.unsetCursor()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            self.scene().delete_selected()
            return
        super().keyPressEvent(event)

    def dragEnterEvent(self, event):
        event.acceptProposedAction() if event.mimeData().hasFormat(MIME) else event.ignore()

    def dragMoveEvent(self, event):
        event.acceptProposedAction() if event.mimeData().hasFormat(MIME) else event.ignore()

    def dropEvent(self, event):
        kind = bytes(event.mimeData().data(MIME)).decode()
        self.scene().add_block(kind, self.mapToScene(event.position().toPoint()))
        event.acceptProposedAction()


class Library(QListWidget):
    """Blocks by group. Drag one onto the diagram, or double-click to add it in the middle."""
    chosen = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self.setDragEnabled(True)
        for group, kinds in LIBRARY:
            head = QListWidgetItem(group)
            font = head.font()
            font.setBold(True)
            head.setFont(font)
            head.setFlags(Qt.ItemFlag.NoItemFlags)
            self.addItem(head)
            for k in kinds:
                item = QListWidgetItem("   " + dp.KINDS[k][0])
                item.setData(Qt.ItemDataRole.UserRole, k)
                item.setToolTip(HELP.get(k, ""))
                self.addItem(item)
        self.itemDoubleClicked.connect(lambda i: i.data(Qt.ItemDataRole.UserRole)
                                       and self.chosen.emit(i.data(Qt.ItemDataRole.UserRole)))
        self.setMaximumWidth(170)

    def startDrag(self, actions):
        item = self.currentItem()
        kind = item.data(Qt.ItemDataRole.UserRole) if item else None
        if not kind:
            return
        data = QMimeData()
        data.setData(MIME, kind.encode())
        drag = QDrag(self)
        drag.setMimeData(data)
        drag.exec(Qt.DropAction.CopyAction)


class DataPane(QWidget):
    """Library at the left, diagram at the right."""

    def __init__(self):
        super().__init__()
        self.scene = DataScene()
        self.view = DataView(self.scene)
        self.library = Library()
        self.library.chosen.connect(self.add_in_middle)
        hint = QLabel("Drag blocks from the library. Drag from a block's output (right side) to "
                      "an input to wire it. One step is one clock cycle.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: gray; padding: 2px 4px;")
        right = QWidget()
        column = QVBoxLayout(right)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        column.addWidget(hint)
        column.addWidget(self.view)
        split = QSplitter()
        split.addWidget(self.library)
        split.addWidget(right)
        split.setStretchFactor(1, 1)
        split.setSizes([150, 700])
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(split)

    def add_in_middle(self, kind):
        at = self.view.mapToScene(self.view.viewport().rect().center())
        taken = [QPointF(b.x, b.y) for b in self.scene.plane.blocks.values()]
        while any(QLineF(at, t).length() < 40 for t in taken):
            at += QPointF(20, 20)
        self.scene.add_block(kind, at)


class DataBlockPanel(QWidget):
    """Name and parameters of the selected data plane block."""
    changed = pyqtSignal(str)       # key for undo grouping

    def __init__(self):
        super().__init__()
        self.block, self.widgets = None, {}
        self.layout_ = QVBoxLayout(self)
        self.title = QLabel()
        font = self.title.font()
        font.setBold(True)
        self.title.setFont(font)
        self.layout_.addWidget(self.title)
        self.form_host = QWidget()
        self.layout_.addWidget(self.form_host)
        self.info = QLabel(wordWrap=True)
        self.info.setStyleSheet("color: gray;")
        self.layout_.addWidget(self.info)
        self.layout_.addStretch()

    def show_block(self, block, type_text=""):
        self.block = block
        old = self.form_host.layout()
        if old is not None:
            QWidget().setLayout(old)        # drop the old form
        form = QFormLayout(self.form_host)
        self.widgets = {}
        self.title.setText(dp.KINDS[block.kind][0])
        name = QLineEdit(block.name)
        name.textEdited.connect(lambda t: self._set("name", t.strip()))
        form.addRow("Name", name)
        self.widgets["name"] = name
        for key, label, choices in FIELDS.get(block.kind, []):
            value = block.params.get(key, "")
            if choices is bool:
                w = QCheckBox()
                w.setChecked(bool(value))
                w.toggled.connect(lambda on, k=key: self._set(k, on))
            elif choices:
                w = QComboBox()
                w.addItems(choices)
                w.setCurrentText(str(value))
                w.currentTextChanged.connect(lambda t, k=key: self._set(k, t))
            else:
                w = QLineEdit(str(value))
                w.textEdited.connect(lambda t, k=key: self._set(k, t.strip()))
            form.addRow(label, w)
            self.widgets[key] = w
        self.set_type(type_text)

    def set_type(self, type_text):
        if self.block is None:
            return
        out = f"Output type: {type_text}" if type_text else ""
        self.info.setText("\n\n".join(x for x in (out, HELP.get(self.block.kind, "")) if x))

    def _set(self, key, value):
        if self.block is None:
            return
        if key == "name":
            self.block.name = value
        else:
            self.block.params[key] = value
        self.changed.emit(f"{self.block.id}.{key}")
