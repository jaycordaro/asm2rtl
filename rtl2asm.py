#!/usr/bin/env python3
"""rtl2asm: turn a Verilog or SystemVerilog state machine into an ASM chart.

    python rtl2asm.py design.sv                     # writes <module>.asm.json beside design.sv
    python rtl2asm.py pkg.sv design.sv --module ctrl --state cs -o ctrl.asm.json

How it works: find the state register, then for every state evaluate the module with the register
held at that state's value. Conditions that do not settle become decisions, assignments become
actions, and the value given to the state register picks the arrow. Logic that does not depend on
the state, or that a chart cannot show (loops, arrays, instances), is copied to "other logic".
"""
import argparse
import re
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from asm_model import (DECISION, KEYWORDS, OUTPUT, STATE, Chart, Parameter, ParseError, Signal,
                       collect_usage, names_in_code, parse_action, parse_actions, parse_expr, validate)
from layout import arrange
from rtl_read import (Assign, Case, Cond, ConvertError, Driver, If, Loop, Node, Opaque, code_text,
                      flat,
                      is_wildcard_connection, keep_targets, load, load_text, lower, names, reads_of,
                      targets_of, write_statements)
from sv_gen import state_codes

MAX_STATES, MAX_STEPS = 256, 1500
UNKNOWN = "x"                       # value of a next-state signal set to 'x
STATE_NAME = re.compile(r"state|^(c|p|n|cur|curr|nxt|next|present)_?(s|st)(_?(r|q|reg|ff))?$|fsm|^st$",
                        re.I)
RESET_NAME = re.compile(r"rst|reset|clr|clear|por", re.I)


class Unsupported(ConvertError):
    pass


# ------------------------------------------------------------------ evaluating expressions
@dataclass
class Val:
    text: str
    value: int | None = None
    dyn: bool = False               # its value follows from the state (or reset) being fixed
    width: int | None = None

    @property
    def settled(self):
        return self.dyn and self.value is not None


def strip_outer(s):
    """Remove brackets that enclose the whole text."""
    s = s.strip()
    while s.startswith("("):
        depth = 0
        for i, c in enumerate(s):
            depth += (c == "(") - (c == ")")
            if depth == 0:
                break
        if i != len(s) - 1:
            break
        s = s[1:-1].strip()
    return s


def is_atom(s):
    return bool(re.fullmatch(r"[\w$.']+(\[[^\[\]]*\])*", s)) or strip_outer(s) != s


def constant(value, width):
    text = f"1'b{value}" if width == 1 else f"{width or 32}'d{value}"
    return Val(text, value, True, width)


COMPARE = {"==": lambda a, b: a == b, "===": lambda a, b: a == b, "!=": lambda a, b: a != b,
           "!==": lambda a, b: a != b, "<": lambda a, b: a < b, ">": lambda a, b: a > b,
           "<=": lambda a, b: a <= b, ">=": lambda a, b: a >= b}
MATHS = {"+": lambda a, b: a + b, "-": lambda a, b: a - b, "&": lambda a, b: a & b,
         "|": lambda a, b: a | b, "^": lambda a, b: a ^ b, "<<": lambda a, b: a << b,
         ">>": lambda a, b: a >> b}


class Evaluator:
    """Simplify expressions given known values for some signals.

    env maps a name to (value, width, text); a value of None means it must not be read yet.
    """

    def __init__(self, module):
        self.m = module

    def bit_width(self, name):
        return self.m.bits(name)

    def fold(self, n, env, root=False):
        """root: n is the entire right side or condition, so its width does not affect a neighbour."""
        handler = getattr(self, "_" + n.cls, None)
        result = handler(n, env, root) if handler else None
        return result or self.rebuild(n, env)

    def rebuild(self, n, env):
        parts, dyn = [], False
        for i, k in enumerate(n.kids):
            if isinstance(k, Node):
                if not k.toks:
                    continue
                v = self.fold(k, env)
                dyn |= v.dyn
                text, space = v.text, bool(k.toks[0].lead)
            else:
                text, space = k.text, bool(k.lead)
            parts.append((" " if space and parts else "") + text)
        return Val("".join(parts), None, dyn)

    def _ParenthesizedExpression(self, n, env, root):
        v = self.fold(n.nodes[0], env, root)
        if not v.settled and not is_atom(v.text):
            v = Val(f"({v.text})", v.value, v.dyn, v.width)
        return v

    def _CastExpression(self, n, env, root):
        left, right = n.nodes
        inner = self.fold(right, env)
        kind = left.text
        return Val(f"{kind}'({strip_outer(inner.text)})", None, inner.dyn,
                   int(kind) if kind.isdigit() else None)

    def _ConditionalPredicate(self, n, env, root):
        return self.fold(n.nodes[0].nodes[0], env, root)

    def _IdentifierName(self, n, env, root):
        name = n.text
        if name in env:
            value, width, text = env[name]
            if value is None or value == UNKNOWN:
                raise Unsupported(f"'{name}' is read before it has a value")
            return Val(text, value, True, width)
        if name not in self.m.decls and (c := self.m.const(name)):
            return Val(name, c[0], False, c[1])
        return Val(name, None, False, self.bit_width(name))

    def _ScopedName(self, n, env, root):
        if "::" in n.words and (c := self.m.const(n.toks[-1].text)):
            return Val(n.text, c[0], False, c[1])

    def _IdentifierSelectName(self, n, env, root):
        name, selects = n.toks[0].text, n.nodes
        sel = selects[0].nodes[0] if len(selects) == 1 and selects[0].nodes else None
        if name in env:
            value = env[name][0]
            if value is None or value == UNKNOWN:
                raise Unsupported(f"'{name}' is read before it has a value")
            index = [self.fold(k, env).value for k in sel.nodes] if sel else [None]
            if None in index or len(index) == 2 and sel.words != [":"]:
                raise Unsupported(f"'{n.text}' selects state bits with a variable index")
            high, low = index if len(index) == 2 else index * 2
            return constant(value >> low & ((1 << high - low + 1) - 1), high - low + 1)
        v = self.rebuild(n, env)
        d = self.m.decls.get(name)
        if sel is not None and sel.cls == "BitSelect" and d and d.plain and d.width.count("[") < 2:
            v.width = 1
        return v

    def _LiteralExpression(self, n, env, root):
        text = n.text
        if text.isdigit():
            return Val(text, int(text), False, 32)
        return Val(text, 0 if text == "'0" else None)

    def _IntegerVectorExpression(self, n, env, root):
        value, width, mask = literal(n.text)
        return Val(n.text, value if mask == 0 else None, False, width)

    def _PrefixUnaryExpression(self, n, env, root):
        op, v = n.words[0], self.fold(n.nodes[-1], env)
        if v.settled:
            if op == "!":
                return constant(int(not v.value), 1)
            if op == "~" and v.width:
                return constant(~v.value & ((1 << v.width) - 1), v.width)
            if op == "|":
                return constant(int(v.value != 0), 1)
            if op == "^":
                return constant(v.value.bit_count() & 1, 1)
            if op == "&" and v.width:
                return constant(int(v.value == (1 << v.width) - 1), 1)
        width = v.width if op in "~-+" else 1
        return Val(op + v.text, None, v.dyn, width)

    def _BinaryExpression(self, n, env, root):
        op = next(w for w in n.words)
        a, b = self.fold(n.nodes[0], env), self.fold(n.nodes[1], env)
        both = a.value is not None and b.value is not None and (a.dyn or b.dyn)
        if op in ("&&", "||"):
            for x, y in ((a, b), (b, a)):
                if x.settled:
                    if bool(x.value) == (op == "||"):
                        return constant(int(op == "||"), 1)
                    if y.settled:
                        return constant(int(bool(y.value)), 1)
                    return y if y.width == 1 or root else Val(f"({y.text} != 0)", None, y.dyn, 1)
        elif op in COMPARE and both:
            return constant(int(COMPARE[op](a.value, b.value)), 1)
        elif op in MATHS and both:
            width = max(a.width or 32, b.width or 32)
            return constant(MATHS[op](a.value, b.value) & ((1 << width) - 1), width)
        elif op in ("&", "|", "^") and a.width == b.width == 1:
            for x, y in ((a, b), (b, a)):
                if x.settled:
                    if op == "&":
                        return y if x.value else constant(0, 1)
                    if op == "|":
                        return constant(1, 1) if x.value else y
                    return Val("!" + (y.text if is_atom(y.text) else f"({y.text})"), None, y.dyn,
                               1) if x.value else y
        v = self.rebuild(n, env)
        if op in COMPARE or op in ("&&", "||", "==?", "!=?"):
            v.width = 1
        elif op in ("&", "|", "^") and a.width == b.width:
            v.width = a.width
        return v

    def _ConditionalExpression(self, n, env, root):
        pred, yes, no = n.nodes
        c = self.fold(pred, env)
        a, b = self.fold(yes, env, root), self.fold(no, env, root)
        if c.settled and (root or a.width and a.width == b.width):
            return a if c.value else b
        v = self.rebuild(n, env)
        v.width = a.width if a.width == b.width else None
        return v

    def _InsideExpression(self, n, env, root):
        return self.match(Cond(n.nodes[0], n.nodes[1].nodes, "inside"), env)

    # ---- conditions
    def cond(self, c, env):
        env = {**env, **c.bound}
        return self.fold(c.node, env, root=True) if c.items is None else self.match(c, env)

    def match(self, c, env):
        """Does the case subject match one of the items?"""
        s = self.fold(c.node, env)
        texts, dyn = [], s.dyn
        for item in c.items:
            v = self._match_one(s, item, c.mode, env)
            dyn |= v.dyn
            if v.settled:
                if v.value:
                    return constant(1, 1)
            else:
                texts.append(v)
        if not texts:
            return constant(0, 1)
        if c.mode == "inside":
            return Val(f"{s.text} inside {{{', '.join(v.text for v in texts)}}}", None, dyn, 1)
        if len(texts) == 1:
            return Val(texts[0].text, None, dyn, 1)
        return Val(" || ".join(v.text if is_atom(v.text) else f"({v.text})" for v in texts),
                   None, dyn, 1)

    def _match_one(self, s, item, mode, env):
        if item.cls == "ValueRangeExpression":
            low, high = (self.fold(k, env) for k in item.nodes)
            if s.settled and None not in (low.value, high.value):
                return constant(int(low.value <= s.value <= high.value), 1)
            return Val(code_text(item.toks), None)
        v = self.fold(item, env)
        if item.cls == "IntegerVectorExpression" and v.value is None:
            value, _, mask = literal(item.text)
            if value is not None and mode in ("casez", "casex", "inside"):
                if s.settled:
                    return constant(int((s.value ^ value) & ~mask == 0), 1)
                return Val(v.text if mode == "inside" else f"{s.text} ==? {v.text}")
        if s.value is not None and v.value is not None and (s.dyn or v.dyn):
            return constant(int(s.value == v.value), 1)
        if mode == "inside":
            return v
        if s.value == 1 and not s.dyn and v.width == 1:         # case (1'b1)
            return Val(v.text, None, v.dyn, 1)
        return Val(f"{s.text} == {v.text if is_atom(v.text) else f'({v.text})'}", None,
                   s.dyn or v.dyn, 1)


def literal(text):
    """(value, width, mask of x/z/? bits) of a based literal; the value has those bits 0."""
    m = re.fullmatch(r"(\d+)?\s*'\s*[sS]?([bodhBODH])\s*([\w?]+)", text)
    if not m:
        return None, None, 0
    bits = {"b": 1, "o": 3, "h": 4}.get(m[2].lower())
    digits = m[3].replace("_", "").lower()
    width = int(m[1]) if m[1] else 32
    if bits is None:
        return (int(digits), width, 0) if digits.isdigit() else (None, width, 1)
    value = mask = 0
    for d in digits:
        unknown = d in "xz?"
        value = value << bits | (0 if unknown else int(d, 16))
        mask = mask << bits | ((1 << bits) - 1 if unknown else 0)
    return value, width, mask


def split_not(v):
    """Condition text without a leading not, and whether one was removed."""
    text, negated = strip_outer(v.text), False
    while text[:1] == "!" or text[:1] == "~" and v.width == 1:
        rest = text[1:].strip()
        if not is_atom(rest):
            break
        text, negated = strip_outer(rest), not negated
    return text, negated


# ------------------------------------------------------------------ statement rewriting
def stmt_reads(s):
    return reads_of([s])


def wire_targets(s):
    """Targets a later statement in the same cycle would see change."""
    return {t for a in flat([s]) if isinstance(a, (Assign, Loop)) and not a.nonblocking
            for t in a.targets}


def definite(stmts):
    """Names certainly given a full value by a statement list."""
    out = set()
    for s in stmts:
        if isinstance(s, Assign):
            if s.whole:
                out |= s.targets
        elif isinstance(s, If):
            out |= definite(s.yes) & definite(s.no)
    return out


def read_before_set(stmts, mine, done):
    """A name in `mine` that is read where it may not have been assigned yet, or None."""
    for s in stmts:
        if isinstance(s, If):
            if bad := (s.cond.reads & mine) - done:
                return bad.pop()
            if bad := read_before_set(s.yes, mine, done) or read_before_set(s.no, mine, done):
                return bad
            done = done | definite(s.yes) & definite(s.no)
        else:
            if bad := (s.reads & mine) - done:
                return bad.pop()
            if s.whole:
                done = done | s.targets
    return None


def move_actions_up(stmts, special):
    """Put unconditional actions ahead of decisions where that cannot change the result."""
    out = []
    for s in stmts:
        if isinstance(s, If):
            out.append(If(s.cond, move_actions_up(s.yes, special), move_actions_up(s.no, special)))
            continue
        at = len(out)
        if not s.targets & special:
            first_if = next((i for i, o in enumerate(out) if isinstance(o, If)), len(out))
            blocked = any(
                targets_of([o]) & s.targets or wire_targets(o) & s.reads
                or not s.nonblocking and stmt_reads(o) & s.targets for o in out[first_if:])
            at = len(out) if blocked else first_if
        out.insert(at, s)
    return out


def move_next_state_down(stmts, special):
    """Decide the next state last, so that other decisions are not repeated for each outcome."""
    out = []
    for s in stmts:
        if isinstance(s, If):
            s = If(s.cond, move_next_state_down(s.yes, special), move_next_state_down(s.no, special))
        at = len(out)
        while at and targets_of([out[at - 1]]) and targets_of([out[at - 1]]) <= special \
                and not targets_of([s]) & special and not stmt_reads(s) & special \
                and not wire_targets(s) & stmt_reads(out[at - 1]):
            at -= 1
        out.insert(at, s)
    return out


# ------------------------------------------------------------------ the converter
class Fsm:
    """One attempt at converting a module, taking `reg` as its state register."""

    def __init__(self, module, reg):
        self.m, self.ev, self.reg = module, Evaluator(module), reg
        self.notes = []
        self.width = module.bits(reg)
        d = module.decls[reg]
        if not d.width is None and d.width.startswith("[") and not d.width.endswith(":0]"):
            raise Unsupported(f"State register '{reg}' does not end at bit 0")
        if d.array or not self.width:
            raise Unsupported(f"'{reg}' is not a vector or enum")
        self.owners = {}
        for dr in module.drivers:
            if dr.kind != "initial":
                for t in dr.targets:
                    self.owners.setdefault(t, []).append(dr)
        self.find_processes()
        self.find_reset()
        self.name_states()

    # ---- finding the parts
    def sole_driver(self, name, kinds):
        found = self.owners.get(name, [])
        return found[0] if len(found) == 1 and found[0].kind in kinds else None

    def leaves(self, name, dr):
        """Right sides that can reach a signal, looking through ?: operators."""
        out = []

        def look(n):
            if n.cls == "ParenthesizedExpression":
                look(n.nodes[0])
            elif n.cls == "ConditionalExpression":
                look(n.nodes[1])
                look(n.nodes[2])
            else:
                out.append(n)
        for s in flat(dr.body):
            if isinstance(s, Assign) and name in s.targets:
                look(s.rhs)
        return out

    def find_processes(self):
        self.ff = self.sole_driver(self.reg, ("ff",))
        if not self.ff:
            raise Unsupported(f"'{self.reg}' is not set by exactly one clocked always block")
        if any(isinstance(s, Opaque) and self.reg in s.targets for s in flat(self.ff.body)):
            raise Unsupported(f"'{self.reg}' is set inside a loop or other statement a chart "
                              "cannot show")
        self.next, self.comb = None, None
        for n in self.leaves(self.reg, self.ff):
            name = n.text
            if n.cls == "IdentifierName" and name != self.reg and name in self.m.decls:
                dr = self.sole_driver(name, ("comb", "assign", "init"))
                if dr is None or self.next not in (None, name):
                    raise Unsupported(f"The next state comes from '{name}', whose value does not "
                                      "follow from the current state")
                self.next, self.comb = name, dr
        self.special = {self.reg} | ({self.next} if self.next else set())
        for dr in {self.ff, self.comb} - {None}:
            dr.run = self.expand_choices(dr.body)

    def expand_choices(self, stmts):
        """state <= c ? A : B  becomes an if."""
        out = []
        for s in stmts:
            if isinstance(s, Assign) and s.targets & self.special:
                rhs = s.rhs
                while rhs.cls == "ParenthesizedExpression":
                    rhs = rhs.nodes[0]
                if rhs.cls == "ConditionalExpression":
                    pred, yes, no = rhs.nodes
                    s = If(Cond(pred), *(self.expand_choices([Assign(s.lhs, v, s.nonblocking)])
                                         for v in (yes, no)))
            elif isinstance(s, If):
                s = If(s.cond, self.expand_choices(s.yes), self.expand_choices(s.no))
            elif isinstance(s, Case):
                s = Case(s.head, s.subject, [(i, self.expand_choices(b)) for i, b in s.items], s.mode)
            out.append(s)
        return out

    def find_reset(self):
        edges = self.ff.edges
        body = self.ff.run
        choices = []
        if len(edges) == 2:
            for edge, sig in edges:
                level = int(edge == "posedge")
                if len(body) == 1 and isinstance(body[0], If) and sig in body[0].cond.reads:
                    choices.append((sig, level, "async"))
        elif len(edges) == 1:
            signals = {n for s in body if isinstance(s, If) for n in s.cond.reads}
            signals = sorted(signals, key=lambda n: (not RESET_NAME.search(n), n))
            choices = [(s, v, "sync") for s in signals if self.m.bits(s) == 1 for v in (1, 0)]
        for sig, level, kind in choices:
            clock = [e for e in edges if e[1] != sig]
            effects = self.reset_effects(body, sig, level)
            if len(clock) == 1 and effects and self.reg in effects:
                off = self.prune(body, {sig: (1 - level, 1, f"1'b{1 - level}")})
                if not any(isinstance(s, Assign) and self.reg in s.targets for s in off) \
                        or kind == "async" or RESET_NAME.search(sig):
                    break
        else:
            raise Unsupported(f"No reset was found for '{self.reg}'; a chart needs a reset state")
        if clock[0][0] != "posedge":
            raise Unsupported("The state register uses the falling clock edge, which charts do not "
                              "support")
        self.clock, self.reset, self.level, self.reset_kind = clock[0][1], sig, level, kind
        if self.m.decls.get(self.clock) is None or self.m.decls[self.clock].direction != "input":
            raise Unsupported(f"The clock '{self.clock}' is not an input of the module")
        self.reset_off = {sig: (1 - level, 1, f"1'b{1 - level}")}
        self.start = effects[self.reg]

    def state_value(self, s, env, before):
        """Value the state (or next-state) signal has after assignment s."""
        if len(s.targets) > 1 or s.lhs.cls not in ("IdentifierName", "IdentifierSelectName"):
            raise Unsupported(f"'{s.text()}' sets the state together with something else")
        if not s.whole:                                     # next[IDLE] = 1'b1
            sel = s.lhs.nodes[0].nodes[0] if len(s.lhs.nodes) == 1 else None
            index = self.ev.fold(sel.nodes[0], env).value if sel and sel.cls == "BitSelect" else None
            bit = self.ev.fold(s.rhs, env, root=True).value
            if None in (index, bit) or not isinstance(before, int):
                raise Unsupported(f"'{s.text()}' sets state bits in a way that does not settle")
            return before & ~(1 << index) | (bit & 1) << index
        rhs = s.rhs.text
        if re.fullmatch(r"(\d+)?'[sS]?[bodhBODH]?[xX]+", rhs.replace(" ", "")):
            return UNKNOWN
        if rhs == "'1":
            return (1 << self.width) - 1
        if rhs == self.next and self.next in env and env[self.next][0] == UNKNOWN:
            return UNKNOWN
        v = self.ev.fold(s.rhs, env, root=True)
        if v.value is None:
            raise Unsupported(f"The next state comes from '{strip_outer(v.text)}', which is not a "
                              "fixed state")
        return v.value & ((1 << self.width) - 1)

    def reset_effects(self, body, sig, level):
        """What reset assigns, with the state register's value, or None if that is not fixed."""
        out = {}
        for s in self.prune(body, {sig: (level, 1, f"1'b{level}")}):
            if self.reg in targets_of([s]):
                if not isinstance(s, Assign) or any(n in self.m.decls for n in s.reads):
                    return None
                try:
                    out[self.reg] = self.state_value(s, {}, out.get(self.reg))
                except Unsupported:
                    return None
        return None if out.get(self.reg) is None else out

    def name_states(self):
        """Which constants name which state values."""
        order = dict(self.m.enum_members(self.reg))
        self.is_enum = bool(order)
        bits = {}

        def note(n):
            while n.cls == "ParenthesizedExpression":
                n = n.nodes[0]
            name = n.toks[-1].text
            if n.cls in ("IdentifierName", "ScopedName") and name not in self.m.decls \
                    and (c := self.m.const(name)):
                order.setdefault(name, c[0])

        def about_state(n):
            return n.cls == "IdentifierName" and n.text in self.special
        for v in self.special:
            for n in self.leaves(v, self.ff if v == self.reg else self.comb):
                note(n)
        for member in self.m.members:
            for n in member.walk():
                if n.cls == "CaseStatement" and about_state(n.nodes[0]):
                    for item in n.find("StandardCaseItem"):
                        if any(item is k for k in n.nodes):
                            for i in item.nodes[:-1]:
                                note(i)
                elif n.cls == "BinaryExpression" and n.words[0] in COMPARE:
                    for a, b in (n.nodes, n.nodes[::-1]):
                        if about_state(a):
                            note(b)
                elif n.cls == "IdentifierSelectName" and n.toks[0].text in self.special \
                        and len(n.nodes) == 1 and len(n.nodes[0].nodes) == 1 \
                        and n.nodes[0].nodes[0].cls == "BitSelect":
                    index = n.nodes[0].nodes[0].nodes[0]
                    if index.cls == "IdentifierName" and (c := self.m.const(index.text)):
                        bits.setdefault(1 << c[0], index.text)
        self.names = {}
        for name, value in order.items():
            self.names.setdefault(value, name)
        self.state_params = set(self.names.values())
        self.known = [v for v in self.names]            # states with names, reached or not
        taken = {t.text for member in self.m.members for t in member.toks} | set(self.m.decls)
        for value, index in bits.items():               # one-hot: state[IDLE]
            if value not in self.names:
                name = "S_" + index
                while name in taken:
                    name += "_"
                self.names[value] = name
        self.prefix = "S"
        while any(re.fullmatch(self.prefix + r"\d+", t) for t in taken):
            self.prefix += "T_"

    def state_name(self, value):
        return self.names.setdefault(value, f"{self.prefix}{value}")

    def state_env(self, value):
        return {self.reg: (value, self.width, self.state_name(value))}

    # ---- fixing the state
    def prune(self, stmts, env):
        """Drop branches settled by env; case statements become if chains."""
        out = []
        for s in stmts:
            if isinstance(s, Case):
                branches, last = [], []
                for items, body in s.items:
                    if items is None:
                        last = body
                for items, body in s.items:
                    if items is None:
                        continue
                    c = Cond(s.subject, items, s.mode)
                    v = self.ev.cond(c, env)
                    if v.settled:
                        if v.value:
                            last = body
                            break
                        continue
                    branches.append((c, body))
                tail = self.prune(last, env)
                for c, body in reversed(branches):
                    c.bound = dict(env)
                    tail = [If(c, self.prune(body, env), tail)]
                out += tail
            elif isinstance(s, If):
                v = self.ev.cond(s.cond, env)
                if v.settled:
                    out += self.prune(s.yes if v.value else s.no, env)
                else:
                    c = Cond(s.cond.node, s.cond.items, s.cond.mode, {**env, **s.cond.bound})
                    out.append(If(c, self.prune(s.yes, env), self.prune(s.no, env)))
            else:
                out.append(s)
        return out

    # ---- choosing what the chart shows
    def expressible(self, s):
        """Can a chart show this one statement or condition?"""
        if isinstance(s, Loop):
            # a loop variable shared with other code has to stay with that code
            if s.outer and any(s.outer in d.reads | d.targets for d in self.m.drivers):
                return False
            try:
                return len(parse_actions(s.action(s.node.text))) == 1
            except ParseError:
                return False
        if isinstance(s, Opaque):
            return False
        try:
            if isinstance(s, Assign):
                parse_action(s.text().rstrip(";"))
            elif isinstance(s, If):
                parse_expr(s.cond.node.text)
            else:
                for n in (s.subject, *(i for items, _ in s.items for i in items or ())):
                    if n.cls != "ValueRangeExpression":
                        parse_expr(n.text)
        except ParseError:
            return False
        return True

    def drawable(self, name, dr):
        d = self.m.decls.get(name)
        return (d is not None and d.width is not None and d.direction != "input"
                and self.owners.get(name) == [dr])

    def choose(self):
        """Split every driver into what the chart shows and what stays as other logic."""
        self.shown = {}                 # driver -> names the chart drives from it
        self.reset_values = {}
        self.join_next_values()
        for dr in self.m.drivers:
            if dr.kind == "ff":
                self.choose_ff(dr)
            elif dr.kind in ("comb", "assign", "init") and not (dr.targets <= set(self.joined)):
                self.choose_comb(dr)
            elif dr.targets and dr.targets <= set(self.joined):
                self.shown[dr] = set(dr.targets)
        self.order_comb()

    def choose_ff(self, dr):
        main = dr is self.ff
        stmts = getattr(dr, "run", None) or dr.body
        resets = any(sig == self.reset for _, sig in dr.edges)
        fits = (("posedge", self.clock) in dr.edges and len(dr.edges) == 1 + resets
                and (not resets or self.reset_kind == "async")
                and all(isinstance(s, Opaque) and not s.blocking
                        or isinstance(s, Assign) and s.nonblocking or isinstance(s, (If, Case))
                        for s in flat(stmts)))
        if not main and not fits:
            return
        if not fits:
            raise Unsupported(f"The always block of '{self.reg}' mixes in blocking assignments")
        effects = {}
        starts = {t for d in self.m.drivers if d.kind == "initial" for t in d.targets}
        if self.reset in reads_of(stmts):
            if self.reset_kind == "async" and not resets:
                return
            effects = self.reset_effects_any(stmts)
        keep = set()
        for t in dr.targets - {self.reg}:
            part = keep_targets(stmts, {t})
            if not self.drawable(t, dr) or not all(map(self.expressible, flat(part))):
                continue
            if t in effects and effects[t] is None:
                continue
            if t not in effects and (t in starts or self.m.decls[t].initial):
                continue                    # its power-up value matters, so leave it where it is
            if not reads_of(part) & self.special and t not in self.joined.values():
                continue
            keep.add(t)
        # an assignment to {a, b} goes wholly one way
        while True:
            split = {t for s in flat(stmts) if isinstance(s, (Assign, Loop))
                     and s.targets & keep
                     and s.targets - keep - {self.reg} for t in s.targets}
            if not split & keep:
                break
            keep -= split
        for t in keep:
            # a register the reset branch leaves out keeps its value during reset
            self.reset_values[t] = self.default_text(effects[t]) if effects.get(t) \
                else "hold" if self.holds_in_reset(stmts, t) else "none"
        if main:
            keep.add(self.reg)
        if keep:
            self.shown[dr] = keep

    def holds_in_reset(self, stmts, name):
        on = {self.reset: (self.level, 1, f"1'b{self.level}")}
        return self.reset in reads_of(keep_targets(stmts, {name})) \
            and name not in targets_of(self.prune(stmts, on))

    def reset_effects_any(self, stmts):
        saved, self.reg = self.reg, None
        try:
            out = {}
            for s in self.prune(stmts, {self.reset: (self.level, 1, f"1'b{self.level}")}):
                value = s.rhs if isinstance(s, Assign) and s.whole else \
                    self.cleared_by(s) if isinstance(s, Loop) else None
                if value is not None and (not s.nonblocking
                                          or any(n in self.m.decls for n in names(value))):
                    value = None
                for t in targets_of([s]):
                    out[t] = value
            return out
        finally:
            self.reg = saved

    def cleared_by(self, loop):
        """Value node if nested loops give every element of an array the same value, else None."""
        node, limits = loop.node, []
        while True:
            parts = re.fullmatch(r"for \((?:int |integer )?(\w+) = 0; \1 < (.+); (?:\1\+\+|\+\+\1"
                                 r"|\1 = \1 \+ 1|\1 \+= 1)\)", head_text(node))
            if not parts:
                return None
            limits.append((parts[1], self.ev.fold(node.nodes[1].nodes[1], {}).value))
            stmt = lower(node.nodes[-1])
            if len(stmt) != 1:
                return None
            if not isinstance(stmt[0], Loop):
                break
            node = stmt[0].node
        a, variables = stmt[0], [v for v, _ in limits]
        if not isinstance(a, Assign) or len(set(variables)) != len(variables) \
                or set(variables) & set(names(a.rhs)):
            return None
        name = a.lhs.toks[0].text
        if a.lhs.text.replace(" ", "") != name + "".join(f"[{v}]" for v in variables):
            return None
        t = self.m.sem_type(name)
        for _, limit in limits:
            if t is None or not t.isUnpackedArray:
                return None
            size = t.canonicalType.range
            if limit != size.width or min(size.left, size.right) != 0:
                return None
            t = t.canonicalType.elementType
        return None if t.isUnpackedArray else a.rhs

    def default_text(self, node):
        text = strip_outer(node.text)
        if pattern := re.fullmatch(r"'\{\s*default\s*:\s*(.+)\}", text):
            text = pattern[1].strip()       # an array with the same value everywhere
        return "" if re.fullmatch(r"'0|0|\d+'[sS]?[bodhBODH]0+", text) else text

    def join_next_values(self):
        """Find pairs like  cnt_next = ...;  cnt <= cnt_next;  and treat them as one register."""
        self.joined = {}                # cnt_next -> cnt
        mentions = Counter(t.text for m in self.m.members for t in m.toks if t.is_id)
        for dr in self.m.drivers:
            if dr.kind != "ff" or not any(t.text == self.reg for d in (self.ff, self.comb) if d
                                          for t in self.m.members[d.member].toks):
                continue
            run = self.prune(dr.body, self.reset_off)
            for s in run:
                if not (isinstance(s, Assign) and s.whole and s.nonblocking
                        and s.rhs.cls == "IdentifierName"):
                    continue
                new, reg = s.rhs.text, s.lhs.text
                src = self.sole_driver(new, ("comb",))
                d = self.m.decls.get(new)
                if reg in self.special or src is None or not d or d.direction != "internal" \
                        or not d.plain or not self.drawable(reg, dr) \
                        or not reads_of(src.body) & self.special:
                    continue
                sets = [a for a in flat(src.body) if isinstance(a, Assign) and new in a.targets]
                # declared once, read once here, and otherwise only assigned
                if mentions[new] != 2 + len(sets) or any(len(a.targets) > 1 for a in sets):
                    continue
                if sum(reg in x.targets for x in flat(run) if isinstance(x, Assign)) == 1:
                    self.joined[new] = reg

    def choose_comb(self, dr):
        must = dr is self.comb
        stmts = getattr(dr, "run", None) or dr.body
        if not must and not reads_of(stmts) & self.special:
            return
        for t in sorted(dr.targets - self.special):
            if t in self.joined:
                continue
            if not self.drawable(t, dr):
                if must:
                    self.split_off(dr, stmts)
                    return
                return
        ok = all(map(self.expressible, flat(stmts))) \
            and not any(isinstance(s, (Assign, Loop)) and s.nonblocking for s in flat(stmts))
        if not ok:
            if must:
                self.split_off(dr, stmts)
            return
        self.shown[dr] = set(dr.targets)

    def split_off(self, dr, stmts):
        """Keep only the next state from an always block whose other outputs cannot be shown."""
        mine = {self.next}
        part = keep_targets(stmts, mine)
        rest = keep_targets(stmts, dr.targets - mine)
        if any(isinstance(s, Assign) and s.nonblocking for s in flat(part)):
            raise Unsupported(f"'{self.next}' is set with '<=' in a combinational block")
        if not all(map(self.expressible, flat(part))) or reads_of(part) & (dr.targets - mine) \
                or any(isinstance(s, Assign) and s.targets & mine for s in flat(rest)):
            raise Unsupported(f"The always block that sets '{self.next}' uses statements a chart "
                              "cannot show")
        self.shown[dr] = mine

    def order_comb(self):
        """Writers before readers; a block in a circular dependency goes to other logic."""
        waiting = [d for d in self.shown if d.kind != "ff"]
        self.comb_order = []
        while waiting:
            sets = {d: self.shown[d] for d in waiting}
            ready = [d for d in waiting if not any(
                d is not o and self.needs(d) & sets[o] for o in waiting)]
            if ready:
                # put the next-state block as late as possible
                ready.sort(key=lambda d: d is self.comb)
                self.comb_order.append(ready[0])
                waiting.remove(ready[0])
                continue
            victim = next(d for d in waiting if d is not self.comb
                          and not d.targets & set(self.joined))
            waiting.remove(victim)
            del self.shown[victim]

    def needs(self, d):
        return reads_of(keep_targets(d.body, self.shown[d]))

    # ---- defaults of combinational signals
    def take_defaults(self, dr):
        """Constant assignments at the top of an always block become default values."""
        body = keep_targets(getattr(dr, "run", None) or dr.body, self.shown[dr])
        top, seen, read = [], set(), set()
        for i, s in enumerate(body):
            if isinstance(s, Loop) and (value := self.cleared_by(s)) is not None:
                name = next(iter(s.targets))
                if dr.kind == "comb" and name not in seen | read and not s.nonblocking \
                        and not any(n in self.m.decls for n in names(value)):
                    self.defaults[name] = value             # every element starts out the same
                    continue
            if not isinstance(s, Assign):
                top += body[i:]
                break
            name = next(iter(s.targets))
            if s.whole and s.rhs.text == self.joined.get(name):
                self.held.add(name)                         # cnt_next = cnt
            elif s.whole and name not in self.special and name not in seen | read \
                    and dr.kind == "comb" and name not in self.joined \
                    and not any(n in self.m.decls for n in s.reads):
                self.defaults[name] = s.rhs
            else:
                seen |= s.targets
                read |= s.reads
                top.append(s)
        return top

    def is_default(self, s, env):
        """Does this assignment only repeat the default?"""
        name = s.lhs.text
        if s.nonblocking:
            return s.rhs.text == name
        if name in self.joined:
            return s.rhs.text == self.joined[name]
        node = self.defaults.get(name)
        here = self.ev.fold(s.rhs, env, root=True)
        if node is None:
            return here.value == 0
        default = self.ev.fold(node, {})
        return here.text == default.text or here.value is not None and here.value == default.value

    def drop_defaults(self, stmts, touched, env):
        out = []
        for s in stmts:
            if isinstance(s, If):
                a, b = set(touched), set(touched)
                yes, no = self.drop_defaults(s.yes, a, env), self.drop_defaults(s.no, b, env)
                touched |= a | b
                if yes or no:
                    out.append(If(s.cond, yes, no))
            elif s.whole and not s.targets & (touched | self.special) and self.is_default(s, env):
                continue
            else:
                touched |= s.targets
                out.append(s)
        return out

    def check_comb(self, dr, stmts, body):
        """Raise if an output of a combinational block is not set on every path of a state."""
        settled = set(self.defaults) | self.held
        mine = self.shown[dr]
        missing = mine - definite(stmts) - settled
        if dr.kind != "comb":
            missing = set()
        if missing:
            raise Unsupported(f"'{min(missing)}' is not set on every path, so it is a latch")
        if bad := read_before_set(stmts, mine, settled):
            raise Unsupported(f"'{bad}' is read before it is set")

    # ---- building the steps of one state
    def statements(self, value):
        """Everything the chart does in one state, in an order that gives the same result."""
        env = self.state_env(value)
        out = []
        for dr in self.comb_order:
            part = self.prune(self.bodies[dr], env)
            self.check_comb(dr, part, self.bodies[dr])
            out += part
        for dr, keep in self.shown.items():
            if dr.kind == "ff":
                body = keep_targets(getattr(dr, "run", None) or dr.body, keep)
                out += self.prune(self.prune(body, self.reset_off), env)
        out = [s for s in out if not (isinstance(s, Assign) and s.rhs.text in self.joined)]
        out = self.drop_defaults(out, set(), env)
        return move_next_state_down(move_actions_up(out, self.special), self.special)

    def prepare(self):
        self.defaults, self.held, self.bodies = {}, set(), {}
        for dr in self.comb_order:
            self.bodies[dr] = self.take_defaults(dr)

    def steps(self, value):
        """Remembering earlier answers removes repeated questions but can also split paths that
        would have met again, so try it both ways and keep the smaller drawing."""
        stmts = self.statements(value)
        results = []
        for use_facts in (True, False):
            try:
                results.append(Walk(self, value, use_facts).run(stmts))
            except TooBig:
                pass
        return min(results, key=lambda r: count_steps(r[0]))

    def discover(self):
        """Steps of every state, following arrows from the reset state."""
        self.graphs = {}
        mask = (1 << self.width) - 1
        queue = [self.start & mask]
        extra = [v for v in self.known if v <= mask]
        while queue or extra:
            value = queue.pop(0) if queue else extra.pop(0)
            if value in self.graphs:
                continue
            if len(self.graphs) >= MAX_STATES:
                raise Unsupported(f"'{self.reg}' takes too many values to be a state register")
            graph, targets = self.steps(value)
            self.graphs[value] = graph
            queue += targets
        if len(self.graphs) < 2 and not self.is_enum:
            raise Unsupported(f"'{self.reg}' never changes state")

    # ---- result
    def convert(self):
        self.choose()
        self.notes_before = list(self.notes)
        try:
            self.prepare()
            self.discover()
        except Unsupported:
            # Retry with the least the chart needs; everything else becomes other logic.
            optional = [d for d in self.shown if d not in (self.ff, self.comb)
                        and not d.targets & set(self.joined)]
            if not optional:
                raise
            for d in optional:
                del self.shown[d]
            self.order_comb()
            self.prepare()
            self.discover()
        return self.build_chart()

    def build_chart(self):
        m = self.m
        out_port = m.decls[self.reg].direction == "output"
        taken = set(m.decls) | {p[0] for p in m.params}
        self.var = self.reg
        if out_port:
            self.var = "fsm_state"
            while self.var in taken:
                self.var += "_q"
        self.rename = {}
        if self.next:
            self.rename[self.next] = self.var + "_next"
        if not out_port and self.var != self.reg:
            self.rename[self.reg] = self.var
        registers = {t for d, keep in self.shown.items() if d.kind == "ff" for t in keep}
        for r in registers - {self.reg}:
            clash = r + "_next"
            if clash in m.decls and clash not in self.joined and clash not in self.rename:
                if m.decls[clash].direction != "internal":
                    raise Unsupported(f"Port '{clash}' has a name asm2rtl needs for register '{r}'")
                self.rename[clash] = clash + "_value"
        self.check_next_state_use()

        chart = Chart(module=m.name, clock=self.clock, reset=self.reset, state_var=self.var)
        chart.reset_style = f"{self.reset_kind}_{'high' if self.level else 'low'}"
        chart.internal_reset = m.decls[self.reset].direction != "input"
        self.add_signals(chart, registers)
        self.add_blocks(chart)
        self.set_codes(chart)
        chart.other_logic = self.other_logic(out_port)
        mentioned = names_in_code(chart.other_logic)
        assigned = collect_usage(chart)[0].regs
        for sig in chart.signals:
            if sig.value in ("none", "hold") and sig.name not in assigned:
                sig.value = ""          # a register that is only ever given its own value
            if sig.external and sig.name not in mentioned:
                sig.external = False
                self.notes.append(f"Output {sig.name} is never driven in the original")
        self.add_parameters(chart)
        if chart.internal_reset and self.reset in registers:
            raise Unsupported("The state machine drives its own reset")
        errors = [p.message for p in validate(chart) if p.severity == "error"]
        if errors:
            raise Unsupported("The result is not a valid chart: " + "; ".join(errors[:3]))
        arrange(chart)
        return chart

    def check_next_state_use(self):
        """Code outside the chart may only read the next state if it always becomes the state."""
        if not self.next:
            return
        outside = False
        for d in self.m.drivers:
            if d.kind == "initial":
                continue
            shown = self.shown.get(d, set())
            rest = d.targets - shown - set(self.joined)
            reads = d.reads if not shown else reads_of(keep_targets(d.body, rest))
            outside |= self.next in reads
        if self.m.decls[self.next].direction == "output":
            raise Unsupported(f"The next state '{self.next}' is an output port")
        run = self.prune(keep_targets(self.ff.run, {self.reg}), self.reset_off)
        simple = len(run) == 1 and isinstance(run[0], Assign) and run[0].rhs.text == self.next
        if outside and not simple:
            raise Unsupported(f"'{self.next}' is used by logic outside the state machine")

    def show(self, text):
        """Apply renames to expression text."""
        if not self.rename:
            return text
        return re.sub(r"(?<![\w$'.])[A-Za-z_]\w*", lambda t: self.rename.get(t[0], t[0]), text)

    def add_signals(self, chart, registers):
        wires = {t for d, keep in self.shown.items() if d.kind != "ff" for t in keep}
        for d in self.m.decls.values():
            name = d.name
            if name in (self.clock, self.reset) and d.direction == "input":
                continue
            driven = name in registers and name != self.reg or name in wires - self.special \
                and name not in self.joined
            if d.direction == "internal" and not driven:
                continue
            value = ""
            if driven and name in registers:
                value = self.reset_values[name]
            elif driven and name in self.defaults:
                value = self.default_text(self.defaults[name])
            value = self.m.settle(value)
            chart.signals.append(Signal(self.rename.get(name, name), d.direction, d.width, d.signed,
                                        value, d.array, d.direction == "output" and not driven))
            if driven and d.initial:
                self.notes.append(f"The power-up value of {name} was dropped; it has its reset value")
        order = {"input": 0, "output": 1, "internal": 2}
        chart.signals.sort(key=lambda s: order[s.direction])

    def add_blocks(self, chart):
        blocks = {v: chart.add_block(STATE, name=self.state_name(v)) for v in self.graphs}
        chart.reset_state = blocks[self.start & ((1 << self.width) - 1)].id
        for value, root in self.graphs.items():
            uses, stack, seen = Counter([root]), [root], {root}
            while stack:
                for n in stack.pop().after:
                    uses[n] += 1
                    if n not in seen:
                        seen.add(n)
                        stack.append(n)

            def gather(step):
                """An action step and the ones after it that nothing else leads to."""
                lines = [step.text]
                while step.after[0].kind == "act" and uses[step.after[0]] == 1:
                    step = step.after[0]
                    lines.append(step.text)
                return "\n".join(map(self.show, lines)), step.after[0]
            made = {}

            def place(step):
                if step.kind == "goto":
                    return blocks[step.text].id
                if step not in made:
                    if step.kind == "act":
                        text, after = gather(step)
                        made[step] = chart.add_block(OUTPUT, actions=text).id
                        chart.connect(made[step], "out", place(after))
                    else:
                        made[step] = chart.add_block(DECISION, cond=self.show(step.text)).id
                        chart.connect(made[step], "true", place(step.after[0]))
                        chart.connect(made[step], "false", place(step.after[1]))
                return made[step]
            state = blocks[value]
            if root.kind == "act":
                state.actions, root = gather(root)
            chart.connect(state.id, "out", place(root))

    def set_codes(self, chart):
        """Keep the original codes, since other logic or a debug port may look at them."""
        by_name = {self.state_name(v): v for v in self.graphs}
        values = [by_name[b.name] for b in chart.ordered_states()]
        for enc in ("binary", "onehot", "gray"):
            if state_codes(chart.ordered_states(), enc) == (self.width, values):
                chart.encoding = enc
                return
        chart.encoding = "custom"
        for b in chart.states():
            b.code = f"{self.width}'d{by_name[b.name]}"

    def add_parameters(self, chart):
        code = names_in_code(chart.other_logic)
        for name, value, kind, local, member in self.m.params:
            if name in self.state_params and name in {b.name for b in chart.states()}:
                continue
            if member is not None and name in self.copied_params:
                continue
            plain = self.m.plain_type(kind)
            if kind.cls == "NamedType" and plain:
                text = f"logic{' signed' if plain[1] else ''}"
                if plain[0] != "1":
                    text += f" {plain[0]}" if plain[0][0] == "[" else f" [({plain[0]})-1:0]"
            else:
                text = self.m.settle(kind.text)
            chart.parameters.append(Parameter(name, value, text, local))

    # ---- logic that stays as code
    def other_logic(self, out_port):
        m = self.m
        out = [i if i.endswith(";") else i + ";" for i in m.imports]
        gone = set(self.joined) | self.special | {t for keep in self.shown.values() for t in keep}
        self.copied_params = set()
        wild = [i for i, n in enumerate(m.members) if n.cls == "HierarchyInstantiation"
                and is_wildcard_connection(n)]
        if wild and set(self.rename) | set(self.joined):
            names_ = sorted(set(self.rename) | set(self.joined))
            self.notes.append(f"An instance uses .* connections; check that it does not rely on "
                              f"{', '.join(names_)}, which no longer exist under that name")
        enum_member = self.state_typedef()
        if enum_member is not None:
            self.rename[m.members[enum_member].words[1]] = self.var + "_t"
        for i, n in enumerate(m.members):
            drivers = [d for d in m.drivers if d.member == i]
            text = None
            if n.cls == "PortDeclaration" or i == enum_member:
                continue
            if n.cls == "ParameterDeclarationStatement":
                text = self.odd_parameters(i, n)
            elif n.cls in ("DataDeclaration", "NetDeclaration"):
                text = self.other_declaration(i, n, gone)
            elif n.cls == "ContinuousAssign":
                left = [d for d in drivers if d not in self.shown]
                if len(left) == len(drivers):
                    text = m.member_text(i, self.rename)
                elif left:
                    text = "\n".join(f"assign {code_text(d.body[0].lhs.toks, self.rename)} = "
                                     f"{code_text(d.body[0].rhs.toks, self.rename)};" for d in left)
            elif n.cls == "ProceduralBlock":
                text = self.other_process(i, n, drivers[0], gone)
            else:
                text = m.member_text(i, self.rename)
            if text:
                out.append(text)
        if out_port:
            out.append(f"assign {self.reg} = {self.var};")
        text = ""
        for t in map(tidy, out):
            # set processes, functions and commented sections apart
            text += ("\n" if text and (t.startswith("//") or "\n" in t) else "") + t + "\n"
        return text

    def state_typedef(self):
        if not self.is_enum:
            return None
        t = self.m.sem_type(self.reg)
        found = self.m.typedefs.get(str(t).split("::")[-1].split(".")[-1])
        return found[0] if found and found[1].cls == "EnumType" else None

    def odd_parameters(self, i, n):
        """A localparam the parameter table cannot hold, such as one with a typedef cast."""
        mine = [p for p in self.m.params if p[4] == i]
        typedefs = set(self.m.typedefs)
        for name, value, kind, local, _ in mine:
            try:
                simple = not set(parse_expr(value)) & typedefs
            except ParseError:
                simple = False
            if not simple and local and name not in self.state_params:
                self.copied_params |= {p[0] for p in mine}
                return self.m.member_text(i, self.rename)
            if not simple:
                raise Unsupported(f"Parameter '{name}' has a value charts do not support")
        return None

    def other_declaration(self, i, n, gone):
        items = [d for d in n.nodes if d.cls == "Declarator"]
        left = [d for d in items if d.toks[0].text not in gone
                and self.m.decls[d.toks[0].text].direction == "internal"
                and not (d.toks[0].text == self.reset)]
        if not left:
            return None
        if len(left) == len(items):
            kind = n.child("EnumType")
            if not (kind and self.is_enum and self.shares_enum(left)):
                return self.m.member_text(i, self.rename)
        head = [k for k in n.kids if not (isinstance(k, Node) and k.cls == "Declarator")
                and k not in n.kids[n.kids.index(items[0]):]]
        toks = [t for k in head for t in (k.toks if isinstance(k, Node) else [k])]
        text = code_text(toks, self.rename)
        if n.child("EnumType") and self.is_enum and self.shares_enum(left):
            text = self.var + "_t"
        return f"{text} {', '.join(code_text(d.toks, self.rename) for d in left)};"

    def shares_enum(self, declarators):
        mine = self.m.enum_members(self.reg)
        return any(self.m.enum_members(d.toks[0].text) == mine for d in declarators)

    def other_process(self, i, n, dr, gone):
        if dr.kind == "initial":
            if not dr.targets & gone:
                return self.m.member_text(i, self.rename)
            self.notes.append("An initial block was dropped for "
                              f"{', '.join(sorted(dr.targets & gone))}; the reset sets the start value")
            body, rest = dr.body, dr.targets - gone
            if not rest:
                return None
            if any(isinstance(s, Opaque) and s.targets & gone for s in flat(body)):
                raise Unsupported("An initial block sets both chart signals and others in a loop")
        elif dr not in self.shown:
            return self.m.member_text(i, self.rename)
        else:
            body, rest = dr.body, dr.targets - self.shown[dr] - set(self.joined)
            if not rest:
                return None
        head = next(w for w in n.words if w.startswith(("always", "initial")))
        stmt = n.nodes[-1]
        if stmt.cls == "TimingControlStatement":
            head += " " + code_text(stmt.nodes[0].toks, self.rename)
        lines = write_statements(keep_targets(body, rest), self.rename)
        return "\n".join([f"{head} begin", *lines, "end"])


def tidy(text):
    """Remove the common indentation; the first line often has none of its own."""
    lines = [ln.rstrip() for ln in text.expandtabs(4).split("\n")]
    pads = [len(ln) - len(ln.lstrip()) for ln in lines if ln]
    cut = min(pads, default=0)
    return "\n".join(ln[cut:] for ln in lines)


# ------------------------------------------------------------------ steps of one state
def head_text(loop):
    """for (...) of a loop, with its spacing made uniform."""
    text = code_text([t for k in loop.kids[:-1] for t in (k.toks if isinstance(k, Node) else [k])])
    text = re.sub(r"\s*(<=|>=|==|\+=|<|=|;)\s*", r" \1 ", text).replace(" ;", ";")
    return re.sub(r"^for\s*\(\s*", "for (", " ".join(text.split())).replace(" )", ")")


class TooBig(Exception):
    pass


class Step:
    """goto (text is the state value), act (one action) or ask (a condition; after = yes, no)."""
    __slots__ = ("kind", "text", "after")

    def __init__(self, kind, text, after):
        self.kind, self.text, self.after = kind, text, after


def count_steps(root):
    seen, stack = {root}, [root]
    while stack:
        for n in stack.pop().after:
            if n not in seen:
                seen.add(n)
                stack.append(n)
    return len(seen)


class Rest:
    """A linked list of statements still to do; shared, so equal remainders are the same object."""
    __slots__ = ("stmt", "then", "reads")

    def __init__(self, stmt, then):
        self.stmt, self.then = stmt, then
        self.reads = stmt_reads(stmt) | (then.reads if then else frozenset())


class Walk:
    """Follow the statements of one state along every path.

    Paths that have the same work left, the same next state and the same relevant answers meet
    again, so the result is a graph whose branches rejoin the way a hand-drawn chart does.
    """

    def __init__(self, fsm, value, use_facts):
        self.f, self.value, self.use_facts = fsm, value, use_facts
        self.rests, self.memo, self.made, self.targets = {}, {}, {}, []
        self.budget = MAX_STEPS * (1 if use_facts else 20)

    def run(self, stmts):
        root = self.follow(self.chain(stmts, None), None, self.value, frozenset())
        return root, self.targets

    def chain(self, stmts, then):
        for s in reversed(stmts):
            key = id(s), id(then)
            if key not in self.rests:
                self.rests[key] = Rest(s, then)
            then = self.rests[key]
        return then

    def step(self, kind, text, *after):
        key = kind, text, after
        if key not in self.made:
            self.made[key] = Step(kind, text, after)
        return self.made[key]

    def follow(self, rest, nxt, state, facts):
        """nxt: value of the next-state signal so far; state: value the register will take."""
        if rest is None:
            if state == UNKNOWN or state is None:
                raise Unsupported(f"State {self.f.state_name(self.value)} has a path on which the "
                                  "next state is not set")
            if state not in self.targets:
                self.targets.append(state)
            return self.step("goto", state)
        facts = frozenset(f for f in facts if f[2] & rest.reads)
        key = id(rest), nxt, state, frozenset(f[:2] for f in facts)
        if key not in self.memo:
            self.budget -= 1
            if self.budget < 0:
                if self.use_facts:
                    raise TooBig
                raise Unsupported(f"State {self.f.state_name(self.value)} has too many paths to draw")
            self.memo[key] = self._follow(rest, nxt, state, facts)
        return self.memo[key]

    def env(self, nxt):
        env = self.f.state_env(self.value)
        if self.f.next:
            name = self.f.state_name(nxt) if isinstance(nxt, int) else ""
            env[self.f.next] = (nxt, self.f.width, name)
        return env

    def _follow(self, rest, nxt, state, facts):
        s, f, env = rest.stmt, self.f, self.env(nxt)
        if isinstance(s, Loop):
            if not s.nonblocking:
                facts = frozenset(x for x in facts if not x[2] & s.targets)
            text = s.action(f.ev.rebuild(s.node, env).text)
            return self.step("act", text, self.follow(rest.then, nxt, state, facts))
        if isinstance(s, Assign):
            if s.targets & f.special:
                name = next(iter(s.targets))
                before = nxt if name == f.next else state
                value = f.state_value(s, env, before)
                if name == f.next:
                    return self.follow(rest.then, value, state, facts)
                return self.follow(rest.then, nxt, value, facts)
            if not s.nonblocking:
                facts = frozenset(x for x in facts if not x[2] & s.targets)
            return self.step("act", self.action(s, env), self.follow(rest.then, nxt, state, facts))

        v = f.ev.cond(s.cond, env)
        if v.settled:
            return self.follow(self.chain(s.yes if v.value else s.no, rest.then), nxt, state, facts)
        text, negated = split_not(v)
        yes, no = (s.no, s.yes) if negated else (s.yes, s.no)
        known = next((x[1] for x in facts if x[0] == text), None)
        if known is not None:
            return self.follow(self.chain(yes if known else no, rest.then), nxt, state, facts)
        used = frozenset(names_in_code(text))
        results = []
        for answer, body in ((True, yes), (False, no)):
            more = facts | {(text, answer, used)} if self.use_facts else facts
            results.append(self.follow(self.chain(body, rest.then), nxt, state, more))
        if results[0] is results[1]:
            return results[0]
        return self.step("ask", text, *results)

    def action(self, s, env):
        f = self.f
        rhs = strip_outer(f.ev.fold(s.rhs, env, root=True).text)
        name = s.lhs.text
        joined = s.whole and name in f.joined or s.lhs.toks[0].text in f.joined
        lhs = self.left_side(s.lhs, env)
        if joined:
            lhs = f.joined[s.lhs.toks[0].text] + lhs[len(s.lhs.toks[0].text):]
        if s.nonblocking or joined:
            return f"{lhs} <= {rhs}"
        if s.whole and f.m.bits(name) == 1 and rhs in ("1'b1", "1", "1'h1", "1'd1", "'1"):
            return lhs
        return f"{lhs} = {rhs}"

    def left_side(self, n, env):
        if n.cls == "IdentifierName":
            return n.text
        if n.cls == "ConcatenationExpression":
            return "{" + ", ".join(self.left_side(k, env) for k in n.nodes) + "}"
        return n.toks[0].text + "".join(self.f.ev.fold(k, env).text for k in n.nodes)


# ------------------------------------------------------------------ finding the state register
def candidates(m):
    """Registers that might be the state, most likely first."""
    scores = {}
    subjects = {n.nodes[0].text for member in m.members for n in member.walk()
                if n.cls == "CaseStatement"}
    for dr in m.drivers:
        if dr.kind != "ff":
            continue
        for name in dr.targets:
            d = m.decls.get(name)
            if d is None or d.array:
                continue
            rhs = [s.rhs for s in flat(dr.body) if isinstance(s, Assign) and name in s.targets
                   and s.whole]
            plain = [n.text for n in rhs if n.cls == "IdentifierName"]
            wires = [w for w in plain if w in m.decls]
            constants = [w for w in plain if w not in m.decls]
            score = 4 * bool(m.enum_members(name)) + 3 * bool(STATE_NAME.search(name))
            score += 2 * (name in subjects or any(w in subjects for w in wires))
            score += 2 * bool(constants)
            score -= 3 * any(n.cls == "BinaryExpression" for n in rhs)
            if score >= 2:
                scores[name] = score
    return sorted(scores, key=lambda n: -scores[n])


def convert_module(m, state=None):
    """Return (chart, notes)."""
    if state is not None:
        if state not in m.decls:
            raise ConvertError(f"There is no signal '{state}' in module '{m.name}'")
        tries = [state]
    else:
        tries = candidates(m)
    if not tries:
        raise ConvertError(f"No state machine was found in module '{m.name}'. If it has one, name "
                           "its state register.")
    first_error = None
    sys.setrecursionlimit(max(sys.getrecursionlimit(), 20000))
    for reg in tries:
        try:
            fsm = Fsm(m, reg)
            chart = fsm.convert()
        except Unsupported as err:
            first_error = first_error or err
            continue
        notes = fsm.notes
        others = [t for t in tries if t != reg and t not in fsm.special
                  and (m.enum_members(t) or STATE_NAME.search(t))]
        if others:
            notes.append(f"The chart follows '{reg}'. {', '.join(others)} may be another state "
                         "register; it stays in the other logic or as a register.")
        return chart, notes
    raise ConvertError(str(first_error))


def convert_files(paths, module=None, state=None, **options):
    """options: defines, incdirs and params, as for rtl_read.load."""
    return convert_module(load(paths, module, **options)[0], state)


def convert_text(text, module=None, state=None):
    return convert_module(load_text(text, module)[0], state)


def main():
    ap = argparse.ArgumentParser(prog="rtl2asm", description="Turn a Verilog or SystemVerilog state "
                                 "machine into an ASM chart for asm2rtl.")
    ap.add_argument("files", nargs="+", help="source files; include any packages the module uses")
    ap.add_argument("-m", "--module", help="module to convert")
    ap.add_argument("-s", "--state", help="state register, if it is not found automatically")
    ap.add_argument("-o", "--output", help="chart to write (default: <module>.asm.json)")
    ap.add_argument("-D", dest="defines", action="append", default=[], metavar="NAME[=VALUE]",
                    help="define a macro")
    ap.add_argument("-I", dest="incdirs", action="append", default=[], metavar="DIR",
                    help="search DIR for `include files")
    ap.add_argument("-G", dest="params", action="append", default=[], metavar="NAME=VALUE",
                    help="give a parameter another value")
    args = ap.parse_args()
    if not all("=" in p for p in args.params):
        ap.error("-G needs NAME=VALUE")
    try:
        chart, notes = convert_files(args.files, args.module, args.state, defines=args.defines,
                                     incdirs=args.incdirs,
                                     params=dict(p.split("=", 1) for p in args.params))
        out = Path(args.output or Path(args.files[-1]).parent / f"{chart.module}.asm.json")
        if not args.output and out.exists():
            raise ConvertError(f"{out} already exists; use -o to choose where to write")
        out.write_text(chart.to_json() + "\n", encoding="utf-8")
    except (OSError, ConvertError) as err:
        sys.exit(f"error: {err}")
    print(f"{out}: {len(chart.states())} states, {len(chart.blocks)} blocks")
    for n in notes:
        print(f"note: {n}")


if __name__ == "__main__":
    main()
