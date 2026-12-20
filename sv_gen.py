#!/usr/bin/env python3
"""Turn an ASM chart into a synthesizable SystemVerilog module.

Command line:  python sv_gen.py chart.asm.json > chart.sv

Structure of the output: an always_ff for the state and registers, and one always_comb that sets
every default and then follows the chart, one case item per state. Each register r is written
through r_next, so an expression that reads r always sees the value from before the clock edge.
Arrays are written straight from a clocked block instead, which lets tools infer memories.
"""
import re
import sys
import textwrap
from dataclasses import dataclass

from asm_model import (DECISION, STATE, Chart, assigned, collect_usage, names_in_code, parse_actions,
                       parse_code, parse_expr, validate, write_action)

TAB = "    "


class Tangled(Exception):
    """Writing the paths as nested ifs would repeat too much."""


class GenerationError(ValueError):
    def __init__(self, problems):
        super().__init__("\n".join(p.message for p in problems))
        self.problems = problems


@dataclass
class If:
    cond: str
    yes: list
    no: list


def merge_point(chart, decision):
    """First step shared by every path out of a decision, or None.

    Steps are block ids inside the ASM block and ("goto", id) for arrival at a state. Emitting the
    shared part once keeps a chain of merging diamonds linear instead of doubling at each one.
    """
    memo = {}

    def post_dominators(step):
        if isinstance(step, tuple):
            return {step}
        if step not in memo:
            after = [post_dominators(s) for s in steps_after(chart, step)]
            memo[step] = {step} | set.intersection(*after)
        return memo[step]

    common = post_dominators(decision) - {decision}
    return max(common, key=lambda s: len(post_dominators(s)), default=None)


def steps_after(chart, bid):
    return [("goto", t) if chart.blocks[t].kind == STATE else t for t in chart.successors(bid)]


def build_path(chart, step, stop, budget):
    """Statements from `step` up to, but not including, `stop`."""
    out = []
    while step is not None and step != stop:
        budget[0] -= 1
        if budget[0] < 0:
            raise Tangled
        if isinstance(step, tuple):
            out.append(f"{chart.state_var}_next = {chart.blocks[step[1]].name};")
            return out
        block = chart.blocks[step]
        if block.kind == DECISION:
            join = merge_point(chart, step)
            yes, no = (build_path(chart, s, join, budget)
                       for s in steps_after(chart, step))
            if yes or no:
                out.append(If(block.cond.strip(), yes, no))
            step = join
        else:
            out += action_statements(block)
            step = steps_after(chart, step)[0]
    return out


def state_body(chart, state, flag):
    """All statements of one state, and how many path flags they use."""
    first = steps_after(chart, state.id)[0]
    inside = inner_blocks(chart, first)
    try:
        return action_statements(state) + build_path(chart, first, None, [3 * len(inside) + 50]), 0
    except Tangled:
        pass
    # Give each block that several arrows enter a flag: whoever leads there raises it, and the block
    # is written once, after all of them.
    entries = {}
    for b in [state.id, *inside]:
        for s in steps_after(chart, b):
            entries[s] = entries.get(s, 0) + 1
    shared = [b for b in inside if entries[b] > 1]
    flags = {b: f"{flag}{i + 1}" for i, b in enumerate(shared)}

    def write(step):
        if isinstance(step, tuple):
            return [f"{chart.state_var}_next = {chart.blocks[step[1]].name};"]
        return [f"{flags[step]} = 1'b1;"] if step in flags else contents(step)

    def contents(bid):
        block, after = chart.blocks[bid], steps_after(chart, bid)
        if block.kind != DECISION:
            return action_statements(block) + write(after[0])
        return [If(block.cond.strip(), write(after[0]), write(after[1]))]

    out = action_statements(state) + write(first)
    for b in shared:
        out.append(If(flags[b], contents(b), []))
    return out, len(shared)


def inner_blocks(chart, first):
    """Blocks between a state and the next states, each after everything that leads to it."""
    order, seen = [], set()

    def visit(step):
        if isinstance(step, tuple) or step in seen:
            return
        seen.add(step)
        for s in steps_after(chart, step):
            visit(s)
        order.append(step)
    visit(first)
    return order[::-1]


def action_statements(block):
    return parse_actions(block.actions)


def through_next(action):
    return action.render("_next" if action.registered else "")


def direct(action):
    return f"{action.lhs} <= {action.rhs};"


def without_names(statements, names):
    """Leave out the actions that only assign these names."""
    out = []
    for s in statements:
        if isinstance(s, If):
            yes, no = without_names(s.yes, names), without_names(s.no, names)
            if yes or no:
                out.append(If(s.cond, yes, no))
        elif isinstance(s, str) or not {n for n, _ in assigned(s)} <= names:
            out.append(s)
    return out


def only_names(statements, names):
    """Just the actions that assign these names, with the decisions around them."""
    out = []
    for s in statements:
        if isinstance(s, If):
            yes, no = only_names(s.yes, names), only_names(s.no, names)
            if yes or no:
                out.append(If(s.cond, yes, no))
        elif not isinstance(s, str) and {n for n, _ in assigned(s)} & names:
            out.append(s)
    return out


def reads_unsettled(statements, name, wires):
    """Does a write to this array use a combinational signal that is set again further on?"""
    waiting, found = set(), False

    def walk(items):
        nonlocal found
        for s in items:
            if isinstance(s, If):
                if only_names([s], {name}):
                    waiting.update(wires & set(parse_expr(s.cond)))
                walk(s.yes)
                walk(s.no)
            elif not isinstance(s, str):
                targets = {n for n, _ in assigned(s)}
                found |= bool(targets & waiting)
                if name in targets:
                    waiting.update(wires & set(s.reads))
    walk(statements)
    return found


def all_actions(statements):
    for s in statements:
        if isinstance(s, If):
            yield from all_actions(s.yes + s.no)
        elif not isinstance(s, str):
            yield s


def reset_group(sig):
    value = sig.value.strip()
    return value if value in ("none", "hold") else "reset"


def directly_written(registers, comb, bodies):
    """Arrays that can be written from a clocked block.

    Not those that share an action with a plain register or an array reset differently, as one
    action cannot sit in two blocks; nor those that use a
    combinational signal which the path sets again later: the clocked block sees its final value.
    """
    names, wires = {s.name for s in registers if s.array.strip()}, {s.name for s in comb}
    group = {s.name: reset_group(s) for s in registers}
    while True:
        bad = set()
        for action in (a for body in bodies for a in all_actions(body)):
            mine = {n for n, _ in assigned(action)}
            if not mine <= names or len({group[n] for n in mine}) > 1:
                bad |= mine & names
        bad |= {n for n in names if any(reads_unsettled(b, n, wires) for b in bodies)}
        if not bad:
            return names
        names -= bad


def fill(sig, name, op, source=None):
    """Give a signal, or every element of an array, its reset or default value, or copy source."""
    value = sig.value.strip()
    value = "'0" if value in ("", "none", "hold") else value
    if not sig.array.strip():
        return f"{name} {op} {value};"
    limits = [re.sub(r"^0\s*:(.*)$", r"(\1) + 1", d.strip()) for d in re.findall(r"\[([^\]]+)\]", sig.array)]
    if any(":" in d for d in limits):
        return f"{name} {op} {source or f"'{{default: {value}}}"};"
    used = set(names_in_code(value + " " + sig.array)) | {sig.name}
    free = [v for v in ("i", "j", "k", "m", "n", "p", "q", "r", "s", "t", "u", "v") if v not in used]
    heads = [f"for (int {v} = 0; {v} < {d}; {v}++)" for v, d in zip(free, limits)]
    index = "".join(f"[{v}]" for v in free[:len(limits)])
    return f"{' '.join(heads)} {name}{index} {op} {source + index if source else value};"


def render(statements, depth, show=through_next):
    pad, lines = TAB * depth, []
    for s in statements:
        if isinstance(s, str):
            lines.append(pad + s)
            continue
        if not isinstance(s, If):
            lines += [pad + ln for ln in write_action(s, show)]
            continue
        cond, yes, no = s.cond, s.yes, s.no
        if not yes:
            cond, yes, no = f"!({cond})", no, []
        lines.append(f"{pad}if ({cond}) begin")
        lines += render(yes, depth + 1, show)
        while len(no) == 1 and isinstance(no[0], If) and no[0].yes:
            lines.append(f"{pad}end else if ({no[0].cond}) begin")
            lines += render(no[0].yes, depth + 1, show)
            no = no[0].no
        if no:
            lines.append(f"{pad}end else begin")
            lines += render(no, depth + 1, show)
        lines.append(f"{pad}end")
    return lines


def data_type(sig):
    width = sig.width.strip()
    text = "logic signed" if sig.signed else "logic"
    if width.startswith("["):
        return f"{text} {width}"
    if width == "1":
        return text
    if width.isdigit():
        return f"{text} [{int(width) - 1}:0]"
    simple = width.isidentifier() or (width.startswith("$") and width.count("(") == 1
                                      and width.endswith(")"))
    return f"{text} [{width}-1:0]" if simple else f"{text} [({width})-1:0]"


def declared(sig, suffix=""):
    dims = sig.array.strip()
    return f"{sig.name}{suffix} {dims}" if dims else sig.name + suffix


def state_codes(states, encoding):
    count = len(states)
    if encoding == "custom":
        codes = [parse_code(b.code) for b in states]
        return max(1, *(w or v.bit_length() for v, w in codes)), [v for v, _ in codes]
    if encoding == "onehot":
        return count, [1 << i for i in range(count)]
    width = max(1, (count - 1).bit_length())
    return width, [i ^ (i >> 1) if encoding == "gray" else i for i in range(count)]


def split_parameters(chart):
    """Header and body parameters. A localparam that a port width needs has to sit in the header."""
    needed = set()
    for s in chart.signals:
        if s.direction != "internal":
            needed |= names_in_code(s.width)
    for p in reversed(chart.parameters):
        if p.name in needed or not p.local:
            needed |= {p.name} | names_in_code(p.value) | names_in_code(p.type)
    header = [p for p in chart.parameters if p.name in needed]
    return header, [p for p in chart.parameters if p.name not in needed]


def parameter_row(p):
    words = ["localparam" if p.local else "parameter", p.type.strip(), p.name]
    return " ".join(w for w in words if w), f"= {p.value.strip()}"


def align(rows):
    """Join (left, right) pairs with the right parts lined up."""
    rows = list(rows)
    width = max((len(a) for a, _ in rows), default=0)
    return [f"{a:<{width}} {b}" for a, b in rows]


def generate(chart):
    from dataplane import check, merged
    errors = [p for p in check(chart) if p.severity == "error"]
    if errors:
        raise GenerationError(errors)
    plain = not chart.blocks
    chart = merged(chart)[0]
    if plain:
        return header_only(chart)
    return write(chart)


def header_only(chart):
    """A module with a data plane and no state machine."""
    out = ["// Generated by asm2rtl. Edit the chart, not this file.", "`default_nettype none", ""]
    out += module_head(chart)
    decls = [(data_type(s), f"{declared(s)};") for s in chart.signals if s.direction == "internal"]
    if chart.internal_reset:
        decls.append(("logic", f"{chart.reset};"))
    if decls:
        out += [TAB + r for r in align(decls)] + [""]
    out += [textwrap.indent(textwrap.dedent(chart.other_logic.expandtabs(4)).strip("\n"), TAB), "",
            "endmodule", "`default_nettype wire", ""]
    return "\n".join(out)


def module_head(chart):
    head = f"module {chart.module}"
    header_params, local_params = split_parameters(chart)
    if header_params:
        rows = align(map(parameter_row, header_params))
        head += " #(\n" + ",\n".join(TAB + r for r in rows) + "\n)"
    ports = [("input  logic", chart.clock)]
    if not chart.internal_reset:
        ports.append(("input  logic", chart.reset))
    ports += [(f"{s.direction:<6} {data_type(s)}", declared(s))
              for d in ("input", "output") for s in chart.signals if s.direction == d]
    out = [head + " (", ",\n".join(TAB + r for r in align(ports)), ");", ""]
    if local_params:
        out += [f"{TAB}{row};" for row in align(map(parameter_row, local_params))] + [""]
    return out


def write(chart):

    use, _ = collect_usage(chart)
    registers = [s for s in chart.signals if s.name in use.regs]
    comb = [s for s in chart.signals
            if s.direction != "input" and not s.external and s.name not in use.regs]
    state, state_next, state_type = (chart.state_var + s for s in ("", "_next", "_t"))
    states = chart.ordered_states()
    reset_name = chart.blocks[chart.reset_state].name
    flag = f"{state}_path"
    bodies = [state_body(chart, b, flag) for b in states]
    flags = [f"{flag}{i + 1}" for i in range(max(n for _, n in bodies))]
    bodies = [body for body, _ in bodies]
    memories = directly_written(registers, comb, bodies)
    registers, arrays = ([s for s in registers if s.name not in memories],
                         [s for s in registers if s.name in memories])

    out = ["// Generated by asm2rtl. Edit the chart, not this file.",
           "`default_nettype none", ""]

    out += module_head(chart)

    # ---- declarations
    width, codes = state_codes(states, chart.encoding)
    vector = f" [{width - 1}:0]" if width > 1 else ""
    rows = align([(b.name, f"= {width}'b{code:0{width}b}" if width <= 16 else f"= {width}'d{code}")
                  for b, code in zip(states, codes)])
    out += [f"{TAB}typedef enum logic{vector} {{", ",\n".join(TAB * 2 + r for r in rows),
            f"{TAB}}} {state_type};", ""]
    decls = [(state_type, f"{state}, {state_next};")]
    decls += [(data_type(s), f"{declared(s)};") for s in chart.signals if s.direction == "internal"]
    decls += [(data_type(s), f"{declared(s, '_next')};") for s in registers]
    if chart.internal_reset:
        decls.append(("logic", f"{chart.reset};"))
    if flags:
        decls.append(("logic", f"{', '.join(flags)};"))
    out += [TAB + r for r in align(decls)] + [""]
    if chart.other_logic.strip():
        heading = [] if chart.other_logic.lstrip().startswith("// Data plane") else [f"{TAB}// Other logic"]
        out += [*heading,
                textwrap.indent(textwrap.dedent(chart.other_logic.expandtabs(4)).strip("\n"), TAB), ""]

    # ---- state and registers
    kind, level = chart.reset_style.split("_")
    edge = "posedge" if level == "high" else "negedge"
    sensitivity = f"posedge {chart.clock}" + (f" or {edge} {chart.reset}" if kind == "async" else "")
    on = f"{'' if level == 'high' else '!'}{chart.reset}"
    off = f"{'!' if level == 'high' else ''}{chart.reset}"
    with_reset = [s for s in registers if s.value.strip() not in ("none", "hold")]
    clocked = [s for s in registers if s.value.strip() != "none"]
    without = [s for s in registers if s.value.strip() == "none"]
    out += [f"{TAB}// State and registers",
            f"{TAB}always_ff @({sensitivity}) begin",
            f"{TAB * 2}if ({on}) begin"]
    out += [TAB * 3 + r for r in align(
        [(state, f"<= {reset_name};")]
        + [(s.name, f"<= {s.value.strip() or chr(39) + '0'};") for s in with_reset
           if not s.array.strip()])]
    out += [TAB * 3 + fill(s, s.name, "<=") for s in with_reset if s.array.strip()]
    out += [f"{TAB * 2}end else begin"]
    out += [TAB * 3 + r for r in align(
        [(state, f"<= {state_next};")] + [(s.name, f"<= {s.name}_next;") for s in clocked
                                               if not s.array.strip()])]
    out += [TAB * 3 + fill(s, s.name, "<=", s.name + "_next") for s in clocked if s.array.strip()]
    out += [f"{TAB * 2}end", f"{TAB}end", ""]
    if without:
        out += [f"{TAB}// Registers without reset", f"{TAB}always_ff @(posedge {chart.clock}) begin"]
        out += [TAB * 2 + r for r in align([(s.name, f"<= {s.name}_next;") for s in without
                                          if not s.array.strip()])]
        out += [TAB * 2 + fill(s, s.name, "<=", s.name + "_next") for s in without if s.array.strip()]
        out += [f"{TAB}end", ""]

    # ---- arrays
    groups = {}
    for s in arrays:
        groups.setdefault(reset_group(s), []).append(s)
    for how, group in groups.items():
        names = {s.name for s in group}
        case = [f"case ({state})"]
        for b, body in zip(states, bodies):
            part = only_names(body, names)
            if part:
                case += [f"{TAB}{b.name}: begin", *render(part, 2, direct), f"{TAB}end"]
        case += [f"{TAB}default: ;", "endcase"]
        sense = sensitivity if how == "reset" else f"posedge {chart.clock}"
        out += [f"{TAB}// Arrays", f"{TAB}always_ff @({sense}) begin"]
        if how == "none":
            out += [TAB * 2 + ln for ln in case]
        else:
            if how == "reset":
                out += [f"{TAB * 2}if ({on}) begin", *(TAB * 3 + fill(s, s.name, "<=") for s in group),
                        f"{TAB * 2}end else begin"]
            else:
                out.append(f"{TAB * 2}if ({off}) begin")
            out += [*(TAB * 3 + ln for ln in case), f"{TAB * 2}end"]
        out += [f"{TAB}end", ""]

    # ---- next state, outputs, register transfers
    out += [f"{TAB}// Next state, outputs and register transfers", f"{TAB}always_comb begin"]
    out += [TAB * 2 + r for r in align(
        [(state_next, f"= {state};")] + [(f"{s.name}_next", f"= {s.name};") for s in registers if not s.array.strip()]
        + [(s.name, f"= {s.value.strip() or chr(39) + '0'};") for s in comb if not s.array.strip()])]
    out += [TAB * 2 + fill(s, s.name + "_next", "=", s.name) for s in registers if s.array.strip()]
    out += [TAB * 2 + fill(s, s.name, "=") for s in comb if s.array.strip()]
    if flags:
        out += [f"{TAB * 2}{{{', '.join(flags)}}} = '0;"]
    out += ["", f"{TAB * 2}case ({state})"]
    for b, body in zip(states, bodies):
        out += [f"{TAB * 3}{b.name}: begin", *render(without_names(body, memories), 4), f"{TAB * 3}end"]
    out += [f"{TAB * 3}default: {state_next} = {reset_name};", f"{TAB * 2}endcase", f"{TAB}end", "",
            "endmodule", "`default_nettype wire", ""]
    return "\n".join(out)


def main():
    if len(sys.argv) != 2:
        sys.exit("usage: sv_gen.py chart.asm.json > chart.sv")
    try:
        with open(sys.argv[1], encoding="utf-8") as f:
            print(generate(Chart.from_json(f.read())), end="")
    except (OSError, ValueError) as err:
        sys.exit(f"error: {err}")


if __name__ == "__main__":
    main()
