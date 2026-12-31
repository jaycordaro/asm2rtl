"""State machines (FSM) to and from charts: the hardware has to stay the same."""
import random
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
pytest.importorskip("pyslang")
from asm2py import ModelError  # noqa: E402
from asm_fsm import (Fsm, FsmError, Rule, State, Transition, from_chart, join_condition, load_chart,  # noqa: E402
                     moves_of, never_taken, remove_state, set_moves, split_condition, to_chart)
from asm_model import DECISION, OUTPUT, STATE, Chart, Signal, validate  # noqa: E402
from lockstep import compare, load_model, stimulus  # noqa: E402

needs_simulator = pytest.mark.skipif(not (shutil.which("iverilog") and shutil.which("verilator")),
                                     reason="needs Icarus Verilog and Verilator")
DESIGNS = [ROOT / "examples" / n for n in ("gcd.asm.json", "uart_tx.asm.json", "mac_burst.asm.json", "traffic_light.sv",
                                           "spi_regs.sv")]
DESIGNS += sorted((ROOT / "tests" / "rtl").glob("*.sv"))


def same(a, b, cycles=2000, seed=1):
    """Both charts give the same outputs in every cycle."""
    one, two = load_model(a), load_model(b)
    for c, now in enumerate(stimulus(a, one, cycles, seed)):
        x, y = one.tick(**now), two.tick(**now)
        assert x == y, f"cycle {c}: {x} became {y}"


# ------------------------------------------------------------------ whole designs
@pytest.mark.parametrize("path", DESIGNS, ids=lambda p: p.name)
def test_designs_survive(path):
    chart, _ = load_chart(path)
    fsm = from_chart(chart)
    text = fsm.to_json()
    again = to_chart(Fsm.from_json(text))
    assert not [p.message for p in validate(again) if p.severity == "error"]
    assert {b.name for b in again.states()} == {b.name for b in chart.states()}
    assert again.signals == chart.signals and again.other_logic == chart.other_logic
    assert again.data_plane == chart.data_plane
    try:
        same(chart, again)
    except ModelError:
        assert path.name in ("spi_regs.sv", "mixed.sv", "packaged.sv")      # need another file


@needs_simulator
@pytest.mark.parametrize("name", ["gcd.asm.json", "uart_tx.asm.json", "mac_burst.asm.json"])
def test_verilog_of_a_converted_chart(tmp_path, name):
    chart = load_chart(ROOT / "examples" / name)[0]
    assert compare(to_chart(from_chart(chart)), tmp_path, cycles=1000) > 1000


def test_what_the_transitions_say():
    fsm = from_chart(load_chart(ROOT / "examples" / "gcd.asm.json")[0])
    assert fsm.reset == "S_IDLE" and [s.name for s in fsm.states] == ["S_IDLE", "S_CALC", "S_DONE"]
    idle, calc, done = fsm.states
    assert idle.transitions == [Transition("S_CALC", "start", "a <= a_in\nb <= b_in")]
    assert calc.transitions == [Transition("S_DONE", "b == 0"),
                                Transition("S_CALC", "!(b == 0) && a < b", "a <= b\nb <= a"),
                                Transition("S_CALC", "!(b == 0) && !(a < b)", "a <= a - b")]
    assert done.actions == "done\nresult = a" and done.transitions == [Transition("S_IDLE")]


# ------------------------------------------------------------------ random state machines, by an interpreter
SIGNALS = [Signal("a"), Signal("b"), Signal("v", "input", "3"), Signal("n", "output", "4"), Signal("m", "output", "4"),
           Signal("q", "output", "4", value="0"), Signal("at", "output", "3")]
TESTS = {"a": lambda e: e["a"] != 0, "!b": lambda e: e["b"] == 0, "v == 3": lambda e: e["v"] == 3,
         "v != 3": lambda e: e["v"] != 3, "v < 2": lambda e: e["v"] < 2, "n > 5": lambda e: e["n"] > 5,
         "(a || b)": lambda e: bool(e["a"] or e["b"]), "!(a && b)": lambda e: not (e["a"] and e["b"]),
         "v >= 2": lambda e: e["v"] >= 2}
ACTIONS = {"n <= n + 1": ("n", lambda e: e["n"] + 1), "n <= v": ("n", lambda e: e["v"]),
           "m <= n": ("m", lambda e: e["n"]), "m <= m + 3": ("m", lambda e: e["m"] + 3),
           "q = v": ("q", lambda e: e["v"]), "q = 4'd9": ("q", lambda e: 9)}


def random_fsm(rng, rules):
    names = [f"S{i}" for i in range(rng.randint(1, 5))]

    def cond(least=0):
        return rng.sample(sorted(TESTS), rng.randint(least, 3))

    def actions():
        return rng.sample(sorted(ACTIONS), rng.randint(0, 2))
    plan = {}
    for i, n in enumerate(names):
        plan[n] = ([f"at = {i}"], [(cond(), actions()) for _ in range(rng.randint(0, 3) if rules else 0)],
                   [(rng.choice(names), cond(), actions()) for _ in range(rng.randint(0, 4))])
    base = Chart(module="random_fsm", signals=[Signal(**vars(s)) for s in SIGNALS])
    states = [State(n, "\n".join(own), [Transition(to, " && ".join(c), "; ".join(a)) for to, c, a in moves],
                    rules=[Rule(" && ".join(c), "\n".join(a)) for c, a in rs]) for n, (own, rs, moves) in plan.items()]
    return Fsm(states, names[0], base), plan, names


@pytest.mark.parametrize("rules", [False, True])
@pytest.mark.parametrize("seed", range(60))
def test_random_machines(seed, rules):
    rng = random.Random(seed)
    fsm, plan, names = random_fsm(rng, rules)
    chart = to_chart(fsm)
    models = [load_model(chart), load_model(to_chart(from_chart(chart)))]
    for m in models:
        m.tick(rst_n=0)
    state, regs = names[0], dict(n=0, m=0)
    for c in range(250):
        now = dict(a=rng.randint(0, 1), b=rng.randint(0, 1), v=rng.randint(0, 7))
        env, new, q, to = {**now, **regs}, dict(regs), 0, state
        _, rs, moves = plan[state]
        taken = next(((t, a) for t, cond, a in moves if all(TESTS[x](env) for x in cond)), (state, []))
        done = [x for cond, a in rs if all(TESTS[k](env) for k in cond) for x in a] + taken[1]
        for x in done:
            name, value = ACTIONS[x]
            if name == "q":
                q = value(env)
            else:
                new[name] = value(env) % 16
        want = dict(n=regs["n"], m=regs["m"], q=q, at=names.index(state))
        for k, m in enumerate(models):
            assert vars(m.tick(rst_n=1, **now)) == want, f"cycle {c}, model {k}, state {state}"
        state, regs = taken[0], new


def test_independent_decisions_become_rules():
    """Eight decisions one after another are 256 ways, but only eight things to do."""
    chart = Chart(module="wide", signals=[Signal("go"), Signal("x", "input", "8"), Signal("y", "output", "8")])
    s, t = chart.add_block(STATE, name="S"), chart.add_block(STATE, name="T")
    chart.connect(t.id, "out", s.id)
    last = (s.id, "out")
    for i in range(8):
        d, o = chart.add_block(DECISION, cond=f"x[{i}]"), chart.add_block(OUTPUT, actions=f"y[{i}] <= !y[{i}]")
        for src, port in [last] if i == 0 else [last, (prev, "out")]:       # noqa: F821
            chart.connect(src, port, d.id)
        chart.connect(d.id, "true", o.id)
        last, prev = (d.id, "false"), o.id
    end = chart.add_block(DECISION, cond="go")
    chart.connect(*last, end.id)
    chart.connect(prev, "out", end.id)
    chart.connect(end.id, "true", t.id)
    chart.connect(end.id, "false", s.id)
    rules, transitions = moves_of(chart, s.id)
    assert [r.condition for r in rules] == [f"x[{i}]" for i in range(8)]
    assert transitions == [Transition("T", "go")]
    again = to_chart(from_chart(chart))
    assert len(again.blocks) == len(chart.blocks)
    same(chart, again)


# ------------------------------------------------------------------ conditions
@pytest.mark.parametrize("text, parts", [
    ("a && !b", [("a", True), ("b", False)]),
    ("a || b && c", [("a || b && c", True)]),
    ("!(a && b) && (c || d)", [("a && b", False), ("c || d", True)]),
    ("!a == b", [("!a == b", True)]),
    ("!!a", [("a", True)]),
    ("x[1] && f(a && b)", [("x[1]", True), ("f(a && b)", True)]),
    ("  ", []),
])
def test_conditions(text, parts):
    assert split_condition(text) == parts
    assert split_condition(join_condition(parts)) == parts


def test_never_taken():
    t = Transition
    assert never_taken([t("A", "x"), t("B", "!x"), t("C")]) == [2]
    assert never_taken([t("A", "v == 1"), t("B", "v != 1"), t("C", "y")]) == [2]
    assert never_taken([t("A"), t("B", "x")]) == [1]
    assert never_taken([t("A", "x"), t("B", "y"), t("C")]) == []


# ------------------------------------------------------------------ editing one state of a chart
def test_editing_a_state_leaves_the_others():
    chart = load_chart(ROOT / "examples" / "uart_tx.asm.json")[0]
    ids = {b.name: b.id for b in chart.states()}
    before = {n: moves_of(chart, i) for n, i in ids.items()}
    kept = {b.id for b in chart.blocks.values()}
    set_moves(chart, ids["S_START"], [], [Transition("S_IDLE", "start"), Transition("S_DATA", "baud == 3", "baud <= 0")])
    after = {n: moves_of(chart, i) for n, i in ids.items()}
    assert after["S_START"] == ([], [Transition("S_IDLE", "start"), Transition("S_DATA", "!start && baud == 3", "baud <= 0")])
    assert {n: m for n, m in after.items() if n != "S_START"} == {n: m for n, m in before.items() if n != "S_START"}
    assert len(kept & set(chart.blocks)) >= len(kept) - 2
    remove_state(chart, ids["S_DATA"])
    assert moves_of(chart, ids["S_START"]) == ([], [Transition("S_IDLE", "start")])
    assert not [e for e in chart.edges if ids["S_DATA"] in (e.src, e.dst)]


def test_a_refused_edit_changes_nothing():
    chart = load_chart(ROOT / "examples" / "gcd.asm.json")[0]
    before, state = chart.to_json(), chart.states()[0].id
    for bad in (Transition("NOWHERE"), Transition("S_CALC", "a &&"), Transition("S_CALC", "", "a <=")):
        with pytest.raises(FsmError):
            set_moves(chart, state, [], [bad])
        assert chart.to_json() == before


def test_order_that_transitions_cannot_show():
    chart = Chart(signals=[Signal("a"), Signal("x", "output")])
    s = chart.add_block(STATE, name="S")
    d, o = chart.add_block(DECISION, cond="a"), chart.add_block(OUTPUT, actions="x = 1")
    e = chart.add_block(DECISION, cond="x")
    for src, port, dst in [(s, "out", d), (d, "true", o), (d, "false", e), (o, "out", e), (e, "true", s), (e, "false", s)]:
        chart.connect(src.id, port, dst.id)
    with pytest.raises(FsmError, match="uses 'x'"):
        from_chart(chart)


def test_damaged_files():
    good = from_chart(load_chart(ROOT / "examples" / "gcd.asm.json")[0]).to_json()
    for bad in ("[]", "{", '{"format": "asm2rtl"}', good.replace('"version": 1', '"version": 9', 1),
                good.replace('"transitions"', '"trans"', 1)):
        with pytest.raises(ValueError):
            Fsm.from_json(bad)


def test_command_line(tmp_path):
    def run(*args):
        return subprocess.run([sys.executable, str(ROOT / "asm_fsm.py"), *map(str, args)], capture_output=True, text=True)
    rtl = ROOT / "examples" / "traffic_light.sv"
    assert run(rtl, "-o", tmp_path / "t.fsm.json").returncode == 0
    assert run(tmp_path / "t.fsm.json", "-o", tmp_path / "t.asm.json").returncode == 0
    assert run(tmp_path / "t.fsm.json", "-o", tmp_path / "t.sv").returncode == 0
    same(load_chart(rtl)[0], load_chart(tmp_path / "t.asm.json")[0])
    same(load_chart(rtl)[0], load_chart(tmp_path / "t.sv")[0])
    assert "S_IDLE  S_CALC  start" in run(ROOT / "examples" / "gcd.asm.json", "--list").stdout
    failed = run(tmp_path / "t.asm.json", "-o", tmp_path / "t.txt")
    assert failed.returncode == 1 and "has to end in" in failed.stderr
