#!/usr/bin/env python3
"""Turn a Python function into an ASMD chart: control as states, data as register transfers.

Command line:  python py2asm.py algorithm.py [-f function] [-o chart.asm.json]

The function is read, never run. Its variables become registers. Statements share a clock cycle until
one needs a value written in that same cycle; then a new state starts. Every loop starts a state too.
Python integers never overflow, so each expression is written with enough bits to be exact, and only
storing it in a variable cuts it to that variable's size.
"""
import argparse
import ast
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from asm_model import DECISION, KEYWORDS, OUTPUT, STATE, Chart, Signal
from layout import arrange


class PythonError(ValueError):
    """The function uses something that cannot be drawn; the message says what and where."""


def fail(node, message):
    raise PythonError(f"line {node.lineno}: {message}" if hasattr(node, "lineno") else message)


# ------------------------------------------------------------------ types and expressions
@dataclass(frozen=True)
class Type:
    width: int
    signed: bool = False
    size: int | None = None             # number of elements, for an array

    @property
    def lo(self):
        return -(1 << (self.width - 1)) if self.signed else 0

    @property
    def hi(self):
        return (1 << (self.width - self.signed)) - 1

    def __str__(self):
        return ("s" if self.signed else "u") + str(self.width) + (f"[{self.size}]" if self.size else "")


INT, BOOL = Type(32, True), Type(1)


def bits_for(lo, hi, signed):
    if signed:
        return max((-lo - 1).bit_length() if lo < 0 else 0, hi.bit_length() if hi > 0 else 0) + 1
    return max(1, hi.bit_length())


def type_for(lo, hi):
    return Type(bits_for(lo, hi, lo < 0), lo < 0)


@dataclass
class Expr:
    """A value with its exact range. Leaves hold SystemVerilog text; other kinds hold operands."""
    kind: str                           # const leaf bool add sub mul neg inv and or xor shl shr div sel
    args: tuple
    lo: int
    hi: int
    reads: frozenset = frozenset()

    @property
    def operands(self):
        """The parts that share this expression's width and sign in SystemVerilog."""
        if self.kind in ("const", "leaf", "bool"):
            return ()
        if self.kind in ("shl", "shr"):
            return self.args[:1]
        return self.args[1:] if self.kind == "sel" else self.args


def const(v):
    return Expr("const", (int(v),), int(v), int(v))


def truth(text, reads):
    return Expr("bool", (text,), 0, 1, reads)


def leaf(text, t, reads):
    return Expr("leaf", (text, t), t.lo, t.hi, frozenset(reads))


def bracket(text):
    if re.fullmatch(r"[\w.$']+|[\w.]+\[[^\[\]]*\]", text):
        return text
    if text[0] in "({" and text[-1] in ")}":
        depth = 0
        for i, c in enumerate(text):
            depth += (c in "({[") - (c in ")}]")
            if depth == 0:
                if i == len(text) - 1:
                    return text
                break
    return f"({text})"


def bare(text):
    """Without parentheses around the whole text."""
    if text[:1] == "(" and bracket(text) == text:
        return text[1:-1]
    return text


class Region:
    """One or more expressions that SystemVerilog evaluates at a common width and sign.

    Sums and products may wrap as long as the low bits asked for are right. A value that is compared,
    divided, shifted right or used as an index has to be exact, so the region must be wide enough.
    """

    def __init__(self, wanted):
        self.leaves, self.exact = [], []
        for e, exact in wanted:
            self.look(e, exact)
        self.signed = any(e.lo < 0 for e in self.exact) or any(
            e.lo < 0 if e.kind == "const" else e.kind == "leaf" and e.args[1].signed for e in self.leaves)
        self.width = max((bits_for(e.lo, e.hi, self.signed) for e in self.exact), default=0)
        natural = max((self.leaf_width(e) for e in self.leaves), default=0)
        self.widen = self.width if self.width > natural else 0

    def look(self, e, exact):
        if exact:
            self.exact.append(e)
        if not e.operands:
            self.leaves.append(e)
        for i, a in enumerate(e.operands):
            self.look(a, e.kind in ("shr", "div", "mod"))

    def leaf_width(self, e):
        if e.kind == "const":
            return max(32, bits_for(e.lo, e.hi, self.signed))
        width, signed = (1, False) if e.kind == "bool" else (e.args[1].width, e.args[1].signed)
        return width + (self.signed and not signed)

    def leaf_text(self, e):
        if e.kind == "const":
            v, width = e.args[0], bits_for(e.lo, e.hi, self.signed)
            if width <= 31 or self.signed and width <= 32 and v != -(1 << 31):
                text = str(v) if v >= 0 else f"-{-v}"
            else:
                text = f"{'-' if v < 0 else ''}{width + (v < 0)}'{'s' if self.signed else ''}d{abs(v)}"
            text = text if v >= 0 else f"({text})"
        else:
            text = e.args[0]
            if self.signed and (e.kind == "bool" or not e.args[1].signed):
                text = f"$signed({{1'b0, {text}}})"
        if self.widen:
            text, self.widen = f"{self.widen}'({bare(text)})", 0
        return text

    def text(self, e):
        if not e.operands:
            t = self.leaf_text(e)
            return f"({t})" if e.kind == "bool" and re.search(r"\s", t) and t[0] != "$" else t
        a = [self.text(x) for x in e.operands]
        k = e.kind
        if k in ("add", "sub"):
            right = a[1] if e.args[1].kind in ("const", "leaf", "mul") else bracket(a[1])
            left = a[0] if e.args[0].kind in ("const", "leaf", "add", "sub", "mul") else bracket(a[0])
            return f"{left} {'+' if k == 'add' else '-'} {right}"
        if k in ("mul", "div", "mod", "and", "or", "xor"):
            op = {"mul": "*", "div": "/", "mod": "%", "and": "&", "or": "|", "xor": "^"}[k]
            return f"{bracket(a[0])} {op} {bracket(a[1])}"
        if k in ("neg", "inv"):
            return f"{'-' if k == 'neg' else '~'}{bracket(a[0])}"
        if k in ("shl", "shr"):
            op = "<<" if k == "shl" else ">>>" if self.signed else ">>"
            return f"{bracket(a[0])} {op} {bracket(exact_text(e.args[1]))}"
        return f"({bracket(e.args[0])} ? {bracket(a[0])} : {bracket(a[1])})"


def exact_text(e):
    return bare(Region([(e, True)]).text(e))


def stored_text(e):
    """For the right side of an assignment, which sets the width itself."""
    if e.kind == "bool":
        return bare(e.args[0])
    return bare(Region([(e, False)]).text(e))


def compare(op, a, b):
    region = Region([(a, True), (b, True)])
    left = region.text(a)
    right = region.text(b)
    return f"{left if a.kind in ('leaf', 'const') else bracket(left)} {op} " \
           f"{right if b.kind in ('leaf', 'const') else bracket(right)}"


def condition(e):
    if e.kind == "bool":
        return bare(e.args[0])
    if e.kind == "leaf" and e.args[1].width == 1 and not e.args[1].signed:
        return e.args[0]
    return compare("!=", e, const(0))


def combine(kind, a, b=None):
    """Arithmetic on ranges; constants are worked out here."""
    reads = a.reads | (b.reads if b else frozenset())
    if kind == "neg":
        lo, hi = -a.hi, -a.lo
    elif kind == "inv":
        lo, hi = ~a.hi, ~a.lo
    elif kind == "add":
        lo, hi = a.lo + b.lo, a.hi + b.hi
    elif kind == "sub":
        lo, hi = a.lo - b.hi, a.hi - b.lo
    elif kind == "mul":
        ends = [x * y for x in (a.lo, a.hi) for y in (b.lo, b.hi)]
        lo, hi = min(ends), max(ends)
    elif kind == "shl":
        ends = [x << min(max(y, 0), 64) for x in (a.lo, a.hi) for y in (b.lo, b.hi)]
        lo, hi = min(ends), max(ends)
    elif kind == "shr":
        ends = [x >> max(y, 0) for x in (a.lo, a.hi) for y in (b.lo, b.hi)]
        lo, hi = min(ends), max(ends)
    elif kind == "div":
        lo, hi = 0, a.hi // max(b.lo, 1)
    elif kind == "mod":
        lo, hi = 0, max(min(a.hi, b.hi - 1), 0)
    elif kind == "and" and (a.lo >= 0 or b.lo >= 0):
        lo, hi = 0, min(x.hi for x in (a, b) if x.lo >= 0)
    else:
        signed = a.lo < 0 or b.lo < 0
        t = Type(max(bits_for(x.lo, x.hi, signed) for x in (a, b)), signed)
        lo, hi = t.lo, t.hi
    if a.kind == "const" and (b is None or b.kind == "const"):
        x, y = a.args[0], b.args[0] if b else 0
        if kind in ("shl", "shr") and y < 0:
            raise PythonError("negative shift")
        return const({"neg": lambda: -x, "inv": lambda: ~x, "add": lambda: x + y, "sub": lambda: x - y,
                      "mul": lambda: x * y, "shl": lambda: x << y, "shr": lambda: x >> y,
                      "div": lambda: x // y, "mod": lambda: x % y, "and": lambda: x & y,
                      "or": lambda: x | y, "xor": lambda: x ^ y}[kind]())
    return Expr(kind, (a,) if b is None else (a, b), lo, hi, reads)


def select(cond, a, b):
    """a if cond else b"""
    if cond.kind == "const":
        return a if cond.args[0] else b
    return Expr("sel", (condition(cond), a, b), min(a.lo, b.lo), max(a.hi, b.hi),
                cond.reads | a.reads | b.reads)


def parse_type(node):
    """A Type from an annotation such as u8, "s16[8]", int or bool; None if it is something else."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        try:
            return parse_type(ast.parse(node.value.strip(), mode="eval").body)
        except SyntaxError:
            return None
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) \
            and isinstance(node.slice.value, int) and node.slice.value > 0:
        base = parse_type(node.value)
        return Type(base.width, base.signed, node.slice.value) if base and not base.size else None
    if isinstance(node, ast.Name):
        if node.id == "int":
            return INT
        if node.id == "bool":
            return BOOL
        m = re.fullmatch(r"(u|s|i|uint|int|U|S|I)(\d+)", node.id)
        if m and 0 < int(m[2]) <= 1024:
            return Type(int(m[2]), m[1][0] not in "uU")
    return None


# ------------------------------------------------------------------ constants in the file
def constant_value(node, known):
    """Value of a constant expression or a list of them, or None."""
    if isinstance(node, ast.Constant):
        return int(node.value) if isinstance(node.value, (bool, int)) else None
    if isinstance(node, ast.Name):
        v = known.get(node.id)
        return v
    if isinstance(node, (ast.List, ast.Tuple)):
        items = [constant_value(e, known) for e in node.elts]
        return items if items and all(isinstance(i, int) for i in items) else None
    if isinstance(node, ast.UnaryOp) and type(node.op) in UNARY:
        v = constant_value(node.operand, known)
        return combine(UNARY[type(node.op)], const(v)).args[0] if isinstance(v, int) else None
    if isinstance(node, ast.BinOp):
        a, b = constant_value(node.left, known), constant_value(node.right, known)
        if isinstance(a, list) and isinstance(b, int) and isinstance(node.op, ast.Mult):
            return a * b
        if not isinstance(a, int) or not isinstance(b, int):
            return None
        if isinstance(node.op, ast.Pow):
            return a ** b if 0 <= b <= 1024 else None
        if type(node.op) in BINARY and not (b == 0 and isinstance(node.op, (ast.FloorDiv, ast.Mod))):
            return combine(BINARY[type(node.op)], const(a), const(b)).args[0]
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "len" \
            and len(node.args) == 1:
        v = constant_value(node.args[0], known)
        return len(v) if isinstance(v, list) else None
    return None


UNARY = {ast.USub: "neg", ast.Invert: "inv"}
BINARY = {ast.Add: "add", ast.Sub: "sub", ast.Mult: "mul", ast.LShift: "shl", ast.RShift: "shr",
          ast.BitAnd: "and", ast.BitOr: "or", ast.BitXor: "xor", ast.FloorDiv: "div", ast.Mod: "mod"}
COMPARE = {ast.Eq: "==", ast.NotEq: "!=", ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">="}


@dataclass
class Loop:
    header: int                         # the state each pass starts in
    step: bool                          # a for loop: continue goes to the step, not to the header
    breaks: list = field(default_factory=list)
    nexts: list = field(default_factory=list)
    written: set = field(default_factory=set)      # by the ways to continue
    out: set = field(default_factory=set)          # by the ways to break


class Converter:
    def __init__(self, tree, name):
        self.constants, self.tables, self.functions = {}, {}, {}
        for s in tree.body:
            if isinstance(s, ast.FunctionDef):
                self.functions[s.name] = s
            target = s.targets[0] if isinstance(s, ast.Assign) and len(s.targets) == 1 else \
                s.target if isinstance(s, ast.AnnAssign) and s.value else None
            if isinstance(target, ast.Name):
                v = constant_value(s.value, self.constants)
                if v is not None:
                    self.constants[target.id] = v
                    if isinstance(v, list):
                        t = parse_type(s.annotation) if isinstance(s, ast.AnnAssign) else None
                        fit = type_for(min(v), max(v))
                        t = Type(t.width, t.signed, len(v)) if t else Type(fit.width, fit.signed, len(v))
                        if min(v) < t.lo or max(v) > t.hi:
                            fail(s, f"a value in {target.id} does not fit {t}")
                        self.tables[target.id] = t
        self.f = self.functions[name]
        self.notes, self.types, self.renamed = [], {}, {}
        self.chart = Chart(module=self.safe_module(name))
        self.used = {"start", "ready", "done", "result", "clk", "rst_n", "state", "state_next", "state_t",
                     self.chart.module}
        self.loops, self.ends, self.written, self.done = [], [], set(), None
        self.counts, self.result_types, self.used_tables = {}, None, set()
        self.env = [{}]

    @staticmethod
    def safe_module(name):
        return name + "_" if name in KEYWORDS else name

    def fresh(self, name):
        name = re.sub(r"\W", "_", name)
        while name in self.used or name in KEYWORDS or name.startswith("state_path"):
            name += "_"
        self.used.add(name)
        return name

    # ---- what each variable is
    def find_types(self):
        f, args = self.f, self.f.args
        if args.vararg or args.kwarg or args.kwonlyargs or args.defaults or args.posonlyargs:
            fail(f, "use plain parameters, without defaults, * or **")
        guessed = []
        for a in args.args:
            t = parse_type(a.annotation) if a.annotation else None
            if a.annotation and t is None:
                fail(a, f"the type of {a.arg} should be like \"u8\", \"s16\", \"u8[16]\", int or bool")
            if t is None:
                guessed.append(a.arg)
            self.types[a.arg] = t or INT
        self.params = [a.arg for a in args.args]
        self.assigned = {}              # name -> statements that assign it
        self.loop_vars = {}
        for s in ast.walk(f):
            if isinstance(s, (ast.Global, ast.Nonlocal, ast.FunctionDef, ast.ClassDef, ast.Lambda)) \
                    and s is not f:
                fail(s, "functions, classes and globals inside the function cannot be drawn")
            if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name):
                t = parse_type(s.annotation)
                if t is None and not (isinstance(s.annotation, ast.Name) and s.annotation.id == "list"):
                    fail(s, f"the type of {s.target.id} should be like u8, s16, \"u8[16]\", int or bool")
                if t and self.types.get(s.target.id, t) != t:
                    fail(s, f"{s.target.id} has two different types")
                if t:
                    self.types[s.target.id] = t
            targets = s.targets if isinstance(s, ast.Assign) else \
                [s.target] if isinstance(s, (ast.AugAssign, ast.AnnAssign, ast.For)) else []
            for t in targets:
                for n in t.elts if isinstance(t, (ast.Tuple, ast.List)) else [t]:
                    base = n.value if isinstance(n, ast.Subscript) else n
                    if not isinstance(base, ast.Name):
                        fail(s, f"cannot assign to '{ast.unparse(n)}'")
                    group = self.loop_vars if isinstance(s, ast.For) else self.assigned
                    group.setdefault(base.id, []).append(s)
        for name in self.loop_vars:
            if name in self.assigned or name in self.params:
                fail(self.loop_vars[name][0], f"{name} is a loop variable and is also assigned "
                     "elsewhere; use two names")
            self.check_loop_variable(name)
        # in the order of the text, so that a copy of a variable can take its type
        statements = sorted((s for group in self.assigned.values() for s in group),
                            key=lambda s: (s.lineno, s.col_offset))
        for s in statements:
            pairs = []
            if isinstance(s, (ast.Assign, ast.AnnAssign)) and s.value is not None:
                for t in s.targets if isinstance(s, ast.Assign) else [s.target]:
                    if isinstance(t, (ast.Tuple, ast.List)) and isinstance(s.value, (ast.Tuple, ast.List)):
                        pairs += zip(t.elts, s.value.elts)
                    else:
                        pairs.append((t, s.value))
            for t, v in pairs:
                if isinstance(t, ast.Name) and t.id not in self.types:
                    self.types[t.id], sure = self.guess(v)
                    if not sure:
                        guessed.append(t.id)
                elif isinstance(t, ast.Name) and not self.types[t.id].size:
                    size = self.list_size(v)
                    if size:
                        have = self.types[t.id]
                        self.types[t.id] = Type(have.width, have.signed, size)
        for name in self.assigned:
            self.types.setdefault(name, INT)
        for _ in range(3):              # a bound may use the variable of an outer loop
            for name, loops in self.loop_vars.items():
                lo, hi = 0, 0
                for s in loops:
                    start, stop, step = self.bounds(s, types_only=True)
                    lo = min(lo, start.lo, stop.lo + step if step < 0 else start.lo)
                    hi = max(hi, start.hi, stop.hi + step - 1 if step > 0 else start.hi)
                self.types[name] = type_for(lo, hi)
        if guessed:
            self.notes.append(f"No size was given for {', '.join(dict.fromkeys(guessed))}, so "
                              f"{'they are' if len(set(guessed)) > 1 else 'it is'} 32 bits and signed. "
                              "Add one to save hardware, for example  x: \"u8\"")

    def check_loop_variable(self, name):
        inside = {id(n) for s in self.loop_vars[name] for part in s.body for n in ast.walk(part)}
        for n in ast.walk(self.f):
            if isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Load) \
                    and id(n) not in inside:
                fail(n, f"{name} is used outside its loop; copy it to another variable first")

    def list_size(self, v):
        """Number of elements if this makes a list."""
        if isinstance(v, (ast.List, ast.Tuple)) and isinstance(v, ast.List):
            return len(v.elts)
        if isinstance(v, ast.BinOp) and isinstance(v.op, ast.Mult) and isinstance(v.left, ast.List) \
                and len(v.left.elts) == 1:
            n = constant_value(v.right, self.known())
            if not isinstance(n, int) or n < 1:
                fail(v, "the size of a list has to be a constant")
            return n
        if isinstance(v, ast.Call) and isinstance(v.func, ast.Name) and v.func.id == "list" \
                and len(v.args) == 1 and isinstance(v.args[0], ast.Name):
            t = self.types.get(v.args[0].id) or self.tables.get(v.args[0].id)
            return t.size if t else None
        return None

    def known(self):
        sizes = {n: [0] * t.size for n, t in self.types.items() if t.size}
        return {**self.constants, **{n: None for n in self.assigned}, **sizes}

    def guess(self, v):
        """(type of a variable first given this value, is it certain)"""
        size = self.list_size(v)
        if size:
            if isinstance(v, ast.Call):
                return self.types.get(v.args[0].id) or self.tables[v.args[0].id], True
            return Type(32, True, size), False
        if isinstance(v, ast.Name) and v.id in self.types:
            return self.types[v.id], True
        if isinstance(v, ast.Subscript) and isinstance(v.value, ast.Name):
            t = self.types.get(v.value.id) or self.tables.get(v.value.id)
            if t:
                return Type(t.width, t.signed), True
        if isinstance(v, (ast.Compare,)) or isinstance(v, ast.Constant) and isinstance(v.value, bool) \
                or isinstance(v, ast.UnaryOp) and isinstance(v.op, ast.Not):
            return BOOL, True
        return INT, False

    # ---- expressions
    def signal(self, name):
        if name not in self.renamed:
            self.renamed[name] = self.fresh(name)
        return self.renamed[name]

    def expr(self, n):
        if isinstance(n, ast.Constant):
            if isinstance(n.value, (bool, int)):
                return const(n.value)
            fail(n, f"'{ast.unparse(n)}' is not a whole number; scale it to fixed point first")
        if isinstance(n, ast.Name):
            if n.id in self.env[-1]:
                return self.env[-1][n.id]
            if len(self.env) == 1 and n.id in self.types:
                if self.types[n.id].size:
                    fail(n, f"{n.id} is a list; use one element at a time, such as {n.id}[i]")
                return leaf(self.signal(n.id), self.types[n.id], {n.id})
            if isinstance(self.constants.get(n.id), int):
                return const(self.constants[n.id])
            fail(n, f"{n.id} is not a parameter, variable or constant")
        if isinstance(n, ast.UnaryOp):
            if isinstance(n.op, ast.Not):
                e = self.expr(n.operand)
                return const(not e.args[0]) if e.kind == "const" else \
                    truth(f"!{bracket(condition(e))}", e.reads)
            if isinstance(n.op, ast.UAdd):
                return self.expr(n.operand)
            return combine(UNARY[type(n.op)], self.expr(n.operand))
        if isinstance(n, ast.BinOp):
            return self.binary(n)
        if isinstance(n, ast.BoolOp):
            parts = [self.expr(v) for v in n.values]
            if len(self.env) == 1 and not self.boolean and any(p.hi > 1 or p.lo < 0 for p in parts):
                fail(n, "'and' and 'or' on numbers work only in conditions")
            op = " && " if isinstance(n.op, ast.And) else " || "
            return truth(op.join(self.grouped(condition(p)) for p in parts),
                         frozenset().union(*(p.reads for p in parts)))
        if isinstance(n, ast.Compare):
            return self.comparison(n)
        if isinstance(n, ast.IfExp):
            return select(self.test(n.test), self.expr(n.body), self.expr(n.orelse))
        if isinstance(n, ast.Subscript):
            return self.element(n)
        if isinstance(n, ast.Call):
            return self.call(n)
        fail(n, f"'{ast.unparse(n)}' cannot be turned into hardware")

    boolean = False

    def test(self, n):
        """An expression used as a condition."""
        before, self.boolean = self.boolean, True
        e = self.expr(n)
        self.boolean = before
        return e

    @staticmethod
    def grouped(text):
        return text if re.fullmatch(r"!?[\w.\[\]]+", text) else f"({text})"

    def binary(self, n):
        if isinstance(n.op, ast.Div):
            fail(n, "'/' gives a fraction; use // for whole numbers")
        a, b = self.expr(n.left), self.expr(n.right)
        if isinstance(n.op, ast.Pow):
            if b.kind != "const" or not 0 <= b.args[0] <= 8:
                if a.kind == "const" and a.args[0] == 2:
                    return combine("shl", const(1), b)
                fail(n, "a power needs a small constant exponent")
            out = const(1) if b.args[0] == 0 else a
            for _ in range(b.args[0] - 1):
                out = combine("mul", out, a)
            return out
        kind = BINARY.get(type(n.op))
        if kind is None:
            fail(n, f"'{ast.unparse(n)}' cannot be turned into hardware")
        if kind in ("div", "mod"):
            if b.kind == "const" and b.args[0] == 0:
                fail(n, "division by zero")
            if b.kind == "const" and b.args[0] > 0 and b.args[0] & (b.args[0] - 1) == 0:
                return combine("shr", a, const(b.args[0].bit_length() - 1)) if kind == "div" \
                    else combine("and", a, const(b.args[0] - 1))
            if a.lo < 0 or b.lo < 0:
                fail(n, "// and % need values that cannot be negative, unless dividing by a constant "
                     "power of two")
            if a.kind != "const":
                self.note_once("The chart contains a divider ('/' or '%'), which is large and slow when "
                               "done in one clock cycle.")
        return combine(kind, a, b)

    def note_once(self, text):
        if text not in self.notes:
            self.notes.append(text)

    def comparison(self, n):
        parts, left = [], self.expr(n.left)
        reads = left.reads
        for op, right in zip(n.ops, n.comparators):
            if isinstance(op, (ast.In, ast.NotIn)):
                if not isinstance(right, (ast.Tuple, ast.List, ast.Set)) or len(n.ops) > 1:
                    fail(n, "'in' needs values written out, such as  x in (1, 2)")
                tests = []
                for v in right.elts:
                    e = self.expr(v)
                    reads |= e.reads
                    tests.append(self.grouped(compare("==", left, e)))
                text = " || ".join(tests)
                return truth(text if isinstance(op, ast.In) else f"!({text})", reads)
            e = self.expr(right)
            if type(op) not in COMPARE:
                fail(n, "use == and != to compare numbers")
            reads |= e.reads
            parts.append((COMPARE[type(op)], left, e))
            left = e
        if all(a.kind == b.kind == "const" for _, a, b in parts):
            return const(all({"==": a.lo == b.lo, "!=": a.lo != b.lo, "<": a.lo < b.lo, "<=": a.lo <= b.lo,
                              ">": a.lo > b.lo, ">=": a.lo >= b.lo}[op] for op, a, b in parts))
        texts = [compare(op, a, b) for op, a, b in parts]
        return truth(" && ".join(map(self.grouped, texts)) if len(texts) > 1 else texts[0], reads)

    def array(self, n):
        """(name, type) of the list in x[i]."""
        if isinstance(n, ast.Name) and n.id in self.types and self.types[n.id].size:
            return n.id, self.types[n.id]
        if isinstance(n, ast.Name) and n.id in self.tables and n.id not in self.types:
            self.used_tables.add(n.id)
            return n.id, self.tables[n.id]
        fail(n, f"'{ast.unparse(n)}' is not a list with a known size")

    def element(self, n):
        name, t = self.array(n.value)
        if isinstance(n.slice, ast.Slice):
            fail(n, "slices cannot be drawn; use a loop")
        i = self.expr(n.slice)
        if i.kind == "const":
            at = i.args[0] + (t.size if i.args[0] < 0 else 0)
            if not 0 <= at < t.size:
                fail(n, f"'{ast.unparse(n)}' is outside the list, which has {t.size} elements")
            if name in self.tables and name not in self.types:
                return const(self.constants[name][at])
            i = const(at)
        return leaf(f"{self.signal(name)}[{exact_text(i)}]", Type(t.width, t.signed), i.reads | {name})

    def call(self, n):
        name = n.func.id if isinstance(n.func, ast.Name) else None
        if name is None or n.keywords or any(isinstance(a, ast.Starred) for a in n.args):
            fail(n, f"'{ast.unparse(n)}' cannot be turned into hardware")
        if name == "len" and len(n.args) == 1:
            return const(self.array(n.args[0])[1].size)
        if name in ("int", "bool") and len(n.args) == 1:
            e = self.test(n.args[0]) if name == "bool" else self.expr(n.args[0])
            return e if name == "int" or e.kind == "const" and e.args[0] in (0, 1) \
                else truth(condition(e), e.reads)
        if name == "abs" and len(n.args) == 1:
            e = self.expr(n.args[0])
            return e if e.lo >= 0 else self.ranged(
                select(truth(compare("<", e, const(0)), e.reads), combine("neg", e), e),
                0, max(-e.lo, e.hi))
        if name in ("min", "max") and len(n.args) > 1:
            out = self.expr(n.args[0])
            for a in n.args[1:]:
                e = self.expr(a)
                if out.kind == e.kind == "const":
                    out = const((min if name == "min" else max)(out.args[0], e.args[0]))
                    continue
                pick = min if name == "min" else max
                best = select(truth(compare("<" if name == "min" else ">", out, e),
                                    out.reads | e.reads), out, e)
                out = self.ranged(best, pick(out.lo, e.lo), pick(out.hi, e.hi))
            return out
        g = self.functions.get(name)
        if g is not None:
            body = [s for s in g.body if not is_docstring(s)]
            if len(body) == 1 and isinstance(body[0], ast.Return) and body[0].value is not None \
                    and len(g.args.args) == len(n.args) and len(self.env) < 20:
                self.env.append({a.arg: self.expr(v) for a, v in zip(g.args.args, n.args)})
                e = self.expr(body[0].value)
                self.env.pop()
                return e
            fail(n, f"{name} can be used here only if it is a single return statement")
        fail(n, f"'{name}' is not available in hardware")

    @staticmethod
    def ranged(e, lo, hi):
        return Expr(e.kind, e.args, lo, hi, e.reads)

    # ---- building the chart
    def state(self, name):
        n = self.counts[name] = self.counts.get(name, 0) + 1
        label = self.fresh(name if n == 1 else f"{name}{n}")
        block = self.chart.add_block(STATE, name=label)
        self.join(block.id)
        self.ends, self.written = [(block.id, "out")], set()
        return block

    def join(self, to):
        for src, port in self.ends:
            self.chart.connect(src, port, to)
        self.ends = []

    def need(self, reads):
        """A register written in this cycle shows its new value only in the next one."""
        if self.written & reads:
            self.state("STEP")

    def act(self, lines, writes):
        if len(self.ends) == 1 and self.ends[0][1] == "out":
            block = self.chart.blocks[self.ends[0][0]]
        else:
            block = self.chart.add_block(OUTPUT)
            self.join(block.id)
            self.ends = [(block.id, "out")]
        block.actions = "\n".join([ln for ln in [block.actions] if ln] + lines)
        self.written |= writes

    def ask(self, e):
        block = self.chart.add_block(DECISION, cond=condition(e))
        self.join(block.id)
        self.ends = []
        return block.id

    def statements(self, body):
        for s in body:
            if not self.ends:
                return                  # nothing gets here, after a return or break
            if is_docstring(s) or isinstance(s, ast.Pass):
                continue
            method = getattr(self, "on_" + type(s).__name__.lower(), None)
            if method is None:
                fail(s, f"'{ast.unparse(s).splitlines()[0]}' cannot be drawn")
            method(s)

    def on_assert(self, s):
        self.note_once("assert statements were left out.")

    def on_annassign(self, s):
        if s.value is not None:
            self.store([(s.target, s.value)], s)

    def on_augassign(self, s):
        value = ast.copy_location(ast.BinOp(reading(s.target), s.op, s.value), s)
        self.store([(s.target, value)], s)

    def on_assign(self, s):
        if len(s.targets) > 1:
            fail(s, "assign one variable at a time")
        t = s.targets[0]
        if not isinstance(t, (ast.Tuple, ast.List)):
            return self.store([(t, s.value)], s)
        if not isinstance(s.value, (ast.Tuple, ast.List)) or len(t.elts) != len(s.value.elts):
            fail(s, "write one value for each variable on the left")
        before = set()
        for e in t.elts:
            if isinstance(e, ast.Subscript) and before & {n.id for n in ast.walk(e.slice)
                                                          if isinstance(n, ast.Name)}:
                fail(s, "the index on the left is changed by the same statement; split it up")
            before |= {e.id} if isinstance(e, ast.Name) else set()
        self.store(list(zip(t.elts, s.value.elts)), s)

    def store(self, pairs, s):
        """Register transfers that all happen at one clock edge."""
        lines, reads, writes = [], set(), set()
        for target, value in pairs:
            if isinstance(target, ast.Name) and self.types[target.id].size:
                more, used = self.fill(target.id, value, s)
                lines += more
                reads |= used
                writes.add(target.id)
                continue
            e = self.expr(value)
            if isinstance(target, ast.Name):
                t, text = self.types[target.id], self.signal(target.id)
                writes.add(target.id)
            else:
                name = target.value.id
                if name not in self.types:
                    fail(s, f"{name} is a constant and cannot be changed" if name in self.tables
                         else f"{name} is not a list with a known size")
                place = self.element(target)
                t, text = self.types[name], place.args[0]
                reads |= place.reads - {name}
                writes.add(name)
            if e.kind == "const" and not t.lo <= e.lo <= t.hi:
                fail(s, f"{e.args[0]} does not fit in {ast.unparse(target)}, which is "
                     f"{Type(t.width, t.signed)}")
            reads |= e.reads
            lines.append(f"{text} <= {stored_text(e)}")
        self.need(reads)
        self.act(lines, writes)

    def fill(self, name, value, s):
        """Give a whole list its values: (lines, names read)."""
        t, size = self.types[name], self.list_size(value)
        if size is None:
            hint = f"; use list({value.id}) to copy" if isinstance(value, ast.Name) else ""
            fail(s, f"{name} needs a list of known size, such as [0] * 8{hint}")
        if size != t.size:
            fail(s, f"{name} has {t.size} elements, but this has {size}")
        target = self.signal(name)
        head = f"for (int {self.index()} = 0; {self.index()} < {size}; {self.index()}++)"
        if isinstance(value, ast.Call):
            other, _ = self.array(value.args[0])
            return [f"{head} {target}[{self.index()}] <= {self.signal(other)}[{self.index()}]"], {other}
        if isinstance(value, ast.BinOp):
            e = self.expr(value.left.elts[0])
            return [f"{head} {target}[{self.index()}] <= {stored_text(e)}"], set(e.reads)
        values = [self.expr(v) for v in value.elts]
        for e in values:
            if e.kind == "const" and not t.lo <= e.lo <= t.hi:
                fail(s, f"{e.args[0]} does not fit in {name}")
        return [f"{target}[{i}] <= {stored_text(e)}" for i, e in enumerate(values)], \
            set().union(*(e.reads for e in values))

    def index(self):
        if not hasattr(self, "index_name"):
            self.index_name = next(c for c in "kmnpqrtuv" if c not in self.types and c not in self.used)
            self.used.add(self.index_name)
        return self.index_name

    def on_expr(self, s):
        fail(s, f"'{ast.unparse(s)}' has no effect in hardware")

    def on_if(self, s):
        e = self.test(s.test)
        if e.kind == "const":
            return self.statements(s.body if e.args[0] else s.orelse)
        self.need(e.reads)
        block, before = self.ask(e), set(self.written)
        self.ends = [(block, "true")]
        self.statements(s.body)
        ends, written = self.ends, self.written
        self.ends, self.written = [(block, "false")], before
        self.statements(s.orelse)
        # a branch that ended in return or break does not matter to what follows
        self.written = (written if ends else set()) | (self.written if self.ends else set())
        self.ends = ends + self.ends

    def header(self, name):
        """The state a loop comes back to; an empty one just made will do."""
        if len(self.ends) == 1:
            block = self.chart.blocks[self.ends[0][0]]
            if block.kind == STATE and not block.actions:
                return block
        return self.state(name)

    def on_while(self, s):
        if s.orelse:
            fail(s, "'else' on a loop cannot be drawn")
        e = self.test(s.test)
        if e.kind == "const" and not e.args[0]:
            return
        loop = Loop(self.header("LOOP").id, False)
        self.run(loop, e, s.body)

    def run(self, loop, e, body, step=None):
        """Test, body, step and back; leaves the ways out as the ends."""
        after = []
        if e.kind != "const":
            block = self.ask(e)
            after, self.ends = [(block, "false")], [(block, "true")]
        left = set(self.written)
        self.loops.append(loop)
        self.statements(body)
        self.loops.pop()
        if step:
            self.ends += loop.nexts
            self.written |= loop.written
            if self.ends:
                step()
        self.join(loop.header)
        self.ends, self.written = after + loop.breaks, left | loop.out if loop.breaks else left

    def on_break(self, s):
        loop = self.loops[-1]
        loop.breaks += self.ends
        loop.out |= self.written
        self.ends = []

    def on_continue(self, s):
        loop = self.loops[-1]
        if loop.step:
            loop.nexts += self.ends
            loop.written |= self.written
            self.ends = []
        else:
            self.join(loop.header)

    def bounds(self, s, types_only=False):
        call = s.iter
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "range"
                and 1 <= len(call.args) <= 3 and isinstance(s.target, ast.Name)):
            fail(s, "loops have to be  for i in range(...)")
        if types_only:
            for a in ast.walk(call):
                if isinstance(a, ast.Name) and a.id in self.loop_vars:
                    self.types.setdefault(a.id, Type(1))
        parts = [self.expr(a) for a in call.args]
        start, stop = (const(0), parts[0]) if len(parts) == 1 else parts[:2]
        step = parts[2] if len(parts) == 3 else const(1)
        if step.kind != "const" or not step.args[0]:
            fail(s, "the step of a range has to be a constant other than 0")
        return start, stop, step.args[0]

    def on_for(self, s):
        if s.orelse:
            fail(s, "'else' on a loop cannot be drawn")
        start, stop, step = self.bounds(s)
        changed = {n.id for part in s.body for n in ast.walk(part)
                   if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
        changed |= {n.value.id for part in s.body for n in ast.walk(part) if isinstance(n, ast.Subscript)
                    and isinstance(n.ctx, ast.Store) and isinstance(n.value, ast.Name)}
        if changed & stop.reads:
            fail(s, f"{', '.join(sorted(changed & stop.reads))} sets the end of this range and changes "
                 "inside the loop; copy it first or use while")
        if s.target.id in changed:
            fail(s, f"{s.target.id} is also the variable of a loop inside this one")
        var, t = self.signal(s.target.id), self.types[s.target.id]
        self.need(start.reads)
        self.act([f"{var} <= {stored_text(start)}"], {s.target.id})
        loop = Loop(self.header("LOOP").id, True)
        i = leaf(var, t, {s.target.id})

        def advance():
            self.need({s.target.id})
            self.act([f"{var} <= {stored_text(combine('add' if step > 0 else 'sub', i, const(abs(step))))}"],
                     {s.target.id})
        self.run(loop, truth(compare("<" if step > 0 else ">", i, stop), stop.reads | i.reads),
                 s.body, advance)

    def on_return(self, s):
        values = [] if s.value is None or isinstance(s.value, ast.Constant) and s.value.value is None \
            else s.value.elts if isinstance(s.value, ast.Tuple) else [s.value]
        self.declare_results(s, values)
        lines, reads = [], set()
        for (name, t), v in zip(self.results, values):
            if t.size:
                if not isinstance(v, ast.Name) or self.array(v)[1].size != t.size:
                    fail(s, f"this should return a list of {t.size} elements")
                k = self.index()
                lines.append(f"for (int {k} = 0; {k} < {t.size}; {k}++) {name}[{k}] <= "
                             f"{self.signal(v.id)}[{k}]")
                reads.add(v.id)
                continue
            e = self.expr(v)
            if e.kind == "const" and not t.lo <= e.lo <= t.hi:
                fail(s, f"{e.args[0]} does not fit in the result, which is {t}")
            lines.append(f"{name} <= {stored_text(e)}")
            reads |= e.reads
        self.need(reads)
        if lines:
            self.act(lines, set())
        self.join(self.done)

    results = None

    def declare_results(self, s, values):
        if self.results is not None:
            if len(values) != len(self.results):
                fail(s, "every return needs the same number of values")
            return
        note = self.f.returns
        if isinstance(note, ast.Constant) and isinstance(note.value, str):
            try:
                note = ast.parse(note.value.strip(), mode="eval").body
            except SyntaxError:
                fail(s, "the return type should be like \"u8\" or \"u8, u8\"")
        if isinstance(note, ast.Subscript) and isinstance(note.value, ast.Name) and note.value.id == "tuple":
            note = note.slice
        notes = note.elts if isinstance(note, ast.Tuple) else [note] if note is not None else []
        if notes and len(notes) != len(values) and values:
            fail(s, f"the return type has {len(notes)} parts and this returns {len(values)}")
        self.results = []
        for i, v in enumerate(values):
            t = parse_type(notes[i]) if notes else None
            if notes and t is None:
                fail(s, "the return type should be like \"u8\", \"s16\", \"u8[16]\", int or bool")
            if t is None:
                t, sure = self.guess(v)
                if not sure:
                    self.note_once("No size was given for the result, so it is 32 bits and signed. Add one, "
                                   "for example  def f(x: \"u8\") -> \"u16\":")
            name = "result" if len(values) == 1 else self.fresh(f"result{i}")
            self.results.append((name, t))

    def convert(self):
        self.find_types()
        names = {n.id for n in ast.walk(self.f) if isinstance(n, ast.Name)}
        chart, ports, copies = self.chart, [], []
        for p in self.params:
            t = self.types[p]
            if t.size and p not in self.assigned:       # read straight from the port
                self.used.discard(p)
                ports.append((self.signal(p), t))
                self.notes.append(f"Keep the input {self.signal(p)} steady until done; it is not copied.")
                continue
            port = self.fresh(p + "_in")
            ports.append((port, t))
            if p not in names:
                continue
            if t.size:
                k = self.index()
                copies.append(f"for (int {k} = 0; {k} < {t.size}; {k}++) {self.signal(p)}[{k}] <= {port}[{k}]")
            else:
                copies.append(f"{self.signal(p)} <= {port}")
        idle = self.state("IDLE")
        idle.actions = "ready"
        done = chart.add_block(STATE, name=self.fresh("DONE"), actions="done")
        self.done = done.id
        chart.connect(done.id, "out", idle.id)
        block = self.ask(truth("start", frozenset()))
        chart.connect(block, "false", idle.id)
        self.ends = [(block, "true")]
        if copies:
            self.act(copies, set(self.params))
        self.statements(self.f.body)
        if self.ends:
            if self.results:
                self.notes.append("Some paths end without a return; there the result keeps its last value.")
            self.join(done.id)
        if not any(e.dst == done.id for e in chart.edges):
            self.notes.append("The function never returns, so done is never set.")

        def signal(name, t, direction="internal", **more):
            return Signal(name, direction, str(t.width), t.signed,
                          array=f"[{t.size}]" if t.size else "", **more)
        chart.signals = [Signal("start"), *(signal(n, t, "input") for n, t in ports),
                         Signal("ready", "output"), Signal("done", "output"),
                         *(signal(n, t, "output") for n, t in self.results or [])]
        inputs = {n for n, _ in ports}
        chart.signals += [signal(new, self.types[old]) for old, new in self.renamed.items()
                          if old in self.types and new not in inputs]
        tables = []
        for name in sorted(self.used_tables & set(self.renamed)):
            t, new = self.tables[name], self.renamed[name]
            chart.signals.append(signal(new, t, external=True))
            tables += [f"assign {new}[{i}] = {'-' if v < 0 else ''}{t.width}'{'s' if t.signed else ''}d{abs(v)};"
                       for i, v in enumerate(self.constants[name])]
        chart.other_logic = "\n".join(tables)
        arrange(chart)
        return chart, self.notes


def is_docstring(s):
    return isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and isinstance(s.value.value, str)


def reading(target):
    """The same variable or element, as a value."""
    out = ast.parse(ast.unparse(target), mode="eval").body
    for n in ast.walk(out):
        ast.copy_location(n, target)
    return out


def read(text):
    try:
        tree = ast.parse(text)
    except SyntaxError as err:
        raise PythonError(f"line {err.lineno}: {err.msg}") from err
    names = [s.name for s in tree.body if isinstance(s, ast.FunctionDef) and not s.name.startswith("_")]
    if not names:
        if any(isinstance(s, ast.ClassDef) for s in tree.body):
            raise PythonError("This file has a class but no function. A model exported by asm2rtl cannot be "
                              "read back; open its chart instead.")
        raise PythonError("There is no function in this file")
    return tree, names


def function_names(text):
    """The functions worth converting: not those that only help another one. The last is likeliest."""
    tree, names = read(text)
    helpers = {c.func.id for f in tree.body if isinstance(f, ast.FunctionDef) for c in ast.walk(f)
               if isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id != f.name}
    return [n for n in names if n not in helpers] or names


def convert_text(text, function=None):
    """Return (chart, notes)."""
    tree, names = read(text)
    if function is not None and function not in names:
        raise PythonError(f"There is no function '{function}'; the file has {', '.join(names)}")
    return Converter(tree, function or names[-1]).convert()


def main():
    ap = argparse.ArgumentParser(prog="py2asm", description="Turn a Python function into an ASMD chart "
                                 "for asm2rtl. The file is read, not run.")
    ap.add_argument("file")
    ap.add_argument("-f", "--function", help="function to convert (default: the last one)")
    ap.add_argument("-o", "--output", help="chart to write (default: <function>.asm.json)")
    args = ap.parse_args()
    try:
        chart, notes = convert_text(Path(args.file).read_text(encoding="utf-8"), args.function)
        out = Path(args.output or Path(args.file).parent / f"{chart.module}.asm.json")
        if not args.output and out.exists():
            raise PythonError(f"{out} already exists; use -o to choose where to write")
        out.write_text(chart.to_json() + "\n", encoding="utf-8")
    except (OSError, PythonError) as err:
        sys.exit(f"error: {err}")
    print(f"{out}: {len(chart.states())} states, {len(chart.blocks)} blocks")
    for n in notes:
        print(f"note: {n}")


if __name__ == "__main__":
    main()
