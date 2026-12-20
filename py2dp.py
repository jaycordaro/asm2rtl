#!/usr/bin/env python3
"""Turn a Python class with a step() method into a data plane: one call of step() is one clock cycle.

    class Mac:
        acc: "s24" = 0                      # state: a Unit Delay with its type and initial value

        def step(self, x: "s16", c: "s8", clear: bool):
            total = 0 if clear else self.acc + x * c
            self.acc = total
            return total

Parameters become Inports, each operation a block, `self` attributes Unit Delays and the returned
values Outports. Values are exact as in Python, except that storing to `self` cuts a value to the
attribute's type and a return type, if given, cuts the result. wrap(x, "s16") and saturate(x, "s16")
become Convert blocks; min(max(x, lo), hi) becomes a Saturation block. The file is read, never run.
"""
import argparse
import ast
import sys
from pathlib import Path

import dataplane as dp
from asm_model import KEYWORDS, Chart, DataPlane
from py2asm import PythonError, constant_value, fail, is_docstring


def classes(tree):
    return [s for s in tree.body if isinstance(s, ast.ClassDef)
            and any(isinstance(f, ast.FunctionDef) and f.name == "step" for f in s.body)]


class Builder:
    def __init__(self, tree, cls, taken=()):
        self.plane, self.notes = DataPlane(), []
        self.constants = {}
        self.functions = {s.name: s for s in tree.body if isinstance(s, ast.FunctionDef)
                          and s.name not in ("wrap", "saturate")}
        for s in tree.body:
            target = s.targets[0] if isinstance(s, ast.Assign) and len(s.targets) == 1 else \
                s.target if isinstance(s, ast.AnnAssign) and s.value else None
            if isinstance(target, ast.Name):
                v = constant_value(s.value, self.constants)
                if isinstance(v, int):
                    self.constants[target.id] = v
        self.cls, self.taken = cls, set(taken)
        self.env, self.state, self.delays, self.numbers = {}, {}, {}, {}
        self.written, self.kinds, self.bools = {}, {}, set()
        self.args = [{}]

    def block(self, kind, name=None, **params):
        b = dp.new_block(self.plane, kind)
        if name:
            b.name = self.fresh(name)
        elif b.name in self.taken:
            b.name = self.fresh(b.name)
        b.params.update({k: v if isinstance(v, bool) else str(v) for k, v in params.items()})
        return b.id

    def fresh(self, name):
        used = {b.name for b in self.plane.blocks.values()} | self.taken
        text = name + "_" if name in KEYWORDS else name
        n = 1
        while text in used:
            n += 1
            text = f"{name}_{n}"
        return text

    def wire(self, src, dst, port=0):
        dp.connect(self.plane, src, dst, port)

    def named(self, bid, name, keep=()):
        """Give the block that computes a variable the variable's name, when it has none of its own."""
        b = self.plane.blocks[bid]
        if b.kind not in ("inport", "delay", "outport") and name not in keep \
                and b.name.rstrip("0123456789") in {dp.KINDS[b.kind][0].replace(" ", ""), "Delay",
                                                    "Compare", "Saturation", "Logic", "Shift", "Constant"}:
            if all(o.name != name for o in self.plane.blocks.values()) and name not in self.taken \
                    and name not in KEYWORDS:
                b.name = name

    def build(self):
        if any(not (isinstance(b, ast.Name) and b.id == "Registers") for b in self.cls.bases):
            fail(self.cls, "the class can only inherit from Registers (from hw)")
        step = next(f for f in self.cls.body if isinstance(f, ast.FunctionDef) and f.name == "step")
        for s in self.cls.body:
            if is_docstring(s) or s is step or isinstance(s, ast.Pass):
                continue
            if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name):
                t = self.type_text(s.annotation, s)
                v = constant_value(s.value, self.constants) if s.value is not None else 0
                if not isinstance(v, int):
                    fail(s, f"the initial value of {s.target.id} has to be a whole number")
                lo, hi = dp.parse_type(t).lo, dp.parse_type(t).hi
                if isinstance(v, int) and not lo <= v <= hi:
                    fail(s, f"{v} does not fit in {t}")
                self.kinds[s.target.id] = t
                bid = self.block("delay", s.target.id, type=t, initial=v)
                self.state[s.target.id] = self.delays[s.target.id] = bid
                continue
            if isinstance(s, ast.FunctionDef) and s.name == "__init__":
                fail(s, "give the state as class attributes with types, such as  acc: \"s24\" = 0")
            fail(s, "the class should have only typed attributes and step()")
        a = step.args
        if a.vararg or a.kwarg or a.kwonlyargs or a.defaults or not a.args or a.args[0].arg != "self":
            fail(step, "write it as  def step(self, x: \"s16\", ...)")
        guessed = []
        for arg in a.args[1:]:
            t = self.type_text(arg.annotation, arg) if arg.annotation else "s32"
            if not arg.annotation:
                guessed.append(arg.arg)
            if t == "u1":
                self.bools.add(arg.arg)
            self.env[arg.arg] = self.block("inport", None, type=t)
            self.plane.blocks[self.env[arg.arg]].name = arg.arg       # may be a signal of the chart
        if guessed:
            self.notes.append(f"No size was given for {', '.join(guessed)}, so 32 bits signed is used.")
        body = [s for s in step.body if not is_docstring(s)]
        returns = [s for s in ast.walk(step) if isinstance(s, ast.Return)]
        if len(returns) > 1 or returns and body[-1] is not returns[0]:
            fail(returns[-1], "step() can have one return, at the end; use  a if c else b  for choices")
        outs = []
        if returns and returns[0].value is not None:
            v = returns[0].value
            outs = v.elts if isinstance(v, ast.Tuple) else [v]
        keep = {o.id for o in outs if isinstance(o, ast.Name)}
        for s in body[:-1] if returns else body:
            self.statement(s, keep)
        for attr, bid in self.delays.items():
            self.wire(self.state[attr], bid)
        self.outputs(step, outs)
        dp.arrange(self.plane)
        return self.plane, self.notes

    def outputs(self, step, outs):
        if step.returns is not None:
            fail(step, "Python would not cut the result to a return type; to give an output a size, "
                 "return wrap(y, \"s16\") or saturate(y, \"s16\")")
        for i, v in enumerate(outs):
            src = self.expr(v)
            name = v.id if isinstance(v, ast.Name) else "y" if len(outs) == 1 else f"y{i}"
            o = self.block("outport")
            used = {b.name for b in self.plane.blocks.values() if b.id != o}
            self.plane.blocks[o].name = name if name not in used else self.fresh(f"{name}_out")
            self.wire(src, o)

    def type_text(self, node, where):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value.strip()
        elif isinstance(node, ast.Name):
            text = node.id
        else:
            fail(where, "a type should be like \"s16\", \"u8\", int or bool")
        try:
            t = dp.parse_type(text)
        except ValueError as err:
            fail(where, str(err))
        return str(t) if t != dp.BOOL else "u1"

    def statement(self, s, keep):
        if isinstance(s, ast.Pass):
            return
        if isinstance(s, ast.AugAssign):
            s = ast.copy_location(ast.Assign([s.target], ast.BinOp(load(s.target), s.op, s.value)), s)
        if isinstance(s, ast.AnnAssign) and s.value is not None:
            s = ast.copy_location(ast.Assign([s.target], s.value), s)
        if not isinstance(s, ast.Assign) or len(s.targets) != 1:
            word = "if" if isinstance(s, ast.If) else "loops" if isinstance(s, (ast.For, ast.While)) \
                else "this"
            fail(s, f"{word} cannot be drawn as a data plane; write each value as an expression "
                 "(a if c else b for a choice)")
        targets, values = s.targets[0], s.value
        pairs = list(zip(targets.elts, values.elts)) if isinstance(targets, ast.Tuple) \
            and isinstance(values, ast.Tuple) and len(targets.elts) == len(values.elts) \
            else [(targets, values)]
        done = [(t, self.expr(v)) for t, v in pairs]           # all right sides first
        for t, bid in done:
            if isinstance(t, ast.Name):
                self.env[t.id] = bid
                self.named(bid, t.id, keep)
            elif isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self":
                if t.attr not in self.delays:
                    fail(s, f"self.{t.attr} needs to be declared in the class, such as  {t.attr}: \"s16\" = 0")
                self.state[t.attr] = bid
                self.written[t.attr] = None             # read again, it is the stored (cut) value
            else:
                fail(s, f"cannot assign to '{ast.unparse(t)}'")

    def constant(self, v):
        if v not in self.numbers:
            self.numbers[v] = self.block("constant", None, value=v)
        return self.numbers[v]

    def number(self, n):
        v = constant_value(n, self.constants)
        return v if isinstance(v, int) else None

    def expr(self, n):
        v = self.number(n)
        if v is not None:
            return self.constant(v)
        if isinstance(n, ast.Name):
            if n.id in self.args[-1]:
                return self.args[-1][n.id]
            if n.id in self.env:
                return self.env[n.id]
            fail(n, f"{n.id} is not a parameter, variable or constant")
        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "self":
            if n.attr not in self.state:
                fail(n, f"self.{n.attr} needs to be declared in the class, such as  {n.attr}: \"s16\" = 0")
            if n.attr in self.written:
                if self.written[n.attr] is None:
                    self.written[n.attr] = self.join("convert", [self.state[n.attr]],
                                                     type=self.kinds[n.attr], overflow="wrap")
                return self.written[n.attr]
            return self.state[n.attr]
        if isinstance(n, ast.BinOp):
            return self.binary(n)
        if isinstance(n, ast.UnaryOp):
            if isinstance(n.op, ast.USub):
                return self.gain(self.expr(n.operand), -1)
            if isinstance(n.op, ast.UAdd):
                return self.expr(n.operand)
            if isinstance(n.op, ast.Not):
                return self.join("logic", [self.expr(n.operand)], op="NOT")
            fail(n, "~ cannot be drawn with these blocks")
        if isinstance(n, ast.Compare):
            if len(n.ops) != 1 or type(n.ops[0]) not in COMPARE:
                fail(n, "compare two values at a time, with == != < <= > >=")
            return self.join("compare", [self.expr(n.left), self.expr(n.comparators[0])],
                             op=COMPARE[type(n.ops[0])])
        if isinstance(n, ast.BoolOp):
            for v in n.values:
                if not self.condition(v):
                    fail(v, "and/or give a value here only for conditions: compare first, "
                         "such as  (a != 0) and (b > 1)")
            return self.join("logic", [self.expr(v) for v in n.values], inputs=len(n.values),
                             op="AND" if isinstance(n.op, ast.And) else "OR")
        if isinstance(n, ast.IfExp):
            return self.join("switch", [self.expr(n.body), self.expr(n.test), self.expr(n.orelse)])
        if isinstance(n, ast.Call):
            return self.call(n)
        fail(n, f"'{ast.unparse(n)}' cannot be drawn as a data plane")

    def condition(self, n):
        """Is it 0 or 1 in Python too, so that a Logical Operator gives the same value?"""
        return isinstance(n, (ast.Compare, ast.BoolOp)) or isinstance(n, ast.UnaryOp) \
            and isinstance(n.op, ast.Not) or isinstance(n, ast.Name) and n.id in self.bools \
            and n.id not in self.args[-1] and self.env.get(n.id) == self.inport(n.id) \
            or isinstance(n, ast.Constant) and n.value in (0, 1)

    def inport(self, name):
        return next((b.id for b in self.plane.blocks.values() if b.kind == "inport" and b.name == name), None)

    def join(self, kind, sources, **params):
        bid = self.block(kind, None, **params)
        for i, s in enumerate(sources):
            self.wire(s, bid, i)
        return bid

    def gain(self, src, g):
        return self.join("gain", [src], gain=g)

    def terms(self, n, sign):
        """Flatten a + b - c into [(+, a), (+, b), (-, c)]."""
        if isinstance(n, ast.BinOp) and isinstance(n.op, (ast.Add, ast.Sub)) and self.number(n) is None:
            flip = "-" if sign == "+" else "+"
            return self.terms(n.left, sign) + self.terms(n.right, sign if isinstance(n.op, ast.Add) else flip)
        return [(sign, n)]

    def binary(self, n):
        if isinstance(n.op, (ast.Add, ast.Sub)):
            parts = self.terms(n, "+")
            if len(parts) > 16:
                fail(n, "a sum can have up to 16 terms; split it up")
            return self.join("sum", [self.expr(t) for _, t in parts], signs="".join(s for s, _ in parts))
        if isinstance(n.op, ast.Mult):
            a, b = self.number(n.left), self.number(n.right)
            if a is not None or b is not None:
                return self.gain(self.expr(n.right if a is not None else n.left), a if a is not None else b)
            return self.join("product", [self.expr(n.left), self.expr(n.right)])
        if isinstance(n.op, (ast.LShift, ast.RShift, ast.FloorDiv)):
            k = self.number(n.right)
            if isinstance(n.op, ast.FloorDiv):
                if not k or k < 0 or k & (k - 1):
                    fail(n, "// works here only with a constant power of two; use >>")
                k = k.bit_length() - 1
            if k is None or k < 0:
                fail(n, "shift by a constant number of bits")
            left = isinstance(n.op, ast.LShift)
            return self.join("shift", [self.expr(n.left)], direction="left" if left else "right", bits=k)
        if isinstance(n.op, ast.Div):
            fail(n, "'/' gives a fraction; use >> to divide by a power of two")
        fail(n, f"'{ast.unparse(n)}' cannot be drawn with these blocks")

    def call(self, n):
        name = n.func.id if isinstance(n.func, ast.Name) else None
        args = n.args
        if name in ("wrap", "saturate") and len(args) == 2:
            t = self.type_text(args[1], n)
            return self.join("convert", [self.expr(args[0])], type=t,
                             overflow="wrap" if name == "wrap" else "saturate")
        if name in ("min", "max") and len(args) == 2:
            inner = args[0] if isinstance(args[0], ast.Call) else args[1]
            limit = args[1] if inner is args[0] else args[0]
            other = "max" if name == "min" else "min"
            if isinstance(inner, ast.Call) and isinstance(inner.func, ast.Name) and inner.func.id == other \
                    and len(inner.args) == 2 and self.number(limit) is not None:
                values = [self.number(a) for a in inner.args]
                if sum(v is not None for v in values) == 1:
                    x = inner.args[values.index(None)]
                    lo, hi = (next(v for v in values if v is not None), self.number(limit))
                    lo, hi = (lo, hi) if name == "min" else (hi, lo)
                    if lo <= hi:
                        return self.join("saturation", [self.expr(x)], lower=lo, upper=hi)
            a, b = self.expr(args[0]), self.expr(args[1])
            test = self.join("compare", [a, b], op="<" if name == "min" else ">")
            return self.join("switch", [a, test, b])
        if name == "abs" and len(args) == 1:
            x = self.expr(args[0])
            test = self.join("compare", [x, self.constant(0)], op="<")
            return self.join("switch", [self.gain(x, -1), test, x])
        g = self.functions.get(name)
        if g is not None:
            body = [s for s in g.body if not is_docstring(s)]
            if len(body) == 1 and isinstance(body[0], ast.Return) and body[0].value is not None \
                    and len(g.args.args) == len(args) and len(self.args) < 20:
                self.args.append({a.arg: self.expr(v) for a, v in zip(g.args.args, args)})
                out = self.expr(body[0].value)
                self.args.pop()
                return out
            fail(n, f"{name} can be used here only if it is a single return statement")
        fail(n, f"'{name}' is not available as a block")


COMPARE = {ast.Eq: "==", ast.NotEq: "!=", ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">="}


def load(target):
    out = ast.parse(ast.unparse(target), mode="eval").body
    for n in ast.walk(out):
        ast.copy_location(n, target)
    return out


def class_names(text):
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    return [c.name for c in classes(tree)]


def convert_text(text, name=None, chart=None):
    """(data plane, notes). Blocks are named so as not to clash with the chart's own names."""
    try:
        tree = ast.parse(text)
    except SyntaxError as err:
        raise PythonError(f"line {err.lineno}: {err.msg}") from err
    found = classes(tree)
    if not found:
        raise PythonError("There is no class with a step() method in this file")
    if name is not None and name not in [c.name for c in found]:
        raise PythonError(f"There is no class '{name}' with a step() method")
    cls = next(c for c in found if c.name == name) if name else found[-1]
    taken = set()
    if chart is not None:
        taken = {chart.clock, chart.reset, chart.module, chart.state_var, chart.state_var + "_next"}
        taken |= {s.name for s in chart.signals}
    return Builder(tree, cls, taken).build()


def main():
    ap = argparse.ArgumentParser(prog="py2dp", description="Turn a Python class with a step() method "
                                 "into the data plane of a chart. The file is read, not run.")
    ap.add_argument("file")
    ap.add_argument("-c", "--cls", help="class to convert (default: the last with step())")
    ap.add_argument("--chart", help="chart to add it to (default: a new chart with no states)")
    ap.add_argument("-o", "--output", help="chart to write (default: <class>.asm.json, or --chart)")
    args = ap.parse_args()
    try:
        chart = Chart.from_json(Path(args.chart).read_text(encoding="utf-8")) if args.chart else None
        plane, notes = convert_text(Path(args.file).read_text(encoding="utf-8"), args.cls, chart)
        if chart is None:
            name = args.cls or class_names(Path(args.file).read_text(encoding="utf-8"))[-1]
            chart = Chart(module=name.lower())
        chart.data_plane = plane
        out = Path(args.output or args.chart or Path(args.file).parent / f"{chart.module}.asm.json")
        if not args.output and not args.chart and out.exists():
            raise PythonError(f"{out} already exists; use -o to choose where to write")
        out.write_text(chart.to_json() + "\n", encoding="utf-8")
    except (OSError, ValueError) as err:
        sys.exit(f"error: {err}")
    print(f"{out}: {len(plane.blocks)} data plane blocks")
    for n in notes:
        print(f"note: {n}")


if __name__ == "__main__":
    main()
