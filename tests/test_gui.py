import os
import subprocess
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402
from PyQt6.QtCore import QPointF, Qt  # noqa: E402
from PyQt6.QtTest import QTest  # noqa: E402
from PyQt6.QtWidgets import QApplication, QMenu  # noqa: E402

from asm_model import DECISION, OUTPUT, STATE  # noqa: E402
from asm2rtl import MainWindow  # noqa: E402

LEFT = Qt.MouseButton.LeftButton


@pytest.fixture(scope="module")
def app():
    yield QApplication.instance() or QApplication([])


@pytest.fixture
def win(app):
    w = MainWindow()
    w.show()
    w.activateWindow()
    app.processEvents()
    yield w
    w.saved = w.history[w.position]     # no "unsaved changes" dialog on close
    w.close()


def at(win, x, y):
    return win.view.mapFromScene(QPointF(x, y))


def place(win, key, x, y):
    QTest.keyClick(win.view, key)
    QTest.mouseClick(win.view.viewport(), LEFT, pos=at(win, x, y))
    return win.scene.selected_blocks()[0]


def drag(win, start, end):
    vp = win.view.viewport()
    QTest.mousePress(vp, LEFT, pos=start)
    QTest.mouseMove(vp, (start + end) / 2)
    QTest.mouseMove(vp, end)
    QTest.mouseRelease(vp, LEFT, pos=end)
    QApplication.processEvents()


def port(win, block, name="out"):
    p = win.scene.blocks[block.id].ports[name].scenePos()
    return at(win, p.x(), p.y())


def test_draw_a_chart_with_the_mouse(win, monkeypatch):
    s = place(win, Qt.Key.Key_S, 0, 50)
    d = place(win, Qt.Key.Key_D, 0, 170)
    assert (s.kind, d.kind) == (STATE, DECISION)
    win.block_panel.cond.setFocus()
    QTest.keyClicks(win.block_panel.cond, "go")
    drag(win, port(win, s), at(win, 0, 210))
    assert win.chart.target(s.id) == d.id
    drag(win, port(win, d, "false"), at(win, 0, 60))
    assert win.chart.target(d.id, "false") == s.id

    # dropping on empty space offers a new block there
    monkeypatch.setattr(QMenu, "exec", lambda menu, *a: menu.actions()[2])
    drag(win, port(win, d, "true"), at(win, 0, 320))
    o = win.chart.blocks[win.chart.target(d.id, "true")]
    assert o.kind == OUTPUT
    win.block_panel.output_actions.setPlainText("hit\nn <= n + 1")
    drag(win, port(win, o), at(win, 0, 60))
    win.signal_panel.declare_missing()
    assert {x.name: x.direction for x in win.chart.signals} == {
        "go": "input", "hit": "output", "n": "internal"}
    code = win.current_code()
    assert "if (go) begin" in code and "n_next = n + 1;" in code and win.problems == []

    # undo everything, then redo everything
    final = win.chart.to_json()
    for _ in win.history:
        win.step_history(-1)
    assert not win.chart.blocks
    for _ in win.history:
        win.step_history(1)
    assert win.chart.to_json() == final


def test_move_delete_duplicate(win):
    a = place(win, Qt.Key.Key_S, 0, 50)
    drag(win, at(win, 0, 60), at(win, 103, 164))
    assert (a.x, a.y) == (100, 150) and win.scene.before_drag is None
    win.step_history(-1)
    a = win.chart.blocks[a.id]
    assert (a.x, a.y) == (0, 50)
    win.scene.blocks[a.id].setSelected(True)
    win.scene.duplicate_selected()
    assert [b.name for b in win.chart.states()] == ["S0", "S1"]
    QTest.keyClick(win.view, Qt.Key.Key_Backspace)
    assert [b.name for b in win.chart.states()] == ["S0"]


def test_letters_typed_in_an_editor_stay_there(win):
    place(win, Qt.Key.Key_S, 0, 50)
    win.edit_block()
    QTest.keyClicks(win.block_panel.name, "SDC")
    QTest.keyClick(win.block_panel.name, Qt.Key.Key_Backspace)
    assert win.chart.states()[0].name == "SD" and win.scene.tool is None


def test_swapping_exits(win):
    d = place(win, Qt.Key.Key_D, 0, 50)
    box = win.block_panel.true_side
    box.setCurrentIndex(box.findData("right"))
    box.activated.emit(box.currentIndex())
    assert (d.true_side, d.false_side) == ("right", "bottom")


def test_files_and_pictures(win, tmp_path):
    win.open_path(ROOT / "examples" / "gcd.asm.json")
    assert win.problems == [] and "module gcd" in win.code
    assert not win.is_modified()
    assert win._write_chart(tmp_path / "copy.asm.json")
    assert (tmp_path / "copy.asm.json").read_text() == (ROOT / "examples" / "gcd.asm.json").read_text()
    for name in ("x.png", "x.svg"):
        assert win.write_picture(str(tmp_path / name)) and (tmp_path / name).stat().st_size > 2000


def test_export_uses_the_latest_edit(win):
    win.open_path(ROOT / "examples" / "gcd.asm.json")
    win.module_panel.fields["module"].clear()
    QTest.keyClicks(win.module_panel.fields["module"], "fresh")
    assert "module fresh" in win.current_code()



def test_import_verilog(win):
    win.import_paths([ROOT / "tests" / "rtl" / "mixed.sv"], module="mixed")
    assert win.is_modified() and "module mixed" in win.code and "add4 u_add" in win.code
    win.tabs.setCurrentWidget(win.logic_panel)
    win.logic_panel.edit.appendPlainText("// more")
    assert "// more" in win.current_code()
    win.step_history(-1)
    assert "// more" not in win.logic_panel.edit.toPlainText()
    before = win.current_code()
    win.arrange_chart()
    for panel in (win.signal_panel, win.module_panel):      # reading the tables back changes nothing
        (panel.store if panel is win.signal_panel else panel.store_params)()
    assert win.current_code() == before


def test_quitting_with_a_block_selected_does_not_crash(tmp_path):
    script = f"""
import sys; sys.path.insert(0, {str(ROOT)!r})
from PyQt6.QtCore import QTimer
import asm2rtl
real = asm2rtl.MainWindow.show
def show(self):
    real(self)
    next(iter(self.scene.blocks.values())).setSelected(True)
    QTimer.singleShot(100, self.close)
asm2rtl.MainWindow.show = show
sys.argv = ["x", {str(ROOT / "examples" / "gcd.asm.json")!r}]
asm2rtl.main()
"""
    run = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
