#!/usr/bin/env python3
"""State machines as a list of states and transitions (FSM), to and from ASM charts and RTL.

    python asm_fsm.py design.sv                      # writes <module>.fsm.json beside design.sv
    python asm_fsm.py chart.asm.json -o chart.fsm.json
    python asm_fsm.py chart.fsm.json -o chart.asm.json
    python asm_fsm.py chart.fsm.json -o chart.sv
    python asm_fsm.py design.sv --list               # prints the transitions

A state has actions that happen in every cycle spent in it. A transition has a condition and actions
that happen when it is taken. The transitions of a state are tried in order and the first whose
condition holds is taken; if none does, the machine stays. A blank condition always holds.
A state can also have rules: conditions with actions that happen whatever the next state is. They are
used where a chart has so many independent decisions that every combination would be a transition.

Everything else of a chart (signals, other logic, data plane) goes along unchanged, so
chart -> FSM -> chart gives hardware that behaves the same. The boxes can come out differently.
"""
import argparse
import json
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

from asm_model import (DECISION, OUTPUT, STATE, Chart, ParseError, assigned, parse_actions,
                       parse_expr, split_actions, tokenize)
from layout import arrange, place_group, size

FORMAT, VERSION = "asm2rtl-fsm", 1
MANY_WAYS = 16                  # out of one state; with more, actions become rules
MAX_WAYS = 128


class FsmError(ValueError):
    pass


@dataclass
class Transition:
    to: str | None              # name of a state; None for an exit that is not connected
    condition: str = ""
    actions: str = ""


@dataclass
class Rule:
    condition: str
    actions: str


@dataclass
class State:
    name: str
    actions: str = ""
    transitions: list[Transition] = field(default_factory=list)
    code: str = ""              # for the "custom" encoding
    rules: list[Rule] = field(default_factory=list)     # done in order, before the transitions
    place: list | None = None   # [x, y] in the drawing; None to have it chosen


@dataclass
class Fsm:
    states: list[State] = field(default_factory=list)
    reset: str | None = None
    base: Chart = field(default_factory=Chart)      # everything of the module except its blocks

    def to_json(self):
        base = json.loads(self.base.to_json())
        for key in ("format", "version", "blocks", "edges", "reset_state"):
            base.pop(key)
        return json.dumps({"format": FORMAT, "version": VERSION, "reset_state": self.reset,
                           "states": [asdict(s) for s in self.states], "module": base}, indent=1)

    @classmethod
    def from_json(cls, text):
        try:
            data = json.loads(text)
            if not isinstance(data, dict) or data.get("format") != FORMAT:
                raise ValueError("this is not an asm2rtl state machine")
            if data.get("version") != VERSION:
                raise ValueError("this state machine was made by a different version of asm2rtl")
            states = [State(**{**s, "transitions": [Transition(**t) for t in s.get("transitions", [])],
                               "rules": [Rule(**x) for x in s.get("rules", [])]})
                      for s in data["states"]]
            empty = json.loads(Chart().to_json())
            base = Chart.from_json(json.dumps({**empty, **data.get("module", {})}))
        except (KeyError, TypeError, AttributeError, json.JSONDecodeError) as err:
            raise ValueError(f"the file is damaged ({err})") from err
        return cls(states, data.get("reset_state"), base)


# ------------------------------------------------------------------ conditions
OPPOSITE = {"!=": "==", ">=": "<", "<=": ">"}
LOOSER = {"||", "?", ":", "->"}         # bind less tightly than &&


def _top(tokens):
    """(index, text) of the operators that are not in brackets."""
    depth, found = 0, []
    for i, t in enumerate(tokens):
        if t.text in ("(", "[", "{"):
            depth += 1
        elif t.text in (")", "]", "}"):
            depth -= 1
        elif depth == 0 and t.kind == "op":
            found.append((i, t.text))
    return found


def _enclosed(tokens):
    """Does one pair of round brackets hold everything?"""
    if len(tokens) < 3 or tokens[0].text != "(":
        return False
    depth = 0
    for i, t in enumerate(tokens):
        depth += (t.text == "(") - (t.text == ")")
        if depth == 0:
            return i == len(tokens) - 1
    return False


def _source(text, tokens):
    return " ".join(text[tokens[0].start:tokens[-1].end].split())


def _literal(text, tokens):
    """(test, whether it has to be true) for one part of a condition."""
    want = True
    while True:
        if _enclosed(tokens):
            tokens = tokens[1:-1]
        elif tokens[0].text == "!" and (_enclosed(tokens[1:]) or all(op == "!" for _, op in _top(tokens[1:]))):
            tokens, want = tokens[1:], not want
        else:
            return _source(text, tokens), want


def split_condition(text):
    """[(test, want)] that all have to hold. Parts in brackets are kept as one test."""
    if not text.strip():
        return []
    parse_expr(text)
    tokens = tokenize(text)
    top = _top(tokens)
    cuts = [] if any(op in LOOSER for _, op in top) else [i for i, op in top if op == "&&"]
    parts, start = [], 0
    for cut in [*cuts, len(tokens)]:
        parts.append(_literal(text, tokens[start:cut]))
        start = cut + 1
    return parts


def join_condition(tests):
    out = []
    for text, want in tests:
        tokens = tokenize(text)
        top = {op for _, op in _top(tokens)}
        if not want:
            out.append(f"!{text}" if not top else f"!({text})")
        else:
            out.append(f"({text})" if top & {"&&", *LOOSER} else text)
    return " && ".join(out)


def _key(test):
    """The same key for tests that ask the same or the opposite, and whether it is the opposite."""
    tokens = tokenize(test)
    top = _top(tokens)
    if len(top) == 1 and top[0][1] in OPPOSITE:
        words = [t.text for t in tokens]
        words[top[0][0]] = OPPOSITE[top[0][1]]
        return tuple(words), True
    return tuple(t.text for t in tokens), False


# ------------------------------------------------------------------ chart to transitions
def _writes(actions, registered=False):
    """Names that a list of action texts gives a value at once (or at the clock edge)."""
    return {n for a in actions for item in parse_actions(a) for n, reg in assigned(item) if reg == registered}


class _Many(Exception):
    pass


def moves_of(chart, state):
    """([Rule], [Transition]) of a state block. At most one of the transitions' conditions holds at a time."""
    name = chart.blocks[state].name
    order = _check(chart, state)
    try:
        found = _ways(chart, state, name)
        rules = []
    except _Many:
        found = [[tests, [], to] for to, tests in _paths(chart, state, name, None)]
        rules = []
        for bid in order:
            if chart.blocks[bid].kind == OUTPUT:
                each = [join_condition(tests) for hit, tests in _paths(chart, state, name, bid) if hit]
                text = " || ".join(f"({c})" if "&&" in c or "||" in c else c for c in each) if len(each) > 1 \
                    else "".join(each)
                rules.append(Rule(text, "\n".join(x for x, _, _ in split_actions(chart.blocks[bid].actions))))
    return rules, [Transition(to, join_condition(tests), "\n".join(actions))
                   for tests, actions, to in _merged(found) if to != name or actions]


def _check(chart, state):
    """The decisions and output boxes after a state in the order they happen, if transitions can show them."""
    name, order, busy = chart.blocks[state].name, [], set()

    def visit(bid):
        if bid is None or chart.blocks[bid].kind == STATE or bid in order:
            return
        if bid in busy:
            raise FsmError(f"State {name} leads to a loop with no state in it")
        busy.add(bid)
        for port in reversed(chart.blocks[bid].ports):
            visit(chart.target(bid, port))
        order.append(bid)
    visit(chart.target(state))
    order.reverse()
    before = {b: set() for b in order}      # what output boxes on the way have set at once
    for bid in order:
        block = chart.blocks[bid]
        try:
            if block.kind == DECISION:
                if both := set(parse_expr(block.cond)) & before[bid]:
                    raise FsmError(f"State {name}: the decision '{block.cond.strip()}' uses '{min(both)}', which a "
                                   "conditional output before it sets. A transition cannot show that order")
                after = before[bid]
            else:
                parse_actions(block.actions)
                after = before[bid] | _writes([x for x, _, _ in split_actions(block.actions)])
        except ParseError as err:
            raise FsmError(f"State {name}: {err}") from err
        for to in chart.successors(bid):
            if to in before:
                before[to] |= after
    return order


def _test(block):
    return _literal(block.cond, tokenize(block.cond))


def _answers(tests, test):
    """How a test has to go for each of these that ask the same. A condition can contradict itself."""
    key, opposite = _key(test)
    return {(w != o) != opposite for t, w in tests for k, o in [_key(t)] if k == key}


def _known(tests, test):
    """How a test went if one of these asked it before."""
    return next(iter(_answers(tests, test)), None)


def _ways(chart, state, name):
    """[[tests, actions, state]] for every way out of a state."""
    found = []

    def walk(bid, tests, actions):
        block = chart.blocks.get(bid)
        if block is None or block.kind == STATE:
            found.append([tests, actions, block and block.name])
            if len(found) > MANY_WAYS:
                raise _Many
        elif block.kind == OUTPUT:
            walk(chart.target(bid), tests, actions + [x for x, _, _ in split_actions(block.actions)])
        else:
            test, want = _test(block)
            known = _known(tests, test)
            for port, value in (("true", want), ("false", not want)):
                if known in (None, value):
                    walk(chart.target(bid, port), [*tests, (test, value)] if known is None else tests, actions)
    walk(chart.target(state), [], [])
    return found


def _paths(chart, state, name, goal):
    """[(next state, or whether block `goal` is passed; tests)], without decisions that do not matter for it."""
    memo = {}

    def reduced(bid):
        if bid not in memo:
            block = chart.blocks.get(bid)
            if goal is not None and bid == goal:
                memo[bid] = True
            elif block is None or block.kind == STATE:
                memo[bid] = (block and block.name) if goal is None else False
            elif block.kind == OUTPUT:
                memo[bid] = reduced(chart.target(bid))
            else:
                test, want = _test(block)
                yes, no = reduced(chart.target(bid, "true")), reduced(chart.target(bid, "false"))
                same = yes is no or not isinstance(yes, list) and not isinstance(no, list) and yes == no
                memo[bid] = yes if same else [test, want, yes, no]
        return memo[bid]
    found = []

    def walk(node, tests):
        if not isinstance(node, list):
            found.append((node, tests))
            if len(found) > MAX_WAYS:
                raise FsmError(f"State {name} has more than {MAX_WAYS} ways out, too many to show as transitions")
            return
        test, want, yes, no = node
        known = _known(tests, test)
        for value, side in ((want, yes), (not want, no)):
            if known in (None, value):
                walk(side, [*tests, (test, value)] if known is None else tests)
    walk(reduced(chart.target(state)), [])
    return found


def _merged(found):
    """Without tests that make no difference: the same happens if they go the other way."""
    again = True
    while again:
        again, seen = False, {}
        for n, (tests, actions, to) in enumerate(found):
            for i, (test, want) in enumerate(tests):
                rest = frozenset(tests[:i] + tests[i + 1:])
                other = seen.get((rest, test, not want, tuple(actions), to))
                if other is not None:
                    found[other][0] = [t for t in found[other][0] if t[0] != test]
                    del found[n]
                    again = True
                    break
                seen[rest, test, want, tuple(actions), to] = n
            if again:
                break
    return found


# ------------------------------------------------------------------ transitions to chart
class _Trees:
    """Builds decisions. A node is (actions, what follows), and what follows is a state's name or the number
    of a decision in `tests`: (test, node if so, node if not). Equal decisions have the same number."""

    def __init__(self):
        self.tests, self.numbers = [], {}

    def grow(self, items, otherwise):
        """The node that does the first of the items [(tests, actions, node to go on with)] that holds."""
        memo = {}

        def tree(items):
            if items not in memo:
                if not items:
                    memo[items] = otherwise
                elif not items[0][0]:
                    memo[items] = items[0][1] + items[0][2][0], items[0][2][1]
                else:
                    if len(memo) > 4000:
                        raise FsmError("The conditions are too many to draw as decisions")
                    test = items[0][0][0][0]
                    key, _ = _key(test)
                    sides = []
                    for side in (True, False):
                        left = []
                        for tests, actions, to in items:
                            if _answers(tests, test) <= {side}:
                                left.append((tuple(x for x in tests if _key(x[0])[0] != key), actions, to))
                        sides.append(tree(tuple(left)))
                    memo[items] = self.join(test, *sides)
            return memo[items]
        return tree(tuple(items))

    def join(self, test, yes, no):
        """A decision, with actions that both sides start with moved above it."""
        if yes == no:
            return yes
        n, reads = 0, set(parse_expr(test))
        while n < min(len(yes[0]), len(no[0])) and yes[0][n] == no[0][n] and not reads & _writes([yes[0][n]]):
            n += 1
        what = test, (yes[0][n:], yes[1]), (no[0][n:], no[1])
        if what not in self.numbers:
            self.numbers[what] = len(self.tests)
            self.tests.append(what)
        return yes[0][:n], self.numbers[what]


def never_taken(transitions):
    """The numbers of the transitions that those before them leave no case for."""
    trees = _Trees()
    node = trees.grow([(tuple(split_condition(t.condition)), (), ((), str(n))) for n, t in enumerate(transitions)],
                      ((), "stay"))
    todo, seen = [node[1]], set()
    while todo:
        what = todo.pop()
        if what not in seen:
            seen.add(what)
            if isinstance(what, int):
                todo += [side[1] for side in trees.tests[what][1:]]
    return [n for n in range(len(transitions)) if str(n) not in seen]


def set_moves(chart, state, rules, transitions):
    """Replace the decisions and output boxes of a state block by ones that do these rules and transitions.
    New blocks get no place yet. Changes nothing if it raises an FsmError."""
    ids = {b.name: b.id for b in chart.states()}
    name = chart.blocks[state].name
    trees = _Trees()

    def read(x):
        try:
            parse_actions(x.actions)
            return tuple(split_condition(x.condition)), tuple(a for a, _, _ in split_actions(x.actions))
        except ParseError as err:
            raise FsmError(f"State {name}: {err}") from err
    for t in transitions:
        if t.to is not None and t.to not in ids:
            raise FsmError(f"State {name} goes to '{t.to}', which is not a state")
    parts = [read(x) for x in rules]
    set_at_once = set()
    for n, (tests, actions) in enumerate([*parts, *(read(t) for t in transitions)]):
        if both := {n for test, _ in tests for n in parse_expr(test)} & set_at_once:
            raise FsmError(f"State {name}: a condition uses '{min(both)}', which a rule of this state sets")
        if n < len(parts):
            set_at_once |= _writes(actions)
    node = trees.grow([(*read(t), ((), t.to)) for t in transitions], ((), name))
    for tests, actions in reversed(parts):
        node = trees.grow([(tests, actions, node)], node)

    for bid in _own_blocks(chart, state):
        chart.remove_block(bid)
    chart.disconnect(state, "out")
    made = {}

    def connect(src, port, node):
        actions, what = node
        key = node if actions else what
        if key is None:
            return
        if not actions and isinstance(what, str):
            chart.connect(src, port, ids[what])
            return
        if key not in made:
            if actions:
                made[key] = chart.add_block(OUTPUT, actions="\n".join(actions)).id
                connect(made[key], "out", ((), what))
            else:
                test, yes, no = trees.tests[what]
                made[key] = chart.add_block(DECISION, cond=test).id
                connect(made[key], "true", yes)
                connect(made[key], "false", no)
        chart.connect(src, port, made[key])
    connect(state, "out", node)


def remove_state(chart, state):
    """Take out a state with its decisions, and the transitions of other states that lead to it."""
    name = chart.blocks[state].name
    moves = {}
    for b in chart.states():
        if b.id != state:
            rules, transitions = moves_of(chart, b.id)
            left = [t for t in transitions if t.to != name]
            if len(left) < len(transitions):
                moves[b.id] = rules, left
    for bid, (rules, transitions) in moves.items():
        set_moves(chart, bid, rules, transitions)
    for bid in [*_own_blocks(chart, state), state]:
        chart.remove_block(bid)
    chart.fsm_places.pop(str(state), None)
    for bid in moves:
        settle(chart, bid)


def _own_blocks(chart, state):
    """The blocks after a state that no other state and no loose block leads to."""
    def after(start):
        seen, todo = set(), chart.successors(start)
        while todo:
            bid = todo.pop()
            if bid not in seen and chart.blocks[bid].kind != STATE:
                seen.add(bid)
                todo += chart.successors(bid)
        return seen
    mine = after(state)
    others = [b.id for b in chart.blocks.values() if b.id != state and b.id not in mine]
    return mine - set().union(*(after(b) for b in others))


def settle(chart, state):
    """Give the blocks of a state places below it, or arrange the whole chart if they do not fit there."""
    block = chart.blocks[state]
    x, y = block.x, block.y
    positions = place_group(chart, block, {b for b in chart.blocks if b != state} - _own_blocks(chart, state))[0]
    dx, dy = x - positions[state][0], y - positions[state][1]
    for bid, (px, py) in positions.items():
        chart.blocks[bid].x, chart.blocks[bid].y = 10 * round((px + dx) / 10), 10 * round((py + dy) / 10)
    block.x, block.y = x, y

    def box(b):
        w, h = size(b)
        return b.x - w / 2 - 20, b.y - 20, b.x + w / 2 + 20, b.y + h + 20
    new = [box(chart.blocks[b]) for b in positions]
    old = [box(b) for b in chart.blocks.values() if b.id not in positions]
    if any(a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3] for a in new for b in old):
        arrange(chart)


# ------------------------------------------------------------------ whole machines
def from_chart(chart):
    """The state machine of a chart. Raises FsmError if transitions cannot show it."""
    names = [b.name for b in chart.states()]
    if len(set(names)) < len(names):
        raise FsmError(f"Two states are called '{next(n for n in names if names.count(n) > 1)}'")
    base = Chart.from_json(chart.to_json())
    base.blocks, base.edges, base.reset_state, base.fsm_places = {}, [], None, {}
    reset = chart.blocks.get(chart.reset_state)
    states = []
    for b in chart.ordered_states():
        rules, transitions = moves_of(chart, b.id)
        states.append(State(b.name, b.actions, transitions, b.code, rules,
                            chart.fsm_places.get(str(b.id))))
    return Fsm(states,
               reset and reset.name, base)


def to_chart(fsm):
    chart = Chart.from_json(fsm.base.to_json())
    ids = {}
    for s in fsm.states:
        if s.name in ids:
            raise FsmError(f"Two states are called '{s.name}'")
        ids[s.name] = chart.add_block(STATE, name=s.name, actions=s.actions, code=s.code).id
        if s.place:
            chart.fsm_places[str(ids[s.name])] = list(s.place)
    if fsm.reset is not None:
        if fsm.reset not in ids:
            raise FsmError(f"The reset state '{fsm.reset}' is not a state")
        chart.reset_state = ids[fsm.reset]
    for s in fsm.states:
        set_moves(chart, ids[s.name], s.rules, s.transitions)
    arrange(chart)
    return chart


def listing(fsm):
    """The transitions as text."""
    rows = [("from", "to", "when", "do")]
    for s in fsm.states:
        for x in s.rules:
            rows.append((s.name, "(any)", x.condition or "always", "; ".join(x.actions.splitlines())))
        for t in s.transitions:
            rows.append((s.name, "stays" if t.to == s.name else t.to or "?", t.condition or "always",
                         "; ".join(t.actions.splitlines())))
    wide = [max(len(r[i]) for r in rows) for i in range(3)]
    lines = [f"reset state: {fsm.reset}"]
    lines += [f"in {s.name}: " + "; ".join(x for x, _, _ in split_actions(s.actions)) for s in fsm.states
              if s.actions.strip()]
    return "\n".join(lines + [""] + ["  ".join([*(c.ljust(w) for c, w in zip(r, wide)), r[3]]).rstrip()
                                     for r in rows])


# ------------------------------------------------------------------ command line
def load_chart(path, module=None, state=None):
    """(Chart, notes) from RTL, a chart or a state machine file."""
    path = Path(path)
    if path.suffix in (".sv", ".v"):
        from rtl2asm import convert_files
        return convert_files([path], module, state)
    text = path.read_text(encoding="utf-8")
    return (to_chart(Fsm.from_json(text)) if path.name.endswith(".fsm.json") else Chart.from_json(text)), []


def main():
    ap = argparse.ArgumentParser(prog="asm_fsm", description="Convert between RTL, ASM charts and state machines.")
    ap.add_argument("file", help=".sv, .v, .asm.json or .fsm.json")
    ap.add_argument("-o", "--output", help=".fsm.json, .asm.json or .sv (default: <module>.fsm.json, or "
                    ".asm.json for a state machine, beside the input)")
    ap.add_argument("--module", help="module to read, for RTL")
    ap.add_argument("--state", help="state register, for RTL")
    ap.add_argument("--list", action="store_true", help="print the transitions and write nothing")
    args = ap.parse_args()
    try:
        chart, notes = load_chart(args.file, args.module, args.state)
        if args.list:
            print(listing(from_chart(chart)))
            return
        kind = ".asm.json" if args.file.endswith(".fsm.json") else ".fsm.json"
        out = Path(args.output) if args.output else Path(args.file).parent / f"{chart.module}{kind}"
        if not args.output and out.exists():
            raise FsmError(f"{out} already exists; use -o to choose where to write")
        if out.suffix == ".sv":
            from sv_gen import generate
            text = generate(chart)
        elif out.name.endswith(".fsm.json"):
            text = from_chart(chart).to_json() + "\n"
        elif out.name.endswith(".asm.json"):
            text = chart.to_json() + "\n"
        else:
            raise FsmError("the output has to end in .fsm.json, .asm.json or .sv")
        out.write_text(text, encoding="utf-8")
    except (OSError, ValueError) as err:
        sys.exit(f"error: {err}")
    print(f"{out}: {len(chart.states())} states")
    for n in notes:
        print(f"note: {n}")


if __name__ == "__main__":
    main()
