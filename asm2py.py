#!/usr/bin/env python3
"""Turn an ASMD chart into a Python model that behaves like its SystemVerilog, clock by clock.

Command line:  python asm2py.py chart.asm.json > model.py

The chart is first written as SystemVerilog and read back with slang, which works out the width and
sign of every expression. So the model wraps, extends and truncates exactly where the hardware does,
and code in the chart's other logic is included. The model has no dependencies and no X or Z values:
anything undefined in hardware is 0.
"""
import argparse
import keyword
import re
import sys
from pathlib import Path

from pyslang import ast, syntax

from asm_model import Chart
from sv_gen import generate


class ModelError(ValueError):
    """The chart uses something the Python model does not cover."""


HELPERS = {
    "_signed": '''def _signed(value, width):
    """The low bits of a value, read as a two's complement number."""
    value &= (1 << width) - 1
    return value - (1 << width) if value >> (width - 1) else value
''',
    "_put": '''def _put(old, at, width, value, total):
    """Replace `width` bits of a `total`-bit value, starting at bit `at`."""
    if at < 0:
        value, width, at = value >> -at, max(width + at, 0), 0
    mask = ((1 << width) - 1) << at
    return (old & ~mask | (value << at) & mask) & ((1 << total) - 1)
''',
    "_bits": '''def _bits(value, at, width):
    """`width` bits of a value, starting at bit `at`."""
    return (value >> at if at >= 0 else value << -at) & ((1 << width) - 1)
''',
    "_at": '''def _at(array, index):
    """An array element, or 0 outside the array."""
    if 0 <= index < len(array):
        return array[index]
    return _copy(array[0], zero=True)
''',
    "_copy": '''def _copy(value, zero=False):
    """Copy a number or a (nested) list, optionally as zeros."""
    if isinstance(value, list):
        return [_copy(v, zero) for v in value]
    return 0 if zero else value
''',
    "_div": '''def _div(a, b):
    """Division that rounds toward zero, as in hardware; 0 when dividing by zero."""
    if b == 0:
        return 0
    return abs(a) // abs(b) * (1 if (a < 0) == (b < 0) else -1)
''',
    "_power": '''def _power(a, b, width):
    """a to the power b, keeping `width` bits."""
    if b < 0:
        return {1: 1, -1: 1 if b % 2 == 0 else -1}.get(a, 0)
    return pow(a, b, 1 << width)
''',
    "_clog2": '''def _clog2(n):
    """Bits needed to count n things."""
    return (n - 1).bit_length() if n > 1 else 0
''',
}
NEEDS = {"_at": ["_copy"]}
RESERVED = {"tick", "reset", "set_inputs", "INPUTS", "OUTPUTS", "self", "range", "list", "int", "len",
            "bool", "max", "min", "abs", "print", "SimpleNamespace"}
COMPARE = {"Equality": "==", "Inequality": "!=", "CaseEquality": "==", "CaseInequality": "!=",
           "WildcardEquality": "==", "WildcardInequality": "!=",
           "LessThan": "<", "LessThanEqual": "<=", "GreaterThan": ">", "GreaterThanEqual": ">="}
RING = {"Add": "+", "Subtract": "-", "Multiply": "*"}
BITWISE = {"BinaryAnd": "&", "BinaryOr": "|", "BinaryXor": "^"}
IGNORED_TASKS = {"$display", "$write", "$error", "$warning", "$info", "$fatal", "$strobe", "$monitor"}


def short(enum_value):
    return str(enum_value).rsplit(".", 1)[-1]


def source(node):
    return " ".join(str(node.syntax).split()) if getattr(node, "syntax", None) else "this code"


def simple(text):
    """Can this go inside a larger expression without parentheses?"""
    if re.fullmatch(r"-?[\w.]+", text):
        return True
    if not re.match(r"[\w.]*[(\[]", text):
        return False
    depth, seen = 0, False
    for i, c in enumerate(text):
        depth += (c in "([") - (c in ")]")
        seen |= depth > 0
        if seen and depth == 0 and i < len(text) - 1 and text[i + 1] not in "[.(":
            return False
    return True


def wrap(text):
    return text if simple(text) else f"({text})"


def strip(text):
    """Drop one pair of parentheses around the whole text."""
    if text.startswith("(") and text.endswith(")"):
        depth = 0
        for i, c in enumerate(text):
            depth += (c == "(") - (c == ")")
            if depth == 0:
                return text[1:-1] if i == len(text) - 1 else text
    return text


def number(value):
    text = str(value)
    return text if abs(value) < 1024 else hex(value)


def constant(node):
    """Integer value of a literal (X and Z bits count as 0), or None."""
    value = getattr(node, "constant", None)
    value = value.value if value is not None else getattr(node, "value", None)
    if type(node).__name__ in ("IntegerLiteral", "UnbasedUnsizedIntegerLiteral") or (
            value is not None and type(value).__name__ == "SVInt"):
        return as_int(value)
    return None


def as_int(v):
    if v.hasUnknown:
        v = type(v)(re.sub("[xzXZ]", "0", v.toString(pyslang_base(), True)))
    return int(v)


def pyslang_base():
    import pyslang
    return pyslang.LiteralBase.Binary


class Model:
    def __init__(self, sv):
        self.compilation = ast.Compilation()
        self.compilation.addSyntaxTree(syntax.SyntaxTree.fromText(sv))
        errors = [d for d in self.compilation.getAllDiagnostics() if d.isError()]
        if errors:
            import pyslang
            for d in errors:
                if short(d.code).strip(")").endswith(("(UnknownModule", "(UnknownPackage",
                                                      "(UnknownPackageMember")):
                    raise ModelError(f"The chart needs {d.args[0]!r}, which is in another file. The Python "
                                     "model covers one module on its own, without instances or packages.")
            text = pyslang.DiagnosticEngine.reportAll(self.compilation.sourceManager, errors)
            raise ModelError("The SystemVerilog for this chart has errors:\n" + text.strip())
        tops = self.compilation.getRoot().topInstances
        self.top = tops[0].body
        self.module = tops[0].name
        self.used, self.names, self.taken = set(), {}, set(RESERVED)
        self.locals, self.shadow, self.lines, self.depth = {}, None, [], 0
        self.trusted, self.lhs = set(), None
        self.tmp = 0

    # ---- names
    def safe(self, name):
        text = re.sub(r"\W", "_", name)
        while keyword.iskeyword(text) or text in self.taken:
            text += "_"
        self.taken.add(text)
        return text

    def helper(self, name):
        self.used.add(name)
        self.used.update(NEEDS.get(name, ()))
        return name

    def name_of(self, symbol):
        key = symbol.hierarchicalPath
        if key in self.names:
            return "self." + self.names[key]
        if key not in self.locals:
            used = set(self.locals.values())
            text = re.sub(r"\W", "_", symbol.name)
            while keyword.iskeyword(text) or text in used or text in RESERVED or text.startswith("new_"):
                text += "_"
            self.locals[key] = text
        return self.locals[key]

    # ---- types
    def info(self, t):
        t = t.canonicalType
        if not t.isIntegral or t.isStruct or t.isPackedUnion:
            raise ModelError(f"The Python model does not cover the type '{t}'")
        return t.bitWidth, t.isSigned

    def fit(self, text, t):
        """Text for a value cut to a type."""
        width, signed = self.info(t)
        if signed:
            return f"{self.helper('_signed')}({strip(text)}, {width})"
        return f"{wrap(text)} & {number((1 << width) - 1)}"

    def zero(self, t, value="0"):
        t = t.canonicalType
        if t.isUnpackedArray:
            if not t.hasFixedRange:
                raise ModelError(f"The Python model does not cover the type '{t}'")
            return f"[{self.zero(t.elementType, value)} for _ in range({t.range.width})]" \
                if t.elementType.canonicalType.isUnpackedArray \
                else f"[{self.zero(t.elementType, value)}] * {t.range.width}"
        self.info(t)
        return value

    # ---- expressions
    def cond(self, n):
        """Text that is true or false."""
        kind = type(n).__name__
        if kind == "BinaryExpression":
            op = short(n.op)
            if op in COMPARE:
                if op.startswith("Wildcard"):
                    mask, value = self.pattern(n.right)
                    if mask is not None:
                        return f"{wrap(self.expr(n.left))} & {mask} {COMPARE[op]} {value}"
                return f"{wrap(self.expr(n.left))} {COMPARE[op]} {wrap(self.expr(n.right))}"
            joined = {"LogicalAnd": "and", "LogicalOr": "or"}.get(op)
            if joined:
                return f"{wrap(self.cond(n.left))} {joined} {wrap(self.cond(n.right))}"
            if op == "LogicalImplication":
                return f"(not {wrap(self.cond(n.left))}) or {wrap(self.cond(n.right))}"
            if op == "LogicalEquivalence":
                return f"bool({self.cond(n.left)}) == bool({self.cond(n.right)})"
        if kind == "UnaryExpression" and short(n.op) == "LogicalNot":
            return f"not {wrap(self.cond(n.operand))}"
        if kind == "UnaryExpression" and short(n.op) in ("BitwiseOr", "BitwiseNor"):
            return f"{wrap(self.expr(n.operand))} {'!=' if short(n.op) == 'BitwiseOr' else '=='} 0"
        if kind == "InsideExpression":
            left, parts = wrap(self.expr(n.left)), []
            for r in n.rangeList:
                if type(r).__name__ == "ValueRangeExpression":
                    if short(r.rangeKind if hasattr(r, "rangeKind") else "Simple") != "Simple":
                        raise ModelError(f"The Python model does not cover '{source(r)}'")
                    parts.append(f"{wrap(self.expr(r.left))} <= {left} <= {wrap(self.expr(r.right))}")
                    continue
                mask, value = self.pattern(r)
                parts.append(f"{left} & {mask} == {value}" if mask is not None
                             else f"{left} == {wrap(self.expr(r))}")
            return " or ".join(map(wrap, parts)) if len(parts) > 1 else parts[0]
        if kind == "ConversionExpression" and self.keeps(n.operand.type, n.type):
            return self.cond(n.operand)
        return self.expr(n)

    def is_cond(self, n):
        kind = type(n).__name__
        if kind == "ConversionExpression":
            return self.keeps(n.operand.type, n.type) and self.is_cond(n.operand)
        return kind == "InsideExpression" or kind == "UnaryExpression" and short(n.op) == "LogicalNot" \
            or kind == "BinaryExpression" and (short(n.op) in COMPARE or short(n.op).startswith("Logical")
                                               and "Shift" not in short(n.op))

    def pattern(self, n):
        """(mask, value) of a literal with X, Z or ? bits, else (None, None)."""
        while type(n).__name__ == "ConversionExpression":
            n = n.operand
        value = getattr(n, "value", None)
        if type(n).__name__ != "IntegerLiteral" or not value.hasUnknown:
            return None, None
        digits = value.toString(pyslang_base(), False)
        digits = digits.rsplit("'", 1)[-1].lstrip("sbSB").rjust(value.bitWidth, "0")
        mask = int("".join("0" if d in "xzXZ?" else "1" for d in digits), 2)
        return number(mask), number(int("".join("1" if d == "1" else "0" for d in digits), 2))

    def keeps(self, old, new):
        """Does every value of the old type stay the same in the new one?"""
        (w, s), (w2, s2) = self.info(old), self.info(new)
        return w2 >= w if s == s2 else s2 and w2 > w

    def raw(self, n, width):
        """Text that is right in its low `width` bits; saves masking every step of a sum."""
        kind = type(n).__name__
        if constant(n) is None and n.type.canonicalType.isIntegral and n.type.bitWidth >= width:
            if kind == "BinaryExpression" and short(n.op) in RING:
                return f"{wrap(self.raw(n.left, width))} {RING[short(n.op)]} " \
                       f"{wrap(self.raw(n.right, width))}"
            if kind == "UnaryExpression" and short(n.op) in ("Minus", "BitwiseNot"):
                return f"{'-' if short(n.op) == 'Minus' else '~'}{wrap(self.raw(n.operand, width))}"
            if kind == "ConversionExpression" and n.operand.type.canonicalType.isIntegral:
                return self.raw(n.operand, width) if n.operand.type.bitWidth >= width \
                    else self.expr(n.operand)
        return self.expr(n)

    def value(self, n):
        """Text of a value to store: comparisons become 0 or 1."""
        if constant(n) is None and n.type.canonicalType.isIntegral and self.is_cond(n):
            return f"int(bool({self.cond(n)}))" if re.search(r"\b(and|or)\b", self.cond(n)) \
                else f"int({self.cond(n)})"
        return strip(self.expr(n))

    def expr(self, n):
        """Text whose value is exactly the value of the expression in its type."""
        kind = type(n).__name__
        if kind == "NamedValueExpression":
            return self.name_of(n.symbol)
        if kind == "LValueReferenceExpression":
            return self.lhs
        if (c := constant(n)) is not None:
            return number(c)
        if kind == "ConversionExpression":
            if not n.type.canonicalType.isIntegral or not n.operand.type.canonicalType.isIntegral:
                raise ModelError(f"The Python model does not cover '{source(n)}'")
            if self.keeps(n.operand.type, n.type):
                return self.expr(n.operand)
            return self.fit(self.raw(n.operand, n.type.bitWidth), n.type)
        if self.is_cond(n):
            return f"int(bool({self.cond(n)}))"
        if kind == "BinaryExpression":
            return self.binary(n)
        if kind == "UnaryExpression":
            return self.unary(n)
        if kind == "ConditionalExpression":
            if len(n.conditions) != 1:
                raise ModelError(f"The Python model does not cover '{source(n)}'")
            return f"({self.expr(n.left)} if {self.cond(n.conditions[0].expr)} else {self.expr(n.right)})"
        if kind == "ConcatenationExpression":
            return self.join([(self.expr(o), *self.info(o.type)) for o in n.operands
                              if not o.type.isVoid])
        if kind == "ReplicationExpression":
            times, width = int(constant(n.count) if constant(n.count) is not None
                               else self.known(n.count)), n.concat.type.bitWidth
            inner = self.expr(n.concat)
            if width == 1:
                return f"({number((1 << times) - 1)} if {inner} else 0)"
            return f"{wrap(inner)} * {number(sum(1 << (width * i) for i in range(times)))}"
        if kind in ("ElementSelectExpression", "RangeSelectExpression"):
            return self.select(n)
        if kind == "CallExpression":
            return self.call(n)
        if kind in ("SimpleAssignmentPatternExpression", "ReplicatedAssignmentPatternExpression"):
            return "[" + ", ".join(self.value(e) for e in n.elements) + "]"
        if kind == "StructuredAssignmentPatternExpression":
            if n.defaultSetter is None or n.indexSetters or n.memberSetters:
                raise ModelError(f"The Python model does not cover '{source(n)}'")
            return self.zero(n.type, self.value(n.defaultSetter)) \
                if not n.defaultSetter.type.canonicalType.isUnpackedArray else \
                "[" + ", ".join([self.value(n.defaultSetter)] * n.type.canonicalType.range.width) + "]"
        raise ModelError(f"The Python model does not cover '{source(n)}'")

    def known(self, n):
        """Value of an expression the compiler can work out."""
        value = n.eval(ast.EvalContext(ast.ASTContext(self.top, ast.LookupLocation.max)))
        if value is None or type(value.value).__name__ != "SVInt":
            raise ModelError(f"'{source(n)}' has to be a constant in the Python model")
        return as_int(value.value)

    def join(self, parts):
        """Concatenate (text, width, signed) pieces, the first one on top."""
        out, at = [], sum(w for _, w, _ in parts)
        for text, w, signed in parts:
            at -= w
            if text == "0":
                continue
            text = wrap(f"{wrap(text)} & {number((1 << w) - 1)}" if signed else text)
            out.append(f"{text} << {at}" if at else text)
        return " | ".join(map(wrap, out)) if len(out) > 1 else out[0] if out else "0"

    def binary(self, n):
        op, (width, signed) = short(n.op), self.info(n.type)
        if op in RING:
            return self.fit(self.raw(n, width), n.type)
        left, right = wrap(self.expr(n.left)), wrap(self.expr(n.right))
        if op in BITWISE:
            return f"{left} {BITWISE[op]} {right}"
        if op == "BinaryXnor":
            return self.fit(f"~({left} ^ {right})", n.type)
        if op in ("Divide", "Mod"):
            div = f"{self.helper('_div')}({strip(left)}, {strip(right)})"
            if op == "Divide":
                return self.fit(div, n.type) if signed else div
            return f"{left} - {div} * {right}"
        if op == "Power":
            return self.fit(f"{self.helper('_power')}({strip(left)}, {strip(right)}, {width})", n.type)
        amount = f"{right} & {number((1 << n.right.type.bitWidth) - 1)}" if n.right.type.isSigned \
            and constant(n.right) is None else right
        amount = wrap(amount)
        if "Left" in op:
            if n.right.type.bitWidth > 8 and constant(n.right) is None:
                amount = f"min({strip(amount)}, {width})"
            return self.fit(f"{left} << {amount}", n.type)
        if op == "LogicalShiftRight" and signed:
            return self.fit(f"({left} & {number((1 << width) - 1)}) >> {amount}", n.type)
        return f"{left} >> {amount}"

    def unary(self, n):
        op, width = short(n.op), self.info(n.operand.type)[0]
        if op in ("Minus", "BitwiseNot"):
            return self.fit(self.raw(n, width), n.type)
        x = wrap(self.expr(n.operand))
        if op == "Plus":
            return x
        full = number((1 << width) - 1)
        bits = f"({x} & {full})" if n.operand.type.isSigned else x
        table = {"BitwiseAnd": f"int({bits} == {full})", "BitwiseNand": f"int({bits} != {full})",
                 "BitwiseOr": f"int({x} != 0)", "BitwiseNor": f"int({x} == 0)",
                 "BitwiseXor": f"{bits}.bit_count() & 1",
                 "BitwiseXnor": f"({bits}.bit_count() + 1) & 1"}
        if op not in table:
            raise ModelError(f"'{source(n)}' inside an expression is not covered; write it on its own")
        return table[op]

    def position(self, n):
        """For a packed select: (the value selected from, text of the lowest bit, bits selected)."""
        t = n.value.type.canonicalType
        r = t.range
        down = r.left >= r.right
        width = n.type.canonicalType.bitWidth
        element = t.bitWidth // r.width

        def place(index, shift=0):
            c = constant(index)
            if c is not None:
                return number(((c - r.right) if down else (r.right - c)) * element + shift * element)
            text = wrap(self.expr(index))
            offset = (-r.right if down else r.right) + shift
            text = text if down else f"-{text}"
            text = f"{text} + {offset}" if offset > 0 else f"{text} - {-offset}" if offset else text
            return f"{wrap(text)} * {element}" if element > 1 else text

        if type(n).__name__ == "ElementSelectExpression":
            return n.value, place(n.selector), width
        count, how = width // element, short(n.selectionKind)
        if how == "Simple":
            return n.value, place(n.right), width
        up = how == "IndexedUp"
        # the selected index nearest bit 0 is the start for [i +: w] of a [7:0], the end for [i -: w]
        return n.value, place(n.left, 0 if up == down else 1 - count), width

    def element(self, n):
        """(array, index text, does the index need checking) for one element of an unpacked array."""
        r = n.value.type.canonicalType.range
        c = constant(n.selector)
        if c is not None:
            if not r.lower <= c <= r.upper if hasattr(r, "lower") else False:
                raise ModelError(f"'{source(n)}' is outside the array")
            return n.value, number(c - min(r.left, r.right)), False
        low, high = min(r.left, r.right), max(r.left, r.right)
        text = wrap(self.expr(n.selector))
        text = f"{text} - {low}" if low > 0 else f"{text} + {-low}" if low else text
        s = n.selector
        while type(s).__name__ == "ConversionExpression" and self.keeps(s.operand.type, s.type):
            s = s.operand
        if type(s).__name__ == "NamedValueExpression" and s.symbol.hierarchicalPath in self.trusted:
            return n.value, strip(text), False
        width, signed = self.info(s.type)
        safe = not signed and low == 0 and (1 << width) - 1 <= high
        return n.value, strip(text), not safe

    def select(self, n):
        if n.value.type.canonicalType.isUnpackedArray:
            if type(n).__name__ != "ElementSelectExpression":
                r = n.value.type.canonicalType.range
                if constant(n.left) is None or constant(n.right) is None \
                        or short(n.selectionKind) != "Simple":
                    raise ModelError(f"The Python model does not cover '{source(n)}'")
                low = min(r.left, r.right)
                ends = sorted((constant(n.left) - low, constant(n.right) - low))
                return f"{self.expr(n.value)}[{ends[0]}:{ends[1] + 1}]"
            array, index, check = self.element(n)
            if check:
                return f"{self.helper('_at')}({self.expr(array)}, {index})"
            return f"{self.expr(array)}[{index}]"
        base, at, width = self.position(n)
        value, total = wrap(self.expr(base)), base.type.canonicalType.bitWidth
        if at.isdigit():
            text = value if at == "0" else f"({value} >> {at})"
            return f"{text} & {number((1 << width) - 1)}"
        last = n.selector if type(n).__name__ == "ElementSelectExpression" else n.left
        if width == 1 and not last.type.isSigned and "-" not in at and total:
            return f"({value} >> {wrap(at)}) & 1"
        return f"{self.helper('_bits')}({strip(value)}, {strip(at)}, {width})"

    def call(self, n):
        if not n.isSystemCall:
            symbol = n.subroutine
            return f"{self.name_of(symbol)}({', '.join(self.value(a) for a in n.arguments)})"
        name, args = n.subroutineName, list(n.arguments)
        if name in ("$signed", "$unsigned"):
            if self.keeps(args[0].type, n.type):
                return self.expr(args[0])
            return self.fit(self.raw(args[0], n.type.bitWidth), n.type)
        if name == "$clog2":
            return f"{self.helper('_clog2')}({self.value(args[0])})"
        if name in ("$countones", "$onehot", "$onehot0"):
            x, (width, signed) = wrap(self.expr(args[0])), self.info(args[0].type)
            x = f"({x} & {number((1 << width) - 1)})" if signed else x
            count = f"{x}.bit_count()"
            return count if name == "$countones" else \
                f"int({count} {'==' if name == '$onehot' else '<='} 1)"
        try:
            return number(self.known(n))
        except ModelError:
            raise ModelError(f"The Python model does not cover '{name}'") from None

    # ---- statements
    def put(self, line):
        self.lines.append("    " * self.depth + line)

    def target(self, n, nonblocking):
        """(text that can be assigned, text of a check or None) for an unpacked left side."""
        kind = type(n).__name__
        if kind == "NamedValueExpression":
            name = self.name_of(n.symbol)
            if nonblocking:
                self.shadow[name] = "new_" + name.removeprefix("self.")
                return self.shadow[name], None
            return name, None
        if kind == "ElementSelectExpression" and n.value.type.canonicalType.isUnpackedArray:
            array, index, check = self.element(n)
            base, outer = self.target(array, nonblocking)
            size = array.type.canonicalType.range.width
            test = f"0 <= {wrap(index)} < {size}" if check else None
            return f"{base}[{index}]", " and ".join(t for t in (outer, test) if t) or None
        raise ModelError(f"The Python model does not cover assigning to '{source(n)}'")

    def store(self, n, text, nonblocking):
        kind = type(n).__name__
        if kind == "ConcatenationExpression":
            self.tmp += 1
            name, at = f"value{self.tmp}", n.type.bitWidth
            self.put(f"{name} = {strip(text)}")
            for o in n.operands:
                width, signed = self.info(o.type)
                at -= width
                part = f"({name} >> {at})" if at else name
                self.store(o, f"{self.helper('_signed')}({strip(part)}, {width})" if signed
                           else f"{part} & {number((1 << width) - 1)}", nonblocking)
            return
        if kind in ("ElementSelectExpression", "RangeSelectExpression") \
                and not n.value.type.canonicalType.isUnpackedArray:
            offsets, inner = [], n
            width = n.type.canonicalType.bitWidth
            while type(inner).__name__ in ("ElementSelectExpression", "RangeSelectExpression") \
                    and not inner.value.type.canonicalType.isUnpackedArray:
                inner, at, _ = self.position(inner)
                offsets.append(at)
            place, check = self.target(inner, nonblocking)
            at = " + ".join(wrap(o) for o in offsets if o != "0") or "0"
            total, signed = self.info(inner.type)
            text = f"{self.helper('_put')}({place}, {strip(at)}, {width}, {strip(text)}, {total})"
            if signed:
                text = f"{self.helper('_signed')}({text}, {total})"
        else:
            place, check = self.target(n, nonblocking)
            if n.type.canonicalType.isUnpackedArray and not text.startswith("["):
                text = f"{self.helper('_copy')}({text})"
        if check:
            self.put(f"if {check}:")
            self.depth += 1
        self.put(f"{place} = {strip(text)}")
        if check:
            self.depth -= 1

    def assign(self, e, nonblocking=None):
        if e.timingControl is not None:
            raise ModelError(f"The Python model does not cover the delay in '{source(e)}'")
        self.lhs = self.expr(e.left) if e.isCompound else None
        self.store(e.left, self.value(e.right), e.isNonBlocking if nonblocking is None else nonblocking)
        self.lhs = None

    def body(self, s):
        """An indented block."""
        self.depth += 1
        before = len(self.lines)
        if s is not None:
            self.statement(s)
        if len(self.lines) == before:
            self.put("pass")
        self.depth -= 1

    def statement(self, s):
        kind = type(s).__name__
        if kind == "StatementList":
            for part in s.list:
                self.statement(part)
        elif kind == "BlockStatement":
            if short(s.blockKind) != "Sequential":
                raise ModelError("The Python model does not cover fork")
            self.statement(s.body)
        elif kind == "EmptyStatement":
            pass
        elif kind == "ExpressionStatement":
            self.do(s.expr)
        elif kind == "VariableDeclStatement":
            v = s.symbol
            self.put(f"{self.name_of(v)} = "
                     f"{self.value(v.initializer) if v.initializer else self.zero(v.type)}")
        elif kind == "ConditionalStatement":
            self.conditional(s, "if")
        elif kind == "CaseStatement":
            self.case(s)
        elif kind == "ForLoopStatement":
            self.loop(s)
        elif kind == "ReturnStatement":
            self.put(f"return {self.value(s.expr)}" if s.expr else "return")
        elif kind == "BreakStatement":
            self.put("break")
        else:
            raise ModelError(f"The Python model does not cover '{source(s)[:60]}'")

    def do(self, e):
        kind = type(e).__name__
        if kind == "AssignmentExpression":
            self.assign(e)
        elif kind == "UnaryExpression" and "crement" in short(e.op):
            sign = "+" if "increment" in short(e.op).lower() else "-"
            self.store(e.operand, self.fit(f"{self.expr(e.operand)} {sign} 1", e.type), False)
        elif kind == "CallExpression" and e.isSystemCall and e.subroutineName in IGNORED_TASKS:
            pass
        elif kind == "ConversionExpression":        # void'(...)
            self.do(e.operand)
        else:
            raise ModelError(f"The Python model does not cover '{source(e)}'")

    def conditional(self, s, word):
        if any(c.pattern is not None for c in s.conditions):
            raise ModelError("The Python model does not cover 'matches'")
        self.put(f"{word} {' and '.join(strip(self.cond(c.expr)) for c in s.conditions)}:")
        self.body(s.ifTrue)
        other = s.ifFalse
        while type(other).__name__ in ("BlockStatement", "StatementList"):
            inner = other.body if type(other).__name__ == "BlockStatement" else \
                other.list[0] if len(other.list) == 1 else None
            if inner is None:
                break
            other = inner
        if other is None or type(other).__name__ == "EmptyStatement":
            return
        if type(other).__name__ == "ConditionalStatement":
            self.conditional(other, "elif")
        else:
            self.put("else:")
            self.body(s.ifFalse)

    def case(self, s):
        how, subject, word = short(s.condition), self.expr(s.expr), "if"
        if not simple(subject):
            self.tmp += 1
            self.put(f"value{self.tmp} = {strip(subject)}")
            subject = f"value{self.tmp}"
        reverse = constant(s.expr) is not None          # case (1'b1)
        for item in s.items:
            tests = []
            for e in item.expressions:
                mask, value = self.pattern(e)
                if mask is not None and how not in ("WildcardXOrZ", "WildcardJustZ", "Inside"):
                    raise ModelError(f"The Python model does not cover '{source(e)}' in a plain case")
                if mask is not None:
                    tests.append(f"{subject} & {mask} == {value}")
                elif reverse and constant(s.expr) == 1:
                    tests.append(self.cond(e))
                else:
                    tests.append(f"{subject} == {wrap(self.expr(e))}")
            self.put(f"{word} {' or '.join(map(strip, tests))}:")
            self.body(item.stmt)
            word = "elif"
        if s.defaultCase is not None:
            if word == "if":
                self.statement(s.defaultCase)
            elif type(s.defaultCase).__name__ != "EmptyStatement":
                self.put("else:")
                self.body(s.defaultCase)

    def loop(self, s):
        """for (int i = a; i < b; i++) becomes a range; anything else a while loop."""
        if len(s.loopVars) != 1 or len(s.steps) != 1 or s.stopExpr is None:
            raise ModelError(f"The Python model does not cover '{source(s)[:60]}'")
        var = s.loopVars[0]
        name, key, stop, step = self.name_of(var), var.hierarchicalPath, s.stopExpr, s.steps[0]
        start = self.value(var.initializer)
        written = set()

        def note(x):
            if type(x).__name__ == "AssignmentExpression":
                collect_targets(x.left, written)
            elif type(x).__name__ == "UnaryExpression" and "crement" in short(x.op):
                collect_targets(x.operand, written)
            return ast.VisitAction.Advance
        s.body.visit(note)
        plain = type(stop).__name__ == "BinaryExpression" and key not in written \
            and type(stop.left).__name__ == "NamedValueExpression" \
            and stop.left.symbol.hierarchicalPath == key
        up = type(step).__name__ == "UnaryExpression" and "increment" in short(step.op).lower()
        down = type(step).__name__ == "UnaryExpression" and "decrement" in short(step.op).lower()
        if plain and (up and short(stop.op) in ("LessThan", "LessThanEqual")
                      or down and short(stop.op) in ("GreaterThan", "GreaterThanEqual")):
            last = wrap(self.expr(stop.right))
            if short(stop.op).endswith("Equal"):
                last = f"{last} {'+' if up else '-'} 1"
            bounds = [start, strip(last)] if start != "0" or down else [strip(last)]
            self.put(f"for {name} in range({', '.join(bounds + (['-1'] if down else []))}):")
            self.trusted.add(key)
            self.body(s.body)
            self.trusted.discard(key)
            return
        self.put(f"{name} = {start}")
        self.put(f"while {strip(self.cond(stop))}:")
        self.body(s.body)
        self.depth += 1
        self.do(step)
        self.depth -= 1

    # ---- module
    def build(self, chart):
        members = list(flatten(self.top))
        functions, processes, clocked, initial = [], [], [], {}
        params, signals, ports = [], [], []
        for m in members:
            kind = type(m).__name__
            if kind == "ParameterSymbol":
                self.names[m.hierarchicalPath] = self.safe(m.name)
                params.append(m)
            elif kind == "TransparentMemberSymbol":
                w = m.wrapped
                self.names[w.hierarchicalPath] = self.safe(w.name)
                params.append(w)
            elif kind in ("NetSymbol", "VariableSymbol"):
                if m.type.canonicalType.isError or getattr(m, "isImplicit", False):
                    raise ModelError(f"'{m.name}' is not declared")
                self.names[m.hierarchicalPath] = self.safe(m.name)
                signals.append(m)
            elif kind == "PortSymbol":
                ports.append(m)
            elif kind == "SubroutineSymbol":
                self.names[m.hierarchicalPath] = self.safe(m.name)
                functions.append(m)
            elif kind == "ContinuousAssignSymbol":
                if m.delay is not None:
                    raise ModelError("The Python model does not cover delays")
                processes.append(("assign", m.assignment))
            elif kind == "ProceduralBlockSymbol":
                self.process(m, chart, processes, clocked, initial)
            elif kind in ("StatementBlockSymbol", "TypeAliasType", "EmptyMemberSymbol", "GenvarSymbol",
                          "WildcardImportSymbol", "ExplicitImportSymbol", "ElabSystemTaskSymbol"):
                pass
            elif kind == "InstanceSymbol":
                raise ModelError(f"The other logic contains the instance '{m.name}'. The Python model "
                                 "covers one module, so it cannot include it.")
            else:
                raise ModelError(f"The Python model does not cover '{source(m)[:60]}'")
        for m in signals:
            if m.initializer is not None:
                if type(m).__name__ == "NetSymbol":
                    processes.append(("net", m))
                else:
                    initial[self.name_of(m)] = self.value(m.initializer)
        return self.write(chart, params, signals, ports, functions, self.order(processes, functions),
                          clocked, initial)

    def process(self, m, chart, processes, clocked, initial):
        how, body = short(m.procedureKind), m.body
        if how in ("Initial", "Final") and not used_by(body)[1]:
            return                                      # parameter checks and messages
        if how == "AlwaysComb":
            processes.append(("block", body))
            return
        timing = body.timing if type(body).__name__ == "TimedStatement" else None
        if how == "Always" and type(timing).__name__ == "ImplicitEventControl":
            processes.append(("block", body.stmt))
            return
        if how not in ("Always", "AlwaysFF") or timing is None:
            raise ModelError(f"The Python model does not cover '{how.lower()}' blocks")
        events = timing.events if type(timing).__name__ == "EventListControl" else [timing]
        names = {(type(e).__name__ == "SignalEventControl" and source(e.expr), short(e.edge))
                 for e in events}
        if all(edge == "None_" for _, edge in names):
            processes.append(("block", body.stmt))
        elif (chart.clock, "PosEdge") not in names:
            raise ModelError(f"The Python model covers logic on the rising edge of '{chart.clock}' "
                             f"only, not '{source(body)[:40]}'")
        else:
            clocked.append((body.stmt, len(names) > 1))

    def order(self, processes, functions):
        """Combinational code, each piece after those that drive what it reads: (list, is it a loop)."""
        inside = {}
        for f in functions:
            inside[f.hierarchicalPath] = used_by(f.body)[0]
        work = []
        for how, p in processes:
            reads, writes = used_by(p if how != "net" else p.initializer)
            if how == "net":
                writes = {p.hierarchicalPath}
            grown = True
            while grown:
                more = set().union(*(inside.get(r, ()) for r in reads)) - reads
                grown = bool(more)
                reads |= more
            work.append((how, p, reads, writes))
        out, looped = [], False
        while work:
            ready = [w for w in work if not any(w[2] & o[3] for o in work if o is not w)]
            if not ready:
                ready, looped = work[:], True
            out += [(w[0], w[1]) for w in ready]
            work = [w for w in work if not any(w is r for r in ready)]
        return out, looped

    def write(self, chart, params, signals, ports, functions, comb, clocked, initial):
        of = {m.name: m for m in signals}
        clock = of[chart.clock]
        inputs = [of[p.name] for p in ports if short(p.direction) == "In" and p.name != chart.clock]
        outputs = [of[p.name] for p in ports if short(p.direction) == "Out"]
        attr = lambda m: self.names[m.hierarchicalPath]         # noqa: E731
        reset = chart.reset if not chart.internal_reset else None
        idle = "1" if chart.reset_style.endswith("low") else "0"

        self.depth = 1
        for p in params:
            self.put(f"{attr(p)} = {self.parameter(p)}")
        if params:
            self.put("")
        self.put("# name: (bits, signed, array size)")
        for title, group in (("INPUTS", inputs), ("OUTPUTS", outputs)):
            self.put(f"{title} = {{")
            for m in group:
                size, t = [], m.type.canonicalType
                while t.isUnpackedArray:
                    size.append(t.range.width)
                    t = t.elementType.canonicalType
                width, signed = self.info(t)
                self.put(f"    {attr(m)!r}: ({width}, {signed}, {tuple(size)}),")
            self.put("}")
        self.put("")

        self.put("def __init__(self):")
        self.depth += 1
        for m in signals:
            if m is clock:
                continue
            value = initial.get("self." + attr(m)) or self.zero(m.type)
            self.put(f"self.{attr(m)} = {idle if m.name == reset else value}")
        self.put("self.reset()")
        self.depth -= 1
        self.put("")

        self.put("def reset(self):")
        self.depth += 1
        if reset:
            self.put('"""Hold reset for one clock edge."""')
            self.put(f"self.tick({attr(of[reset])}={1 - int(idle)})")
            self.put(f"self.{attr(of[reset])} = {idle}")
        else:
            self.put('"""Clear every register. The chart makes its own reset signal."""')
            self.put(f"self.{attr(of[chart.reset])} = {1 - int(idle)}")
            self.put("self._edge()")
        self.depth -= 1
        self.put("")
        quick = [only(p) for p, is_async in clocked if is_async]
        if any(type(p).__name__ != "ConditionalStatement" for p in quick):
            raise ModelError("An always block with an asynchronous reset has to start with 'if (reset)'")
        for line in (TICK if quick else TICK.replace(ASYNC, "")).splitlines():
            self.put(line) if line else self.lines.append("")
        self.put("")

        for f in functions:
            self.function(f)
        self.put("def _settle(self):")
        self.depth += 1
        self.put('"""Combinational logic."""')
        pieces, looped = comb
        if looped:
            self.put("# these depend on each other, so repeat until nothing changes")
            self.put("for _ in range(100):")
            self.depth += 1
            self.put(f"before = {self.helper('_copy')}(list(self.__dict__.values()))")
        for how, p in pieces:
            self.locals = {}
            if how == "assign":
                self.assign(p, False)
            elif how == "net":
                self.put(f"{self.name_of(p)} = {self.value(p.initializer)}")
            else:
                self.statement(p)
        if looped:
            self.put("if before == list(self.__dict__.values()):")
            self.put("    return")
            self.depth -= 1
            self.put('raise RuntimeError("the combinational logic does not settle")')
        if not pieces:
            self.put("pass")
        self.depth -= 1
        self.put("")

        self.put("def _edge(self):")
        self.depth += 1
        self.put('"""Rising clock edge: every register takes its new value at the same time."""')
        start, self.shadow = len(self.lines), {}
        for p, _ in clocked:
            self.locals = {}
            self.statement(p)
        self.commit(start, signals, attr)
        self.depth -= 1
        if quick:
            self.put("")
            self.put("def _async_reset(self):")
            self.depth += 1
            self.put('"""Reset that does not wait for the clock. Returns whether it is active."""')
            self.put("active = False")
            start, self.shadow = len(self.lines), {}
            for p in quick:
                self.locals = {}
                self.put(f"if {strip(self.cond(p.conditions[0].expr))}:")
                self.put("    active = True")
                self.body(p.ifTrue)
            self.commit(start, signals, attr)
            self.put("return active")
            self.depth -= 1
        title = "".join(w[:1].upper() + w[1:] for w in self.module.split("_")) or "Model"
        title = title if title.isidentifier() and not keyword.iskeyword(title) else "Model"
        head = [f'"""Clock-accurate Python model of {self.module}. Generated by asm2rtl; edit the chart, not '
                'this file.\n', f"    m = {title}()"]
        sample = ", ".join(f"{attr(m)}=..." for m in [i for i in inputs if i.name != reset][:3])
        head += [f"    out = m.tick({sample})     # one clock cycle; returns the outputs during it", "",
                 "Registers can be read between cycles as attributes of m.", '"""',
                 "from types import SimpleNamespace", "", ""]
        for name, text in HELPERS.items():
            if name in self.used | {"_signed", "_copy"}:
                head += text.split("\n") + [""]
        head += [f"class {title}:"]
        tail = ["", "", 'if __name__ == "__main__":', f"    model = {title}()",
                "    for cycle in range(10):", "        print(cycle, vars(model.tick()))", ""]
        return "\n".join(line.rstrip() for line in head + self.lines + tail)

    def commit(self, start, signals, attr):
        """Surround code from line `start` with: copy the registers, then store all the copies."""
        body, self.lines[start:] = self.lines[start:], []
        arrays = {"self." + attr(m) for m in signals if m.type.canonicalType.isUnpackedArray}
        for name, new in self.shadow.items():
            self.put(f"{new} = {self.helper('_copy') + '(' + name + ')' if name in arrays else name}")
        self.lines += body
        for name, new in self.shadow.items():
            self.put(f"{name} = {new}")

    def parameter(self, p):
        value = p.value.value
        kind = type(value).__name__
        if kind == "SVInt":
            return number(as_int(value))
        if isinstance(value, (list, tuple)):
            def lists(v):
                return [lists(x.value) if isinstance(x.value, (list, tuple)) else as_int(x.value)
                        for x in v]
            return repr(lists(value))
        raise ModelError(f"The Python model does not cover the parameter '{p.name}'")

    def function(self, f):
        self.locals = {}
        if any(short(a.direction) != "In" for a in f.arguments):
            raise ModelError(f"The Python model covers functions with inputs only, not '{f.name}'")
        if short(f.subroutineKind) != "Function" or f.returnType.isVoid:
            raise ModelError(f"The Python model does not cover the task '{f.name}'")
        args = [self.name_of(a) for a in f.arguments]
        self.put(f"def {self.names[f.hierarchicalPath]}({', '.join(['self', *args])}):")
        self.depth += 1
        result = self.name_of(f.returnValVar)
        self.put(f"{result} = {self.zero(f.returnType)}")
        self.statement(f.body)
        self.put(f"return {result}")
        self.depth -= 1
        self.put("")


TICK = '''def tick(self, **inputs):
    """Run one clock cycle: apply the inputs, note the outputs, then clock the registers.

    Inputs keep their value until they are changed.
    """
    self.set_inputs(**inputs)
    self._settle()
    if self._async_reset():
        self._settle()
    outputs = SimpleNamespace(**{name: _copy(getattr(self, name)) for name in self.OUTPUTS})
    self._edge()
    return outputs

def set_inputs(self, **inputs):
    for name, value in inputs.items():
        if name not in self.INPUTS:
            raise TypeError(f"there is no input {name!r}; the inputs are {', '.join(self.INPUTS)}")
        width, signed, size = self.INPUTS[name]

        def fit(v, dims):
            if dims:
                if len(v) != dims[0]:
                    raise ValueError(f"{name} needs {dims[0]} values, not {len(v)}")
                return [fit(x, dims[1:]) for x in v]
            return _signed(int(v), width) if signed else int(v) & ((1 << width) - 1)
        setattr(self, name, fit(value, size))'''

ASYNC = """    if self._async_reset():
        self._settle()
"""


def only(s):
    """The statement inside any begin ... end around it."""
    while type(s).__name__ in ("BlockStatement", "StatementList"):
        if type(s).__name__ == "BlockStatement":
            s = s.body
        elif len(s.list) == 1:
            s = s.list[0]
        else:
            break
    return s


def flatten(scope):
    """The members of a module, with those of its generate blocks."""
    for m in scope:
        kind = type(m).__name__
        if kind in ("GenerateBlockSymbol", "GenerateBlockArraySymbol"):
            if not getattr(m, "isUninstantiated", False):
                yield from flatten(m)
        else:
            yield m


def collect_targets(n, out):
    while type(n).__name__ in ("ElementSelectExpression", "RangeSelectExpression", "ConversionExpression"):
        n = n.operand if type(n).__name__ == "ConversionExpression" else n.value
    if type(n).__name__ == "ConcatenationExpression":
        for o in n.operands:
            collect_targets(o, out)
    elif type(n).__name__ == "NamedValueExpression":
        out.add(n.symbol.hierarchicalPath)


def used_by(node):
    """(everything a piece of code reads, everything it writes), as paths. What a block sets before
    using counts as written only, since it does not wait for anything else."""
    mentioned, writes = set(), set()

    def look(x):
        kind = type(x).__name__
        if kind == "AssignmentExpression":
            collect_targets(x.left, writes)
        elif kind == "UnaryExpression" and "crement" in short(x.op):
            collect_targets(x.operand, writes)
        elif kind == "NamedValueExpression":
            mentioned.add(x.symbol.hierarchicalPath)
        elif kind == "CallExpression" and not x.isSystemCall:
            mentioned.add(x.subroutine.hierarchicalPath)
        return ast.VisitAction.Advance
    node.visit(look)
    return mentioned - writes, writes


def convert(chart):
    """Python source of the model."""
    return Model(generate(chart)).build(chart)


def main():
    ap = argparse.ArgumentParser(prog="asm2py", description="Write a clock-accurate Python model of an "
                                 "ASMD chart.")
    ap.add_argument("chart")
    ap.add_argument("-o", "--output", help="file to write (default: standard output)")
    args = ap.parse_args()
    try:
        text = convert(Chart.from_json(Path(args.chart).read_text(encoding="utf-8")))
        if args.output:
            Path(args.output).write_text(text, encoding="utf-8")
        else:
            print(text, end="")
    except (OSError, ValueError) as err:
        sys.exit(f"error: {err}")


if __name__ == "__main__":
    main()
