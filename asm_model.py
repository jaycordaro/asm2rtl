"""ASM chart model: data, file format, text parsing and design checks. No Qt here.

A chart has three kinds of block:
    state     rectangle; a name plus actions done whenever the machine is in the state
    decision  diamond; a condition with a 1 exit ("true") and a 0 exit ("false")
    output    rounded box; actions done only on the path that reaches it

Actions, one per line:
    busy              busy = 1'b1 this cycle, default value otherwise
    sel = 2'd3        combinational assignment this cycle
    cnt <= cnt + 1    register transfer on the next clock edge
    for (int i = 0; i < N; i++) a[i] <= b[i]      many transfers on the same clock edge
"""
from __future__ import annotations

import json
import re
import textwrap
from dataclasses import asdict, dataclass, field, fields

FORMAT = "asm2rtl"
OLD_FORMATS = ("asm-studio",)
VERSION = 1

STATE, DECISION, OUTPUT = "state", "decision", "output"
KINDS = (STATE, DECISION, OUTPUT)
SIDES = ("bottom", "left", "right")
DIRECTIONS = ("input", "output", "internal")
ENCODINGS = ("binary", "onehot", "gray", "custom")
RESETS = ("async_low", "async_high", "sync_low", "sync_high")

KEYWORDS = set("""
accept_on alias always always_comb always_ff always_latch and assert assign assume automatic before
begin bind bins binsof bit break buf bufif0 bufif1 byte case casex casez cell chandle checker class
clocking cmos config const constraint context continue cover covergroup coverpoint cross deassign
default defparam design disable dist do edge else end endcase endchecker endclass endclocking
endconfig endfunction endgenerate endgroup endinterface endmodule endpackage endprimitive endprogram
endproperty endspecify endsequence endtable endtask enum event eventually expect export extends
extern final first_match for force foreach forever fork forkjoin function generate genvar global
highz0 highz1 if iff ifnone ignore_bins illegal_bins implements implies import incdir include initial
inout input inside instance int integer interconnect interface intersect join join_any join_none
large let liblist library local localparam logic longint macromodule matches medium modport module
nand negedge nettype new nexttime nmos nor noshowcancelled not notif0 notif1 null or output package
packed parameter pmos posedge primitive priority program property protected pull0 pull1 pulldown
pullup pulsestyle_ondetect pulsestyle_onevent pure rand randc randcase randsequence rcmos real
realtime ref reg reject_on release repeat restrict return rnmos rpmos rtran rtranif0 rtranif1 s_always
s_eventually s_nexttime s_until s_until_with scalared sequence shortint shortreal showcancelled signed
small soft solve specify specparam static string strong strong0 strong1 struct super supply0 supply1
sync_accept_on sync_reject_on table tagged task this throughout time timeprecision timeunit tran
tranif0 tranif1 tri tri0 tri1 triand trior trireg type typedef union unique unique0 unsigned until
until_with untyped use uwire var vectored virtual void wait wait_order wand weak weak0 weak1 while
wildcard wire with within wor xnor xor
""".split())
EXPR_KEYWORDS = {"signed", "unsigned", "int", "logic", "inside"}  # legal inside an expression
IDENT_RE = re.compile(r"[A-Za-z_]\w*\Z")


# ------------------------------------------------------------------ data
@dataclass
class Block:
    id: int
    kind: str
    x: float = 0            # centre of the block
    y: float = 0            # top of the block
    name: str = ""          # state only
    actions: str = ""       # state and output
    cond: str = ""          # decision only
    code: str = ""          # state only; used by the "custom" encoding, e.g. 3'b101 or 5
    true_side: str = "bottom"
    false_side: str = "right"

    @property
    def ports(self):
        return ("true", "false") if self.kind == DECISION else ("out",)

    def side(self, port):
        return {"true": self.true_side, "false": self.false_side}.get(port, "bottom")


@dataclass
class Edge:
    src: int
    port: str
    dst: int


@dataclass
class Signal:
    name: str
    direction: str = "input"
    width: str = "1"
    signed: bool = False
    value: str = ""         # reset value (register) or default value (combinational); also
                            # "none": ignores reset, "hold": keeps its value while in reset
    array: str = ""         # unpacked size, such as [N] or [0:3]; blank for a plain signal
    external: bool = False  # driven by the chart's other logic, not by its blocks


@dataclass
class Parameter:
    name: str
    value: str = "1"
    type: str = "int"       # blank for an untyped parameter
    local: bool = False     # localparam


@dataclass
class DataBlock:
    """A block of the data plane. Its output is the signal called `name`."""
    id: int
    kind: str
    name: str = ""
    x: float = 0            # centre
    y: float = 0            # centre
    params: dict = field(default_factory=dict)


@dataclass
class Wire:
    src: int                # block whose output it carries
    dst: int
    port: int               # input of dst, from 0


@dataclass
class DataPlane:
    blocks: dict[int, DataBlock] = field(default_factory=dict)
    wires: list[Wire] = field(default_factory=list)

    def source(self, dst, port):
        return next((w.src for w in self.wires if (w.dst, w.port) == (dst, port)), None)

    def to_data(self):
        return {"blocks": [asdict(b) for b in self.blocks.values()],
                "wires": [asdict(w) for w in self.wires]}

    @classmethod
    def from_data(cls, data):
        blocks = [DataBlock(**b) for b in data["blocks"]]
        plane = cls({b.id: b for b in blocks}, [Wire(**w) for w in data["wires"]])
        if any(w.src not in plane.blocks or w.dst not in plane.blocks for w in plane.wires):
            raise ValueError("the file is damaged (a wire has no block)")
        return plane


@dataclass
class Chart:
    module: str = "my_asm"
    clock: str = "clk"
    reset: str = "rst_n"
    reset_style: str = "async_low"
    encoding: str = "binary"
    reset_state: int | None = None
    state_var: str = "state"
    internal_reset: bool = False    # the reset comes from the other logic, not from a port
    other_logic: str = ""           # SystemVerilog copied into the module as it is
    blocks: dict[int, Block] = field(default_factory=dict)
    edges: list[Edge] = field(default_factory=list)
    signals: list[Signal] = field(default_factory=list)
    parameters: list[Parameter] = field(default_factory=list)
    data_plane: DataPlane | None = None     # optional Simulink-style datapath beside the chart
    fsm_places: dict = field(default_factory=dict)  # str(state block id) -> [x, y] in the state graph

    # ---- editing
    def add_block(self, kind, x=0, y=0, **kw):
        block = Block(max(self.blocks, default=0) + 1, kind, x, y, **kw)
        if kind == STATE:
            if not block.name:
                block.name = self.fresh_state_name()
            if self.reset_state is None:
                self.reset_state = block.id
        self.blocks[block.id] = block
        return block

    def fresh_state_name(self, base="S0"):
        used = {b.name for b in self.blocks.values() if b.kind == STATE}
        if base not in used:
            return base
        stem = re.sub(r"\d+\Z", "", base)
        n = 0
        while f"{stem}{n}" in used:
            n += 1
        return f"{stem}{n}"

    def remove_block(self, bid):
        del self.blocks[bid]
        self.edges = [e for e in self.edges if bid not in (e.src, e.dst)]
        if self.reset_state == bid:
            self.reset_state = next((b.id for b in self.states()), None)

    def connect(self, src, port, dst):
        """Each exit drives one arrow, so a new arrow replaces the old one."""
        self.disconnect(src, port)
        self.edges.append(Edge(src, port, dst))

    def disconnect(self, src, port):
        self.edges = [e for e in self.edges if (e.src, e.port) != (src, port)]

    # ---- queries
    def target(self, src, port="out"):
        return next((e.dst for e in self.edges if (e.src, e.port) == (src, port)), None)

    def successors(self, bid):
        return [t for p in self.blocks[bid].ports if (t := self.target(bid, p)) is not None]

    def states(self):
        return [b for b in self.blocks.values() if b.kind == STATE]

    def reachable(self, start):
        seen, queue = [], [start]
        while queue:
            bid = queue.pop(0)
            if bid not in seen:
                seen.append(bid)
                queue += self.successors(bid)
        return seen

    def ordered_states(self):
        """Reset state first, then in the order the chart reaches them."""
        order = []
        if self.reset_state in self.blocks:
            order = [b for b in self.reachable(self.reset_state) if self.blocks[b].kind == STATE]
        order += [b.id for b in self.states() if b.id not in order]
        return [self.blocks[b] for b in order]

    # ---- files
    def to_json(self):
        data = asdict(self)
        data["blocks"] = list(data["blocks"].values())
        if self.data_plane and self.data_plane.blocks:
            data["data_plane"] = self.data_plane.to_data()
        else:
            del data["data_plane"]          # files without one stay as they were
        data["fsm_places"] = {k: v for k, v in self.fsm_places.items() if int(k) in self.blocks}
        if not data["fsm_places"]:
            del data["fsm_places"]
        return json.dumps({"format": FORMAT, "version": VERSION, **data}, indent=1)

    @classmethod
    def from_json(cls, text):
        try:
            data = json.loads(text)
            if not isinstance(data, dict) or data.pop("format", None) not in (FORMAT, *OLD_FORMATS):
                raise ValueError("this is not an asm2rtl chart")
            if data.pop("version", None) != VERSION:
                raise ValueError("this chart was made by a different version of asm2rtl")
            blocks = [Block(**b) for b in data.pop("blocks")]
            edges = [Edge(**e) for e in data.pop("edges")]
            signals = [Signal(**s) for s in data.pop("signals")]
            parameters = [Parameter(**p) for p in data.pop("parameters")]
            plane = data.pop("data_plane", None)
            data["data_plane"] = DataPlane.from_data(plane) if plane else None
            chart = cls(blocks={b.id: b for b in blocks}, edges=edges, signals=signals,
                        parameters=parameters, **data)
        except (KeyError, TypeError, json.JSONDecodeError) as err:
            raise ValueError(f"the file is damaged ({err})") from err
        for b in blocks:
            if b.kind not in KINDS or b.true_side not in SIDES or b.false_side not in SIDES:
                raise ValueError(f"the file is damaged (block {b.id})")
        for e in edges:
            if e.src not in chart.blocks or e.dst not in chart.blocks \
                    or e.port not in chart.blocks[e.src].ports:
                raise ValueError("the file is damaged (an arrow has no block)")
        if any(s.direction not in DIRECTIONS for s in signals) \
                or chart.encoding not in ENCODINGS or chart.reset_style not in RESETS:
            raise ValueError("the file is damaged (unknown setting)")
        return chart


# ------------------------------------------------------------------ text parsing
class ParseError(ValueError):
    pass


TOKEN_RE = re.compile(r"""
    (?P<ws>\s+)
  | (?P<num>(?:\d[\d_]*)?'[sS]?[bodhBODH][0-9a-fA-FxXzZ?_]+ | '[01xXzZ](?!\w) | \d[\d_]*(?!\w))
  | (?P<id>\$?[A-Za-z_]\w*(?:(?:\.|::)[A-Za-z_]\w*)*)
  | (?P<op><<<=|>>>=|<<<|>>>|===|!==|==\?|!=\?|<<=|>>=|<<|>>|<=|>=|==|!=|&&|\|\||~&|~\||~\^|\^~|\*\*
       |\+\+|--|[-+*/%&|^]=|\+:|-:|[-+*/%&|^~!<>=?:,(){}\[\]'])
""", re.X)
ASSIGN_OPS = {"=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>=", "<<<=", ">>>="}
BINARY_ONLY = {"*", "/", "%", "&&", "||", "==", "!=", "===", "!==", "==?", "!=?", "<", ">", "<=", ">=",
               "<<", ">>", "<<<", ">>>", "**", "?", ":", ",", "+:", "-:", "inside"}
PAIRS = {")": "(", "]": "[", "}": "{"}


@dataclass
class Token:
    kind: str
    text: str
    start: int
    end: int


def tokenize(text):
    tokens, pos = [], 0
    while pos < len(text):
        m = TOKEN_RE.match(text, pos)
        if not m:
            raise ParseError(f"unexpected '{text[pos]}' in '{text.strip()}'")
        if m.lastgroup != "ws":
            tokens.append(Token(m.lastgroup, m.group(), m.start(), m.end()))
        pos = m.end()
    return tokens


def check_tokens(tokens, text):
    """Catch the common slips; Verilator does the full syntax check."""
    text = text.strip()
    if not tokens:
        raise ParseError("expression is empty")
    stack, prev = [], None
    for t in tokens:
        is_operator = t.kind == "op" or t.text == "inside"
        if t.text in ASSIGN_OPS:
            hint = " (use == to compare)" if t.text == "=" else ""
            raise ParseError(f"'{t.text}' is not allowed inside '{text}'{hint}")
        if t.text in ("++", "--"):
            raise ParseError(f"'{t.text}' is not supported in '{text}'; write the addition out")
        if t.kind == "id" and t.text in KEYWORDS - EXPR_KEYWORDS:
            raise ParseError(f"'{t.text}' is a SystemVerilog keyword")
        after_operand = prev and (prev.kind == "num" or prev.text in (")", "]", "}")
                                  or (prev.kind == "id" and prev.text != "inside"))
        if after_operand and not is_operator:
            raise ParseError(f"missing operator before '{t.text}' in '{text}'")
        if not after_operand and (t.text in BINARY_ONLY or t.text in PAIRS):
            raise ParseError(f"missing value before '{t.text}' in '{text}'")
        if t.text in PAIRS.values():
            stack.append(t.text)
        elif t.text in PAIRS:
            if not stack or stack.pop() != PAIRS[t.text]:
                raise ParseError(f"unmatched '{t.text}' in '{text}'")
        prev = t
    if stack:
        raise ParseError(f"unclosed '{stack[-1]}' in '{text}'")
    if prev.kind == "op" and prev.text not in PAIRS or prev.text == "inside":
        raise ParseError(f"missing value after '{prev.text}' in '{text}'")


def names_in(tokens):
    """Names read; a.b counts as a, and pkg::name is left out because it needs no declaration."""
    return [t.text.split(".")[0] for t in tokens if t.kind == "id" and "::" not in t.text
            and not t.text.startswith("$") and t.text not in EXPR_KEYWORDS]


def parse_expr(text):
    """Return the names an expression reads; raise ParseError if it is malformed."""
    tokens = tokenize(text)
    check_tokens(tokens, text)
    return names_in(tokens)


@dataclass
class Action:
    lhs: str
    rhs: str
    registered: bool
    targets: list           # Tokens of the assigned names, positioned within lhs
    reads: list             # names read by the right side and by indices on the left
    bare: bool = False      # written as just a name

    def render(self, suffix=""):
        """Blocking assignment, with `suffix` added to each assigned name."""
        lhs = self.lhs
        for t in reversed(self.targets):
            lhs = lhs[:t.end] + suffix + lhs[t.end:]
        return f"{lhs} = {self.rhs};"


def parse_action(text):
    tokens = tokenize(text)
    depth, split = 0, None
    for i, t in enumerate(tokens):
        depth += (t.text in "([{") - (t.text in ")]}") if t.kind == "op" and len(t.text) == 1 else 0
        if depth == 0 and (t.text == "<=" or t.text in ASSIGN_OPS):
            split = i
            break
    if split is not None and tokens[split].text not in ("=", "<="):
        raise ParseError(f"'{tokens[split].text}' is not supported in '{text}'; write it out in full")
    left = tokens if split is None else tokens[:split]
    lhs = text[:len(text) if split is None else tokens[split].start].rstrip()
    if not left:
        raise ParseError(f"nothing is assigned in '{text}'")
    check_tokens(left, lhs)

    # Left side: name, name[...], or {a, b[...], ...}
    targets, depth, expect = [], 0, True
    concat = left[0].text == "{"
    if concat and left[-1].text != "}":
        raise ParseError(f"cannot assign to '{lhs}'")
    for t in left[1:-1] if concat else left:
        if t.text == "[":
            depth += 1
        elif t.text == "]":
            depth -= 1
        elif depth == 0:
            if t.kind == "id" and expect and t.text not in EXPR_KEYWORDS and t.text[0] != "$" \
                    and "::" not in t.text:
                base = t.text.split(".")[0]
                targets.append(Token("id", base, t.start, t.start + len(base)))
                expect = False
            elif concat and t.text == "," and not expect:
                expect = True
            else:
                raise ParseError(f"cannot assign to '{lhs}'")
    if not targets:
        raise ParseError(f"cannot assign to '{lhs}'")
    positions = {t.start for t in targets}
    reads = names_in([t for t in left if t.start not in positions])

    if split is None:
        if len(tokens) != 1:
            raise ParseError(f"'{text}' needs a value, for example '{lhs} = 1'")
        return Action(lhs, "1'b1", False, targets, reads, bare=True)
    rhs = text[tokens[split].end:].strip()
    return Action(lhs, rhs, tokens[split].text == "<=", targets, reads + parse_expr(rhs))


@dataclass
class Branch:
    """An if inside a for action."""
    cond: str
    yes: list
    no: list


@dataclass
class Loop:
    """A for action: many transfers in one clock cycle, not steps in time."""
    head: str               # for (int i = 0; i < N; i++)
    body: list              # Action, Loop or Branch
    reads: list             # names read anywhere in it, without its own loop variables


def assigned(item):
    """[(name, is a register transfer)] for everything an action assigns."""
    if isinstance(item, Action):
        return [(t.text, item.registered) for t in item.targets]
    parts = item.body if isinstance(item, Loop) else item.yes + item.no
    return [a for p in parts for a in assigned(p)]


def write_action(item, show):
    """Lines of SystemVerilog for an action; show(action) gives the text of one assignment."""
    if isinstance(item, Action):
        return [show(item)]

    def block(head, items):
        inner = [ln for i in items for ln in write_action(i, show)]
        if len(inner) == 1:
            return [f"{head} {inner[0]}"]
        return [f"{head} begin", *("    " + ln for ln in inner), "end"]
    if isinstance(item, Loop):
        return block(item.head, item.body)
    out = block(f"if ({item.cond})", item.yes)
    return out + block("else", item.no) if item.no else out


def _group(text, pos):
    """Contents of the (...) at pos, and the position after it."""
    m = re.compile(r"\s*\(").match(text, pos)
    if not m:
        raise ParseError(f"expected '(' in '{' '.join(text.split())}'")
    depth = 0
    for i in range(m.end() - 1, len(text)):
        depth += (text[i] == "(") - (text[i] == ")")
        if depth == 0:
            return text[m.end():i], i + 1
    raise ParseError(f"unclosed '(' in '{' '.join(text.split())}'")


def _loop_head(text):
    parts = [p.strip() for p in text.split(";")]
    m = re.fullmatch(r"(?:int|integer)\s+(?:unsigned\s+)?([A-Za-z_]\w*)\s*=\s*(.+)", parts[0], re.S)
    if len(parts) != 3 or not m:
        raise ParseError("write loops as 'for (int i = 0; i < N; i++) a[i] <= b[i]'")
    var = m[1]
    reads = parse_expr(m[2]) + parse_expr(parts[1])
    step = re.fullmatch(rf"(?:{var}\s*(?:\+\+|--)|(?:\+\+|--)\s*{var}|{var}\s*[-+*]?=\s*(.+)"
                        rf"|{var}\s*(?:<<|>>)=\s*(.+))", parts[2], re.S)
    if not step:
        raise ParseError(f"loop step '{parts[2]}' is not supported")
    if step[1] or step[2]:
        reads += parse_expr(step[1] or step[2])
    return var, [r for r in reads if r != var]


def _statement(text, pos):
    """Parse one statement inside (or starting) a for action: (list of items, reads, end)."""
    pos = re.compile(r"[\s;]*").match(text, pos).end()
    word = re.compile(r"(for|if|begin)\b|").match(text, pos)
    if word[1] == "for":
        head, end = _group(text, word.end())
        var, reads = _loop_head(head)
        body, inner, end = _statement(text, end)
        reads += [r for r in inner if r != var]
        return [Loop(f"for ({' '.join(head.split())})", body, reads)], reads, end
    if word[1] == "if":
        cond, end = _group(text, word.end())
        reads = parse_expr(cond)
        yes, more, end = _statement(text, end)
        reads, no = reads + more, []
        if other := re.compile(r"[\s;]*else\b").match(text, end):
            no, more, end = _statement(text, other.end())
            reads += more
        return [Branch(" ".join(cond.split()), yes, no)], reads, end
    if word[1] == "begin":
        items, reads, end = [], [], word.end()
        while not (stop := re.compile(r"[\s;]*end\b").match(text, end)):
            if not text[end:].strip(" \n\t;"):
                raise ParseError("a loop has 'begin' without 'end'")
            more, inner, end = _statement(text, end)
            items += more
            reads += inner
        return items, reads, stop.end()
    end = re.compile(r"[^;\n]*").match(text, pos).end()
    if not text[pos:end].strip():
        raise ParseError("a loop has nothing to do")
    action = parse_action(text[pos:end].strip())
    return [action], list(action.reads), end


def split_actions(text):
    """[(source text, parsed action or None, error or None)] for the text of a box."""
    text = re.sub(r"//[^\n]*", "", text)
    out, pos = [], 0
    while pos < len(text):
        pos = re.compile(r"[\s;]*").match(text, pos).end()
        if pos >= len(text):
            break
        line_end = re.compile(r"[^;\n]*").match(text, pos).end()
        if re.compile(r"for\b").match(text, pos):
            try:
                items, _, end = _statement(text, pos)
                out.append((" ".join(text[pos:end].split()), items[0], None))
            except ParseError as err:
                end = re.compile(r"[^\n]*").match(text, pos).end()
                out.append((text[pos:end].strip(), None, err))
            pos = end
            continue
        source = text[pos:line_end].strip()
        try:
            out.append((source, parse_action(source), None))
        except ParseError as err:
            out.append((source, None, err))
        pos = line_end
    return out


def action_lines(text):
    return [source for source, _, _ in split_actions(text)]


def parse_actions(text):
    parts = split_actions(text)
    for _, _, err in parts:
        if err:
            raise err
    return [item for _, item, _ in parts]


WRAP = 46


def display_lines(text):
    """Lines as drawn in a box, and whether any had to be folded."""
    out, folded = [], False
    for line in action_lines(text):
        if len(line) > WRAP:
            parts = textwrap.wrap(line, WRAP, subsequent_indent="    ", break_long_words=False,
                                  break_on_hyphens=False)
            folded |= len(parts) > 1
            out += parts
        else:
            out.append(line)
    return out, folded


# ------------------------------------------------------------------ checks
@dataclass
class Problem:
    severity: str           # "error" or "warning"
    message: str
    block: int | None = None


@dataclass
class Usage:
    """How the chart uses each name; the value is the first block that does so."""
    comb: dict = field(default_factory=dict)
    regs: dict = field(default_factory=dict)
    reads: dict = field(default_factory=dict)


def collect_usage(chart):
    """Usage over every block that parses, plus a Problem for each piece that does not."""
    use, problems = Usage(), []
    for b in chart.blocks.values():
        if b.kind == DECISION:
            try:
                for n in parse_expr(b.cond):
                    use.reads.setdefault(n, b.id)
            except ParseError as err:
                text = str(err) if b.cond.strip() else "Decision has no condition"
                problems.append(Problem("error", text, b.id))
            continue
        for _, item, err in split_actions(b.actions):
            if err:
                problems.append(Problem("error", str(err), b.id))
                continue
            for name, registered in assigned(item):
                (use.regs if registered else use.comb).setdefault(name, b.id)
            for n in item.reads:
                use.reads.setdefault(n, b.id)
    return use, problems


def names_in_code(text):
    """Every identifier in a piece of SystemVerilog, outside comments and strings."""
    text = re.sub(r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"', " ", text, flags=re.S)
    return set(re.findall(r"(?<![\w$'])[A-Za-z_]\w*", text)) - KEYWORDS


def parse_code(text):
    """Value and width of a state code such as 5, 3'b101 or 4'hA; width is None if not given."""
    m = re.fullmatch(r"\s*(?:(\d+)\s*)?'([bodhBODH])\s*([0-9a-fA-F_]+)\s*|\s*(\d+)\s*", text)
    if not m:
        raise ValueError
    if m[4]:
        return int(m[4]), None
    value = int(m[3].replace("_", ""), {"b": 2, "o": 8, "d": 10, "h": 16}[m[2].lower()])
    width = int(m[1]) if m[1] else None
    if width is not None and value >> width:
        raise ValueError
    return value, width


def undeclared(chart):
    """Signals the chart uses but does not declare, with a best guess for each."""
    use, _ = collect_usage(chart)
    known = {s.name for s in chart.signals} | {p.name for p in chart.parameters}
    known |= {chart.clock, chart.reset} | {b.name for b in chart.states()}
    known |= names_in_code(chart.other_logic)
    out = {}
    for name in [*use.reads, *use.comb, *use.regs]:
        if name not in known and name not in out:
            kind = "internal" if name in use.regs else "output" if name in use.comb else "input"
            out[name] = Signal(name, kind)
    return list(out.values())


def find_stateless_loop(chart):
    """A block on a loop that never passes through a state, or None."""
    colour = {}

    def visit(bid):
        colour[bid] = 1
        for n in chart.successors(bid):
            if chart.blocks[n].kind == STATE:
                continue
            if colour.get(n) == 1:
                return n
            if n not in colour and (hit := visit(n)) is not None:
                return hit
        colour[bid] = 2
        return None

    for b in chart.blocks.values():
        if b.kind != STATE and b.id not in colour and (hit := visit(b.id)) is not None:
            return hit
    return None


def validate(chart):
    use, problems = collect_usage(chart)

    def error(msg, block=None):
        problems.append(Problem("error", msg, block))

    def warn(msg, block=None):
        problems.append(Problem("warning", msg, block))

    # --- names
    owners = {}

    def claim(name, what, block=None):
        if not IDENT_RE.match(name):
            error(f"{what} has no name" if not name else
                  f"'{name}' is not a legal name for {what.lower()}", block)
        elif name in KEYWORDS:
            error(f"{what} '{name}' is a SystemVerilog keyword", block)
        elif name in owners:
            error(f"{what} '{name}' has the same name as {owners[name].lower()} '{name}'", block)
        else:
            owners[name] = what

    if not IDENT_RE.match(chart.state_var) or chart.state_var in KEYWORDS:
        error(f"'{chart.state_var}' is not a legal name for the state signal")
    for n in ("", "_next", "_t"):
        owners[chart.state_var + n] = "Generated name"
    elsewhere = names_in_code(chart.other_logic)
    imports = re.search(r"^\s*import\b.*\*", chart.other_logic, re.M)
    if not IDENT_RE.match(chart.module) or chart.module in KEYWORDS:
        error(f"'{chart.module}' is not a legal module name")
    claim(chart.clock, "Clock")
    claim(chart.reset, "Reset")

    params = set()

    def constant(text, what):
        try:
            for n in parse_expr(text):
                if n not in params:
                    error(f"{what} uses '{n}', which is not a parameter")
        except ParseError as err:
            error(f"{what}: {err}")

    for p in chart.parameters:
        claim(p.name, "Parameter")
        constant(p.value, f"Value of parameter '{p.name}'")
        params.add(p.name)
    signals = {}
    for s in chart.signals:
        claim(s.name, "Signal")
        signals.setdefault(s.name, s)
        if s.width.strip().startswith("["):
            for part in re.split(r"[\[\]:]+", s.width.strip().strip("[]")):
                constant(part, f"Width of '{s.name}'")
        else:
            constant(s.width, f"Width of '{s.name}'")
        if s.width.strip().isdigit() and int(s.width) == 0:
            error(f"Width of '{s.name}' must be at least 1")
        if s.array.strip():
            if not re.fullmatch(r"(\s*\[[^\[\]]+\])+\s*", s.array):
                error(f"Array size of '{s.name}' should look like [8] or [N]")
            else:
                for part in (p for d in re.findall(r"\[([^\]]+)\]", s.array) for p in d.split(":")):
                    constant(part, f"Array size of '{s.name}'")
        value = s.value.strip()
        if value in ("none", "hold"):
            if s.name not in use.regs:
                error(f"'{s.name}' is not a register, so its default cannot be '{value}'")
        elif value and s.direction != "input" and not s.external:
            constant(value, f"Reset/default value of '{s.name}'")
    for b in chart.states():
        claim(b.name, "State", b.id)
    if chart.encoding == "custom":
        codes = {}
        for b in chart.states():
            try:
                code = parse_code(b.code)[0]
            except ValueError:
                error(f"State {b.name} needs a code, such as 5 or 3'b101", b.id)
                continue
            if code in codes:
                error(f"States {codes[code]} and {b.name} have the same code", b.id)
            codes[code] = b.name
    for name in use.regs:
        if name in signals:
            claim(name + "_next", "Generated name", use.regs[name])

    # --- how signals are used
    state_names = {b.name for b in chart.states()}
    for name, block in {**use.regs, **use.comb, **use.reads}.items():
        if name in signals or name in params or name in state_names and name in use.reads \
                and name not in use.regs and name not in use.comb:
            continue
        if name in (chart.clock, chart.reset):
            error(f"'{name}' is the clock or reset and cannot be used in the chart", block)
        elif name in state_names:
            error(f"'{name}' is a state; draw an arrow to it instead", block)
        elif name not in elsewhere:
            if imports and name not in use.regs and name not in use.comb:
                warn(f"'{name}' is not declared here; it should come from the imported package", block)
            else:
                error(f"'{name}' is not declared", block)
    for name, block in {**use.regs, **use.comb}.items():
        if name in params:
            error(f"'{name}' is a parameter and cannot be assigned", block)
        elif name in signals and signals[name].direction == "input":
            error(f"'{name}' is an input and cannot be assigned", block)
        elif name in signals and signals[name].external:
            error(f"'{name}' is driven by the other logic and cannot be assigned here", block)
        if name in use.regs and name in use.comb:
            error(f"'{name}' is assigned with both '=' and '<='; pick one", block)
    for s in chart.signals:
        driven = s.name in use.regs or s.name in use.comb
        if s.external and s.direction != "input":
            if s.name not in elsewhere:
                error(f"'{s.name}' is marked as driven by the other logic, which does not mention it")
        elif s.direction == "input" and s.name not in use.reads and s.name not in elsewhere:
            warn(f"Input '{s.name}' is never used")
        elif s.direction != "input" and not driven:
            warn(f"'{s.name}' is never assigned, so it stays at its default value")
        if s.name in use.comb and s.name in use.reads:
            warn(f"'{s.name}' is combinational and also read in the chart; a reader sees only "
                 "values set earlier on the same path", use.reads[s.name])

    # --- structure
    if not chart.states():
        error("The chart has no states")
        return problems
    if chart.reset_state not in {b.id for b in chart.states()}:
        error("No reset state is chosen")
    for b in chart.blocks.values():
        for port in b.ports:
            if chart.target(b.id, port) is None:
                exit_ = {"true": "1 exit", "false": "0 exit"}.get(port, "exit")
                error(f"{describe(b)}: {exit_} is not connected", b.id)
        if b.kind == OUTPUT and not list(action_lines(b.actions)):
            warn("Conditional output box is empty", b.id)
        if b.kind == DECISION:
            t, f = chart.target(b.id, "true"), chart.target(b.id, "false")
            if t is not None and t == f:
                warn(f"{describe(b)}: both exits go to the same block", b.id)
    if (hit := find_stateless_loop(chart)) is not None:
        error(f"{describe(chart.blocks[hit])} is on a loop with no state in it", hit)
    if chart.reset_state in chart.blocks:
        seen = set(chart.reachable(chart.reset_state))
        for b in chart.blocks.values():
            if b.id not in seen:
                warn(f"{describe(b)} cannot be reached from the reset state", b.id)
    problems.sort(key=lambda p: p.severity != "error")
    return problems


def describe(b):
    if b.kind == STATE:
        return f"State {b.name or '(unnamed)'}"
    if b.kind == DECISION:
        return f"Decision '{b.cond.strip()}'" if b.cond.strip() else "Decision"
    first = next(iter(action_lines(b.actions)), "")
    return f"Output box '{first}'" if first else "Output box"
