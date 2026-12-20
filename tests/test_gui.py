import os
import subprocess
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402
from PyQt6.QtCore import QPoint, QPointF, Qt  # noqa: E402
from PyQt6.QtTest import QTest  # noqa: E402
from PyQt6.QtGui import QWheelEvent  # noqa: E402
from PyQt6.QtWidgets import QApplication, QMenu  # noqa: E402

from asm_model import DECISION, OUTPUT, STATE, Chart, Signal  # noqa: E402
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


def test_large_chart_opens_quickly(win):
    """Hundreds of blocks spread far beyond the usual canvas."""
    chart = Chart(module="large", signals=[Signal("go")])
    count = 400
    for i in range(count):
        chart.add_block(DECISION if i % 2 else STATE, (i % 40) * 600, (i // 40) * 400,
                        **({"cond": "go"} if i % 2 else {"name": f"S{i}"}))
    ids = list(chart.blocks)
    for i, bid in enumerate(ids):
        nxt = ids[(i + 1) % count]
        if i % 2:
            chart.connect(bid, "true", nxt)
            chart.connect(bid, "false", ids[(i * 7 + 1) // 2 * 2 % count])
        else:
            chart.connect(bid, "out", nxt)
    start = time.perf_counter()
    win.set_chart(chart, None)
    assert time.perf_counter() - start < 20
    scene = win.scene
    assert scene.sceneRect().contains(scene.chart_rect())
    before = {k: pts for k, (_, pts) in scene.routed.items()}
    moved = ids[5]
    scene.blocks[moved].setPos(scene.blocks[moved].pos() + QPointF(0, 60))
    scene.route()
    changed = {k for k, (_, pts) in scene.routed.items() if pts != before[k]}
    touching = {(e.src, e.port) for e in chart.edges if moved in (e.src, e.dst)}
    assert touching <= changed and len(changed) < 60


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


def test_zoom_keeps_the_point_under_the_mouse(win):
    win.open_path(ROOT / "examples" / "gcd.asm.json")
    view, spot = win.view, QPointF(200, 150)
    for delta in (120, 480, -960, 240):
        before, scale = view.mapToScene(spot.toPoint()), view.transform().m11()
        view.wheelEvent(QWheelEvent(spot, view.mapToGlobal(spot), QPoint(), QPoint(0, delta),
                                    Qt.MouseButton.NoButton, Qt.KeyboardModifier.ControlModifier,
                                    Qt.ScrollPhase.NoScrollPhase, False))
        assert (view.transform().m11() > scale) == (delta > 0)
        moved = view.mapFromScene(before) - spot.toPoint()
        assert moved.manhattanLength() <= 4
    assert win.zoom_button.text() == f"{100 * view.transform().m11():.0f}%"


def test_zoom_works_from_a_tiny_fit_and_stops_at_the_limits(win):
    a = place(win, "S", 0, 0)
    win.scene.create(STATE, QPointF(90000, 0))
    win.view.fit()
    tiny = win.view.transform().m11()
    assert tiny < win.view.MIN_ZOOM
    win.view.zoom(1.25)
    assert win.view.transform().m11() == pytest.approx(tiny * 1.25)
    for _ in range(60):
        win.view.zoom(1.25)
    assert win.view.transform().m11() == pytest.approx(win.view.MAX_ZOOM)
    for _ in range(60):
        win.view.zoom(0.8)
    assert win.view.transform().m11() == pytest.approx(win.view.MIN_ZOOM)
    win.view.actual_size()
    assert win.view.transform().m11() == pytest.approx(1) and a


@pytest.mark.parametrize("how", ["tool", "space", "middle"])
def test_pan_moves_the_view_and_not_the_blocks(win, how):
    win.open_path(ROOT / "examples" / "gcd.asm.json")
    view, block = win.view, next(iter(win.chart.blocks.values()))
    start = at(win, block.x, block.y + 15)          # on a block, which must stay where it is
    place_before, scene_before = (block.x, block.y), view.mapToScene(start)
    view.setFocus()
    if how == "tool":
        QTest.keyClick(view, "H")
        assert win.pan_action.isChecked()
    elif how == "space":
        QTest.keyPress(view, Qt.Key.Key_Space)
    button = Qt.MouseButton.MiddleButton if how == "middle" else LEFT
    end = start + QPoint(70, 45)
    QTest.mousePress(view.viewport(), button, pos=start)
    QTest.mouseMove(view.viewport(), end)
    QTest.mouseRelease(view.viewport(), button, pos=end)
    assert (view.mapFromScene(scene_before) - end).manhattanLength() <= 2
    assert (block.x, block.y) == place_before and not win.is_modified()
    if how == "space":
        QTest.keyRelease(view, Qt.Key.Key_Space)
    elif how == "tool":
        QTest.keyClick(view, Qt.Key.Key_Escape)
    assert not view.hand and not view.space and view.grabbed is None
    drag(win, end, end + QPoint(60, 0))             # ordinary dragging is back
    assert block.x > place_before[0]
