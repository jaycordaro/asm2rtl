"""The data plane: a Simulink-style diagram of discrete-time blocks, one step per clock cycle.

Wires carry plain integers. A block's output is as wide as it needs to be to hold every value it can
produce, so nothing overflows until a Convert block, a Unit Delay with a type, or an Outport that
drives a smaller signal cuts it. The data plane and the chart become one module: Inports read the
module's inputs or the chart's signals, Outports drive the module's outputs or signals the chart reads.
"""
import re
from dataclasses import dataclass

from asm_model import (IDENT_RE, KEYWORDS, Chart, DataBlock, DataPlane, Problem, Signal, Wire,
                       validate)

# kind: (title, default parameters)
KINDS = {
    "inport": ("Inport", {"type": "s16"}),
    "outport": ("Outport", {}),
    "constant": ("Constant", {"value": "1", "type": ""}),
    "gain": ("Gain", {"gain": "2"}),
    "sum": ("Sum", {"signs": "++"}),
    "product": ("Product", {}),
    "delay": ("Unit Delay", {"initial": "0", "type": "", "enable": False, "reset": False}),
    "switch": ("Switch", {}),
    "compare": ("Relational Operator", {"op": "<"}),
    "convert": ("Convert", {"type": "s16", "overflow": "wrap"}),
    "saturation": ("Saturation", {"lower": "-128", "upper": "127"}),
    "shift": ("Bit Shift", {"direction": "right", "bits": "1"}),
    "logic": ("Logical Operator", {"op": "AND", "inputs": "2"}),
}
OPS = ("==", "!=", "<", "<=", ">", ">=")
LOGIC = ("AND", "OR", "XOR", "NOT")


@dataclass(frozen=True)
class Type:
    width: int
    signed: bool = False

    @property
    def lo(self):
        return -(1 << (self.width - 1)) if self.signed else 0

    @property
    def hi(self):
        return (1 << (self.width - self.signed)) - 1

    def __str__(self):
        return ("s" if self.signed else "u") + str(self.width)

    def declare(self):
        vector = f" [{self.width - 1}:0]" if self.width > 1 else ""
        return f"logic{' signed' if self.signed else ''}{vector}"


BOOL = Type(1)


def bits_for(lo, hi, signed):
    if signed:
        return max((-lo - 1).bit_length() if lo < 0 else 0, hi.bit_length() if hi > 0 else 0) + 1
    return max(1, hi.bit_length())


def type_for(lo, hi):
    return Type(bits_for(lo, hi, lo < 0), lo < 0)


def parse_type(text):
    """s16, u8, bool or int; None if blank. Raises ValueError otherwise."""
    text = text.strip()
    if not text:
        return None
    if text == "bool":
        return BOOL
    if text == "int":
        return Type(32, True)
    m = re.fullmatch(r"([su])(\d+)", text)
    if not m or not 1 <= int(m[2]) <= 1024:
        raise ValueError(f"'{text}' is not a type; write s16 for signed 16 bits, u8 for unsigned 8")
    return Type(int(m[2]), m[1] == "s")


def parse_int(text):
    text = str(text).strip().replace("_", "")
    try:
        return int(text, 0)
    except ValueError:
        raise ValueError(f"'{text}' is not a whole number") from None


def inputs(block):
    """Names of a block's inputs, in port order."""
    k, p = block.kind, block.params
    if k in ("inport", "constant"):
        return []
    if k == "sum":
        return [f"{s}" for s in signs(block)]
    if k in ("product", "compare"):
        return ["", ""]
    if k == "switch":
        return ["", "control", ""]
    if k == "delay":
        return [""] + ["enable"] * bool(p.get("enable")) + ["reset"] * bool(p.get("reset"))
    if k == "logic":
        return [""] if p.get("op") == "NOT" else [""] * max(2, count(p.get("inputs", "2")))
    return [""]


def count(text):
    try:
        return min(max(int(text), 1), 16)
    except ValueError:
        return 2


def signs(block):
    found = [c for c in block.params.get("signs", "++") if c in "+-"]
    return found if found else ["+", "+"]


def new_block(plane, kind, x=0, y=0, name=None):
    bid = max(plane.blocks, default=0) + 1
    block = DataBlock(bid, kind, name or "", x, y, dict(KINDS[kind][1]))
    if not name:
        stem = {"inport": "in", "outport": "out", "delay": "Delay", "compare": "Compare",
                "saturation": "Saturation", "logic": "Logic", "shift": "Shift"}.get(kind, KINDS[kind][0])
        used = {b.name for b in plane.blocks.values()}
        n = 1
        while f"{stem}{n}" in used:
            n += 1
        block.name = f"{stem}{n}"
    plane.blocks[bid] = block
    return block


def connect(plane, src, dst, port):
    """An input takes one wire, so a new one replaces the old."""
    plane.wires = [w for w in plane.wires if (w.dst, w.port) != (dst, port)]
    plane.wires.append(Wire(src, dst, port))


def remove(plane, bid):
    del plane.blocks[bid]
    plane.wires = [w for w in plane.wires if bid not in (w.src, w.dst)]


# ------------------------------------------------------------------ checking and typing
class Analysis:
    """Types of every output, the problems found, and the module's extra ports."""

    def __init__(self, chart):
        self.chart, self.plane = chart, chart.data_plane or DataPlane()
        self.types, self.problems = {}, []
        self.signals = {s.name: s for s in chart.signals}
        self.ports, self.driven = [], {}            # new module ports; chart signals the plane drives
        self.run()

    def error(self, text, block=None):
        self.problems.append(Problem("error", text, ("data", block) if block else ("data", None)))

    def warn(self, text, block=None):
        self.problems.append(Problem("warning", text, ("data", block) if block else ("data", None)))

    def value_of(self, b, key):
        try:
            return parse_int(b.params.get(key, ""))
        except ValueError as err:
            self.error(f"{b.name}: {err}", b.id)
            return None

    def type_of(self, b, key="type"):
        try:
            return parse_type(b.params.get(key, ""))
        except ValueError as err:
            self.error(f"{b.name}: {err}", b.id)
            return None

    def signal_type(self, name, b):
        """Type of a chart signal that the data plane uses."""
        s = self.signals[name]
        if s.array.strip():
            self.error(f"{b.name}: '{name}' is an array; the data plane carries single values", b.id)
            return None
        width = s.width.strip()
        params = {p.name: p.value.strip() for p in self.chart.parameters}
        width = params.get(width, width)
        if not width.isdigit() or int(width) < 1:
            self.error(f"{b.name}: the width of '{name}' has to be a number here", b.id)
            return None
        return Type(int(width), s.signed)

    def run(self):
        plane, blocks = self.plane, self.plane.blocks
        names = {}
        reserved = {self.chart.clock, self.chart.reset, self.chart.state_var,
                    self.chart.state_var + "_next", self.chart.module}
        for b in blocks.values():
            if b.kind not in KINDS:
                self.error(f"Unknown block kind '{b.kind}'", b.id)
                continue
            what = KINDS[b.kind][0]
            if not IDENT_RE.match(b.name) or b.name in KEYWORDS:
                self.error(f"{what} needs a name that is a legal signal name, not '{b.name}'", b.id)
            elif b.name in names:
                self.error(f"Two blocks are called '{b.name}'", b.id)
            elif b.name in reserved:
                self.error(f"'{b.name}' is already used by the chart", b.id)
            elif b.name in self.signals and b.kind not in ("inport", "outport"):
                self.error(f"'{b.name}' is a signal of the chart; give the block another name", b.id)
            names[b.name] = b
        seen = set()
        for w in plane.wires:
            if w.port >= len(inputs(blocks[w.dst])):
                self.error(f"{blocks[w.dst].name} has a wire to an input it does not have", w.dst)
            if (w.dst, w.port) in seen:
                self.error(f"{blocks[w.dst].name} has two wires to one input", w.dst)
            seen.add((w.dst, w.port))
        for b in blocks.values():
            for port, label in enumerate(inputs(b)):
                if plane.source(b.id, port) is None:
                    which = f"input {port + 1}" if len(inputs(b)) > 1 else "input"
                    self.error(f"{b.name}: {label or which} is not connected", b.id)
            if b.kind not in ("outport",) and not any(w.src == b.id for w in plane.wires):
                self.warn(f"{b.name}: the output is not used", b.id)
        if any(p.severity == "error" for p in self.problems):
            return
        self.work_out_types()
        if not any(p.severity == "error" for p in self.problems):
            self.find_loops()

    def work_out_types(self):
        plane, blocks = self.plane, self.plane.blocks
        waiting = dict(blocks)
        while waiting:
            ready = [b for b in waiting.values() if self.can_type(b)]
            if not ready:
                stuck = next((b for b in waiting.values() if b.kind == "delay"), None)
                if stuck is not None:
                    self.error(f"{stuck.name} is in a feedback loop, so it needs a type", stuck.id)
                else:
                    b = next(iter(waiting.values()))
                    self.error(f"{b.name} is on a loop without a Unit Delay", b.id)
                return
            for b in ready:
                del waiting[b.id]
                t = self.output_type(b)
                if t is None:
                    return
                self.types[b.id] = t

    def can_type(self, b):
        """Is everything known that this block's output type depends on?"""
        if b.kind == "delay" and self.type_of(b) is not None:
            return True
        if b.kind in ("compare", "logic"):
            needed = range(len(inputs(b))) if b.kind == "compare" else []
        elif b.kind == "convert":
            needed = [] if self.type_of(b) else [0]
        else:
            needed = [0, 2] if b.kind == "switch" else [0] if b.kind == "delay" else range(len(inputs(b)))
        return all(self.plane.source(b.id, p) in self.types for p in needed)

    def input_type(self, b, port):
        return self.types[self.plane.source(b.id, port)]

    def output_type(self, b):
        k, p = b.kind, b.params
        if k == "inport":
            if b.name in self.signals:
                return self.signal_type(b.name, b)
            t = self.type_of(b)
            if t is None:
                self.error(f"{b.name} needs a type, such as s16 or u8", b.id)
                return None
            self.ports.append(Signal(b.name, "input", str(t.width), t.signed))
            return t
        if k == "outport":
            t = self.input_type(b, 0)
            if b.name in self.signals:
                s = self.signals[b.name]
                if s.direction == "input":
                    self.error(f"{b.name}: '{b.name}' is an input of the module and cannot be driven", b.id)
                    return None
                own = self.signal_type(b.name, b)
                if own is None:
                    return None
                self.driven[b.name] = own
                return own
            self.ports.append(Signal(b.name, "output", str(t.width), t.signed, external=True))
            return t
        if k == "constant":
            v, t = self.value_of(b, "value"), self.type_of(b)
            if v is None:
                return None
            if t is not None and not t.lo <= v <= t.hi:
                self.error(f"{b.name}: {v} does not fit in {t}", b.id)
                return None
            return t or type_for(min(v, 0), max(v, 0))
        if k == "delay":
            t = self.type_of(b) or self.input_type(b, 0)
            v = self.value_of(b, "initial")
            if v is not None and not t.lo <= v <= t.hi:
                self.error(f"{b.name}: the initial value {v} does not fit in {t}", b.id)
            return t
        if k == "convert":
            t = self.type_of(b)
            if t is None:
                self.error(f"{b.name} needs a type, such as s16 or u8", b.id)
            if p.get("overflow") not in ("wrap", "saturate"):
                self.error(f"{b.name}: overflow should be wrap or saturate", b.id)
            return t
        if k in ("compare", "logic"):
            if k == "compare" and p.get("op") not in OPS:
                self.error(f"{b.name}: the operator should be one of {' '.join(OPS)}", b.id)
            if k == "logic" and p.get("op") not in LOGIC:
                self.error(f"{b.name}: the operator should be one of {' '.join(LOGIC)}", b.id)
            return BOOL
        ins = [self.types.get(self.plane.source(b.id, i)) for i in range(len(inputs(b)))]
        if k == "gain":
            g = self.value_of(b, "gain")
            if g is None:
                return None
            ends = [g * ins[0].lo, g * ins[0].hi]
            return type_for(min(ends + [0]), max(ends + [0]))
        if k == "sum":
            lo = sum(t.lo if s == "+" else -t.hi for s, t in zip(signs(b), ins))
            hi = sum(t.hi if s == "+" else -t.lo for s, t in zip(signs(b), ins))
            return type_for(min(lo, 0), max(hi, 0))
        if k == "product":
            ends = [x * y for x in (ins[0].lo, ins[0].hi) for y in (ins[1].lo, ins[1].hi)]
            return type_for(min(ends + [0]), max(ends + [0]))
        if k == "switch":
            return type_for(min(ins[0].lo, ins[2].lo), max(ins[0].hi, ins[2].hi))
        if k == "saturation":
            lo, hi = self.value_of(b, "lower"), self.value_of(b, "upper")
            if lo is None or hi is None:
                return None
            if lo > hi:
                self.error(f"{b.name}: the lower limit is above the upper limit", b.id)
                return None
            lo, hi = max(lo, ins[0].lo), min(hi, ins[0].hi)
            return type_for(min(lo, hi, 0), max(lo, hi, 0))
        if k == "shift":
            n = self.value_of(b, "bits")
            if n is None or not 0 <= n <= 256 or p.get("direction") not in ("left", "right"):
                self.error(f"{b.name}: shift left or right by 0 to 256 bits", b.id)
                return None
            t = ins[0]
            if p["direction"] == "left":
                return type_for(min(t.lo << n, 0), max(t.hi << n, 0))
            return type_for(min(t.lo >> n, 0), max(t.hi >> n, 0))
        raise AssertionError(k)

    def find_loops(self):
        """A loop that has no Unit Delay in it would be combinational."""
        blocks, after = self.plane.blocks, {}
        for w in self.plane.wires:
            if blocks[w.dst].kind != "delay":
                after.setdefault(w.src, []).append(w.dst)
        state = {}

        def visit(b):
            state[b] = 1
            for n in after.get(b, ()):
                if state.get(n) == 1:
                    return n
                if n not in state and (hit := visit(n)) is not None:
                    return hit
            state[b] = 2
            return None
        for b in blocks:
            if b not in state and (hit := visit(b)) is not None:
                self.error(f"{blocks[hit].name} is on a loop without a Unit Delay", hit)
                return


# ------------------------------------------------------------------ SystemVerilog
def literal(v, t):
    text = f"{t.width}'{'s' if t.signed else ''}d{abs(v)}"
    return f"-{text}" if v < 0 else text


def extend(text, old, new):
    """The value of `text`, of type old, as type new (cut if new is smaller)."""
    if old == new:
        return text
    if old.signed == new.signed:
        return f"{new.width}'({text})"
    if new.signed:
        return f"{new.width}'($signed({{1'b0, {text}}}))"
    return f"$unsigned({new.width}'({text}))"


def common(*types):
    return type_for(min(min(t.lo for t in types), 0), max(t.hi for t in types))


def clamp(text, old, lo, hi, new):
    """Saturate a value to [lo, hi] and give it type new."""
    c = common(old, type_for(min(lo, 0), max(hi, 0)))
    x = extend(text, old, c)
    parts = []
    if hi < old.hi:
        parts.append(f"({x} > {literal(hi, c)}) ? {literal(hi, new)}")
    if lo > old.lo:
        parts.append(f"({x} < {literal(lo, c)}) ? {literal(lo, new)}")
    return " : ".join(parts + [extend(text, old, new)])


def code(chart, a):
    """Declarations and logic of the data plane, as text for the module."""
    plane, blocks, types = a.plane, a.plane.blocks, a.types
    decls, logic, regs = [], [], []
    kind, level = chart.reset_style.split("_")
    edge = "posedge" if level == "high" else "negedge"
    sense = f"posedge {chart.clock}" + (f" or {edge} {chart.reset}" if kind == "async" else "")
    on = f"{'' if level == 'high' else '!'}{chart.reset}"

    def source(b, port, t=None):
        s = blocks[plane.source(b.id, port)]
        return extend(s.name, types[s.id], t) if t else s.name

    def truth(b, port):
        s = blocks[plane.source(b.id, port)]
        return s.name if types[s.id] == BOOL else f"({s.name} != 0)"

    order = sorted(blocks.values(), key=lambda b: (b.x, b.y))
    for b in order:
        t, k, p = types[b.id], b.kind, b.params
        if k == "inport":
            continue
        if k == "outport":
            logic.append(f"assign {b.name} = {source(b, 0, t)};")
            continue
        decls.append(f"{t.declare()} {b.name};")
        if k == "constant":
            text = literal(parse_int(p["value"]), t)
        elif k == "gain":
            g = parse_int(p["gain"])
            text = f"{source(b, 0, t)} * {literal(g, t) if g >= 0 else '(' + literal(g, t) + ')'}"
        elif k == "sum":
            text = ""
            for i, sign in enumerate(signs(b)):
                part = source(b, i, t)
                text = (f"-{part}" if sign == "-" else part) if not i else f"{text} {sign} {part}"
        elif k == "product":
            text = f"{source(b, 0, t)} * {source(b, 1, t)}"
        elif k == "switch":
            text = f"{truth(b, 1)} ? {source(b, 0, t)} : {source(b, 2, t)}"
        elif k == "compare":
            c = common(a.input_type(b, 0), a.input_type(b, 1))
            text = f"{source(b, 0, c)} {p['op']} {source(b, 1, c)}"
        elif k == "logic":
            parts = [truth(b, i) for i in range(len(inputs(b)))]
            text = f"!{parts[0]}" if p["op"] == "NOT" else \
                f" {dict(AND='&&', OR='||', XOR='^')[p['op']]} ".join(parts)
        elif k == "convert":
            old = a.input_type(b, 0)
            text = clamp(source(b, 0), old, t.lo, t.hi, t) if p["overflow"] == "saturate" \
                else source(b, 0, t)
        elif k == "saturation":
            text = clamp(source(b, 0), a.input_type(b, 0), parse_int(p["lower"]), parse_int(p["upper"]), t)
        elif k == "shift":
            old, n = a.input_type(b, 0), parse_int(p["bits"])
            if p["direction"] == "left":
                text = f"{source(b, 0, t)} <<< {n}" if n else source(b, 0, t)
            else:
                text = extend(f"{source(b, 0)} {'>>>' if old.signed else '>>'} {n}", old, t) if n \
                    else source(b, 0, t)
        elif k == "delay":
            init = literal(parse_int(p.get("initial", "0") or "0"), t)
            body = [f"if ({on}) {b.name} <= {init};"]
            if p.get("reset"):
                body.append(f"else if ({truth(b, inputs(b).index('reset'))}) {b.name} <= {init};")
            enable = f"if ({truth(b, 1)}) " if p.get("enable") else ""
            body.append(f"else {enable}{b.name} <= {source(b, 0, t)};")
            regs.append([f"always_ff @({sense}) begin", *("    " + ln for ln in body), "end"])
            continue
        logic.append(f"assign {b.name} = {text};")
    lines = ["// Data plane: one step per clock cycle", *decls]
    lines += logic
    for r in regs:
        lines += r
    return "\n".join(lines)


def merged(chart):
    """A chart with the data plane folded in as ports and other logic, plus the data plane's problems."""
    a = Analysis(chart)
    out = Chart.from_json(chart.to_json())
    out.data_plane = None
    if not chart.data_plane or not chart.data_plane.blocks:
        return out, a
    if any(p.severity == "error" for p in a.problems):
        return out, a
    out.signals += a.ports
    for s in out.signals:
        if s.name in a.driven:
            s.external = True
    text = code(chart, a)
    out.other_logic = f"{out.other_logic.rstrip()}\n\n{text}" if out.other_logic.strip() else text
    return out, a


def check(chart):
    """Problems of the chart and its data plane together."""
    flat, a = merged(chart)
    problems = list(a.problems)
    if not any(p.severity == "error" for p in problems):
        found = validate(flat)
        if chart.data_plane and chart.data_plane.blocks and not chart.blocks:
            found = [p for p in found if p.message not in ("The chart has no states",)]
        problems += found
    problems.sort(key=lambda p: p.severity != "error")
    return problems


def control_only(chart):
    """Is there nothing on the control plane, only a data plane?"""
    return not chart.blocks and bool(chart.data_plane and chart.data_plane.blocks)


# ------------------------------------------------------------------ layout
def arrange(plane):
    """Left to right in the order of the signal flow. Unit Delays count as sources, so feedback
    runs back to the left. In each column blocks sit level with what feeds them, where they can."""
    blocks = plane.blocks
    column = {b: 0 for b in blocks}
    for _ in range(len(blocks)):
        changed = False
        for w in plane.wires:
            if blocks[w.dst].kind != "delay" and column[w.dst] < column[w.src] + 1:
                column[w.dst] = column[w.src] + 1
                changed = True
        if not changed:
            break
    last = max(column.values(), default=0)
    for b in blocks.values():
        if b.kind == "outport":
            column[b.id] = last + 1 if any(c == last and blocks[k].kind != "outport"
                                           for k, c in column.items()) else last
    for b in blocks.values():                       # a delay goes just before what it feeds first
        if b.kind == "delay":
            after = [column[w.dst] for w in plane.wires if w.src == b.id]
            column[b.id] = max(0, min(after, default=1) - 1)
    columns = {}
    for b in sorted(blocks.values(), key=lambda b: (b.kind != "inport", b.kind == "delay", b.id)):
        columns.setdefault(column[b.id], []).append(b)
    feeds = {b: [w.src for w in plane.wires if w.dst == b] for b in blocks}
    uses = {b: [w.dst for w in plane.wires if w.src == b] for b in blocks}
    gap, y = 70, {}
    for c in sorted(columns):
        for i, b in enumerate(columns[c]):
            y[b.id] = i * gap
    for _ in range(4):
        for c in sorted(columns):                   # follow what feeds each block
            place(columns[c], y, feeds, gap, column, c, lambda k, c: column[k] < c)
        for c in sorted(columns, reverse=True):     # and what each block feeds
            place(columns[c], y, uses, gap, column, c, lambda k, c: column[k] > c)
    for c in sorted(columns):
        place(columns[c], y, feeds, gap, column, c, lambda k, c: column[k] < c)
    top = min(y.values(), default=0)
    for b in blocks.values():
        b.x, b.y = 60 + column[b.id] * 170, 60 + y[b.id] - top


def place(col, y, links, gap, column, c, wanted):
    """Move a column's blocks toward the average height of their links, keeping them apart."""
    def target(b):
        ys = [y[k] for k in links[b.id] if k in y and wanted(k, c)]
        return sum(ys) / len(ys) if ys else y[b.id]
    order = sorted(col, key=lambda b: (target(b), y[b.id]))
    at = None
    for b in order:
        t = target(b)
        y[b.id] = t if at is None else max(t, at + gap)
        at = y[b.id]
    col[:] = order
