"""Run a chart's Python model and its SystemVerilog side by side."""
import random
import subprocess

from asm2py import convert
from sv_gen import generate


def load_model(chart):
    space = {"__name__": "model"}
    exec(compile(convert(chart), "model.py", "exec"), space)        # our own generated code
    return next(v for k, v in space.items() if isinstance(v, type) and hasattr(v, "INPUTS"))()


def names(entry):
    """Every element of a port: [''] or ['[0]', '[1]', ...], the last index first."""
    out = [""]
    for n in entry[2]:
        out = [f"{a}[{i}]" for a in out for i in range(n)]
    return out


def flat(value):
    return [x for v in value for x in flat(v)] if isinstance(value, list) else [value]


def nested(values, size):
    if not size:
        return values[0]
    step = len(values) // size[0]
    return [nested(values[i * step:(i + 1) * step], size[1:]) for i in range(size[0])]


SIMULATORS = [          # Icarus is quicker, Verilator knows more of the language
    [["iverilog", "-g2012", "-o", "sim", "dut.sv", "tb.sv"], ["vvp", "-n", "sim"]],
    [["verilator", "--binary", "-Wno-fatal", "-O0", "--top-module", "tb", "dut.sv", "tb.sv"],
     ["obj_dir/Vtb", "+verilator+rand+reset+0"]]]


def simulate(folder):
    for steps in SIMULATORS:
        for cmd in steps:
            run = subprocess.run(cmd, cwd=folder, capture_output=True, text=True, timeout=300)
            if run.returncode:
                break
        else:
            return run.stdout
    raise AssertionError(run.stdout + run.stderr)


def rtl_outputs(chart, model, vectors, folder):
    """Outputs of the SystemVerilog for each input vector, just before each clock edge."""
    real = {s.name for s in chart.signals} | {chart.reset}

    def port(n):                        # the model calls a port named tick or reset tick_ or reset_
        return n if n in real else n.rstrip("_")

    ins = [(f"p_{n}{e}", w) for n, (w, s, d) in model.INPUTS.items() for e in names((w, s, d))]
    outs = [f"p_{n}{e}" for n, entry in model.OUTPUTS.items() for e in names(entry)]
    ports = {**model.INPUTS, **model.OUTPUTS}
    total, at = sum(w for _, w in ins), 0
    tb = ["module tb;", "  logic clock = 0;"]
    tb += [f"  logic {'signed ' * s}[{w - 1}:0] p_{n} {''.join(f'[0:{d - 1}]' for d in size)};"
           for n, (w, s, size) in ports.items()]
    tb += [f"  logic [{total - 1}:0] data [0:{len(vectors) - 1}];", f"  logic [{total - 1}:0] now;",
           f"  {chart.module} dut(.{chart.clock}(clock), "
           + ", ".join(f".{port(n)}(p_{n})" for n in ports) + ");",
           "  initial begin", '    $readmemh("in.hex", data);',
           f"    for (int c = 0; c < {len(vectors)}; c++) begin", "      now = data[c];"]
    for name, w in ins:
        tb.append(f"      {name} = now[{at} +: {w}];")
        at += w
    tb += ['      #5; $display("' + " ".join(["%b"] * len(outs)) + '", ' + ", ".join(outs) + ");",
           "      clock = 1; #5; clock = 0;", "    end", "    $finish;", "  end", "endmodule"]
    rows = []
    for vector in vectors:
        value, at = 0, 0
        for n, (w, _, _) in model.INPUTS.items():
            for x in flat(vector[n]):
                value |= (x & ((1 << w) - 1)) << at
                at += w
        rows.append(f"{value:x}")
    (folder / "in.hex").write_text("\n".join(rows) + "\n")
    (folder / "dut.sv").write_text(generate(chart))
    (folder / "tb.sv").write_text("\n".join(tb))
    return [ln.split() for ln in simulate(folder).splitlines() if ln and set(ln) <= set("01xz ")]


def stimulus(chart, model, cycles, seed=1, bias=0.5, **fixed):
    """Random inputs that mostly hold still now and then, with one reset in the middle."""
    rng, low, now, out = random.Random(seed), chart.reset_style.endswith("low"), {}, []
    for c in range(cycles):
        for n, (w, signed, size) in model.INPUTS.items():
            if n in (chart.reset, chart.reset + '_'):
                now[n] = int((c in (0, 1, cycles // 2)) != low)
            elif n in fixed:
                now[n] = fixed[n]
            elif c == 0 or rng.random() < bias:
                count = len(names((w, signed, size)))
                pick = [rng.choice([rng.getrandbits(w), rng.getrandbits(w), rng.getrandbits(min(w, 3)),
                                    (1 << w) - 1]) for _ in range(count)]
                pick = [p - (1 << w) if signed and p >> (w - 1) else p for p in pick]
                now[n] = nested(pick, size)
        out.append(dict(now))
    return out


def compare(chart, folder, cycles=1500, **options):
    """Both must give the same outputs in every cycle. Returns how many values were compared."""
    model = load_model(chart)
    vectors = stimulus(chart, model, cycles, **options)
    rtl = rtl_outputs(chart, model, vectors, folder)
    assert len(rtl) == len(vectors)
    checked = 0
    for c, (vector, expected) in enumerate(zip(vectors, rtl)):
        out, at = model.tick(**vector), 0
        for n, (w, signed, _) in model.OUTPUTS.items():
            for x in flat(getattr(out, n)):
                bits, at = expected[at], at + 1
                if c == 0 or "x" in bits:       # before reset, or undefined in the hardware
                    continue
                y = int(bits, 2)
                y = y - (1 << w) if signed and y >> (w - 1) else y
                assert x == y, f"cycle {c}: {n} is {x} in Python and {y} in SystemVerilog"
                assert type(x) is int
                checked += 1
    return checked
