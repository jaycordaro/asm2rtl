"""Python to ASMD and back: the function, the chart's Python model and its RTL must all agree."""
import random
import re
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
pytest.importorskip("pyslang")
from asm2py import ModelError, convert  # noqa: E402
from asm_model import Chart, validate  # noqa: E402
from lockstep import compare, flat, load_model, nested, stimulus  # noqa: E402
from py2asm import PythonError, convert_text, function_names  # noqa: E402
from rtl2asm import convert_files  # noqa: E402

needs_simulator = pytest.mark.skipif(not (shutil.which("iverilog") and shutil.which("verilator")),
                                     reason="needs Icarus Verilog and Verilator")
DESIGNS = [ROOT / "examples" / n for n in ("gcd.asm.json", "uart_tx.asm.json", "traffic_light.sv")]
DESIGNS += sorted(p for p in (ROOT / "tests" / "rtl").glob("*.sv") if p.stem not in ("mixed", "packaged"))


def chart_of(path):
    return Chart.from_json(path.read_text()) if path.suffix == ".json" else convert_files([path])[0]


# ------------------------------------------------------------------ ASMD to Python
@needs_simulator
@pytest.mark.parametrize("path", DESIGNS, ids=lambda p: p.name)
def test_model_matches_rtl(tmp_path, path):
    assert compare(chart_of(path), tmp_path) > 1000


@needs_simulator
@pytest.mark.parametrize("reset", ["async_low", "async_high", "sync_low", "sync_high"])
def test_model_resets(tmp_path, reset):
    chart = chart_of(DESIGNS[1])
    chart.reset_style = reset
    assert compare(chart, tmp_path, cycles=300, bias=0.1) > 100


def test_model_says_what_it_cannot_do():
    with pytest.raises(ModelError, match="add4"):
        convert(convert_files([ROOT / "tests" / "rtl" / "mixed.sv"], "mixed")[0])
    model = load_model(chart_of(DESIGNS[0]))
    with pytest.raises(TypeError, match="no input 'nope'"):
        model.tick(nope=1)


# ------------------------------------------------------------------ Python to ASMD
PROGRAMS = {
    "gcd": (ROOT / "examples" / "gcd.py").read_text(),
    "fir": (ROOT / "examples" / "fir.py").read_text(),
    "isqrt": '''
def isqrt(n: "u16") -> "u8":
    root: "u16" = 0
    bit: "u16" = 1 << 14
    while bit > n:
        bit >>= 2
    while bit:
        if n >= root + bit:
            n -= root + bit
            root = (root >> 1) + bit
        else:
            root >>= 1
        bit >>= 2
    return root
''',
    "sort": '''
def sort(x: "s8[6]") -> "s8[6]":
    for i in range(len(x) - 1):
        for j in range(len(x) - 1 - i):
            if x[j] > x[j + 1]:
                x[j], x[j + 1] = x[j + 1], x[j]
    return x
''',
    "divide": '''
def divide(a: "u12", b: "u6") -> "u12, u6":
    if b == 0:
        return 4095, 0
    q: "u12" = 0
    r: "u7" = 0
    for i in range(11, -1, -1):
        r = (r << 1) | ((a >> i) & 1)
        q <<= 1
        if r >= b:
            r -= b
            q |= 1
    return q, r
''',
    "crc": '''
POLY = 0x07
def crc(data: "u8[4]") -> "u8":
    c: "u8" = 0xFF
    for i in range(4):
        c ^= data[i]
        for _ in range(8):
            c = ((c << 1) ^ POLY) & 0xFF if c & 0x80 else (c << 1) & 0xFF
    return c
''',
    "search": '''
def search(x: "u8[8]", key: "u8") -> "s5":
    """Skips odd values, stops at 200 or more."""
    found: "s5" = -1
    for i in range(0, 8, 1):
        if x[i] % 2 == 1:
            continue
        if x[i] == key or not (x[i] < 200):
            found = i
            break
    else_value: "s5" = found if found >= 0 else -2
    return else_value
''',
    "histogram": '''
def histogram(x: "u8[8]") -> "u8[4], bool":
    bins: "u8[4]" = [0] * 4
    for i in range(8):
        bins[x[i] // 64] += 1
    peak = bins[0]
    for i in range(1, 4):
        peak = max(peak, bins[i])
    return bins, peak in (4, 5, 6, 7, 8)
''',
    "cordic": '''
ANGLES = [8192, 4836, 2555, 1297, 651, 326, 163, 81]
def step(a, b, i, up):
    return a + (b >> i) if up else a - (b >> i)
def cordic(angle: "s16") -> "s18, s18":
    x: "s18"; y: "s18"; z: "s18"
    x, y, z = 9949, 0, angle
    for i in range(8):
        up = z >= 0
        x, y, z = step(x, y, i, not up), step(y, x, i, up), z - ANGLES[i] if up else z + ANGLES[i]
    return x, y
''',
    "names": '''
def module(start: "u4", input: "u4", state: "u4") -> "u8":
    """Every name here already means something in the hardware."""
    reg: "u8" = start + input
    while True:
        reg += state
        if reg > 40 or state == 0:
            break
    return reg
''',
    "copy": '''
def copy(x: "u8[4]", n: "u2") -> "u16":
    y = list(x)
    y[n] = 0
    y[-1] ^= 1
    total: "u16" = 0
    i: "u3" = 0
    while i < 4:
        k = i
        i += 1
        if k == n:
            continue
        total += y[k] * (k + 1)
    return total
''',
}


def rows(entry, rng):
    """A random value for one port."""
    w, signed, size = entry
    count = 1
    for d in size:
        count *= d
    out = [rng.choice([rng.getrandbits(w), rng.getrandbits(min(w, 4)), (1 << w) - 1, 1 << (w - 1)])
           for _ in range(count)]
    return nested([v - (1 << w) if signed and v >> (w - 1) else v for v in out], size)


def cut(value, entry):
    w, signed, _ = entry
    out = []
    for v in flat(list(value) if isinstance(value, (list, tuple)) else [value]):
        v = int(v) & ((1 << w) - 1)
        out.append(v - (1 << w) if signed and v >> (w - 1) else v)
    return out


def call(model, **inputs):
    """Pulse start, wait for done, return the outputs."""
    assert model.tick(start=1, **inputs).ready
    for cycles in range(1, 200000):
        out = model.tick(start=0)
        if out.done:
            return out, cycles
    raise AssertionError("never done")


def agree(text, trials=60, seed=1, module=None):
    """The function and the model of its chart must give the same answers."""
    chart, _ = convert_text(text, module)
    assert not [p.message for p in validate(chart) if p.severity == "error"]
    space = {}
    exec(text, space)                   # only the programs in this file
    function = space[module or function_names(text)[-1]]
    model, rng = load_model(chart), random.Random(seed)
    ports = [n for n in model.INPUTS if n not in ("rst_n", "start")]
    results = [n for n in model.OUTPUTS if n not in ("ready", "done")]
    for _ in range(trials):
        inputs = {n: rows(model.INPUTS[n], rng) for n in ports}
        out, _ = call(model, **inputs)
        want = function(*(list(v) if isinstance(v, list) else v for v in inputs.values()))
        want = want if isinstance(want, tuple) else (want,)
        for n, w in zip(results, want, strict=True):
            assert flat([getattr(out, n)]) == cut(w, model.OUTPUTS[n]), (n, inputs)
    return chart


@pytest.mark.parametrize("name", PROGRAMS)
def test_programs(name):
    agree(PROGRAMS[name])


@needs_simulator
@pytest.mark.parametrize("name", PROGRAMS)
def test_program_rtl(tmp_path, name):
    chart, _ = convert_text(PROGRAMS[name])
    assert compare(chart, tmp_path, cycles=2500, bias=0.02, start=1) > 2000


TYPES = ["u1", "u3", "u8", "s4", "s8", "u16", "s16", "u32", "s33", "u40"]


def expression(rng, names, depth):
    """Random Python arithmetic that never divides by zero or shifts by a negative amount."""
    if depth == 0 or rng.random() < 0.15:
        return rng.choice([*names, *names, str(rng.choice([0, 1, 2, 3, 7, 100, 255, 2 ** 31, 2 ** 36]))])
    a, b = (expression(rng, names, depth - 1) for _ in range(2))
    kind = rng.randrange(13)
    if kind < 6:
        return f"({a} {rng.choice('+-*&|^')} {b})"
    if kind == 6:
        return f"{rng.choice('-~')}{a}"
    if kind == 7:
        return f"({a} >> {rng.choice(['1', '3', '(' + names[0] + ' & 7)'])})"
    if kind == 8:
        return f"({a} << {rng.choice(['1', '4', '(' + names[0] + ' & 3)'])})"
    if kind == 9:
        test = f"{a} {rng.choice(['<', '<=', '==', '!=', '>', '>='])} {b}"
        return f"({a} if {test} else {b})" if rng.random() < 0.7 else f"({test})"
    if kind == 10:
        return f"{rng.choice(['min', 'max'])}({a}, {b})"
    if kind == 11:
        return f"({a} {rng.choice(['//', '%'])} {rng.choice([2, 8, 64])})"
    return f"abs({a})" if rng.random() < 0.5 else f"(abs({a}) {rng.choice(['//', '%'])} (abs({b}) + 1))"


def random_function(seed):
    rng = random.Random(seed)
    names = ["a", "b", "c"]
    params = ", ".join(f'{n}: "{rng.choice(TYPES)}"' for n in names)
    e = expression(rng, names, rng.choice([1, 2, 2, 3]))
    return f'def f({params}) -> "{rng.choice([*TYPES, "s400", "s400"])}":\n    return {e}\n'


@pytest.mark.parametrize("seed", range(0, 400, 20))
@pytest.mark.filterwarnings("ignore:Bitwise inversion")
def test_random_expressions(seed):
    for s in range(seed, seed + 20):
        text = random_function(s)
        try:
            agree(text, trials=40, seed=s)
        except PythonError as err:
            assert "does not fit" in str(err)           # everything folded into one big constant
        except AssertionError as err:
            raise AssertionError(f"{text}\n{err}") from None


@needs_simulator
@pytest.mark.parametrize("seed", range(0, 60, 3))
def test_random_expression_rtl(tmp_path, seed):
    chart, _ = convert_text(random_function(seed).replace('"u1":\n', '"s60":\n'))
    compare(chart, tmp_path, cycles=300, start=1)


def random_program(seed):
    """Nested ifs and loops over a few variables, to try the scheduling."""
    rng = random.Random(seed)
    names = ["a", "b", "c", "d"]

    def block(depth, pad, inside):
        out = []
        for _ in range(rng.randint(1, 4)):
            k = rng.randrange(10)
            v, e = rng.choice(names), expression(rng, names, 1)
            if k < 4 or depth == 0:
                out.append(f"{pad}{v} = ({e}) & 1023")
            elif k == 4:
                out.append(f"{pad}m[{rng.choice(names)} & 3], {v} = {v}, m[{rng.choice(names)} & 3]")
            elif k < 7:
                out += [f"{pad}if {e} > {rng.choice(names)}:", *block(depth - 1, pad + "    ", inside)]
                if rng.random() < 0.6:
                    out += [f"{pad}else:", *block(depth - 1, pad + "    ", inside)]
            elif k == 7 and inside:
                out += [f"{pad}if {v} & 1:", f"{pad}    {rng.choice(['break', 'continue', 'return a, b'])}"]
            else:
                i = f"i{len(pad)}"
                out += [f"{pad}for {i} in range({rng.choice(['3', v + ' & 3', '2, -1, -1'])}):",
                        f"{pad}    m[{i} & 3] = ({v} + {i}) & 1023", *block(depth - 1, pad + "    ", True)]
        return out
    body = "\n".join(block(3, "    ", False))
    return f'''def f(a: "u10", b: "u10") -> "u10, u10":
    c: "u10" = 5
    d: "u10" = a
    m: "u10[4]" = [1, 2, 3, 4]
{body}
    return (a + m[0] + m[1] * 3) & 1023, b ^ c ^ d ^ m[2] ^ m[3]
'''


def without_changed_bounds(text):
    """Is the program one the converter accepts? It refuses a range end that its loop changes."""
    try:
        convert_text(text)
        return True
    except PythonError as err:
        assert "sets the end of this range" in str(err), err
        return False


@pytest.mark.parametrize("seed", range(0, 300, 20))
def test_random_programs(seed):
    for s in range(seed, seed + 20):
        text = random_program(s)
        if without_changed_bounds(text):
            try:
                agree(text, trials=6, seed=s)
            except AssertionError as err:
                raise AssertionError(f"{text}\n{err}") from None


@pytest.mark.parametrize("body, message", [
    ("return x / 2", "use // for whole numbers"),
    ("return x // -3", "cannot be negative"),
    ("return 1.5", "fixed point"),
    ("print(x)\n    return x", "no effect in hardware"),
    ("return foo(x)", "not available"),
    ("return y", "not a parameter"),
    ("for v in [1, 2]:\n        x += v\n    return x", "range"),
    ("for i in range(x):\n        x += 1\n    return x", "sets the end of this range"),
    ("for i in range(4):\n        x += 1\n    return i", "used outside its loop"),
    ("x = 300\n    return x", "does not fit"),
    ("x, y = x\n    return x", "one value for each"),
    ("return x if x else (1, 2)", "cannot be turned into hardware"),
])
def test_clear_messages(body, message):
    with pytest.raises(PythonError, match=re.escape(message)) as err:
        convert_text(f'def f(x: "u8") -> "u8":\n    {body}\n')
    assert str(err.value).startswith("line ")


def test_files_that_are_not_algorithms():
    for text, message in (("x = 1", "no function"), ("def f(:", "line 1"),
                          (convert(chart_of(DESIGNS[0])), "cannot be read back")):
        with pytest.raises(PythonError, match=message):
            convert_text(text)


def test_sizes_are_noted():
    _, notes = convert_text("def f(x):\n    n = 0\n    return n + x\n")
    assert any("x, n" in n and "32 bits" in n for n in notes)
    assert stimulus and not convert_text(PROGRAMS["gcd"])[1]


def test_helpers_are_not_offered():
    assert function_names(PROGRAMS["fir"]) == ["fir"]
    assert function_names("def a(x): return x\ndef b(x): return x") == ["a", "b"]
