"""The data plane: a reference simulator written from the block definitions, the Python model made
from the generated SystemVerilog, the RTL itself and the Python class it came from must all agree."""
import random
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
pytest.importorskip("pyslang")
import dataplane as dp  # noqa: E402
from asm_model import Chart, DataPlane, Signal  # noqa: E402
from hw import Registers, saturate, wrap  # noqa: E402
from lockstep import compare, load_model  # noqa: E402
from py2asm import PythonError  # noqa: E402
from py2dp import class_names, convert_text  # noqa: E402
from sv_gen import generate  # noqa: E402

needs_simulator = pytest.mark.skipif(not (shutil.which("iverilog") and shutil.which("verilator")),
                                     reason="needs Icarus Verilog and Verilator")


# ------------------------------------------------------------------ a reference, straight from the rules
def cut(v, t, how="wrap"):
    if how == "saturate":
        return max(t.lo, min(t.hi, v))
    v &= (1 << t.width) - 1
    return v - (1 << t.width) if t.signed and v >> (t.width - 1) else v


class Reference:
    """Steps a data plane exactly as the block definitions say, with Python integers."""

    def __init__(self, chart):
        self.a = dp.Analysis(chart)
        assert not [p for p in self.a.problems if p.severity == "error"], self.a.problems
        self.plane = chart.data_plane
        self.state = {b.id: dp.parse_int(b.params.get("initial") or 0)
                      for b in self.plane.blocks.values() if b.kind == "delay"}

    def step(self, inputs):
        blocks, plane, value = self.plane.blocks, self.plane, {}

        def get(bid):
            if bid in value:
                return value[bid]
            b = blocks[bid]
            k, p = b.kind, b.params
            src = [plane.source(bid, i) for i in range(len(dp.inputs(b)))]
            x = [None] * len(src)

            def arg(i):
                if x[i] is None:
                    x[i] = get(src[i])
                return x[i]
            if k == "inport":
                v = inputs[b.name]
            elif k == "delay":
                v = self.state[bid]
            elif k == "constant":
                v = dp.parse_int(p["value"])
            elif k == "gain":
                v = arg(0) * dp.parse_int(p["gain"])
            elif k == "sum":
                v = sum(arg(i) if s == "+" else -arg(i) for i, s in enumerate(dp.signs(b)))
            elif k == "product":
                v = arg(0) * arg(1)
            elif k == "switch":
                v = arg(0) if arg(1) != 0 else arg(2)
            elif k == "compare":
                v = int(eval(f"{arg(0)} {p['op']} {arg(1)}"))
            elif k == "logic":
                bits = [arg(i) != 0 for i in range(len(src))]
                v = int(not bits[0] if p["op"] == "NOT" else all(bits) if p["op"] == "AND"
                        else any(bits) if p["op"] == "OR" else sum(bits) % 2)
            elif k == "convert":
                v = cut(arg(0), dp.parse_type(p["type"]), p["overflow"])
            elif k == "saturation":
                v = max(dp.parse_int(p["lower"]), min(dp.parse_int(p["upper"]), arg(0)))
            elif k == "shift":
                n = dp.parse_int(p["bits"])
                v = arg(0) << n if p["direction"] == "left" else arg(0) >> n
            elif k == "outport":
                v = cut(arg(0), self.a.types[bid])
            value[bid] = v
            return v
        out = {b.name: get(b.id) for b in blocks.values() if b.kind == "outport"}
        nxt = {}
        for b in blocks.values():
            if b.kind != "delay":
                continue
            names = dp.inputs(b)
            src = lambda label: get(plane.source(b.id, names.index(label)))   # noqa: E731
            if b.params.get("reset") and src("reset") != 0:
                nxt[b.id] = dp.parse_int(b.params.get("initial") or 0)
            elif b.params.get("enable") and src("enable") == 0:
                nxt[b.id] = self.state[b.id]
            else:
                nxt[b.id] = cut(get(plane.source(b.id, 0)), self.a.types[b.id])
        self.state = nxt
        return out


def run_against_model(chart, cycles, seed):
    """The reference and the Python model of the generated RTL give the same outputs."""
    model, ref, rng = load_model(chart), Reference(chart), random.Random(seed)
    ins = {n: v for n, v in model.INPUTS.items() if n not in (chart.reset, chart.reset + "_")}
    model.tick(**{chart.reset: 0})
    for c in range(cycles):
        now = {}
        for n, (w, signed, _) in ins.items():
            v = rng.choice([rng.getrandbits(w), rng.getrandbits(min(w, 2)), (1 << w) - 1])
            now[n] = v - (1 << w) if signed and v >> (w - 1) else v
        want = ref.step(now)
        got = model.tick(**{chart.reset: 1}, **now)
        for n, v in want.items():
            assert getattr(got, n) == v, f"cycle {c}: {n} is {getattr(got, n)}, should be {v}"


# ------------------------------------------------------------------ random diagrams
TYPES = ["s8", "u8", "s4", "u1", "s12", "u16", "s16"]


def random_plane(rng):
    plane = DataPlane()

    def add(kind, **params):
        b = dp.new_block(plane, kind)
        b.params.update({k: v if isinstance(v, bool) else str(v) for k, v in params.items()})
        return b

    sources = [add("inport", type=rng.choice(TYPES)) for _ in range(rng.randint(1, 3))]
    delays = []
    for _ in range(rng.randint(0, 2)):
        t = rng.choice(TYPES)
        lo, hi = dp.parse_type(t).lo, dp.parse_type(t).hi
        d = add("delay", type=t, initial=rng.randint(lo, hi), enable=rng.random() < .3,
                reset=rng.random() < .3)
        delays.append(d)
        sources.append(d)
    for _ in range(rng.randint(1, 3)):
        sources.append(add("constant", value=rng.randint(-20, 20)))
    for _ in range(rng.randint(2, 8)):
        kind = rng.choice(["gain", "sum", "sum", "product", "switch", "compare", "logic", "convert",
                           "saturation", "shift", "shift"])
        if kind == "gain":
            b = add(kind, gain=rng.choice([-3, -1, 0, 2, 5, 7]))
        elif kind == "sum":
            b = add(kind, signs="".join(rng.choice("+-") for _ in range(rng.randint(2, 4))))
        elif kind == "compare":
            b = add(kind, op=rng.choice(dp.OPS))
        elif kind == "logic":
            b = add(kind, op=rng.choice(dp.LOGIC), inputs=rng.randint(2, 3))
        elif kind == "convert":
            b = add(kind, type=rng.choice(TYPES), overflow=rng.choice(["wrap", "saturate"]))
        elif kind == "saturation":
            lo = rng.randint(-50, 20)
            b = add(kind, lower=lo, upper=lo + rng.randint(0, 60))
        elif kind == "shift":
            b = add(kind, direction=rng.choice(["left", "right"]), bits=rng.randint(0, 5))
        else:
            b = add(kind)
        for port in range(len(dp.inputs(b))):
            dp.connect(plane, rng.choice(sources).id, b.id, port)
        sources.append(b)
    for d in delays:
        for port in range(len(dp.inputs(d))):
            dp.connect(plane, rng.choice(sources).id, d.id, port)
    for _ in range(rng.randint(1, 3)):
        o = add("outport")
        dp.connect(plane, rng.choice(sources[len(delays):]).id, o.id, 0)
    dp.arrange(plane)
    return plane


def random_chart(seed):
    chart = Chart(module=f"plane{seed}")
    chart.data_plane = random_plane(random.Random(seed))
    return chart


@pytest.mark.parametrize("seed", range(40))
def test_random_planes_match_reference(seed):
    chart = random_chart(seed)
    assert not [p.message for p in dp.check(chart) if p.severity == "error"]
    run_against_model(chart, 300, seed)


@needs_simulator
@pytest.mark.parametrize("seed", range(6))
def test_random_planes_match_rtl(tmp_path, seed):
    assert compare(random_chart(100 + seed), tmp_path, cycles=400) > 0


@needs_simulator
@pytest.mark.parametrize("style", ["async_low", "async_high", "sync_low", "sync_high"])
def test_reset_styles(tmp_path, style):
    chart = Chart.from_json((ROOT / "examples" / "mac_burst.asm.json").read_text())
    chart.reset_style = style
    assert compare(chart, tmp_path, cycles=800) > 1000


def test_saved_and_read_back():
    chart = random_chart(7)
    again = Chart.from_json(chart.to_json())
    assert again.data_plane == chart.data_plane and generate(again) == generate(chart)
    assert Chart.from_json(Chart().to_json()).data_plane is None


# ------------------------------------------------------------------ Python classes
def python_matches(text, cycles=400, seed=1):
    """The class run as Python and the model of the RTL made from it agree, cycle by cycle."""
    plane, _ = convert_text(text)
    chart = Chart(module="from_python")
    chart.data_plane = plane
    space = {}
    exec(compile(text, "test.py", "exec"), space)       # our own test programs
    cls = space[class_names(text)[-1]]
    obj, model, rng = cls(), load_model(chart), random.Random(seed)
    model.tick(rst_n=0)
    for c in range(cycles):
        now = {}
        for n, (w, signed, _) in model.INPUTS.items():
            if n == "rst_n":
                continue
            v = rng.choice([rng.getrandbits(w), rng.getrandbits(min(w, 2)), (1 << w) - 1])
            now[n] = v - (1 << w) if signed and v >> (w - 1) else v
        want = obj.step(**now)
        want = want if isinstance(want, tuple) else (want,)
        got = model.tick(rst_n=1, **now)
        outs = [b.name for b in sorted(plane.blocks.values(), key=lambda b: b.id) if b.kind == "outport"]
        for n, v in zip(outs, want):
            assert getattr(got, n) == v, f"cycle {c}: {n} is {getattr(got, n)}, Python gives {v}"
    return chart


def test_mac_example():
    text = (ROOT / "examples" / "mac.py").read_text()
    python_matches(text, 2000)


def test_mac_burst_example():
    chart = Chart.from_json((ROOT / "examples" / "mac_burst.asm.json").read_text())
    assert not [p for p in dp.check(chart) if p.severity == "error"]
    assert "input  logic [7:0]         length" in generate(chart)


PROGRAMS = {
    "iir": '''
from hw import Registers, saturate
class Iir(Registers):
    y1: "s20" = 0
    def step(self, x: "s16"):
        y = x + self.y1 - (self.y1 >> 3)
        self.y1 = y
        return saturate(y >> 2, "s16")
''',
    "moving_sum": '''
from hw import Registers
class MovingSum(Registers):
    a: "s12" = 0
    b: "s12" = 0
    c: "s12" = 0
    def step(self, x: "s12"):
        total = x + self.a + self.b + self.c
        self.a, self.b, self.c = x, self.a, self.b
        return total
''',
    "counter": '''
from hw import Registers
class Counter(Registers):
    n: "u8" = 0
    def step(self, up: bool, clear: bool):
        self.n = 0 if clear else self.n + 1 if up else self.n
        wrapped = self.n == 0
        return self.n, wrapped
''',
    "abs_max": '''
LIMIT = 100
def clip(v):
    return min(max(v, -LIMIT), LIMIT)
class AbsMax:
    def step(self, a: "s8", b: "s8"):
        return clip(abs(a) * 3 - b), max(a, b), min(a, b) // 4, (a > 0) and not (b > 0)
''',
    "wrap_bits": '''
from hw import Registers, wrap
class WrapBits(Registers):
    s: "u4" = 3
    def step(self, x: "u8", k: "s8"):
        self.s += x
        mixed = wrap(self.s * k - (x << 2), "s6")
        return mixed, self.s
''',
}


@pytest.mark.parametrize("name", PROGRAMS)
def test_python_programs(name):
    python_matches(PROGRAMS[name], 600)


def random_class(rng):
    params = [(f"p{i}", rng.choice(['"s8"', '"u8"', '"s4"', "bool", '"u3"'])) for i in range(rng.randint(1, 3))]
    attrs = [(f"r{i}", rng.choice(['"s12"', '"u6"', '"s16"', "bool"])) for i in range(rng.randint(0, 2))]
    names = [p for p, _ in params] + [f"self.{a}" for a, _ in attrs]

    def expr(depth):
        if depth <= 0 or rng.random() < 0.3:
            return rng.choice(names + [str(rng.randint(-9, 9))])
        a, b = expr(depth - 1), expr(depth - 1)
        return rng.choice([f"({a} + {b})", f"({a} - {b})", f"({a} * {b})", f"({a} >> {rng.randint(0, 3)})",
                           f"({a} << {rng.randint(0, 2)})", f"({a} if {b} > 0 else {expr(depth - 1)})",
                           f"max({a}, {b})", f"min({a}, {b})", f"abs({a})", f"(({a} < {b}) or ({b} == 3))",
                           f"saturate({a}, \"s7\")", f"wrap({a}, \"u5\")", f"({a} // 4)", f"-{a}",
                           f"(not {a})"])
    lines = ["from hw import Registers, saturate, wrap", "class Random(Registers):"]
    lines += [f"    {a}: {t} = 0" for a, t in attrs]
    lines.append(f"    def step(self, {', '.join(f'{p}: {t}' for p, t in params)}):")
    local = []
    for i in range(rng.randint(1, 4)):
        target = rng.choice([f"v{i}"] + [f"self.{a}" for a, _ in attrs])
        lines.append(f"        {target} = {expr(3)}")
        if target.startswith("v"):
            names.append(target)
            local.append(target)
    for a, _ in attrs:
        names.append(f"self.{a}")
    outs = rng.sample(names, min(len(names), rng.randint(1, 3)))
    lines.append(f"        return {', '.join(outs)}")
    return "\n".join(lines) + "\n"


@pytest.mark.parametrize("seed", range(40))
def test_random_python_classes(seed):
    text = random_class(random.Random(seed))
    try:
        python_matches(text, 150, seed)
    except AssertionError as err:
        raise AssertionError(f"{err}\n{text}") from None


# ------------------------------------------------------------------ helpers run as Python
def test_hw_helpers():
    assert wrap(200, "s8") == -56 and wrap(-1, "u4") == 15 and wrap(3, "bool") == 1
    assert saturate(200, "s8") == 127 and saturate(-5, "u4") == 0

    class R(Registers):
        a: "u4" = 0
        b = 0
    r = R()
    r.a, r.b = 17, 17
    assert (r.a, r.b) == (1, 17)


# ------------------------------------------------------------------ what is refused, and how it says so
def plane_of(*spec):
    plane = DataPlane()
    for kind, params in spec:
        b = dp.new_block(plane, kind)
        b.params.update(params)
    return plane


def problems(plane, **chart):
    c = Chart(**chart)
    c.data_plane = plane
    return [p.message for p in dp.check(c) if p.severity == "error"]


def test_loop_needs_a_delay():
    plane = plane_of(("inport", {}), ("sum", {}), ("outport", {}))
    dp.connect(plane, 1, 2, 0)
    dp.connect(plane, 2, 2, 1)
    dp.connect(plane, 2, 3, 0)
    assert any("loop without a Unit Delay" in m for m in problems(plane))


def test_feedback_delay_needs_a_type():
    plane = plane_of(("inport", {}), ("sum", {}), ("delay", {}), ("outport", {}))
    for src, dst, port in [(1, 2, 0), (3, 2, 1), (2, 3, 0), (3, 4, 0)]:
        dp.connect(plane, src, dst, port)
    assert any("Delay1 is in a feedback loop, so it needs a type" in m for m in problems(plane))
    plane.blocks[3].params["type"] = "s20"
    assert problems(plane) == []


def test_unconnected_and_bad_values():
    plane = plane_of(("inport", {"type": "x9"}), ("gain", {"gain": "two"}), ("outport", {}))
    found = problems(plane)
    assert any("Gain1: input is not connected" in m for m in found)
    assert any("out1: input is not connected" in m for m in found)
    plane = plane_of(("constant", {"value": "300", "type": "u8"}), ("outport", {}))
    dp.connect(plane, 1, 2, 0)
    assert any("300 does not fit in u8" in m for m in problems(plane))


def test_names_must_not_clash():
    plane = plane_of(("constant", {}), ("outport", {}))
    dp.connect(plane, 1, 2, 0)
    plane.blocks[1].name = "clk"
    assert any("already used by the chart" in m for m in problems(plane))
    plane.blocks[1].name = "count"
    assert any("is a signal of the chart" in m for m in problems(plane, signals=[Signal("count", "internal", "4")]))


def test_ports_join_the_chart():
    """An Inport named like a chart signal reads it, an Outport named like one drives it."""
    plane = plane_of(("inport", {}), ("gain", {"gain": "3"}), ("outport", {}))
    dp.connect(plane, 1, 2, 0)
    dp.connect(plane, 2, 3, 0)
    plane.blocks[1].name, plane.blocks[3].name = "level", "scaled"
    chart = Chart(module="joined", signals=[Signal("level", "internal", "4"), Signal("scaled", "output", "6")])
    chart.data_plane = plane
    found = problems(plane, module="joined", signals=chart.signals)
    assert found == [], found
    text = generate(chart)
    assert "assign scaled = Gain1;" in text and "input  logic [3:0] level" not in text
    plane.blocks[1].name, plane.blocks[3].name = "raw", "level"
    chart.signals[0].direction = "input"
    assert any("is an input of the module" in m for m in problems(plane, signals=chart.signals))


@pytest.mark.parametrize("text, message", [
    ('class A:\n def step(self, x: "s8") -> "s8":\n  return x', "return wrap(y"),
    ('class A:\n def step(self, x: "s8", y: "s8"):\n  return x and y', "and/or give a value"),
    ('class A:\n a: "u4" = 20\n def step(self, x: "s8"):\n  return x', "20 does not fit in u4"),
    ('class A:\n def step(self, x: "s8"):\n  if x: x = 1\n  return x', "a if c else b"),
    ('class A:\n def step(self, x: "s8"):\n  return x / 2', "use >>"),
    ('class A:\n def step(self, x: "s8"):\n  self.q = x\n  return x', "self.q needs to be declared"),
    ('def f(x):\n return x', "no class with a step() method"),
])
def test_python_refused(text, message):
    with pytest.raises(PythonError, match=None) as err:
        convert_text(text)
    assert message in str(err.value), str(err.value)
