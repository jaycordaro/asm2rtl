"""The control plane as a state graph: states, and arrows for the transitions between them.

The chart stays the one source. The graph is made from it (asm_fsm.py), and what is edited here is
written back to the chart one state at a time, so the rest of the chart keeps its shape."""
import html
import math

from PyQt6.QtCore import QPointF, QRectF, Qt, pyqtSignal
from PyQt6.QtGui import QBrush, QColor, QFont, QFontMetricsF, QPainter, QPainterPath, QPainterPathStroker, QPen, QPolygonF
from PyQt6.QtWidgets import (QCheckBox, QComboBox, QFormLayout, QGraphicsItem, QGraphicsScene, QHBoxLayout,
                             QHeaderView, QLabel, QLineEdit, QPlainTextEdit, QPushButton, QTableWidget,
                             QTableWidgetItem, QVBoxLayout, QWidget)

from asm_fsm import FsmError, Rule, Transition, moves_of
from asm_model import split_actions
from canvas import mono
from dataplane_view import DataView

PAPER, INK, DIM = QColor("#f7f8fa"), QColor("#20242b"), QColor("#5b6472")
FILL, EDGE, WIRE = QColor("#dbe8fd"), QColor("#3e6fc4"), QColor("#75839b")
SELECTED, BAD = QColor("#1f6feb"), QColor("#d1242f")
LABELS = 16                     # arrows; with more, the conditions are in the tooltips and the table
DO_ONLY = "(do only)"
GRID = 10


def short(text, n):
    text = " ".join(text.split())
    return text if len(text) <= n else text[:n - 1] + "…"


def one_line(actions):
    return "; ".join(source for source, _, _ in split_actions(actions))


def says(t):
    """A transition as text: condition / actions."""
    return (t.condition or "always") + (f" / {one_line(t.actions)}" if t.actions.strip() else "")


class StateItem(QGraphicsItem):
    def __init__(self, block, graph):
        super().__init__()
        self.block, self.graph = block, graph
        self.name_font, self.small = QFont(mono(12)), QFont(mono(9))
        self.setFlags(QGraphicsItem.GraphicsItemFlag.ItemIsMovable | QGraphicsItem.GraphicsItemFlag.ItemIsSelectable
                      | QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges)
        self.setZValue(2)
        self.problem = False
        self.measure()

    def measure(self):
        self.prepareGeometryChange()
        found = [source for source, _, _ in split_actions(self.block.actions)]
        self.lines = [short(x, 28) for x in found[:3]] + ([f"… {len(found) - 3} more"] if len(found) > 3 else [])
        big, small = QFontMetricsF(self.name_font), QFontMetricsF(self.small)
        w = max([big.horizontalAdvance(self.block.name), *(small.horizontalAdvance(x) for x in self.lines)]) + 34
        h = 32 + (len(self.lines) * small.height() + 4 if self.lines else 0)
        self.rect = QRectF(-w / 2, -h / 2, w, h)
        self.setToolTip("<br>".join(html.escape(x) for x in found[:20]))

    def dot(self):
        return QPointF(self.rect.right(), 0)

    def boundingRect(self):
        return self.rect.adjusted(-6, -6, 8, 6)

    def paint(self, p, option, widget=None):
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        edge = BAD if self.problem else SELECTED if self.isSelected() else EDGE
        p.setPen(QPen(edge, 2.2 if self.isSelected() or self.problem else 1.4))
        p.setBrush(FILL)
        p.drawRoundedRect(self.rect, 15, 15)
        if self.graph.chart.reset_state == self.block.id:
            p.setPen(QPen(edge, 1))
            p.drawRoundedRect(self.rect.adjusted(3, 3, -3, -3), 12, 12)
        p.setPen(INK)
        p.setFont(self.name_font)
        top = QRectF(self.rect.left(), self.rect.top() + (4 if self.lines else 0), self.rect.width(), 28 if self.lines else 32)
        p.drawText(top, Qt.AlignmentFlag.AlignCenter, self.block.name)
        p.setFont(self.small)
        p.setPen(DIM)
        y, step = top.bottom(), QFontMetricsF(self.small).height()
        for x in self.lines:
            p.drawText(QRectF(self.rect.left(), y, self.rect.width(), step), Qt.AlignmentFlag.AlignCenter, x)
            y += step
        if not self.graph.exporting:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(edge)
            p.drawEllipse(self.dot(), 4, 4)

    def itemChange(self, change, value):
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionChange:
            return QPointF(round(value.x() / GRID) * GRID, round(value.y() / GRID) * GRID)
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionHasChanged:
            self.graph.draw_arrows()
        return super().itemChange(change, value)


class ArrowItem(QGraphicsItem):
    """All transitions from one state to another, or the arrow that marks the reset state."""

    def __init__(self, src, dst, transitions, points, lines, at):
        super().__init__()
        self.src, self.dst, self.transitions = src, dst, transitions
        self.path = QPainterPath(points[0])
        for q in points[1:]:
            self.path.lineTo(q)
        end = points[-1]
        back = next((q for q in reversed(points) if math.hypot(q.x() - end.x(), q.y() - end.y()) > 7), points[0])
        angle = math.atan2(end.y() - back.y(), end.x() - back.x())
        self.head = QPolygonF([end, *(end - QPointF(10 * math.cos(angle + s), 10 * math.sin(angle + s))
                                      for s in (0.4, -0.4))])
        stroker = QPainterPathStroker()
        stroker.setWidth(10)
        self.hit = stroker.createStroke(self.path)
        self.lines, self.small = lines, QFont(mono(9))
        m = QFontMetricsF(self.small)
        w = max((m.horizontalAdvance(x) for x in lines), default=0) + 8
        h = m.height() * len(lines)
        self.box = QRectF(at.x() - w / 2, at.y() - h / 2, w, h) if lines else QRectF()
        self.setZValue(1)
        if transitions:
            self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable)
            self.setToolTip("<br>".join(html.escape(short(says(t), 200)) for t in transitions[:12])
                            + "<br>…" * (len(transitions) > 12))

    def boundingRect(self):
        return self.hit.boundingRect().united(self.head.boundingRect()).united(self.box).adjusted(-3, -3, 3, 3)

    def shape(self):
        shape = QPainterPath(self.hit)
        shape.addRect(self.box)
        return shape

    def paint(self, p, option, widget=None):
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        color = SELECTED if self.isSelected() else WIRE
        p.setPen(QPen(color, 2.2 if self.isSelected() else 1.4))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(self.path)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(color)
        p.drawPolygon(self.head)
        if self.lines:
            p.setBrush(PAPER)
            p.drawRect(self.box)
            p.setFont(self.small)
            p.setPen(SELECTED if self.isSelected() else DIM)
            p.drawText(self.box, Qt.AlignmentFlag.AlignCenter, "\n".join(self.lines))


def curve(*c):
    n, out = len(c) - 1, []
    for i in range(61):
        t = i / 60
        f = [math.comb(n, k) * t ** k * (1 - t) ** (n - k) for k in range(n + 1)]
        out.append(QPointF(sum(a * q.x() for a, q in zip(f, c)), sum(a * q.y() for a, q in zip(f, c))))
    return out


def outside(points, a, b):
    """The part of a line between two states that is outside both."""
    def inside(q, item):
        return item.rect.adjusted(-2, -2, 2, 2).translated(item.pos()).contains(q)
    half = len(points) // 2
    first = next((i for i in range(half, -1, -1) if inside(points[i], a)), -1) + 1
    last = next((i for i in range(half, len(points)) if inside(points[i], b)), len(points)) - 1
    return points[first:last + 1] if last > first else points


class FsmScene(QGraphicsScene):
    picked = pyqtSignal()                   # the selection changed
    linked = pyqtSignal(int, int)           # an arrow was drawn between two states
    moved = pyqtSignal()
    wanted = pyqtSignal(QPointF)            # double-click on empty space: a new state here
    removal = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.setBackgroundBrush(QBrush(PAPER))
        self.chart, self.states, self.arrows, self.moves = None, {}, [], {}
        self.trouble, self.exporting, self.loading = "", False, False
        self.pulled = self.line = None
        self.selectionChanged.connect(lambda: None if self.loading else self.picked.emit())

    # ---- building
    def load(self, chart, selected=None):
        """Draw a chart. `selected`: the block id of a state to select."""
        self.loading = True
        self.clear()
        self.chart, self.states, self.arrows, self.moves, self.trouble = chart, {}, [], {}, ""
        self.pulled = self.line = None
        try:
            for b in chart.states():
                self.moves[b.id] = moves_of(chart, b.id)
            names = [b.name for b in chart.states()]
            if len(set(names)) < len(names):
                raise FsmError("Two states have the same name")
        except FsmError as err:
            self.trouble = str(err)
            text = self.addText(f"This chart cannot be shown as a state graph yet.\n{err}")
            text.setDefaultTextColor(DIM)
            self.loading = False
            self.setSceneRect(self.itemsBoundingRect().adjusted(-40, -40, 40, 40))
            return
        for b in chart.ordered_states():
            self.states[b.id] = StateItem(b, self)
        self.place()
        for item in self.states.values():
            self.addItem(item)
        self.draw_arrows()
        if selected in self.states:
            self.states[selected].setSelected(True)
        self.loading = False
        self.setSceneRect(self.itemsBoundingRect().adjusted(-300, -200, 300, 200))

    def place(self):
        """Where the user put them, or around an ellipse wide enough for the names and conditions."""
        items = list(self.states.values())
        known = {i: self.chart.fsm_places[str(i.block.id)] for i in items if str(i.block.id) in self.chart.fsm_places}
        if known:
            for item, (x, y) in known.items():
                item.setPos(x, y)
            x = max(p[0] for p in known.values()) + 220
            y = min(p[1] for p in known.values())
            for item in items:
                if item not in known:
                    item.setPos(x, y)
                    y += item.rect.height() + 60
            return
        arrows = len({(s, t.to) for s, (_, ts) in self.moves.items() for t in ts})
        side, gap = (130, 70) if arrows <= LABELS else (40, 40)
        radius = 70 + 14 * len(items)
        while True:
            for i, item in enumerate(items):
                angle = math.pi + 2 * math.pi * i / len(items)
                item.setPos(1.8 * radius * math.cos(angle), radius * math.sin(angle))
            rects = [i.rect.translated(i.pos()) for i in items]
            if radius > 6000 or not any(a.adjusted(-side, -gap, side, gap).intersects(b)
                                        for n, a in enumerate(rects) for b in rects[n + 1:]):
                return
            radius *= 1.12

    def remember_places(self):
        self.chart.fsm_places = {str(i): [s.pos().x(), s.pos().y()] for i, s in self.states.items()}

    def draw_arrows(self):
        if len(self.states) != len(self.moves):
            return
        chosen = {(a.src, a.dst) for a in self.arrows if a.isSelected()}
        blocked, self.loading = self.loading, True
        for a in self.arrows:
            self.removeItem(a)
        self.arrows = []
        ids = {s.block.name: i for i, s in self.states.items()}
        groups = {}
        for i, (_, transitions) in self.moves.items():
            for t in transitions:
                if t.to in ids:
                    groups.setdefault((i, ids[t.to]), []).append(t)
        labels = len(groups) <= LABELS
        middle = QPointF(sum(s.pos().x() for s in self.states.values()), sum(s.pos().y() for s in self.states.values())) \
            / max(len(self.states), 1)
        for (i, j), found in groups.items():
            a, b = self.states[i], self.states[j]
            points = self.loop(a, middle) if a is b else self.between(a, b)
            lines = [short(says(t), 38) for t in found[:2]] + ([f"+{len(found) - 2} more"] if len(found) > 2 else [])
            lines = [] if not labels or lines == ["always"] else lines
            at = points[30]
            if a is b:
                at = at + QPointF(0, (-1 if at.y() < a.pos().y() else 1) * (8 * len(lines) + 1))
            self.arrows.append(ArrowItem(i, j, found, outside(points, a, b), lines, at))
        if self.chart.reset_state in self.states:
            item = self.states[self.chart.reset_state]
            end = item.pos() + QPointF(item.rect.left() - 2, 0)
            far = end - QPointF(44, 26)
            self.arrows.append(ArrowItem(None, self.chart.reset_state, [], [far + (end - far) * (k / 60) for k in range(61)],
                                         ["reset"], far - QPointF(22, 4)))
        for a in self.arrows:
            self.addItem(a)
            a.setSelected((a.src, a.dst) in chosen)
        self.loading = blocked

    def between(self, a, b):
        p, q = a.pos(), b.pos()
        d = q - p
        length = math.hypot(d.x(), d.y()) or 1
        bow = 16 + 0.12 * length            # to its own side, so that there and back are two lines
        return curve(p, (p + q) / 2 + QPointF(-d.y(), d.x()) * (bow / length), q)

    def loop(self, item, middle):
        up = -1 if item.pos().y() <= middle.y() + 1 else 1
        p = item.pos() + QPointF(0, up * item.rect.height() / 2)
        return curve(p + QPointF(-14, -up * 6), p + QPointF(-34, up * 52), p + QPointF(34, up * 52), p + QPointF(14, -up * 6))

    def show_problems(self, problems):
        bad = {p.block for p in problems if p.severity == "error"}
        for i, item in self.states.items():
            if item.problem != (i in bad):
                item.problem = i in bad
                item.update()

    # ---- what is selected
    def selected_state(self):
        """(block id, name of the state its selected arrow leads to), or (None, None)."""
        for item in self.selectedItems():
            if isinstance(item, StateItem):
                return item.block.id, None
            if isinstance(item, ArrowItem):
                return item.src, self.states[item.dst].block.name
        return None, None

    def delete_selected(self):
        if self.selectedItems():
            self.removal.emit()

    # ---- the mouse
    def state_at(self, pos):
        return next((s for s in self.states.values() if s.rect.translated(s.pos()).contains(pos)), None)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            for s in self.states.values():
                away = event.scenePos() - s.pos() - s.dot()
                if math.hypot(away.x(), away.y()) < 9:
                    self.pulled = s
                    self.line = self.addPath(QPainterPath(), QPen(SELECTED, 1.4, Qt.PenStyle.DashLine))
                    event.accept()
                    return
        self.before = {i: s.pos() for i, s in self.states.items()}
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.pulled is not None:
            path = QPainterPath(self.pulled.pos() + self.pulled.dot())
            path.lineTo(event.scenePos())
            self.line.setPath(path)
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self.pulled is not None:
            src, self.pulled = self.pulled, None
            self.removeItem(self.line)
            self.line = None
            target = self.state_at(event.scenePos())
            if target is not None:
                self.linked.emit(src.block.id, target.block.id)
            return
        super().mouseReleaseEvent(event)
        if any(self.states[i].pos() != p for i, p in getattr(self, "before", {}).items() if i in self.states):
            self.remember_places()
            self.moved.emit()

    def mouseDoubleClickEvent(self, event):
        if self.state_at(event.scenePos()) is None and not self.trouble:
            self.wanted.emit(event.scenePos())
        else:
            super().mouseDoubleClickEvent(event)


class FsmView(DataView):
    """Zoom, pan and delete work as on the data plane."""

    def dragEnterEvent(self, event):
        event.ignore()

    def fit(self):
        scene = self.scene()
        super().fit()
        if scene.states:
            self.centerOn(scene.itemsBoundingRect().center())


class FsmPanel(QWidget):
    """The selected state: its name, what it does, and its transitions in the order they are tried."""
    renamed = pyqtSignal(str)
    acted = pyqtSignal(str)
    reset_wanted = pyqtSignal()
    moved = pyqtSignal(list, list)          # rules, transitions

    def __init__(self):
        super().__init__()
        self.block, self.names, self.loading = None, [], False
        self.hint = QLabel("Select a state or an arrow to edit it.\n\nDouble-click empty space to add a state. Drag from "
                           "the dot on a state to another one, or to itself, to add a transition. Delete removes "
                           "what is selected.", wordWrap=True, margin=12)
        self.hint.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.body = QWidget()
        self.name = QLineEdit(font=mono())
        self.reset = QCheckBox("Reset state")
        self.actions = QPlainTextEdit(font=mono(), placeholderText="done, or y = a + b, or count <= count + 1")
        self.actions.setTabChangesFocus(True)
        self.actions.setMaximumHeight(66)
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Goes to", "Condition", "Actions"])
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(26)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        head = self.table.horizontalHeader()
        head.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        head.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.setColumnWidth(0, 120)
        self.note = QLabel(wordWrap=True)
        buttons = QHBoxLayout()
        for text, slot in (("Add", self.add), ("Remove", self.remove), ("Up", lambda: self.shift(-1)),
                           ("Down", lambda: self.shift(1))):
            b = QPushButton(text)
            b.clicked.connect(lambda _, s=slot: s())
            buttons.addWidget(b)
        buttons.addStretch()
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        form.addRow("State", self.name)
        form.addRow("", self.reset)
        form.addRow("Actions", self.actions)
        column = QVBoxLayout(self.body)
        column.addLayout(form)
        column.addWidget(self.table)
        column.addLayout(buttons)
        column.addWidget(self.note)
        whole = QVBoxLayout(self)
        whole.setContentsMargins(0, 0, 0, 0)
        whole.addWidget(self.hint)
        whole.addWidget(self.body)
        self.name.textEdited.connect(lambda t: self.renamed.emit(t.strip()))
        self.actions.textChanged.connect(lambda: self.loading or self.acted.emit(self.actions.toPlainText()))
        self.reset.clicked.connect(self.reset_wanted)
        self.table.itemChanged.connect(lambda _: self.loading or self.send())
        self.show_state(None)

    def show_state(self, block, names=(), is_reset=False, moves=((), ()), to=None):
        self.loading, self.block, self.names = True, block, list(names)
        self.hint.setVisible(block is None)
        self.body.setVisible(block is not None)
        if block is not None:
            if self.name.text().strip() != block.name:
                self.name.setText(block.name)
            if self.actions.toPlainText() != block.actions:
                self.actions.setPlainText(block.actions)
            self.reset.setChecked(is_reset)
            self.reset.setEnabled(not is_reset)
            self.fill([*moves[0], *moves[1]])
            self.tell("")
            self.table.clearSelection()
            row = next((n for n, m in enumerate([*moves[0], *moves[1]]) if to and getattr(m, "to", None) == to), None)
            if row is not None:
                self.table.selectRow(row)
        self.loading = False

    def tell(self, text):
        self.note.setText(text or "Tried from the top. If none holds, the state stays. "
                          f"{DO_ONLY} runs its actions wherever the state goes next.")
        self.note.setStyleSheet(f"color: {BAD.name() if text else 'gray'};")

    def fill(self, moves):
        was, self.loading = self.loading, True
        self.table.setRowCount(len(moves))
        for row, m in enumerate(moves):
            box = QComboBox()
            box.addItems([*self.names, DO_ONLY] + (["(nowhere yet)"] if getattr(m, "to", "") is None else []))
            box.setCurrentText(DO_ONLY if isinstance(m, Rule) else m.to or "(nowhere yet)")
            box.activated.connect(lambda _: self.send())
            self.table.setCellWidget(row, 0, box)
            for col, text in ((1, m.condition), (2, one_line(m.actions))):
                item = QTableWidgetItem(text)
                item.setFont(mono())
                item.setToolTip(text)
                self.table.setItem(row, col, item)
        self.loading = was

    def rows(self):
        out = []
        for row in range(self.table.rowCount()):
            to = self.table.cellWidget(row, 0).currentText()
            cond, actions = (self.table.item(row, c).text().strip() for c in (1, 2))
            out.append(Rule(cond, actions) if to == DO_ONLY else
                       Transition(None if to == "(nowhere yet)" else to, cond, actions))
        return out

    def send(self):
        rows = self.rows()
        self.moved.emit([m for m in rows if isinstance(m, Rule)], [m for m in rows if isinstance(m, Transition)])

    def add(self):
        """The new row counts once it has a condition or an action."""
        self.fill([*self.rows(), Transition(self.block.name)])
        self.table.setCurrentCell(self.table.rowCount() - 1, 1)
        self.table.editItem(self.table.item(self.table.rowCount() - 1, 1))

    def remove(self):
        chosen = {i.row() for i in self.table.selectedIndexes()}
        if chosen:
            self.fill([m for n, m in enumerate(self.rows()) if n not in chosen])
            self.send()

    def shift(self, step):
        row, rows = self.table.currentRow(), self.rows()
        if 0 <= row and 0 <= row + step < len(rows):
            rows[row], rows[row + step] = rows[row + step], rows[row]
            self.fill(rows)
            self.table.selectRow(row + step)
            self.send()
