import random
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from asm_model import (DECISION, OUTPUT, STATE, Chart, ParseError, Signal, parse_action,  # noqa: E402
                       parse_expr, undeclared, validate)
from router import route_all  # noqa: E402
from sv_gen import GenerationError, generate  # noqa: E402

needs_iverilog = pytest.mark.skipif(not shutil.which("iverilog"), reason="needs Icarus Verilog")
needs_verilator = pytest.mark.skipif(not shutil.which("verilator"), reason="needs Verilator")
EXAMPLES = [ROOT / "examples" / f"{n}.asm.json" for n in ("gcd", "uart_tx")]


def load(name):
    return Chart.from_json((ROOT / "examples" / f"{name}.asm.json").read_text())


def errors(chart):
    return [p.message for p in validate(chart) if p.severity == "error"]


def simulate(tmp_path, sv, tb):
    (tmp_path / "dut.sv").write_text(sv)
    (tmp_path / "tb.sv").write_text(tb)
    for cmd in (["iverilog", "-g2012", "-o", "sim", "dut.sv", "tb.sv"], ["vvp", "-n", "sim"]):
        run = subprocess.run(cmd, cwd=tmp_path, capture_output=True, text=True, timeout=60)
        assert run.returncode == 0, run.stdout + run.stderr
    return run.stdout


# ------------------------------------------------------------------ parsing
@pytest.mark.parametrize("text, rendered", [
    ("busy", "busy = 1'b1;"),
    ("sel = 2'd3", "sel = 2'd3;"),
    ("ok = a <= b", "ok = a <= b;"),
    ("cnt <= cnt + 1", "cnt_n = cnt + 1;"),
    ("r[i+1] <= d", "r_n[i+1] = d;"),
    ("{c, s[3:0]} <= {1'b0, x} + W'(y)", "{c_n, s_n[3:0]} = {1'b0, x} + W'(y);"),
    ("x <= {4{a[0]}}", "x_n = {4{a[0]}};"),
    ("x <= (m inside {1, 2}) ? -a : ~b", "x_n = (m inside {1, 2}) ? -a : ~b;"),
])
def test_actions(text, rendered):
    a = parse_action(text)
    assert a.render("_n" if a.registered else "") == rendered


@pytest.mark.parametrize("text", [
    "", "a =", "= b", "cnt++", "a += 1", "a b", "a[0]", "3 = a", "a + b = c", "a = (b", "a = b)",
    "a = b = c", "{a, 3} = b", "{a b} = c", "a = b &&", "a = `X", "a = begin", "a = b == ", "{a,} = b",
])
def test_bad_actions(text):
    with pytest.raises(ParseError):
        parse_action(text)


def test_expression_reads():
    assert parse_expr("a[i] == 8'hFF && $clog2(N) > '0 || W'(q)") == ["a", "i", "N", "W", "q"]


# ------------------------------------------------------------------ checks
def small():
    c = Chart(signals=[Signal("go"), Signal("y", "output")])
    s = c.add_block(STATE, name="S_A", actions="y")
    d = c.add_block(DECISION, cond="go")
    c.connect(s.id, "out", d.id)
    c.connect(d.id, "true", s.id)
    c.connect(d.id, "false", s.id)
    return c, s, d


def test_clean_chart_has_no_errors():
    assert errors(small()[0]) == []


def test_problems_are_found():
    c, s, d = small()
    c.disconnect(d.id, "true")
    assert any("1 exit is not connected" in e for e in errors(c))
    c, s, d = small()
    d.cond = "go = 1"
    assert any("use ==" in e for e in errors(c))
    c, s, d = small()
    s.actions = "go\ny\ny <= 1\nzz"
    text = "\n".join(errors(c))
    assert "'go' is an input" in text and "both '=' and '<='" in text and "'zz' is not declared" in text
    c, s, d = small()
    o = c.add_block(OUTPUT, actions="y")
    c.connect(d.id, "true", o.id)
    c.connect(o.id, "out", d.id)
    assert any("no state in it" in e for e in errors(c))
    with pytest.raises(GenerationError):
        generate(c)
    c, s, d = small()
    s.name = "y"
    assert any("same name" in e for e in errors(c))


def test_undeclared_guesses():
    c, s, d = small()
    c.signals = []
    s.actions = "y\nr <= r + 1"
    assert {x.name: x.direction for x in undeclared(c)} == {"go": "input", "y": "output", "r": "internal"}


def test_bad_files_are_rejected():
    for text in ("", "[]", "{}", '{"format": "asm2rtl", "version": 1}'):
        with pytest.raises(ValueError):
            Chart.from_json(text)


def test_deleting_the_reset_state_picks_another():
    c = Chart()
    a, b = c.add_block(STATE), c.add_block(STATE)
    assert (a.name, b.name, c.reset_state) == ("S0", "S1", a.id)
    c.remove_block(a.id)
    assert c.reset_state == b.id


# ------------------------------------------------------------------ generated code
@needs_verilator
@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.name)
@pytest.mark.parametrize("encoding", ["binary", "onehot", "gray"])
@pytest.mark.parametrize("reset", ["async_low", "async_high", "sync_low", "sync_high"])
def test_examples_lint(tmp_path, path, encoding, reset):
    chart = Chart.from_json(path.read_text())
    chart.encoding, chart.reset_style = encoding, reset
    (tmp_path / "x.sv").write_text(generate(chart))
    run = subprocess.run(["verilator", "--lint-only", "-Wall", "-Wno-DECLFILENAME", "-Wno-WIDTHEXPAND",
                          "-Wno-WIDTHTRUNC", "x.sv"], cwd=tmp_path, capture_output=True, text=True)
    assert run.returncode == 0, run.stderr


@needs_iverilog
def test_gcd(tmp_path):
    out = simulate(tmp_path, generate(load("gcd")), """
module tb;
  logic clk = 0, rst_n = 0, start = 0, ready, done; logic [7:0] a_in, b_in, result;
  gcd dut(.*);
  always #5 clk = ~clk;
  function automatic int ref_gcd(int x, int y); while (y != 0) begin int t; t = x % y; x = y; y = t; end
    return x; endfunction
  initial begin
    repeat (2) @(negedge clk); rst_n = 1;
    for (int i = 0; i < 300; i++) begin
      int x, y; x = i < 20 ? i % 4 : $urandom_range(255); y = i < 20 ? i / 4 : $urandom_range(255);
      while (!ready) @(negedge clk);
      a_in = x; b_in = y; start = 1; @(negedge clk); start = 0;
      while (!done) @(negedge clk);
      if (result != ref_gcd(x, y)) $display("BAD %0d %0d %0d", x, y, result);
    end
    $display("FINISHED"); $finish;
  end
  initial begin #20000000 $display("TIMEOUT"); $finish; end
endmodule""")
    assert "FINISHED" in out and "BAD" not in out


@needs_iverilog
def test_uart(tmp_path):
    out = simulate(tmp_path, generate(load("uart_tx")), """
module tb;
  logic clk = 0, rst_n = 0, start = 0, ready, tx; logic [7:0] data;
  uart_tx #(.CLKS_PER_BIT(5)) dut(.*);
  always #5 clk = ~clk;
  initial begin
    repeat (2) @(negedge clk); rst_n = 1;
    for (int i = 0; i < 256; i++) begin
      logic [9:0] frame; frame = {1'b1, 8'(i), 1'b0};
      @(negedge clk);
      if (!ready || !tx) $display("BAD idle");
      data = i; start = 1;
      for (int b = 0; b < 10; b++) for (int k = 0; k < 5; k++) begin
        @(negedge clk); start = 0; data = 8'hxx;
        if (tx !== frame[b] || ready) $display("BAD %0d bit %0d", i, b);
      end
    end
    $display("FINISHED"); $finish;
  end
endmodule""")
    assert "FINISHED" in out and "BAD" not in out


def random_chart(rng):
    """States, decisions and output boxes wired at random, with heavy merging and no stateless loop."""
    c = Chart(module="dut", encoding=rng.choice(["binary", "onehot", "gray"]),
              signals=[Signal("x", "input", "6")]
              + [Signal(f"y{i}", "output", value=rng.choice(["", "1'b1"])) for i in range(4)]
              + [Signal(f"r{i}", "output", "8", value=str(i)) for i in range(3)])

    def actions():
        pool = [f"y{i} = 1'b{v}" for i in range(4) for v in (0, 1)]
        pool += ["y0", "r0 <= r0 + 8'd1", "r1 <= r0 ^ r2", "r2 <= r1 + 8'd3", "r0[3:0] <= r1[7:4]"]
        return "\n".join(rng.sample(pool, rng.randint(0, 3)))

    states = [c.add_block(STATE, name=f"S{i}", actions=actions()) for i in range(rng.randint(1, 6))]
    inner = [c.add_block(DECISION, cond=f"x[{rng.randrange(6)}]") if rng.random() < .6 else
             c.add_block(OUTPUT, actions=actions()) for _ in range(rng.randint(0, 14))]
    for b in states:
        c.connect(b.id, "out", rng.choice(inner + states).id)
    for i, b in enumerate(inner):
        later = inner[i + 1:i + 4] * 2 + states         # only forward, so no stateless loop
        for port in b.ports:
            c.connect(b.id, port, rng.choice(later).id)
    return c


def interpret(chart, inputs):
    """Walk the chart directly, one ASM block per clock; independent of sv_gen."""
    regs, at, trace = {f"r{i}": i for i in range(3)}, chart.reset_state, []
    for x in inputs:
        ys = {s.name: int(s.value == "1'b1") for s in chart.signals if s.name[0] == "y"}
        new = dict(regs)
        step = at
        while True:
            b = chart.blocks[step]
            if b.kind == DECISION:
                step = chart.target(step, "true" if x >> int(b.cond[2]) & 1 else "false")
            else:
                for line in b.actions.splitlines():
                    if line == "r0 <= r0 + 8'd1":
                        new["r0"] = regs["r0"] + 1 & 255
                    elif line == "r1 <= r0 ^ r2":
                        new["r1"] = regs["r0"] ^ regs["r2"]
                    elif line == "r2 <= r1 + 8'd3":
                        new["r2"] = regs["r1"] + 3 & 255
                    elif line == "r0[3:0] <= r1[7:4]":
                        new["r0"] = new["r0"] & 0xF0 | regs["r1"] >> 4
                    else:
                        ys[line[:2]] = int(line[-1]) if "=" in line else 1
                step = chart.target(step)
            if chart.blocks[step].kind == STATE:
                break
        trace.append(" ".join(str(v) for v in [*ys.values(), *regs.values()]))
        regs, at = new, step
    return trace


@needs_iverilog
@pytest.mark.parametrize("seed", range(60))
def test_random_charts_match_interpreter(tmp_path, seed):
    rng = random.Random(seed)
    chart = random_chart(rng)
    assert errors(chart) == []
    assert Chart.from_json(chart.to_json()) == chart
    inputs = [rng.randrange(64) for _ in range(200)]
    vectors = "".join(f"x = {x}; #1 $display(\"%0d %0d %0d %0d %0d %0d %0d\", y0,y1,y2,y3,r0,r1,r2);"
                      " #4 clk = 1; #5 clk = 0;\n" for x in inputs)
    out = simulate(tmp_path, generate(chart), f"""
module tb;
  logic clk = 0, rst_n = 1; logic [5:0] x; logic y0,y1,y2,y3; logic [7:0] r0,r1,r2;
  dut d(.*);
  initial begin
    #1 rst_n = 0; #5 rst_n = 1; #4;
{vectors} $finish;
  end
endmodule""")
    assert [l for l in out.splitlines() if l[:1].isdigit()] == interpret(chart, inputs)


def test_merging_diamonds_stay_small():
    c = Chart(signals=[Signal("x", width="40"), Signal("n", "output", "40")])
    s = c.add_block(STATE)
    last = [(s, "out")]
    for i in range(40):
        d, o = c.add_block(DECISION, cond=f"x[{i}]"), c.add_block(OUTPUT, actions=f"n[{i}] = 1'b1")
        for b, port in last:
            c.connect(b.id, port, d.id)
        c.connect(d.id, "true", o.id)
        last = [(o, "out"), (d, "false")]
    for b, port in last:
        c.connect(b.id, port, s.id)
    assert generate(c).count("if (x[") == 40


# ------------------------------------------------------------------ arrows
@pytest.mark.parametrize("seed", range(15))
def test_routes_avoid_blocks(seed):
    rng = random.Random(seed)
    cells = rng.sample([(i, j) for i in range(5) for j in range(5)], 12)
    rects = {n: (i * 240, j * 140, i * 240 + rng.choice([120, 160]), j * 140 + rng.choice([40, 80]))
             for n, (i, j) in enumerate(cells)}
    links = [(n, n, rng.choice(["bottom", "left", "right"]), rng.randrange(12)) for n in rects]
    for key, points in route_all(rects, links).items():
        for (ax, ay), (bx, by) in zip(points, points[1:]):
            assert ax == bx or ay == by
            for l, t, r, b in rects.values():
                assert not (max(ax, bx) > l and min(ax, bx) < r and max(ay, by) > t and min(ay, by) < b)
