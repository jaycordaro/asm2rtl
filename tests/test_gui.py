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
from pages import paginate  # noqa: E402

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


def test_python_both_ways(win, monkeypatch):
    win.open_path(ROOT / "examples" / "gcd.py")
    assert win.is_modified() and "module gcd" in win.code and "a_next = a - b" in win.code
    space = {}
    exec(win.python_model(), space)             # the model asm2rtl just wrote
    model = space["Gcd"]()
    out = model.tick(start=1, a_in=48, b_in=36)
    while not out.done:
        out = model.tick(start=0)
    assert out.result == 12
    shown = []
    monkeypatch.setattr("asm2rtl.QMessageBox.warning", lambda *a: shown.append(a[2]))
    win.import_python_file(ROOT / "tests" / "lockstep.py", "flat")
    assert shown and "module gcd" in win.code


def test_data_plane_editing(win, tmp_path, app):
    """Add blocks from the library, wire them with the mouse, set a parameter, undo, save, open."""
    win.planes.setCurrentIndex(1)
    pane, scene, view = win.data_pane, win.data_scene, win.data_pane.view
    app.processEvents()
    for kind in ("inport", "gain", "outport"):
        pane.add_in_middle(kind)
    plane = win.chart.data_plane
    inport, gain, outport = sorted(plane.blocks.values(), key=lambda b: b.id)
    for b, x in ((inport, 0), (gain, 120), (outport, 240)):
        scene.items_by_id[b.id].setPos(x, 0)
    app.processEvents()

    def drag(src, dst, port):
        a = view.mapFromScene(scene.items_by_id[src.id].output_point())
        b = view.mapFromScene(scene.items_by_id[dst.id].input_point(port))
        vp = view.viewport()
        QTest.mousePress(vp, LEFT, pos=a)
        QTest.mouseMove(vp, b)
        QTest.mouseRelease(vp, LEFT, pos=b)
        app.processEvents()
    drag(inport, gain, 0)
    drag(gain, outport, 0)
    assert len(plane.wires) == 2
    win.refresh_code()
    assert "assign out1 = Gain1;" in win.code and "input  logic signed [15:0] in1" in win.code

    scene.clearSelection()
    scene.items_by_id[gain.id].setSelected(True)
    app.processEvents()
    assert win.block_stack.currentWidget() is win.data_panel
    box = win.data_panel.widgets["gain"]
    box.selectAll()
    QTest.keyClicks(box, "-5")
    win.refresh_code()
    assert "assign Gain1 = 19'(in1) * (-19'sd5);" in win.code
    assert "Output type: s19" in win.data_panel.info.text()

    win.step_history(-1)
    assert win.chart.data_plane.blocks[gain.id].params["gain"] != "-5"
    win.step_history(1)
    assert win.chart.data_plane.blocks[gain.id].params["gain"] == "-5"

    scene.clearSelection()
    scene.items_by_id[gain.id].setSelected(True)
    QTest.keyClick(view, Qt.Key.Key_Delete)
    assert gain.id not in win.chart.data_plane.blocks and win.chart.data_plane.wires == []
    win.step_history(-1)
    assert len(win.chart.data_plane.wires) == 2

    path = tmp_path / "plane.asm.json"
    win._write_chart(path)
    again = Chart.from_json(path.read_text())
    assert again.data_plane == win.chart.data_plane


def test_data_plane_from_python(win, monkeypatch):
    """A class with step() goes onto the data plane of the open chart; the control plane stays."""
    win.open_path(ROOT / "examples" / "gcd.asm.json")
    states = len(win.chart.blocks)
    monkeypatch.setattr("asm2rtl.QMessageBox.question", lambda *a: None)
    win.import_python_file(ROOT / "examples" / "mac.py")
    assert len(win.chart.blocks) == states and win.chart.data_plane and win.planes.currentIndex() == 1
    assert "assign y = Convert1;" in win.code and "module gcd" in win.code
    space = {}
    exec(win.python_model(), space)             # the model asm2rtl just wrote
    assert "Gcd" in space
    shown = []
    monkeypatch.setattr("asm2rtl.QMessageBox.warning", lambda *a: shown.append(a[2]))
    win.arrange_chart()                         # arranges the data plane, the tab in front
    assert len(win.chart.blocks) == states and not shown


def test_state_graph_editing(win, tmp_path, app, monkeypatch):
    """Draw a machine as a state graph; the chart and the code follow, and undo works."""
    win.show_form(1)
    app.processEvents()
    graph, view, vp = win.fsm_scene, win.fsm_view, win.fsm_view.viewport()
    said = []
    monkeypatch.setattr("asm2rtl.QMessageBox.warning", lambda *a: said.append(a[2]))
    for name, x in (("IDLE", -120), ("RUN", 120)):
        QTest.mouseDClick(vp, LEFT, pos=view.mapFromScene(QPointF(x, 0)))
        app.processEvents()
        win.fsm_panel.name.selectAll()
        QTest.keyClicks(win.fsm_panel.name, name)
    ids = {b.name: b.id for b in win.chart.states()}
    assert set(ids) == {"IDLE", "RUN"} and win.chart.reset_state == ids["IDLE"]

    def pull(src, dst, condition):
        monkeypatch.setattr("asm2rtl.QInputDialog.getText", lambda *a: (condition, True))
        a, b = graph.states[ids[src]], graph.states[ids[dst]]
        QTest.mousePress(vp, LEFT, pos=view.mapFromScene(a.pos() + a.dot()))
        QTest.mouseMove(vp, view.mapFromScene(b.pos()))
        QTest.mouseRelease(vp, LEFT, pos=view.mapFromScene(b.pos()))
        app.processEvents()
    pull("IDLE", "RUN", "go")
    pull("RUN", "IDLE", "")
    win.signal_panel.declare_missing()
    win.refresh_code()
    assert win.code and "if (go) begin" in win.code and not said
    pull("RUN", "RUN", "")                      # IDLE takes every case already
    assert len(said) == 1 and "never go to IDLE" in said[0]

    graph.clearSelection()
    graph.states[ids["RUN"]].setSelected(True)
    table = win.fsm_panel.table
    assert table.rowCount() == 1 and table.cellWidget(0, 0).currentText() == "IDLE"
    table.item(0, 1).setText("stop &&")         # refused: the chart stays as it is
    app.processEvents()
    assert "missing value" in win.fsm_panel.note.text() and [b.cond for b in win.chart.blocks.values() if b.cond] == ["go"]
    table.item(0, 1).setText("stop")
    app.processEvents()
    assert sorted(b.cond for b in win.chart.blocks.values() if b.cond) == ["go", "stop"]
    win.step_history(-1)
    assert [b.cond for b in win.chart.blocks.values() if b.cond] == ["go"] and win.as_fsm
    win.step_history(1)

    arrow = next(a for a in graph.arrows if a.src == ids["RUN"])
    graph.clearSelection()
    arrow.setSelected(True)
    QTest.keyClick(view, Qt.Key.Key_Delete)
    assert [b.cond for b in win.chart.blocks.values() if b.cond] == ["go"]
    graph.clearSelection()
    graph.states[ids["RUN"]].setSelected(True)
    QTest.keyClick(view, Qt.Key.Key_Delete)
    assert [b.name for b in win.chart.states()] == ["IDLE"] and len(win.chart.blocks) == 1

    win.show_form(0)
    assert win.control.currentWidget() is win.view and win.tools[STATE].isEnabled()


def test_state_graph_of_files(win, tmp_path, app, monkeypatch):
    """RTL to state graph, saved as a state machine and opened again; pictures and moved states."""
    win.open_path(ROOT / "examples" / "traffic_light.sv")
    win.show_form(1)
    before = win.code
    assert len(win.fsm_scene.states) == 4 and before
    item = next(iter(win.fsm_scene.states.values()))
    vp, view = win.fsm_view.viewport(), win.fsm_view
    start = view.mapFromScene(item.pos())
    QTest.mousePress(vp, LEFT, pos=start)
    for k in (10, 30, 50):
        QTest.mouseMove(vp, start + QPoint(0, k))
    QTest.mouseRelease(vp, LEFT, pos=start + QPoint(0, 50))
    places = win.chart.fsm_places
    assert len(places) == 4
    win.refresh_code()
    assert win.code == before                   # where states are drawn is not in the code
    path = tmp_path / "t.fsm.json"
    monkeypatch.setattr("asm2rtl.QFileDialog.getSaveFileName", lambda *a: (str(path), ""))
    win.export_fsm()
    for name in ("g.png", "g.svg"):
        assert win.write_picture(str(tmp_path / name)) and (tmp_path / name).stat().st_size > 2000
    win.saved = win.history[win.position]
    win.open_path(path)
    assert win.as_fsm and list(win.chart.fsm_places.values()) == list(places.values())
    assert "module traffic_light" in win.code
    win.arrange_chart()
    assert win.chart.fsm_places == {}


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


def big_chart(states=6, steps=25):
    """Long states whose decisions leave for other states and rejoin further down."""
    chart = Chart(signals=[Signal("go"), Signal("busy", "output")])
    tops = [chart.add_block(STATE, name=f"ST{i}", y=200 * i) for i in range(states)]
    for i, top in enumerate(tops):
        last = (top.id, "out")
        for n in range(steps):
            d, o = chart.add_block(DECISION, cond="go"), chart.add_block(OUTPUT, actions="busy")
            chart.connect(*last, d.id)
            chart.connect(d.id, "true", o.id)
            if n % 3:
                chart.connect(d.id, "false", tops[(i + n) % states].id)
                last = (o.id, "out")
            else:
                join = chart.add_block(OUTPUT, actions="busy")
                chart.connect(o.id, "out", join.id)
                chart.connect(d.id, "false", join.id)
                last = (join.id, "out")
        chart.connect(*last, tops[(i + 1) % states].id)
    return chart


def test_page_view(win, tmp_path):
    chart = big_chart()
    win.set_chart(chart, None)
    before, code = chart.to_json(), win.code
    win.page_action.trigger()
    scene, pages = win.scene, win.scene.pages
    assert len(pages) > 3 and win.page == 0
    assert sorted(b for p in pages for b in p.blocks) == sorted(chart.blocks)
    where = {b: n for n, p in enumerate(pages) for b in p.blocks}
    boxes = []
    for n, page in enumerate(pages):
        l, t, r, b = page.rect
        here = [scene.blocks[i].scene_rect() for i in page.blocks]
        here += [tag.rect for tag in [*page.entries, *page.exits.values()]]
        for i, (x0, y0, x1, y1) in enumerate(here):
            assert l < x0 and t < y0 and x1 < r and y1 < b
            assert not any(x0 < c and a < x1 and y0 < d and e < y1 for a, e, c, d in here[:i])
        boxes += here
    # every arrow that changes page has a tag at each end with the same name
    crossing = [e for e in chart.edges if where[e.src] != where[e.dst]]
    assert crossing and sum(len(p.exits) for p in pages) == len(crossing)
    names = []
    for e in crossing:
        out = pages[where[e.src]].exits[e.src, e.port]
        back = next(t for t in pages[where[e.dst]].entries if t.block == e.dst)
        assert out.text == f"{back.text.split()[0]}  p{where[e.dst] + 1}" and e.src in back.others
        names.append((back.text.split()[0], e.dst))
    assert len({n for n, _ in names}) == len({d for _, d in set(names)})

    win.turn_page(1)
    assert win.page == 1 and win.page_label.text() == f"Page 2 of {len(pages)}"
    e = next(e for e in crossing if where[e.dst] != 1)
    win.show_page(where[e.src])
    tag = pages[where[e.src]].exits[e.src, e.port]
    QTest.mouseClick(win.view.viewport(), LEFT, pos=at(win, sum(tag.rect[::2]) / 2, tag.point[1]))
    assert win.page == where[e.dst] and [b.id for b in scene.selected_blocks()] == [e.dst]

    pdf = tmp_path / "chart.pdf"
    assert win.write_picture(str(pdf))
    paper, _ = paginate(chart, {i: (b.rect.width(), b.rect.height()) for i, b in scene.blocks.items()})
    assert pdf.read_bytes().count(b"/Type /Page\n") == len(paper)
    assert scene.sheet == win.window_shape() and len(scene.pages) == len(pages)
    assert win.write_picture(str(tmp_path / "page.png"))

    win.page_action.trigger()                   # looking at pages changed nothing
    assert not scene.pages and chart.to_json() == before and win.current_code() == code
    b = next(iter(chart.blocks.values()))
    assert scene.blocks[b.id].pos() == QPointF(b.x, b.y)


def test_editing_in_page_view(win):
    win.set_chart(big_chart(), None)
    places = {b.id: (b.x, b.y) for b in win.chart.blocks.values()}
    win.page_action.trigger()
    block = win.chart.blocks[win.scene.pages[2].blocks[0]]
    win.fit(block)
    item = win.scene.blocks[block.id]
    item.setSelected(True)
    spot = win.view.mapFromScene(item.pos())
    block.actions = block.cond = "go " + "|| go " * 12
    win.scene.refresh_block(block.id)
    win.scene.route()
    assert (win.view.mapFromScene(item.pos()) - spot).manhattanLength() <= 4
    drag(win, at(win, item.x(), item.y() + 20), at(win, item.x() + 90, item.y() + 90))
    QTest.keyClick(win.view, "S")               # blocks are neither moved nor added here
    assert win.scene.tool is None
    edge = next(e for e in win.chart.edges if e.src == block.id)
    win.scene.clearSelection()
    win.scene.arrows[edge.src, edge.port].setSelected(True)
    win.scene.delete_selected()
    assert win.chart.target(edge.src, edge.port) is None
    win.step_history(-1)
    assert win.scene.pages and win.chart.target(edge.src, edge.port) == edge.dst
    assert {b.id: (b.x, b.y) for b in win.chart.blocks.values()} == places


def test_page_view_of_small_and_empty_charts(win):
    win.page_action.trigger()                   # empty chart
    win.turn_page(1)
    win.open_path(ROOT / "examples" / "gcd.asm.json")
    assert len(win.scene.pages) == 1 and not win.scene.pages[0].exits
    win.set_chart(Chart(), None)
    win.page_action.trigger()
    assert win.tools[STATE].isEnabled()


def test_resizing_refits_until_zoomed(win):
    view = win.view

    def scale_at(w, h):
        win.resize(w, h)
        QApplication.processEvents()
        return view.transform().m11()

    def fills(rect):
        shown = view.mapToScene(view.viewport().rect()).boundingRect()
        return shown.contains(rect) and max(rect.width() / shown.width(),
                                            rect.height() / shown.height()) > 0.85
    win.set_chart(big_chart(), None)
    small = scale_at(1000, 700)
    assert fills(win.scene.chart_rect())
    assert scale_at(1700, 1100) > small and fills(win.scene.chart_rect())

    win.page_action.trigger()
    win.turn_page(1)
    for size in ((1000, 700), (1700, 1100), (1900, 800), (1900, 760), (1100, 900)):
        first = win.scene.pages[win.page].blocks[0]
        scale_at(*size)
        QTest.qWait(250)                        # pages are laid out again once resizing stops
        shown, page = view.mapToScene(view.viewport().rect()).boundingRect(), win.page
        rect = win.scene.page_rect(page)
        assert first in win.scene.pages[page].blocks and shown.contains(rect)
        assert min(rect.width() / shown.width(), rect.height() / shown.height()) > 0.85
    view.zoom(1.5)
    zoomed = view.transform().m11()
    sheet = win.scene.sheet
    assert scale_at(1800, 700) == pytest.approx(zoomed)     # a zoom the user chose is kept
    QTest.qWait(250)
    assert win.scene.sheet == sheet and view.transform().m11() == pytest.approx(zoomed)
    win.fit()
    assert win.scene.sheet == win.window_shape() and fills(win.scene.page_rect(win.page))


def test_edge_arrows_turn_pages(win):
    back, forward = win.view.edge_arrows
    win.set_chart(big_chart(), None)
    assert not back.isVisible() and not forward.isVisible()
    win.page_action.trigger()
    assert not back.isVisible() and forward.isVisible()
    for n in range(1, len(win.scene.pages)):
        QTest.mouseClick(forward, LEFT)
        assert win.page == n and back.isVisible()
    assert not forward.isVisible()
    QTest.mouseClick(back, LEFT)
    assert win.page == len(win.scene.pages) - 2 and forward.isVisible()
    win.page_action.trigger()
    assert not back.isVisible() and not forward.isVisible()
