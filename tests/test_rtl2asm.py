"""Convert RTL to a chart, generate RTL from the chart, and run both side by side."""
import random
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
from asm_model import DECISION, STATE, Chart, Signal, validate  # noqa: E402
from rtl2asm import convert_files, convert_text  # noqa: E402
from rtl_read import ConvertError  # noqa: E402
from sv_gen import generate  # noqa: E402
from test_asm import interpret, random_chart  # noqa: E402

RTL = ROOT / "tests" / "rtl"
needs_iverilog = pytest.mark.skipif(not shutil.which("iverilog"), reason="needs Icarus Verilog")
needs_verilator = pytest.mark.skipif(not shutil.which("verilator"), reason="needs Verilator")


def run(cmd, cwd):
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=240)
    assert r.returncode == 0, (r.stdout + r.stderr)[-3000:]
    return r.stdout


def comparison(module, ports, clock, reset, low, params="", cycles=3000, finish="$finish(0);"):
    """A testbench module that drives both versions and counts differing outputs."""
    def width(w):
        return f"[{w}-1:0]" if w != 1 else ""
    ins = [(n, w) for n, d, w in ports if d == "input" and n not in (clock, reset)]
    outs = [(n, w) for n, d, w in ports if d == "output"]
    decl = "".join(f"  logic {width(w)} {n};\n" for n, w in ins)
    decl += "".join(f"  logic {width(w)} orig_{n}, gen_{n};\n" for n, w in outs)

    def pins(p):
        both = [(n, n) for n in (clock, reset)] + [(n, n) for n, _ in ins]
        return ", ".join(f".{a}({b})" for a, b in both + [(n, p + n) for n, _ in outs])
    active, idle = ("1'b0", "1'b1") if low else ("1'b1", "1'b0")
    check = "".join(f"      if (orig_{n} !== gen_{n}) begin bad++; if (bad < 4) $display(\"{module} {n} t=%0t"
                    f" %h %h\", $time, orig_{n}, gen_{n}); end\n" for n, _ in outs)
    drive = "".join(f"      {n} = $urandom;\n" for n, _ in ins)
    return f"""
module tb_{module};
  logic {clock} = 0, {reset} = {idle};
{decl}  int bad = 0;
  {module} {params} u_orig({pins('orig_')});
  {module}_gen {params} u_gen({pins('gen_')});
  initial begin
{drive}    #1 {reset} = {active};
    repeat (2) begin #5 {clock} = 1; #5 {clock} = 0; end
    {reset} = {idle};
    repeat ({cycles}) begin
{drive}      if ($urandom_range(60) == 0) {reset} = {active}; else {reset} = {idle};
      #4;
{check}      #1 {clock} = 1; #2;
{check}      #3 {clock} = 0;
    end
    $display("{module} bad=%0d", bad);
    {finish}
  end
endmodule
"""


def regenerate(chart):
    assert [p for p in validate(chart) if p.severity == "error"] == []
    assert Chart.from_json(chart.to_json()) == chart
    return re.sub(rf"\bmodule {chart.module}\b", f"module {chart.module}_gen", generate(chart))


def simulate(tmp_path, text, count, verilator=False):
    """Icarus keeps unknown values apart; Verilator accepts more of the language."""
    if verilator:
        tops = re.findall(r"^module (tb_\w+)", text, re.M)
        text += "module top;\n" + "".join(f"  {t} i_{t}();\n" for t in tops) + "endmodule\n"
    (tmp_path / "all.sv").write_text(text)
    if verilator:
        run(["verilator", "--binary", "--timing", "-Wno-fatal", "-Wno-lint", "-O0", "--x-assign", "0",
             "--x-initial", "0", "-j", "4", "--top-module", "top", "-o", "sim", "all.sv"], tmp_path)
        out = run([str(tmp_path / "obj_dir" / "sim")], tmp_path)
    else:
        run(["iverilog", "-g2012", "-o", "sim", "all.sv"], tmp_path)
        out = run(["vvp", "-n", "sim"], tmp_path)
    assert len(re.findall(r"bad=0\b", out)) == count, out[-3000:]


def port_list(chart, values):
    def width(w):
        # widths in the test designs are simple sums, or [high:0]
        return eval(w[1:-3], {}, values) + 1 if w.startswith("[") else int(eval(w, {}, values))
    return [(s.name, s.direction, width(s.width)) for s in chart.signals if s.direction != "internal"]


# file -> (state names expected in the chart, text expected in other logic, parameter values)
DESIGNS = {
    "verilog95": ({"IDLE", "RUN", "WAIT", "FIN"}, "", {}),
    "onehot_index": ({"S_IDLE", "S_READ", "S_DLY", "S_DONE"}, "", {}),
    "three_process": ({"S_IDLE", "S_A", "S_B"}, "", {}),
    "one_process": ({"IDLE", "LOAD", "SHIFT", "GAP"}, "", {"W": 8, "CW": 3}),
    "datapath": ({"S_IDLE", "S_ACC", "S_OUT"}, "always_ff", {"W": 8}),
    "opcodes": ({"FETCH", "EXEC", "MEM", "HALT"}, "", {}),
    "literals": ({"S0", "S1", "S2", "S3"}, "assign state", {}),
    "packaged": ({"P_OFF", "P_ON", "P_HOT"}, "", {}),
    "two_machines": ({"M_IDLE", "M_REQ", "M_BUSY"}, "", {}),
    "mixed": ({"S_IDLE", "S_FILL", "S_SUM"}, "add4 u_add", {}),
    "arrays": ({"S_IDLE", "S_LOAD", "S_MIX", "S_OUT"}, "", {"N": 5, "W": 8}),
    "enabled": ({"A", "B", "C"}, "", {}),
}


@needs_iverilog
@needs_verilator
@pytest.mark.parametrize("name", DESIGNS)
def test_design_matches(tmp_path, name):
    states, other, values = DESIGNS[name]
    path = RTL / f"{name}.sv"
    chart, notes = convert_files([path], module=name)
    assert {s.name for s in chart.states()} == states
    assert other in chart.other_logic
    tb = comparison(name, port_list(chart, values), chart.clock, chart.reset
                    if not chart.internal_reset else "rst_in", chart.reset_style.endswith("low")
                    and not chart.internal_reset)
    simulate(tmp_path, path.read_text() + regenerate(chart) + tb, 1,
             verilator=name in ("opcodes", "three_process", "arrays"))


def random_array_module(rng, name):
    """One state machine with arrays of every reset kind, plain registers and wires."""
    size = rng.choice([3, 4])

    def value(i, comb):
        pick = [f"a[{i}]", f"b[{i}]", "x", "y", "d", "a[d[1:0] % 3]", "4'd3"]
        pick += ["v", f"w[{i}]"] if comb else []
        return f"{rng.choice(pick)} {rng.choice(['+', '^', '&', '-'])} {rng.choice(pick)}"

    def loop(targets, op, comb, i="i"):
        rows = []
        for t in targets:
            row = f"{t}[i] {op} {value('i', comb)};"
            shift = f"{t}[i] {op} {rng.choice('ab')}[{size - 1} - i];"
            row = rng.choice([row, shift])
            if rng.random() < .4:
                row = f"if ({value('i', comb)}) {row}" + (
                    f" else {t}[i] {op} {value('i', comb)};" if rng.random() < .5 else "")
            rows.append(row)
        lo = rng.choice([0, 0, 1])
        return f"for (int i = {lo}; i < {size}; i++) begin {' '.join(rows)} end"

    def statements(depth, comb):
        out = []
        for _ in range(rng.randint(1, 3)):
            k = rng.random()
            if depth and k < .35:
                out.append(f"if ({value(0, True)}) begin {statements(depth - 1, comb)} end"
                           + (f" else begin {statements(depth - 1, comb)} end" if rng.random() < .6 else ""))
            elif comb:
                out.append(rng.choice([f"v = {value(1, True)};", f"w[{rng.randrange(size)}] = {value(0, True)};",
                                       loop(["w"], "=", True)]))
            else:
                out.append(rng.choice([
                    f"x <= {value(0, True)};", f"a[{rng.randrange(size)}] <= {value(1, True)};",
                    f"b[d[0]] <= {value(2, True)};", loop(["a"], "<=", rng.random() < .3),
                    loop(["b"], "<=", False), loop(["a", "b"], "<=", False),
                    f"st <= S{rng.randrange(3)};"]))
        return " ".join(out)
    cases = {c: " ".join(f"S{i}: begin {statements(2, c)} end" for i in range(3)) for c in (True, False)}
    clear_b = rng.choice([f"for (int i = 0; i < {size}; i++) b[i] <= 4'd5;", ""])
    edge = rng.choice(["", " or posedge rst"])
    shown = " ^ ".join(f"(a[{i}] + 4'd{i})" for i in range(size))
    also = " ^ ".join(f"(b[{i}] - 4'd{i})" for i in range(size))
    wires = " ^ ".join(f"(w[{i}] + 4'd{i})" for i in range(size))
    return f"""module {name} (input logic clk, rst, input logic [3:0] d, y,
  output logic [3:0] oa, ob, ow, ov, ox);
  typedef enum logic [1:0] {{S0, S1, S2}} st_t; st_t st;
  logic [3:0] a [{size}], b [{size}], w [{size}]; logic [3:0] v, x;
  always_comb begin v = 4'd0; for (int i = 0; i < {size}; i++) w[i] = 4'd0;
    case (st) {cases[True]} default: ; endcase end
  always_ff @(posedge clk{edge}) if (rst) begin st <= S0; x <= 4'd0;
    for (int i = 0; i < {size}; i++) a[i] <= 4'd0; {clear_b} end
  else case (st) {cases[False]} default: st <= S0; endcase
  assign oa = {shown}; assign ob = {also}; assign ow = {wires}; assign ov = v; assign ox = x;
endmodule
"""


@needs_verilator
def test_random_array_modules_match(tmp_path):
    text, count, drawn = "", 60, 0
    for seed in range(count):
        name = f"arr{seed}"
        source = random_array_module(random.Random(seed), name)
        chart, _ = convert_text(source)
        drawn += any("for (" in b.actions for b in chart.blocks.values())
        text += source + regenerate(chart) + comparison(name, port_list(chart, {}), "clk", "rst", False,
                                                        cycles=1500, finish="")
    assert drawn > count * 3 // 4
    simulate(tmp_path, text, count, verilator=True)


def test_loops_are_drawn_in_their_state():
    chart, _ = convert_files([RTL / "arrays.sv"], module="arrays")
    load = next(b for b in chart.states() if b.name == "S_LOAD")
    assert "for (int j = 0; j < N-1; j = j + 1) sh[j] <= sh[j+1]" in load.actions
    values = {s.name: (s.array, s.value) for s in chart.signals}
    assert values["sh"][1] == "" and values["ram"][1] == "none" and values["two"] == ("[2][3]", "8'd1")
    assert "ram[n] <= bus" in load.actions and "w" in values
    assert "_next [" not in generate(chart)         # arrays are written directly, so RAM can be inferred


@needs_iverilog
def test_array_write_keeps_the_value_at_its_place_on_the_path(tmp_path):
    """The wire changes after the write, so the write must not see the final value."""
    chart = Chart(module="late", signals=[
        Signal("d", width="4"), Signal("q", "output", "4"), Signal("v", "internal", "4"),
        Signal("m", "internal", "4", array="[2]")])
    chart.add_block(STATE, actions="v = d\nm[0] <= v\nv = 4'd9\nq = m[0]")
    chart.connect(1, "out", 1)
    code = generate(chart)
    assert "m_next" in code
    (tmp_path / "all.sv").write_text(code + """
module tb; logic clk = 0, rst_n = 1; logic [3:0] d = 5, q; late u (.*);
  initial begin #1 rst_n = 0; #1 rst_n = 1; #1 clk = 1; #1 $display("q=%0d", q); end endmodule
""")
    run(["iverilog", "-g2012", "-o", "sim", "all.sv"], tmp_path)
    assert "q=5" in run(["vvp", "-n", "sim"], tmp_path)


def test_loop_text_errors_are_reported():
    for text, message in (("for (int i = 0; i < 4; i++)", "nothing to do"),
                          ("for (i = 0; i < 4; i++) a[i] <= 1", "write loops as"),
                          ("for (int i = 0; i < 4; i++) begin a[i] <= 1", "without 'end'")):
        chart = Chart()
        chart.add_block(STATE, actions=text)
        assert any(message in p.message for p in validate(chart)), text


@needs_iverilog
def test_traffic_light_example_matches(tmp_path):
    path = ROOT / "examples" / "traffic_light.sv"
    chart, notes = convert_files([path])
    assert notes == [] and len(chart.states()) == 4
    tb = comparison("traffic_light", port_list(chart, {}), chart.clock, chart.reset, True)
    simulate(tmp_path, path.read_text() + regenerate(chart) + tb, 1)


def test_spi_example_keeps_its_instance():
    chart, _ = convert_files([ROOT / "examples" / "spi_regs.sv"])
    assert "spi_slave u_spi (" in chart.other_logic
    assert any("<= rx_d" in b.actions for b in chart.blocks.values())


@pytest.mark.parametrize("seed", range(300))
def test_random_charts_survive_the_round_trip(seed):
    rng = random.Random(seed)
    chart = random_chart(rng)
    back, _ = convert_text(generate(chart))
    inputs = [rng.randrange(64) for _ in range(300)]
    assert interpret(back, inputs) == interpret(chart, inputs)


@pytest.mark.parametrize("name", ["gcd", "uart_tx"])
def test_examples_keep_their_shape(name):
    chart = Chart.from_json((ROOT / "examples" / f"{name}.asm.json").read_text())
    back, notes = convert_text(generate(chart))
    assert notes == [] and back.other_logic == ""
    count = [sum(b.kind == k for b in chart.blocks.values()) for k in (STATE, DECISION)]
    assert count == [sum(b.kind == k for b in back.blocks.values()) for k in (STATE, DECISION)]


# ------------------------------------------------------------------ random RTL
class RandomRtl:
    """Random state machines in several coding styles, with overrides, nesting and case chains."""

    def __init__(self, seed):
        self.r = random.Random(seed)
        self.name = f"m{seed}"
        self.n = self.r.randint(2, 6)
        self.style = self.r.choice(["one", "two", "two", "three"])
        self.low, self.sync = self.r.random() < .5, self.r.random() < .5
        self.enable = self.style != "three" and self.r.random() < .3

    def pick(self, *items):
        return self.r.choice(items)

    def cond(self, var):
        r = self.r
        c = self.pick(f"x[{r.randrange(6)}]", f"x[{r.randrange(6)}]", f"r0[{r.randrange(3)}]",
                      f"!x[{r.randrange(6)}]", "r1 > r2", f"x[2:0] == 3'd{r.randrange(8)}",
                      f"{var} == S{r.randrange(self.n)}", f"{var} != S{r.randrange(self.n)}")
        if r.random() < .25:
            c = f"({c}) {self.pick('&&', '||')} ({self.cond(var)})"
        if r.random() < .1:
            c = f"!({c})"
        return c

    def value(self, var):
        a, b = self.pick("r0", "r1", "r2"), self.pick("r0", "r1", "r2")
        return self.pick(f"{a} + 8'd1", f"{a} ^ {b}", f"{{{a}[6:0], x[0]}}", "8'(x)", a,
                         f"{self.cond(var)} ? {a} : {b}", f"({var} == S0) ? {a} : {b} - 8'd3")

    def assign(self, ctx):
        r, var = self.r, "state"
        kind = self.pick(*ctx)
        if kind == "next":
            target, op = ("nxt", "=") if self.style != "one" else ("state", "<=")
            if r.random() < .2:
                return f"{target} {op} {self.cond(var)} ? S{r.randrange(self.n)} : S{r.randrange(self.n)};"
            return f"{target} {op} S{r.randrange(self.n)};"
        if kind == "y":
            return self.pick(f"y[{r.randrange(4)}] = {self.cond(var)};", f"z = {self.cond(var)};",
                             f"y = x[3:0];", f"z = 1'b{r.randrange(2)};", "y = 4'd5;")
        if kind == "rn":                    # r2 through r2_next
            return f"r2_next = {self.value(var)};"
        t = self.pick(*(("r0", "r1") if self.style != "one" else ("r0", "r1", "r2")))
        if r.random() < .15:
            return "{r0[3:0], r1} <= {r1, x[3:0]};"
        return self.pick(f"{t} <= {self.value(var)};", f"{t} <= {self.value(var)};",
                         f"{t}[{r.randrange(8)}] <= {self.cond(var)};")

    def body(self, ctx, depth, pad):
        out = []
        for _ in range(self.r.randint(1, 3)):
            roll = self.r.random()
            if depth and roll < .45:
                out.append(f"{pad}if ({self.cond('state')}) begin")
                out += self.body(ctx, depth - 1, pad + "  ")
                if self.r.random() < .6:
                    out += [f"{pad}end else begin", *self.body(ctx, depth - 1, pad + "  ")]
                out.append(f"{pad}end")
            elif depth and roll < .6:
                style = self.pick("case", "casez", "unique0 case")
                out.append(f"{pad}{style} (x[4:2])")
                for v in self.r.sample(range(7), 3):
                    label = f"3'd{v}" if style != "casez" else self.pick(f"3'b{v & 1}?{v >> 1 & 1}",
                                                                         f"3'd{v}, 3'd7")
                    out += [f"{pad}  {label}: begin", *self.body(ctx, depth - 1, pad + "    "),
                            f"{pad}  end"]
                if self.r.random() < .5:
                    out += [f"{pad}  default: begin", *self.body(ctx, depth - 1, pad + "    "),
                            f"{pad}  end"]
                out.append(f"{pad}endcase")
            else:
                out.append(pad + self.assign(ctx))
        return out

    def by_state(self, ctx, pad):
        out = [f"{pad}case (state)"]
        for i in range(self.n):
            out += [f"{pad}  S{i}: begin", *self.body(ctx, 2, pad + "    "), f"{pad}  end"]
        return out + [f"{pad}  default: ;", f"{pad}endcase"]

    def clocked(self, resets, body):
        edge = "" if self.sync else (" or negedge rst" if self.low else " or posedge rst")
        test = "!rst" if self.low else "rst"
        begin = "end else if (x[5] || state == S0) begin" if self.enable else "end else begin"
        return [f"  always_ff @(posedge clk{edge}) begin", f"    if ({test}) begin",
                *(f"      {t}" for t in resets), f"    {begin}", *body, "    end", "  end"]

    def text(self):
        codes = self.r.sample(range(8), self.n)
        comb_body = ["y = '0;", self.pick("z = 1'b0;", "z = 1'b1;")]
        L = [f"module {self.name}(input logic clk, rst, input logic [5:0] x, output logic [3:0] y,",
             "  output logic z, output logic [7:0] r0, r1, r2, output logic q, output logic [2:0] dbg);",
             "  typedef enum logic [2:0] {" + ", ".join(f"S{i}=3'd{c}" for i, c in enumerate(codes))
             + "} st_t;"]
        both = ["r0 <= '0;", self.pick("r1 <= 8'd7;", "")]
        if self.style == "one":
            L += ["  st_t state;", "  assign dbg = state;", f"  assign q = {self.cond('state')};"]
            L += self.clocked(["state <= S0;", *both, "r2 <= 8'd1;"],
                              [*("      " + s for s in self.r.choice([[], ["r2 <= r2 + 8'd1;"]])),
                               *self.by_state(["next", "next", "r"], "      ")])
            L += ["  always_comb begin", *("    " + s for s in comb_body),
                  *self.by_state(["y"], "    "), "  end"]
        else:
            L += ["  st_t state, nxt;", "  logic [7:0] r2_next;", "  assign dbg = state;"]
            L += self.clocked(["state <= S0;", "r2 <= 8'd1;"],
                              ["      state <= nxt;", "      r2 <= r2_next;"])
            L += ["  always_comb begin", "    nxt = state;", "    r2_next = r2;",
                  *("    " + s for s in comb_body), *self.by_state(["next", "next", "y", "rn"], "    "),
                  "  end"]
            var = "state"
            body = self.by_state(["r"], "      ")
            if self.style == "three":
                var = "nxt"
                body.append(f"      if (nxt == S{self.r.randrange(self.n)}) r1 <= r1 + 8'd1;")
            L += self.clocked(both, body)
            L.append(f"  assign q = {self.cond(var)};")
        return "\n".join(L + ["endmodule", ""])


PORTS = [("clk", "input", 1), ("rst", "input", 1), ("x", "input", 6), ("y", "output", 4),
         ("z", "output", 1), ("r0", "output", 8), ("r1", "output", 8), ("r2", "output", 8),
         ("q", "output", 1), ("dbg", "output", 3)]


@needs_verilator
@pytest.mark.parametrize("batch", range(8))
def test_random_rtl_matches(tmp_path, batch):
    text, size = "", 25
    for seed in range(batch * size, (batch + 1) * size):
        m = RandomRtl(seed)
        source = m.text()
        chart, _ = convert_text(source)
        text += source + regenerate(chart) + comparison(m.name, PORTS, "clk", "rst", m.low, cycles=1500, finish="")
    simulate(tmp_path, text, size, verilator=True)


TANGLED = [3, 5, 10, 13, 20, 21, 22, 28, 30, 32, 33, 35]


@needs_verilator
def test_tangled_paths_match(tmp_path):
    """Charts whose paths cannot be nested neatly are written with path flags."""
    text, count = "", 0
    for seed in TANGLED:
        m = RandomRtl(seed)
        source = m.text()
        code = regenerate(convert_text(source)[0])
        assert "state_path1" in code
        text += source + code + comparison(m.name, PORTS, "clk", "rst", m.low, cycles=3000, finish="")
        count += 1
    simulate(tmp_path, text, count, verilator=True)


def test_register_held_in_reset():
    chart, _ = convert_text("module m(input clk, rst, go, d, output reg q); reg [0:0] st;\n"
                            "localparam A = 0, B = 1;\nalways @(posedge clk) if (rst) st <= A; else\n"
                            "case (st) A: if (go) begin q <= d; st <= B; end B: st <= A; endcase\n"
                            "endmodule")
    assert next(s for s in chart.signals if s.name == "q").value == "hold"
    reset, rest = generate(chart).split("if (rst) begin")[1].split("end else begin")[:2]
    assert "q " not in reset and "q_next;" in rest


# ------------------------------------------------------------------ things that cannot be converted
HEAD = "module m(input clk, rst, go, output reg q);\n localparam A = 1'd0, B = 1'd1; reg state, nxt, r;\n"
SEQ = " always @(posedge clk) if (rst) state <= A; else state <= nxt;\n"


@pytest.mark.parametrize("source, message", [
    ("module m(input a, output b); assign b = a; endmodule", "No state machine was found"),
    ("module m(; endmodule", "syntax errors"),
    ("", "No module"),
    (HEAD + " always @(posedge clk) case (state) A: if (go) state <= B; B: state <= A; endcase\n"
     "endmodule", "No reset"),
    (HEAD + SEQ + " always @* case (state) A: if (go) nxt = B; B: nxt = A; endcase\nendmodule",
     "is a latch"),
    (HEAD + SEQ + " always @* case (state) A: nxt = r; B: nxt = A; endcase\n"
     " always @(posedge clk) r <= go;\nendmodule", "not a fixed state"),
    ("module m(input clk, rst, inout p); endmodule", "inout"),
])
def test_clear_errors(source, message):
    with pytest.raises(ConvertError, match=message):
        convert_text(source)


def test_latched_output_stays_as_code():
    chart, _ = convert_text(
        HEAD + SEQ + " always @* begin nxt = state; case (state) A: if (go) nxt = B; B: nxt = A; "
        "endcase end\n always @* if (state == B) q = go;\nendmodule")
    assert "if (state == B) q = go;" in chart.other_logic


def test_command_line(tmp_path):
    source = tmp_path / "x.sv"
    source.write_text((RTL / "three_process.sv").read_text())
    cmd = [sys.executable, str(ROOT / "rtl2asm.py"), str(source)]
    assert "3 states" in run(cmd, tmp_path)
    again = subprocess.run(cmd, capture_output=True, text=True)
    assert again.returncode == 1 and "already exists" in again.stderr


CONSTANTS = """package sizes; localparam int W = 8; localparam logic [3:0] START = 4'd11;
  localparam int LOW = -3; endpackage
module sized import sizes::*; #(parameter int N = 2, parameter int M = sizes::W / 4,
                                parameter logic [3:0] FIRST = START) (
    input logic clk, rst_n, go, input logic [W-1:0] a, input logic [sizes::W*N-1:0] b,
    output logic [W*N-1:0] acc, output logic [M-1:0] low, output logic [3:0] cnt);
  localparam int DEPTH = $clog2(N) + 1;
  typedef enum logic [1:0] {IDLE, RUN, DONE} state_t;
  state_t state;
  logic signed [W-1:0] off;
  logic [W-1:0] mem [W/2];
  always_ff @(posedge clk or negedge rst_n)
    if (!rst_n) begin state <= IDLE; acc <= '0; cnt <= START; off <= LOW; low <= '0;
      for (int i = 0; i < W/2; i++) mem[i] <= '0; end
    else case (state)
      IDLE: if (go) begin state <= RUN; cnt <= FIRST; mem[a[1:0]] <= a; end
      RUN: begin off <= off - 1'sd1; acc <= acc + b + mem[b[1:0]] + (W*N)'(off); cnt <= cnt - 1'b1;
                 if (cnt == 0) state <= DONE; end
      default: begin state <= IDLE; low <= M'(acc); end
    endcase
endmodule
"""


def test_package_constants_become_values(tmp_path):
    path = tmp_path / "sized.sv"
    path.write_text(CONSTANTS)
    chart, _ = convert_files([path], module="sized")
    signals = {s.name: s for s in chart.signals}
    assert signals["a"].width == "8" and signals["b"].width == "8*N"
    assert signals["cnt"].value == "4'd11" and signals["off"].value == "(-3)"
    assert {p.name: p.value for p in chart.parameters if not p.local} == {
        "N": "2", "M": "8 / 4", "FIRST": "4'd11"}


@needs_iverilog
@needs_verilator
@pytest.mark.parametrize("n", [2, 3])
def test_package_constants_and_parameter_values_match(tmp_path, n):
    """The chart has the given parameter values as defaults, so it needs none where it is used."""
    path = tmp_path / "sized.sv"
    path.write_text(CONSTANTS)
    chart, _ = convert_files([path], module="sized", params={"N": str(n)})
    assert next(p.value for p in chart.parameters if p.name == "N") == str(n)
    ports = port_list(chart, {"N": n, "M": 2})
    original = CONSTANTS.replace("int N = 2", f"int N = {n}")
    tb = comparison("sized", ports, "clk", "rst_n", True)
    simulate(tmp_path, original + regenerate(chart) + tb, 1, verilator=True)


def test_defines_and_include_folders(tmp_path):
    (tmp_path / "inc").mkdir()
    (tmp_path / "inc" / "w.svh").write_text("`define WIDTH 5\n")
    path = tmp_path / "x.sv"
    path.write_text('`include "w.svh"\n`ifdef GOOD\nmodule m(input clk, rst, input [`WIDTH-1:0] go, '
                    "output reg q);\n localparam A = 1'd0, B = `CODE; reg state, nxt, r;\n" + SEQ +
                    " always @* case (state) A: nxt = |go; B: nxt = A; endcase\n"
                    " always @* q = state == B;\nendmodule\n`endif\n")
    with pytest.raises(ConvertError):
        convert_files([path])
    with pytest.raises(ConvertError, match="not a fixed state"):
        convert_files([path], defines=["GOOD", "CODE=1'd1"], incdirs=[tmp_path / "inc"])
    path.write_text(path.read_text().replace("nxt = |go", "if (go) nxt = B; else nxt = A"))
    chart, _ = convert_files([path], defines=["GOOD", "CODE=1'd1"], incdirs=[tmp_path / "inc"])
    assert next(s.width for s in chart.signals if s.name == "go") == "5"


def test_unknown_parameter_is_reported(tmp_path):
    path = tmp_path / "sized.sv"
    path.write_text(CONSTANTS)
    with pytest.raises(ConvertError, match="no parameter 'Q'"):
        convert_files([path], module="sized", params={"Q": "1"})
