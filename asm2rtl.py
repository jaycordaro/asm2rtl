#!/usr/bin/env python3
"""asm2rtl: draw an algorithmic state machine chart and get SystemVerilog.

    python asm2rtl.py [chart.asm.json, design.sv or algorithm.py]
"""
import re
import shutil
import subprocess
import signal
import sys
import traceback
import tempfile
import time
from pathlib import Path

from PyQt6.QtCore import QMarginsF, QPointF, QRectF, QSize, Qt, QTimer
from PyQt6.QtGui import (QAction, QActionGroup, QColor, QIcon, QImage, QKeySequence, QPageLayout,
                         QPageSize, QPainter, QPdfWriter,
                         QPalette, QPen, QPixmap, QPolygonF, QShortcut, QSyntaxHighlighter,
                         QTextCharFormat)
from PyQt6.QtSvg import QSvgGenerator
from PyQt6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QFileDialog,
                             QFormLayout, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit, QListWidget,
                             QListWidgetItem, QMainWindow, QMenu, QMessageBox, QPlainTextEdit, QPushButton,
                             QSizePolicy, QSplitter, QStackedWidget, QTableWidget, QTableWidgetItem, QTabWidget,
                             QToolButton, QVBoxLayout, QWidget)

from asm_model import (DataPlane, DECISION, DIRECTIONS, ENCODINGS, KEYWORDS, OUTPUT, STATE, Chart, Parameter,
                       Signal, undeclared, validate)
from canvas import BAD, FILL, INK, KIND_NAMES, OPEN, ChartScene, ChartView, mono
from asm_fsm import (Fsm, FsmError, Transition, from_chart, moves_of, never_taken, remove_state, set_moves,
                     settle, to_chart)
from fsm_view import FsmPanel, FsmScene, FsmView
from layout import arrange
from pages import PAPER, shaped
from py2asm import convert_text, function_names
from py2dp import class_names as data_class_names
from py2dp import convert_text as data_from_python
from dataplane import Analysis, arrange as arrange_data, check, inputs as dp_inputs
from dataplane_view import DataBlockPanel, DataPane
from sv_gen import generate

EXAMPLES = Path(__file__).resolve().parent / "examples"
FILTER = "ASM chart (*.asm.json)"
FSM_FILTER = "State machine (*.fsm.json)"
OPEN_FILTER = "Charts and state machines (*.asm.json *.fsm.json)"
RTL_FILTER = "Verilog (*.sv *.v *.svh *.vh)"
PYTHON_FILTER = "Python (*.py)"
ACTION_HELP = ("One action per line:\n"
               "busy\t\thigh in this cycle\n"
               "sel = 2'd3\tset in this cycle\n"
               "cnt <= cnt + 1\tregister, updates at the clock edge\n"
               "for (int i = 0; i < N; i++) a[i] <= b[i]\n\t\tmany transfers at one clock edge")
RESET_NAMES = {"async_low": "Asynchronous, active low", "async_high": "Asynchronous, active high",
               "sync_low": "Synchronous, active low", "sync_high": "Synchronous, active high"}
ENCODING_NAMES = {"binary": "Binary", "onehot": "One-hot", "gray": "Gray",
                  "custom": "Custom (code in each state)"}


class Highlighter(QSyntaxHighlighter):
    def __init__(self, document, dark):
        super().__init__(document)
        colours = (("#79b8ff", "#ffab70", "#8b949e") if dark else ("#0550ae", "#953800", "#6e7781"))
        self.rules = []
        for pattern, colour in zip((r"\b(?:%s)\b" % "|".join(sorted(KEYWORDS)),
                                    r"(?:\b\d+)?'[sS]?[bodhBODH][0-9a-fA-FxzXZ_]+|'[01]\b|\b\d+\b",
                                    r"//.*|`\w+.*"), colours):
            fmt = QTextCharFormat()
            fmt.setForeground(QColor(colour))
            self.rules.append((re.compile(pattern), fmt))

    def highlightBlock(self, text):
        for pattern, fmt in self.rules:
            for m in pattern.finditer(text):
                self.setFormat(m.start(), m.end() - m.start(), fmt)


def combo(items):
    box = QComboBox()
    for key, name in items.items():
        box.addItem(name, key)
    return box


def choose(box, key):
    box.setCurrentIndex(box.findData(key))


class ActionEdit(QPlainTextEdit):
    def __init__(self, placeholder):
        super().__init__(placeholderText=placeholder)
        self.setFont(mono())
        self.setTabChangesFocus(True)


class BlockPanel(QStackedWidget):
    """Editor for the selected block."""

    def __init__(self, window):
        super().__init__()
        self.window_, self.block, self.loading = window, None, False

        hint = QLabel("Select a block to edit it.\n\n"
                      "S, D and C place a state, decision or conditional output. Drag from the dot "
                      "on a block to the next block to draw an arrow, or drop it on empty space to "
                      "create the next block there.")
        hint.setWordWrap(True)
        hint.setAlignment(Qt.AlignmentFlag.AlignTop)
        hint.setMargin(12)
        self.addWidget(hint)

        self.name = QLineEdit(font=mono())
        self.code = QLineEdit(font=mono(), placeholderText="only for custom encoding, e.g. 3'b101")
        self.reset = QCheckBox("Reset state")
        self.state_actions = ActionEdit(ACTION_HELP)
        self.addWidget(self._form(("Name", self.name), ("Code", self.code), ("", self.reset),
                                  ("Actions", self.state_actions)))
        self.cond = QLineEdit(font=mono(), placeholderText="start && cnt == 0")
        sides = {"bottom": "Bottom", "left": "Left", "right": "Right"}
        self.true_side, self.false_side = combo(sides), combo(sides)
        self.addWidget(self._form(("Condition", self.cond), ("1 (true) exit", self.true_side),
                                  ("0 (false) exit", self.false_side)))
        self.output_actions = ActionEdit(ACTION_HELP)
        self.addWidget(self._form(("Actions", self.output_actions)))

        self.name.textEdited.connect(lambda t: self._set("name", t.strip()))
        self.code.textEdited.connect(lambda t: self._set("code", t.strip()))
        self.cond.textEdited.connect(lambda t: self._set("cond", t))
        for edit in (self.state_actions, self.output_actions):
            edit.textChanged.connect(lambda e=edit: self._set("actions", e.toPlainText()))
        self.reset.clicked.connect(self._set_reset)
        self.true_side.activated.connect(lambda: self._set_side("true_side", "false_side"))
        self.false_side.activated.connect(lambda: self._set_side("false_side", "true_side"))

    def _form(self, *rows):
        page = QWidget()
        form = QFormLayout(page)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        for label, widget in rows:
            form.addRow(label, widget)
        return page

    def show_block(self, block):
        self.loading, self.block = True, block
        if block is None:
            self.setCurrentIndex(0)
        elif block.kind == STATE:
            self.setCurrentIndex(1)
            self.name.setText(block.name)
            self.code.setText(block.code)
            self.code.setEnabled(self.window_.chart.encoding == "custom")
            is_reset = self.window_.chart.reset_state == block.id
            self.reset.setChecked(is_reset)
            self.reset.setEnabled(not is_reset)
            self.state_actions.setPlainText(block.actions)
        elif block.kind == DECISION:
            self.setCurrentIndex(2)
            self.cond.setText(block.cond)
            choose(self.true_side, block.true_side)
            choose(self.false_side, block.false_side)
        else:
            self.setCurrentIndex(3)
            self.output_actions.setPlainText(block.actions)
        self.loading = False

    def focus_editor(self):
        edit = [None, self.name, self.cond, self.output_actions][self.currentIndex()]
        if edit:
            edit.setFocus()
            edit.selectAll()

    def _set(self, attr, value):
        if self.loading or self.block is None or getattr(self.block, attr) == value:
            return
        setattr(self.block, attr, value)
        self.window_.scene.refresh_block(self.block.id)
        self.window_.commit((self.block.id, attr))

    def _set_side(self, attr, other):
        """Two exits cannot share a side, so picking a taken side swaps them."""
        new = (self.true_side if attr == "true_side" else self.false_side).currentData()
        old = getattr(self.block, attr)
        if new == old:
            return
        if getattr(self.block, other) == new:
            setattr(self.block, other, old)
        setattr(self.block, attr, new)
        self.show_block(self.block)
        self.window_.scene.refresh_block(self.block.id)
        self.window_.commit()

    def _set_reset(self):
        self.window_.chart.reset_state = self.block.id
        self.show_block(self.block)
        self.window_.scene.update()
        self.window_.commit()


class Table(QTableWidget):
    def __init__(self, headers):
        super().__init__(0, len(headers))
        self.setHorizontalHeaderLabels(headers)
        self.verticalHeader().hide()
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)

    def text(self, row, col):
        item = self.item(row, col)
        return item.text().strip() if item else ""

    def put(self, row, col, text):
        item = QTableWidgetItem(text)
        item.setFont(mono())
        self.setItem(row, col, item)

    def put_tick(self, row, col, on):
        item = QTableWidgetItem()
        item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                      | Qt.ItemFlag.ItemIsUserCheckable)
        item.setCheckState(Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)
        self.setItem(row, col, item)

    def ticked(self, row, col):
        return self.item(row, col).checkState() == Qt.CheckState.Checked

    def selected_rows(self):
        return {i.row() for i in self.selectionModel().selectedRows()}


def row_of(*widgets):
    box = QHBoxLayout()
    for w in widgets:
        box.addWidget(w)
    box.addStretch()
    return box


class SignalPanel(QWidget):
    def __init__(self, window):
        super().__init__()
        self.window_, self.loading = window, False
        self.table = Table(["Name", "Direction", "Width", "Array", "Signed", "Reset / default",
                            "Other logic"])
        self.table.horizontalHeaderItem(5).setToolTip(
            "Reset value of a register, or the value of a combinational output when nothing sets "
            "it.\nBlank means 0. Enter none for a register without reset, "
            "or hold for one that keeps its value during reset.")
        self.table.horizontalHeaderItem(3).setToolTip(
            "Number of elements for an array, such as [16] or [N]. Blank for a plain signal.")
        self.table.horizontalHeaderItem(6).setToolTip(
            "Tick if the code in the Other logic tab drives this signal, not the chart")
        header = self.table.horizontalHeader()
        for col in (0, 1, 4, 5, 6):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        add, remove, missing = (QPushButton(t) for t in ("Add", "Remove", "Declare missing"))
        missing.setToolTip("Add every name the chart uses but that is not declared yet")
        layout = QVBoxLayout(self)
        layout.addWidget(self.table)
        layout.addLayout(row_of(add, remove, missing))
        self.table.itemChanged.connect(lambda: self.store())
        add.clicked.connect(self.add)
        remove.clicked.connect(self.remove)
        missing.clicked.connect(self.declare_missing)

    def load(self):
        self.loading = True
        signals = self.window_.chart.signals
        for r in range(self.table.rowCount()):
            self.table.cellWidget(r, 1).hide()      # Qt deletes replaced widgets only later
        self.table.setRowCount(len(signals))
        for r, s in enumerate(signals):
            self.table.put(r, 0, s.name)
            box = combo({d: d for d in DIRECTIONS})
            choose(box, s.direction)
            box.activated.connect(lambda: self.store())
            self.table.setCellWidget(r, 1, box)
            self.table.put(r, 2, s.width)
            self.table.put(r, 3, s.array)
            self.table.put_tick(r, 4, s.signed)
            self.table.put(r, 5, s.value)
            self.table.put_tick(r, 6, s.external)
        self.loading = False

    def store(self):
        if self.loading:
            return
        t = self.table
        self.window_.chart.signals = [
            Signal(t.text(r, 0), t.cellWidget(r, 1).currentData(), t.text(r, 2),
                   t.ticked(r, 4), t.text(r, 5), t.text(r, 3), t.ticked(r, 6))
            for r in range(t.rowCount())]
        self.window_.commit()

    def _unused(self):
        used = {s.name for s in self.window_.chart.signals}
        return next(f"sig{n}" for n in range(len(used) + 1) if f"sig{n}" not in used)

    def add(self):
        self.window_.chart.signals.append(Signal(self._unused()))
        self.load()
        self.window_.commit()
        self.table.setCurrentCell(self.table.rowCount() - 1, 0)
        self.table.editItem(self.table.currentItem())

    def remove(self):
        gone = self.table.selected_rows()
        signals = self.window_.chart.signals
        self.window_.chart.signals = [s for r, s in enumerate(signals) if r not in gone]
        self.load()
        self.window_.commit()

    def declare_missing(self):
        self.window_.chart.signals += undeclared(self.window_.chart)
        self.load()
        self.window_.commit()


class ModulePanel(QWidget):
    def __init__(self, window):
        super().__init__()
        self.window_, self.loading = window, False
        self.fields = {k: QLineEdit(font=mono()) 
                       for k in ("module", "clock", "reset", "state_var")}
        self.reset_style = combo(RESET_NAMES)
        self.encoding = combo({e: ENCODING_NAMES[e] for e in ENCODINGS})
        self.params = Table(["Parameter", "Default value", "Type", "Local"])
        self.params.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        add, remove = QPushButton("Add"), QPushButton("Remove")
        layout = QVBoxLayout(self)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        for label, widget in (("Module name", self.fields["module"]), ("Clock", self.fields["clock"]),
                              ("Reset", self.fields["reset"]), ("Reset type", self.reset_style),
                              ("State signal", self.fields["state_var"]),
                              ("State encoding", self.encoding)):
            form.addRow(label, widget)
        layout.addLayout(form)
        layout.addWidget(self.params)
        layout.addLayout(row_of(add, remove))
        for key, edit in self.fields.items():
            edit.textEdited.connect(lambda text, k=key: self._set(k, text.strip()))
        self.reset_style.activated.connect(
            lambda: self._set("reset_style", self.reset_style.currentData()))
        self.encoding.activated.connect(lambda: self._set("encoding", self.encoding.currentData()))
        self.params.itemChanged.connect(lambda: self.store_params())
        add.clicked.connect(self.add)
        remove.clicked.connect(self.remove)

    def load(self):
        self.loading = True
        chart = self.window_.chart
        for key, edit in self.fields.items():
            edit.setText(getattr(chart, key))
        choose(self.reset_style, chart.reset_style)
        choose(self.encoding, chart.encoding)
        self.params.setRowCount(len(chart.parameters))
        for r, p in enumerate(chart.parameters):
            self.params.put(r, 0, p.name)
            self.params.put(r, 1, p.value)
            self.params.put(r, 2, p.type)
            self.params.put_tick(r, 3, p.local)
        self.loading = False

    def _set(self, key, value):
        setattr(self.window_.chart, key, value)
        self.window_.commit(("module", key))

    def store_params(self):
        if self.loading:
            return
        t = self.params
        self.window_.chart.parameters = [Parameter(t.text(r, 0), t.text(r, 1), t.text(r, 2), t.ticked(r, 3))
                                         for r in range(t.rowCount())]
        self.window_.commit()

    def add(self):
        used = {p.name for p in self.window_.chart.parameters}
        name = next(f"P{n}" for n in range(len(used) + 1) if f"P{n}" not in used)
        self.window_.chart.parameters.append(Parameter(name))
        self.load()
        self.window_.commit()
        self.params.setCurrentCell(self.params.rowCount() - 1, 0)
        self.params.editItem(self.params.currentItem())

    def remove(self):
        gone = self.params.selected_rows()
        params = self.window_.chart.parameters
        self.window_.chart.parameters = [p for r, p in enumerate(params) if r not in gone]
        self.load()
        self.window_.commit()


class LogicPanel(QWidget):
    """SystemVerilog that sits in the module beside the state machine."""

    def __init__(self, window):
        super().__init__()
        self.window_ = window
        self.edit = ActionEdit("SystemVerilog copied into the module as it is: instances, assigns, "
                               "counters, memories. It can read the chart's signals, and the chart "
                               "can read what it declares.")
        self.edit.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        dark = self.palette().color(QPalette.ColorRole.Base).lightness() < 128
        self.highlighter = Highlighter(self.edit.document(), dark)
        layout = QVBoxLayout(self)
        layout.addWidget(self.edit)
        self.edit.textChanged.connect(self.store)

    def load(self):
        if self.edit.toPlainText() != self.window_.chart.other_logic:
            self.edit.blockSignals(True)
            self.edit.setPlainText(self.window_.chart.other_logic)
            self.edit.blockSignals(False)

    def store(self):
        # highlighting also reports a change, so compare first
        if self.window_.chart.other_logic != self.edit.toPlainText():
            self.window_.chart.other_logic = self.edit.toPlainText()
            self.window_.commit(("module", "other_logic"))


def tool_icon(kind):
    pix = QPixmap(48, 36)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(QPen(INK, 2.5))
    p.setBrush(FILL[kind])
    r = QRectF(4, 6, 40, 24)
    if kind == STATE:
        p.drawRect(r)
    elif kind == OUTPUT:
        p.drawRoundedRect(r, 12, 12)
    else:
        p.drawPolygon(QPolygonF([QPointF(24, 3), QPointF(45, 18), QPointF(24, 33), QPointF(3, 18)]))
    p.end()
    return QIcon(pix)


class MainWindow(QMainWindow):
    def __init__(self, path=None):
        super().__init__()
        self.chart, self.path = Chart(), None
        self.history, self.position, self.last_key, self.last_time = [], 0, None, 0
        self.code, self.problems = "", []

        self.scene = ChartScene(self.chart)
        self.view = ChartView(self.scene)
        self.block_panel = BlockPanel(self)
        self.signal_panel = SignalPanel(self)
        self.module_panel = ModulePanel(self)
        self.logic_panel = LogicPanel(self)
        self.data_pane = DataPane()
        self.data_scene = self.data_pane.scene
        self.data_panel = DataBlockPanel()
        self.block_stack = QStackedWidget()
        self.block_stack.addWidget(self.block_panel)
        self.block_stack.addWidget(self.data_panel)
        self.fsm_scene = FsmScene()
        self.fsm_view = FsmView(self.fsm_scene)
        self.fsm_panel = FsmPanel()
        self.block_stack.addWidget(self.fsm_panel)
        self.analysis = None
        self.tabs = QTabWidget()
        for panel, name in ((self.block_stack, "Block"), (self.signal_panel, "Signals"),
                            (self.module_panel, "Module"), (self.logic_panel, "Other logic")):
            self.tabs.addTab(panel, name)
        self.preview = QPlainTextEdit(readOnly=True, lineWrapMode=QPlainTextEdit.LineWrapMode.NoWrap)
        self.preview.setFont(mono())
        dark = self.palette().color(QPalette.ColorRole.Base).lightness() < 128
        self.highlighter = Highlighter(self.preview.document(), dark)
        self.problem_list = QListWidget()
        self.problem_list.itemActivated.connect(self.go_to_problem)
        self.problem_list.itemClicked.connect(self.go_to_problem)

        self.planes = QTabWidget()
        self.control = QStackedWidget()         # the control plane as ASM chart or as state graph
        self.control.addWidget(self.view)
        self.control.addWidget(self.fsm_view)
        self.planes.addTab(self.control, "Control plane")
        self.planes.addTab(self.data_pane, "Data plane")
        self.planes.currentChanged.connect(self.plane_changed)
        left = QSplitter(Qt.Orientation.Vertical)
        left.addWidget(self.planes)
        left.addWidget(self.problem_list)
        left.setSizes([680, 110])
        right = QSplitter(Qt.Orientation.Vertical)
        right.addWidget(self.tabs)
        right.addWidget(self.preview)
        right.setSizes([330, 460])
        split = QSplitter()
        split.addWidget(left)
        split.addWidget(right)
        split.setSizes([820, 540])
        split.setStretchFactor(0, 1)
        self.setCentralWidget(split)
        self.resize(1360, 840)
        self.statusBar()

        self.refresh_timer = QTimer(self, singleShot=True, interval=120)
        self.refresh_timer.timeout.connect(self.refresh_code)
        self.scene.selectionChanged.connect(self.selection_changed)
        self.scene.edited.connect(self.commit)
        self.scene.placed.connect(lambda: self.set_tool(None))
        self.scene.edit_requested.connect(self.edit_block)
        self.data_scene.edited.connect(self.data_edited)
        self.data_scene.selection.connect(self.data_selected)
        self.data_panel.changed.connect(self.data_param_changed)
        self.fsm_scene.picked.connect(self.fsm_selected)
        self.fsm_scene.linked.connect(self.fsm_link)
        self.fsm_scene.moved.connect(self.commit)
        self.fsm_scene.wanted.connect(self.fsm_add_state)
        self.fsm_scene.removal.connect(self.fsm_delete)
        self.fsm_panel.renamed.connect(lambda t: self.fsm_set("name", t))
        self.fsm_panel.acted.connect(lambda t: self.fsm_set("actions", t))
        self.fsm_panel.reset_wanted.connect(self.fsm_reset)
        self.fsm_panel.moved.connect(self.fsm_moves)
        self._build_actions()
        self.shape_timer = QTimer(self, singleShot=True, interval=150)
        self.shape_timer.timeout.connect(self.reshape_pages)
        self.view.resized.connect(self.shape_timer.start)
        self.view.turn.connect(self.turn_page)
        self.scene.moved.connect(self.follow_block)
        self.scene.tag_clicked.connect(self.follow_tag)
        self.view.zoomed.connect(lambda _: self.update_page_tools())
        for bar in (self.view.horizontalScrollBar(), self.view.verticalScrollBar()):
            bar.valueChanged.connect(lambda _: self.update_page_tools())
        self.set_chart(Chart(), None)
        self.view.setFocus()
        if path:
            self.open_path(path)

    # ---- menus
    def _action(self, menu, text, slot, shortcut=None):
        action = QAction(text, self)
        action.triggered.connect(lambda: slot())
        if shortcut:
            action.setShortcut(shortcut)
        menu.addAction(action)
        return action

    def _build_actions(self):
        key = QKeySequence.StandardKey
        bar = self.menuBar()
        m = bar.addMenu("File")
        self._action(m, "New", self.new, key.New)
        self._action(m, "Open…", self.open, key.Open)
        examples = m.addMenu("Open Example")
        for p in sorted(EXAMPLES.glob("*.asm.json")):
            self._action(examples, p.name.removesuffix(".asm.json"),
                         lambda p=p: self.open_example(p))
        m.addSeparator()
        self._action(m, "Import Verilog…", self.import_rtl, "Ctrl+I")
        self._action(m, "Import Python…", self.import_python, "Ctrl+Shift+I")
        m.addSeparator()
        self._action(m, "Save", self.save, key.Save)
        self._action(m, "Save As…", self.save_as, key.SaveAs)
        m.addSeparator()
        export = self._action(m, "Export SystemVerilog…", self.export_sv, "Ctrl+E")
        self._action(m, "Export Python Model…", self.export_python)
        self._action(m, "Export State Machine…", self.export_fsm)
        self._action(m, "Export Picture…", self.export_picture, "Ctrl+Shift+E")
        m.addSeparator()
        self._action(m, "Quit", self.close, key.Quit).setMenuRole(QAction.MenuRole.QuitRole)

        m = bar.addMenu("Edit")
        self.undo_action = self._action(m, "Undo", lambda: self.step_history(-1), key.Undo)
        self.redo_action = self._action(m, "Redo", lambda: self.step_history(1), key.Redo)
        m.addSeparator()
        self.arrange_action = self._action(m, "Arrange Chart", self.arrange_chart)
        self.duplicate_action = self._action(m, "Duplicate", self.scene.duplicate_selected, "Ctrl+D")
        self._action(m, "Delete", lambda: self.front().scene().delete_selected())
        for k in ("Delete", "Backspace"):       # only while the canvas has the keyboard
            QShortcut(QKeySequence(k), self.view, self.scene.delete_selected,
                      context=Qt.ShortcutContext.WidgetShortcut)

        m = bar.addMenu("View")
        zoom_in = self._action(m, "Zoom In", lambda: self.front().zoom(1.25))
        zoom_in.setShortcuts([QKeySequence("Ctrl++"), QKeySequence("Ctrl+=")])
        zoom_out = self._action(m, "Zoom Out", lambda: self.front().zoom(0.8), "Ctrl+-")
        self._action(m, "Actual Size", lambda: self.front().actual_size(), "Ctrl+1")
        fit = self._action(m, "Fit", self.fit, "Ctrl+0")
        m.addSeparator()
        self.form_group = QActionGroup(self)
        self.forms = []
        for text, name, keys in (("ASM", "Control Plane as ASM Chart", "Ctrl+Shift+A"),
                                 ("FSM", "Control Plane as State Graph", "Ctrl+Shift+F")):
            action = QAction(name, self, checkable=True, shortcut=keys, iconText=text)
            action.setToolTip(name)
            action.triggered.connect(lambda _, n=len(self.forms): self.show_form(n))
            self.form_group.addAction(action)
            m.addAction(action)
            self.forms.append(action)
        self.forms[0].setChecked(True)
        m.addSeparator()
        self.page_action = QAction("Page View", self, checkable=True, shortcut="Ctrl+Shift+P")
        self.page_action.toggled.connect(self.set_page_view)
        m.addAction(self.page_action)
        before = self._action(m, "Previous Page", lambda: self.turn_page(-1), "Ctrl+[")
        after = self._action(m, "Next Page", lambda: self.turn_page(1), "Ctrl+]")
        for k, step in (("PgUp", -1), ("PgDown", 1)):
            QShortcut(QKeySequence(k), self.view, lambda step=step: self.turn_page(step),
                      context=Qt.ShortcutContext.WidgetShortcut)

        m = bar.addMenu("Code")
        copy = self._action(m, "Copy SystemVerilog", self.copy_code, "Ctrl+Shift+C")
        lint = self._action(m, "Check with Verilator", self.lint, "Ctrl+L")

        tools = self.addToolBar("Tools")
        tools.setMovable(False)
        tools.setIconSize(QSize(24, 18))
        tools.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.tool_group = QActionGroup(self)
        self.tool_group.setExclusionPolicy(QActionGroup.ExclusionPolicy.ExclusiveOptional)
        self.tools = {}
        for kind, letter in ((STATE, "S"), (DECISION, "D"), (OUTPUT, "C")):
            action = QAction(tool_icon(kind), KIND_NAMES[kind], self, checkable=True)
            action.setToolTip(f"Place a {KIND_NAMES[kind].lower()} ({letter})")
            action.triggered.connect(lambda on, k=kind: self.set_tool(k if on else None))
            self.tool_group.addAction(action)
            tools.addAction(action)
            self.tools[kind] = action
            QShortcut(QKeySequence(letter), self.view, lambda k=kind: self.set_tool(k),
                      context=Qt.ShortcutContext.WidgetShortcut)
        self.pan_action = QAction("Pan", self, checkable=True)
        self.pan_action.setToolTip("Drag to move around the chart (H). "
                                   "Or hold space and drag, or drag with the middle button.")
        self.pan_action.triggered.connect(lambda on: self.set_tool("pan" if on else None))
        self.tool_group.addAction(self.pan_action)
        QShortcut(QKeySequence("H"), self.view, lambda: self.set_tool("pan"),
                  context=Qt.ShortcutContext.WidgetShortcut)
        QShortcut(QKeySequence("Escape"), self.view, lambda: self.set_tool(None),
                  context=Qt.ShortcutContext.WidgetShortcut)
        for k in ("Return", "Enter"):
            QShortcut(QKeySequence(k), self.view, self.edit_block,
                      context=Qt.ShortcutContext.WidgetShortcut)
        tools.addSeparator()
        for action in (copy, export, lint):
            tools.addAction(action)
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        tools.addWidget(spacer)
        zoom_out.setIconText("\u2212")
        zoom_in.setIconText("+")
        before.setIconText("\u2039")
        after.setIconText("\u203a")
        self.page_label = QLabel(alignment=Qt.AlignmentFlag.AlignCenter)
        self.page_label.setMinimumWidth(96)
        self.page_tools = [before, tools.addWidget(self.page_label), after]
        tools.insertAction(self.page_tools[1], before)
        tools.addAction(after)
        tools.addSeparator()
        for action in reversed(self.forms):
            tools.addAction(action)
        tools.addSeparator()
        tools.addAction(self.pan_action)
        self.zoom_button = QToolButton(text="100%", toolTip="Actual size")
        self.zoom_button.setMinimumWidth(56)
        self.zoom_button.clicked.connect(lambda: self.front().actual_size())
        for view in (self.view, self.fsm_view, self.data_pane.view):
            view.zoomed.connect(lambda _: self.show_zoom())
        tools.addAction(zoom_out)
        tools.addWidget(self.zoom_button)
        tools.addAction(zoom_in)
        tools.addAction(fit)

    def front(self):
        """The view that is on top: the chart, the state graph or the data plane."""
        return self.data_pane.view if self.planes.currentIndex() == 1 else self.control.currentWidget()

    def show_zoom(self):
        self.zoom_button.setText(f"{100 * self.front().transform().m11():.0f}%")

    # ---- the control plane as a state graph
    @property
    def as_fsm(self):
        return self.control.currentIndex() == 1

    def show_form(self, n):
        """Show the control plane as ASM chart (0) or state graph (1)."""
        self.planes.setCurrentIndex(0)
        if n:
            self.page_action.setChecked(False)
            self.set_tool(None)
        self.control.setCurrentIndex(n)
        self.forms[n].setChecked(True)
        self.update_forms()
        if n:
            self.fsm_refresh(next((b.id for b in self.scene.selected_blocks() if b.kind == STATE), None))
            QApplication.processEvents()        # the view needs its size to fit the graph
            self.fsm_view.fit()
        else:
            self.fit()
            self.selection_changed()
        self.front().setFocus()
        self.show_zoom()

    def update_forms(self):
        """Decisions, output boxes and pages are only for the chart."""
        chart = self.planes.currentIndex() == 0 and not self.as_fsm
        for action in (*self.tools.values(), self.pan_action, self.page_action, self.duplicate_action):
            action.setEnabled(chart and not (self.scene.paged and action in self.tools.values()))
        self.arrange_action.setEnabled(not (chart and self.scene.paged))

    def fsm_refresh(self, selected=None, to=None):
        """Draw the graph again from the chart, and show a state in the panel."""
        self.fsm_scene.load(self.chart, selected)
        self.fsm_scene.show_problems(self.problems)
        self.fsm_show(selected, to)

    def fsm_show(self, state, to=None):
        block = self.chart.blocks.get(state) if state in self.fsm_scene.states else None
        self.fsm_panel.show_state(block, [b.name for b in self.chart.ordered_states()], self.chart.reset_state == state,
                                  self.fsm_scene.moves.get(state, ((), ())), to)
        self.block_stack.setCurrentWidget(self.fsm_panel)
        if block is not None:
            self.tabs.setCurrentWidget(self.block_stack)

    def fsm_selected(self):
        self.fsm_show(*self.fsm_scene.selected_state())

    def fsm_changed(self, state, key=None, to=None):
        """The chart was edited from the graph."""
        self.scene.load(self.chart)
        self.fsm_refresh(state, to)
        self.commit(key)

    def fsm_set(self, attr, value):
        block = self.fsm_panel.block
        if block is None or getattr(block, attr) == value:
            return
        setattr(block, attr, value)
        self.scene.refresh_block(block.id)
        item = self.fsm_scene.states.get(block.id)
        if item is not None:
            item.measure()
            item.update()
        try:                                    # arrows carry names, and actions can make a graph impossible
            self.fsm_scene.moves = {b.id: moves_of(self.chart, b.id) for b in self.chart.states()}
            self.fsm_scene.draw_arrows()
        except FsmError:
            pass
        self.commit((block.id, attr))

    def fsm_reset(self):
        self.chart.reset_state = self.fsm_panel.block.id
        self.fsm_changed(self.fsm_panel.block.id)

    def fsm_moves(self, rules, transitions):
        """Write the panel's table to the chart, or say what is wrong and leave the chart as it is."""
        block = self.fsm_panel.block
        try:
            if never := never_taken(transitions):
                t = transitions[never[0]]
                raise FsmError(f"The transition to {t.to} on '{t.condition or 'always'}' can never happen: those before "
                               "it cover every case. Give it a condition, or move it up.")
            set_moves(self.chart, block.id, rules, transitions)
        except ValueError as err:
            self.fsm_panel.tell(str(err))
            return
        settle(self.chart, block.id)
        QTimer.singleShot(0, lambda: self.fsm_changed(block.id))    # not while the table is still sending

    def fsm_link(self, src, dst):
        name, to = self.chart.blocks[src].name, self.chart.blocks[dst].name
        text, ok = QInputDialog.getText(self, f"{name} to {to}", "Condition (blank: whenever no other one holds)")
        if not ok:
            return
        rules, transitions = self.fsm_scene.moves[src]
        new = Transition(to, text.strip())
        try:
            together = [*transitions, new]
            if never_taken(together):           # the others cover every case, so it has to come first
                together = [new, *transitions]
                if never := never_taken(together):
                    raise FsmError(f"{name} would then never go to {together[never[0]].to}. Change the condition of its "
                                   "other transitions first.")
            set_moves(self.chart, src, rules, together)
        except ValueError as err:
            QMessageBox.warning(self, "Cannot add this transition", str(err))
            return
        settle(self.chart, src)
        self.fsm_changed(src, to=to)

    def fsm_add_state(self, pos):
        if self.fsm_scene.states:
            self.fsm_scene.remember_places()
        low = max((b.y for b in self.chart.blocks.values()), default=-120)
        block = self.chart.add_block(STATE, 0, low + 160)
        self.chart.connect(block.id, "out", block.id)       # it stays until it has a transition
        self.chart.fsm_places[str(block.id)] = [round(pos.x(), -1), round(pos.y(), -1)]
        self.fsm_changed(block.id)
        self.fsm_panel.name.setFocus()
        self.fsm_panel.name.selectAll()

    def fsm_delete(self):
        states = [i.block.id for i in self.fsm_scene.selectedItems() if hasattr(i, "block")]
        arrows = [(i.src, self.chart.blocks[i.dst].name) for i in self.fsm_scene.selectedItems()
                  if hasattr(i, "transitions") and i.src not in states]
        try:
            for src, to in arrows:
                rules, transitions = moves_of(self.chart, src)
                set_moves(self.chart, src, rules, [t for t in transitions if t.to != to])
                settle(self.chart, src)
            for state in states:
                remove_state(self.chart, state)
        except FsmError as err:
            self.chart = Chart.from_json(self.history[self.position])
            QMessageBox.warning(self, "Cannot delete", str(err))
        self.fsm_changed(arrows[0][0] if arrows and not states else None)

    def export_fsm(self):
        try:
            text = from_chart(self.chart).to_json() + "\n"
        except FsmError as err:
            QMessageBox.warning(self, "Cannot export a state machine", str(err))
            return
        start = Path(self._folder()) / f"{self.chart.module}.fsm.json"
        name, _ = QFileDialog.getSaveFileName(self, "Export state machine", str(start), FSM_FILTER)
        if name:
            self._write(name, text)

    def set_tool(self, kind):
        if kind in self.tools and self.scene.paged:
            self.statusBar().showMessage("Turn off Page View to add blocks", 5000)
            return
        hand = kind == "pan"
        self.pan_action.setChecked(hand)
        kind = None if hand else kind
        self.scene.tool = kind
        for k, action in self.tools.items():
            action.setChecked(k == kind)
        if kind:
            self.view.setDragMode(ChartView.DragMode.NoDrag)
            self.view.setFocus()
            self.statusBar().showMessage(f"Click to place a {KIND_NAMES[kind].lower()}; Esc cancels")
        else:
            self.view.setDragMode(ChartView.DragMode.RubberBandDrag)
            if hand:
                self.view.setFocus()
                self.statusBar().showMessage("Drag to move around the chart; Esc when done")
            else:
                self.statusBar().clearMessage()
        self.view.set_hand(hand)

    # ---- page view
    def set_page_view(self, on):
        self.set_tool(None)
        self.scene.set_sheet(self.window_shape())
        self.scene.set_paged(on)
        self.update_forms()
        self.selection_changed()
        self.scene.show_problems(self.problems)
        chosen = self.scene.selected_blocks()
        if on and not chosen:
            self.show_page(0)
        else:
            self.fit(chosen[0] if chosen else None)

    def window_shape(self):
        area = self.view.viewport()
        return shaped(area.width() / max(area.height(), 1))

    def reshape_pages(self, force=False):
        """Lay the pages out again to fill the window, unless the user has zoomed in on something."""
        sheet = self.window_shape()
        if self.scene.pages and sheet != self.scene.sheet and (force or self.view.fitted):
            whole = self.view.fitted and self.view.fitted_rect is None
            first = next(iter(self.scene.pages[self.page].blocks), None)
            self.scene.set_sheet(sheet)
            self.view.fit() if whole else self.fit(self.chart.blocks.get(first))

    def fit(self, block=None):
        """Show the whole chart or, in the page view, the current page or the one with a block."""
        if self.front() is not self.view:
            self.front().fit()
            return
        if not self.scene.pages:
            self.view.fit()
        else:
            if block is None and self.window_shape() != self.scene.sheet:
                self.reshape_pages(force=True)
            n = self.page if block is None \
                else next(i for i, p in enumerate(self.scene.pages) if block.id in p.blocks)
            self.show_page(n)

    @property
    def page(self):
        return self.scene.page_at(self.view.mapToScene(self.view.viewport().rect().center()))

    def show_page(self, n):
        self.view.fit(self.scene.page_rect(min(max(n, 0), len(self.scene.pages) - 1)))
        self.update_page_tools()

    def turn_page(self, step):
        if self.scene.pages:
            self.show_page(self.page + step)

    def update_page_tools(self):
        pages = len(self.scene.pages)
        n = self.page if pages else 0
        self.page_label.setText(f"Page {n + 1} of {pages}")
        for action in self.page_tools:
            action.setVisible(self.scene.paged)
        self.page_tools[0].setEnabled(n > 0)
        self.page_tools[2].setEnabled(n < pages - 1)
        self.view.show_edge_arrows(n > 0, n < pages - 1)

    def follow_block(self, shift):
        """Keep the block being edited in sight when the pages are laid out again."""
        scale = self.view.transform().m11()
        self.view.pan(-shift.x() * scale, -shift.y() * scale)
        self.update_page_tools()

    def follow_tag(self, tag, screen_pos):
        block = tag.others[0]
        if len(tag.others) > 1:
            menu = QMenu()
            for bid in tag.others:
                b = self.chart.blocks[bid]
                text = (b.name or b.cond or b.actions.partition("\n")[0]).strip() or "unnamed"
                page = next(i for i, p in enumerate(self.scene.pages) if bid in p.blocks)
                menu.addAction(f"Page {page + 1}: {text}".replace("&", "&&")).setData(bid)
            choice = menu.exec(screen_pos)
            if choice is None:
                return
            block = choice.data()
        self.scene.clearSelection()
        self.scene.blocks[block].setSelected(True)
        self.fit(self.chart.blocks[block])

    # ---- chart, undo, refresh
    def set_chart(self, chart, path):
        self.path = path
        self.history, self.position, self.last_key = [chart.to_json()], 0, None
        self.saved = self.history[0]
        self.show_chart(chart)
        self.show_page(0) if self.scene.pages else self.view.fit()
        self.fsm_view.fit()

    def show_chart(self, chart, selected=(), selected_data=()):
        self.set_tool(None)
        self.chart = chart
        self.scene.load(chart, selected)
        self.data_scene.load(chart.data_plane or DataPlane(), selected_data)
        if self.as_fsm:
            self.fsm_refresh(next(iter(selected), None))
        self.signal_panel.load()
        self.module_panel.load()
        self.logic_panel.load()
        self.selection_changed()
        self.refresh_code()
        self.update_title()
        self.update_page_tools()

    def commit(self, key=None):
        """Record an edit. Quick successive edits with the same key undo as one."""
        snapshot = self.chart.to_json()
        if snapshot == self.history[self.position]:
            return
        now = time.monotonic()
        del self.history[self.position + 1:]
        if key and key == self.last_key and now - self.last_time < 1.5:
            self.history[self.position] = snapshot
        else:
            self.history.append(snapshot)
            self.position += 1
        self.last_key, self.last_time = key, now
        self.update_title()
        self.refresh_timer.start()

    def step_history(self, step):
        if 0 <= self.position + step < len(self.history):
            self.position += step
            self.last_key = None
            keep = [self.fsm_scene.selected_state()[0]] if self.as_fsm else \
                [b.id for b in self.scene.selected_blocks()]
            keep_data = [b.id for b in self.data_scene.selected_blocks()]
            self.show_chart(Chart.from_json(self.history[self.position]), keep, keep_data)

    def is_modified(self):
        return self.history[self.position] != self.saved

    def update_title(self):
        name = self.path.name if self.path else "Untitled"
        self.setWindowTitle(f"{name}[*] - asm2rtl")
        self.setWindowModified(self.is_modified())
        self.undo_action.setEnabled(self.position > 0)
        self.redo_action.setEnabled(self.position < len(self.history) - 1)

    def selection_changed(self):
        if self.as_fsm:                 # the panel shows what is selected in the graph
            return
        blocks = self.scene.selected_blocks()
        block = blocks[0] if len(blocks) == 1 else None
        if block is not self.block_panel.block or block is None:
            self.block_panel.show_block(block)
        if block:
            self.block_stack.setCurrentWidget(self.block_panel)
            self.tabs.setCurrentWidget(self.block_stack)

    # ---- data plane
    def plane_changed(self, index):
        self.front().setFocus()
        self.update_forms()
        self.show_zoom()
        if index == 1:
            self.data_selected(next(iter(self.data_scene.selected_blocks()), None))
        else:
            self.block_stack.setCurrentWidget(self.fsm_panel if self.as_fsm else self.block_panel)

    def data_selected(self, block):
        if self.planes.currentIndex() != 1:
            return
        if block is None:
            self.data_panel.block = None
            self.block_stack.setCurrentWidget(self.block_panel)
            self.block_panel.show_block(None)
            return
        if block is not self.data_panel.block:
            self.data_panel.show_block(block, self.type_of(block))
        self.block_stack.setCurrentWidget(self.data_panel)
        self.tabs.setCurrentWidget(self.block_stack)

    def type_of(self, block):
        t = self.analysis.types.get(block.id) if self.analysis else None
        return str(t) if t else ""

    def data_edited(self, key=None):
        """The data plane belongs to the chart once it has a block, and leaves it when it has none."""
        plane = self.data_scene.plane
        self.chart.data_plane = plane if plane.blocks else None
        self.commit(key)

    def data_param_changed(self, key):
        block = self.data_panel.block
        plane = self.data_scene.plane
        count = len(dp_inputs(block))
        plane.wires = [w for w in plane.wires if w.dst != block.id or w.port < count]
        item = self.data_scene.items_by_id.get(block.id)
        if item is not None:
            item.prepareGeometryChange()
            item.update()
        if key.endswith((".signs", ".enable", ".reset", ".inputs", ".op")):
            self.data_scene.load(plane, {block.id})
        self.data_scene.reroute(block.id)
        self.data_edited(key)

    def edit_block(self):
        if self.scene.selected_blocks():
            self.block_stack.setCurrentWidget(self.block_panel)
            self.tabs.setCurrentWidget(self.block_stack)
            self.block_panel.focus_editor()

    def refresh_code(self):
        self.refresh_timer.stop()
        has_data = bool(self.chart.data_plane and self.chart.data_plane.blocks)
        self.problems = check(self.chart) if self.chart.blocks or has_data else []
        self.analysis = Analysis(self.chart) if has_data else None
        errors = [p for p in self.problems if p.severity == "error"]
        self.code = ""
        if not self.chart.blocks and not has_data:
            text = "// The SystemVerilog appears here as you draw."
        elif errors:
            count = "1 error" if len(errors) == 1 else f"{len(errors)} errors"
            text = f"// Fix {count} to see the SystemVerilog.\n" + "".join(
                f"//   {p.message}\n" for p in errors)
        else:
            try:
                text = self.code = generate(self.chart)
            except ValueError as err:
                text = f"// {err}"
        if text != self.preview.toPlainText():
            bar = self.preview.verticalScrollBar()
            at = bar.value()
            self.preview.setPlainText(text)
            bar.setValue(at)
        self.scene.show_problems(self.problems)
        self.fsm_scene.show_problems(self.problems)
        self.data_scene.show_analysis(self.analysis, self.problems)
        if self.data_panel.block is not None:
            self.data_panel.set_type(self.type_of(self.data_panel.block))
        self.problem_list.clear()
        for p in self.problems:
            item = QListWidgetItem(f"{p.severity.capitalize()}: {p.message}")
            item.setForeground(BAD if p.severity == "error" else OPEN)
            item.setData(Qt.ItemDataRole.UserRole, p.block)
            self.problem_list.addItem(item)
        if not self.problems:
            self.problem_list.addItem("No problems")

    def go_to_problem(self, item):
        bid = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(bid, tuple) and bid[1] in self.data_scene.items_by_id:
            self.planes.setCurrentIndex(1)
            self.data_scene.clearSelection()
            self.data_scene.items_by_id[bid[1]].setSelected(True)
            self.data_pane.view.centerOn(self.data_scene.items_by_id[bid[1]])
            return
        if bid in self.scene.blocks:
            if self.as_fsm and bid in self.fsm_scene.states:
                self.planes.setCurrentIndex(0)
                self.fsm_scene.clearSelection()
                self.fsm_scene.states[bid].setSelected(True)
                self.fsm_view.centerOn(self.fsm_scene.states[bid])
                return
            self.show_form(0)
            self.scene.clearSelection()
            self.scene.blocks[bid].setSelected(True)
            if self.view.transform().m11() < 0.6:       # too small to read
                self.view.actual_size()
            self.view.fitted = False
            self.view.centerOn(self.scene.blocks[bid])

    # ---- files
    def confirm_discard(self):
        if not self.is_modified():
            return True
        button = QMessageBox.StandardButton
        answer = QMessageBox.question(self, "Unsaved changes", "Save your changes to this chart?",
                                      button.Save | button.Discard | button.Cancel)
        return self.save() if answer == button.Save else answer == button.Discard

    def new(self):
        if self.confirm_discard():
            self.set_chart(Chart(), None)

    def open(self):
        if self.confirm_discard():
            name, _ = QFileDialog.getOpenFileName(self, "Open chart", self._folder(), OPEN_FILTER)
            if name:
                self.open_path(name)

    def open_example(self, path):
        if self.confirm_discard():
            self.open_path(path)
            self.path = None            # so Save does not overwrite the example
            self.update_title()

    def import_rtl(self):
        if self.confirm_discard():
            names, _ = QFileDialog.getOpenFileNames(
                self, "Import Verilog (select packages too)", self._folder(), RTL_FILTER)
            if names:
                self.import_paths(names)

    def import_paths(self, paths, module=None, **options):
        """Convert a state machine from RTL and show it as a new, unsaved chart.

        options: defines, incdirs and params, as for rtl_read.load."""
        try:
            from rtl2asm import convert_module
            from rtl_read import load
        except ImportError:
            QMessageBox.warning(self, "Cannot import", "Importing needs the pyslang package:\n"
                                "pip install pyslang")
            return
        try:
            found, names = load(paths, module, **options)
            if module is None and len(names) > 1:
                module, ok = QInputDialog.getItem(self, "Import Verilog", "Module to convert:", names,
                                                  names.index(found.name), False)
                if not ok:
                    return
                found, _ = load(paths, module, **options)
            chart, notes = convert_module(found)
        except (OSError, ValueError) as err:
            QMessageBox.warning(self, "Cannot import", str(err))
            return
        self.show_imported(chart, notes)

    def show_imported(self, chart, notes):
        self.set_chart(chart, None)
        self.saved = None               # it exists nowhere yet, so closing should ask
        self.update_title()
        if notes:
            QMessageBox.information(self, "Imported with notes", "\n\n".join(notes))

    def import_python(self):
        if self.confirm_discard():
            name, _ = QFileDialog.getOpenFileName(self, "Import Python", self._folder(), PYTHON_FILTER)
            if name:
                self.import_python_file(name)

    def import_python_file(self, path, function=None):
        """A function becomes the control plane (an ASMD chart), a class with step() the data plane.
        The file is read, not run."""
        try:
            text = Path(path).read_text(encoding="utf-8")
            classes = data_class_names(text)
            names = []
            if function not in classes:
                try:
                    names = [n for n in function_names(text) if n not in ("wrap", "saturate")]
                except ValueError:
                    if not classes:
                        raise
            if function is None and len(names) + len(classes) > 1:
                choices = [f"Control plane: {n}()" for n in names] + [f"Data plane: class {n}" for n in classes]
                picked, ok = QInputDialog.getItem(self, "Import Python", "What to convert:", choices,
                                                  len(choices) - 1, False)
                if not ok:
                    return
                function = picked.split()[-1].rstrip("()")
            elif function is None:
                function = (classes or names or [None])[0]
            if function in classes:
                self.import_data_plane(text, function)
                return
            chart, notes = convert_text(text, function)
        except (OSError, ValueError) as err:
            QMessageBox.warning(self, "Cannot import", f"{Path(path).name}: {err}")
            return
        self.show_imported(chart, notes)

    def import_data_plane(self, text, name):
        """Put a Python class on the data plane of the chart that is open; the control plane stays."""
        plane, notes = data_from_python(text, name, self.chart)
        if self.chart.data_plane and self.chart.data_plane.blocks:
            button = QMessageBox.StandardButton
            if QMessageBox.question(self, "Replace the data plane?",
                                    "This chart already has a data plane. Replace it?",
                                    button.Yes | button.Cancel) != button.Yes:
                return
        if not self.chart.blocks and not (self.chart.data_plane and self.chart.data_plane.blocks):
            self.chart.module = name.lower()
        self.chart.data_plane = plane
        self.show_chart(self.chart)
        self.commit()
        self.planes.setCurrentIndex(1)
        self.data_pane.view.fit()
        if notes:
            QMessageBox.information(self, "Imported with notes", "\n\n".join(notes))

    def arrange_chart(self):
        if self.planes.currentIndex() == 1:
            if self.data_scene.plane.blocks:
                arrange_data(self.data_scene.plane)
                self.data_scene.load(self.data_scene.plane)
                self.data_edited()
                self.data_pane.view.fit()
            return
        if self.as_fsm:
            self.chart.fsm_places = {}
            self.fsm_refresh(self.fsm_scene.selected_state()[0])
            self.fsm_view.fit()
            self.commit()
            return
        if self.chart.blocks:
            arrange(self.chart)
            self.scene.load(self.chart)
            self.selection_changed()
            self.commit()
            self.view.fit()

    def open_path(self, path):
        if Path(path).suffix in (".sv", ".v"):
            self.import_paths([path])
            return
        if Path(path).suffix == ".py":
            self.import_python_file(path)
            return
        try:
            text = Path(path).read_text(encoding="utf-8")
            if str(path).endswith(".fsm.json"):
                self.show_imported(to_chart(Fsm.from_json(text)), [])
                self.show_form(1)
                return
            chart = Chart.from_json(text)
        except (OSError, ValueError) as err:
            QMessageBox.warning(self, "Cannot open chart", f"{Path(path).name}: {err}")
            return
        self.set_chart(chart, Path(path))

    def _folder(self):
        return str(self.path.parent if self.path else Path.home())

    def save(self):
        return self._write_chart(self.path) if self.path else self.save_as()

    def save_as(self):
        start = self.path or Path(self._folder()) / f"{self.chart.module}.asm.json"
        name, _ = QFileDialog.getSaveFileName(self, "Save chart", str(start), FILTER)
        return bool(name) and self._write_chart(Path(name))

    def _write_chart(self, path):
        if not self._write(path, self.chart.to_json() + "\n"):
            return False
        self.path, self.saved = path, self.history[self.position]
        self.last_key = None
        self.update_title()
        return True

    def _write(self, path, text):
        try:
            Path(path).write_text(text, encoding="utf-8")
        except OSError as err:
            QMessageBox.warning(self, "Cannot save", str(err))
            return False
        self.statusBar().showMessage(f"Saved {path}", 5000)
        return True

    # ---- code
    def current_code(self):
        self.refresh_code()
        if not self.code:
            self.statusBar().showMessage("Fix the errors listed below the chart first", 5000)
        return self.code

    def copy_code(self):
        if code := self.current_code():
            QApplication.clipboard().setText(code)
            self.statusBar().showMessage("SystemVerilog copied", 3000)

    def export_sv(self):
        if code := self.current_code():
            start = Path(self._folder()) / f"{self.chart.module}.sv"
            name, _ = QFileDialog.getSaveFileName(self, "Export SystemVerilog", str(start),
                                                  "SystemVerilog (*.sv)")
            if name:
                self._write(name, code)

    def python_model(self):
        """Source of a Python model that behaves like the generated code, or None after a message."""
        if not self.current_code():
            return None
        try:
            from asm2py import convert
        except ImportError:
            QMessageBox.warning(self, "Cannot export", "The Python model needs the pyslang package:\n"
                                "pip install pyslang")
            return None
        try:
            return convert(self.chart)
        except ValueError as err:
            QMessageBox.warning(self, "Cannot export a Python model", str(err))
            return None

    def export_python(self):
        if text := self.python_model():
            start = Path(self._folder()) / f"{self.chart.module}_model.py"
            name, _ = QFileDialog.getSaveFileName(self, "Export Python model", str(start), PYTHON_FILTER)
            if name:
                self._write(name, text)

    def lint(self):
        code = self.current_code()
        if not code:
            return
        tool = shutil.which("verilator") or shutil.which("verilator", path="/opt/homebrew/bin:/usr/local/bin")
        if not tool:
            QMessageBox.information(self, "Verilator not found",
                                    "Install Verilator to check the code, for example with "
                                    "'brew install verilator'.")
            return
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            with tempfile.TemporaryDirectory() as folder:
                file = f"{self.chart.module}.sv"
                (Path(folder) / file).write_text(code, encoding="utf-8")
                run = subprocess.run([tool, "--lint-only", "-Wall", file], cwd=folder,
                                     capture_output=True, text=True, timeout=60)
            output = run.stderr.strip()
        except (OSError, subprocess.TimeoutExpired) as err:
            output = str(err)
        finally:
            QApplication.restoreOverrideCursor()
        box = QMessageBox(self)
        box.setWindowTitle("Verilator")
        if output:
            found = len(re.findall(r"^%(?:Warning-|Error(?!: Exiting))", output, re.M))
            box.setText(f"Verilator reported {found} issue{'s' * (found != 1)}." if found
                        else "Verilator could not finish.")
            box.setDetailedText(output)
        else:
            box.setText("Verilator found no problems.")
        box.exec()

    # ---- picture
    def export_picture(self):
        if not self.chart.blocks:
            return
        start = Path(self._folder()) / f"{self.chart.module}.png"
        kinds = "PNG image (*.png);;SVG drawing (*.svg)"
        if self.scene.pages:            # PNG and SVG show the current page, PDF has them all
            start, kinds = start.with_suffix(".pdf"), f"PDF with every page (*.pdf);;{kinds}"
        name, _ = QFileDialog.getSaveFileName(self, "Export picture", str(start), kinds)
        if name and not self.write_picture(name):
            QMessageBox.warning(self, "Cannot save", f"Could not write {name}")

    def write_graph(self, name):
        """The state graph as PNG or SVG."""
        scene, svg = self.fsm_scene, name.lower().endswith(".svg")
        selected, scene.loading, scene.exporting = scene.selectedItems(), True, True
        scene.clearSelection()
        rect = scene.itemsBoundingRect().adjusted(-20, -20, 20, 20)
        if svg:
            target = QSvgGenerator()
            target.setFileName(name)
            target.setSize(rect.size().toSize())
            target.setViewBox(QRectF(0, 0, rect.width(), rect.height()))
        else:
            target = QImage((rect.size() * 2).toSize(), QImage.Format.Format_RGB32)
        painter = QPainter()
        ok = painter.begin(target)
        if ok:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            scene.render(painter, source=rect)
            painter.end()
            ok = svg or target.save(name)
        for item in selected:
            item.setSelected(True)
        scene.loading = scene.exporting = False
        return ok

    def write_picture(self, name):
        if self.as_fsm:
            return self.write_graph(name)
        pdf = name.lower().endswith(".pdf")
        sheet, where = self.scene.sheet, self.view.save_place()
        if pdf:
            self.scene.set_sheet(PAPER)         # on screen, pages have the shape of the window
        rects = [self.scene.chart_rect().adjusted(-20, -20, 20, 20)]
        if self.scene.pages:
            rects = [self.scene.page_rect(n) for n in range(len(self.scene.pages))]
            rects = rects if pdf else [rects[self.page]]
        rect = rects[0]
        selected = self.scene.selectedItems()
        problems, self.scene.exporting = self.problems, True
        self.scene.clearSelection()
        self.scene.show_problems([])
        svg = name.lower().endswith(".svg")
        if pdf:
            target = QPdfWriter(name)
            target.setPageLayout(QPageLayout(QPageSize(QPageSize.PageSizeId.Letter),
                                             QPageLayout.Orientation.Landscape, QMarginsF()))
        elif svg:
            target = QSvgGenerator()
            target.setFileName(name)
            target.setSize(rect.size().toSize())
            target.setViewBox(QRectF(0, 0, rect.width(), rect.height()))
        else:
            target = QImage((rect.size() * 2).toSize(), QImage.Format.Format_RGB32)
        painter = QPainter()
        ok = painter.begin(target)
        if ok:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            for n, rect in enumerate(rects):
                if n:
                    target.newPage()
                self.scene.render(painter, source=rect)
            painter.end()
            ok = pdf or svg or target.save(name)
        self.scene.exporting = False
        self.scene.set_sheet(sheet)
        self.view.restore_place(where)
        for item in selected:
            item.setSelected(True)
        self.scene.show_problems(problems)
        return ok

    def closeEvent(self, event):
        if self.confirm_discard():
            self.refresh_timer.stop()
            self.shape_timer.stop()
            self.scene.shut_down()
            self.fsm_scene.blockSignals(True)       # clearing a selection while closing would call back
            self.data_scene.blockSignals(True)
            event.accept()
        else:
            event.ignore()


def report_error(kind, error, trace):
    """Show an unexpected error; without this hook PyQt would abort and lose the chart."""
    traceback.print_exception(kind, error, trace)
    if not report_error.showing:
        report_error.showing = True
        QMessageBox.critical(None, "asm2rtl", f"Something went wrong: {error or kind.__name__}\n\n"
                             "The chart is still open. Details are in the terminal.")
        report_error.showing = False


report_error.showing = False


def main():
    signal.signal(signal.SIGINT, signal.SIG_DFL)        # Ctrl-C in the terminal quits
    sys.excepthook = report_error
    app = QApplication(sys.argv)
    app.setApplicationName("asm2rtl")
    window = MainWindow(sys.argv[1] if len(sys.argv) > 1 else None)
    window.show()
    window.fit()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
