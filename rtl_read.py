"""Read Verilog or SystemVerilog with slang and present one module in a form rtl2asm can work on:
a light syntax tree, declarations, and the drivers (always blocks and assigns) as statement lists.
"""
import re
from collections import Counter
from dataclasses import dataclass, field
from itertools import takewhile
from pathlib import Path

import pyslang
from pyslang import ast, parsing, syntax

from asm_model import KEYWORDS


class ConvertError(ValueError):
    """The module cannot be turned into a chart; the message says why."""


# ------------------------------------------------------------------ syntax tree
class Tok:
    __slots__ = ("text", "is_id", "lead")

    def __init__(self, token):
        self.text = token.rawText.strip()
        self.is_id = token.kind == parsing.TokenKind.Identifier
        self.lead = [(str(t.kind)[11:], t.getRawText()) for t in token.trivia]


class Node:
    """A syntax node. `cls` is slang's class name without the Syntax ending."""
    __slots__ = ("cls", "kids", "_toks")

    def __init__(self, node):
        self.cls = type(node).__name__.removesuffix("Syntax")
        self.kids = []
        self._toks = None
        for k in node:
            if k is None:
                continue
            if isinstance(k, parsing.Token):
                if k.rawText:
                    self.kids.append(Tok(k))
            else:
                self.kids.append(Node(k))

    @property
    def toks(self):
        if self._toks is None:
            self._toks = [t for k in self.kids for t in ([k] if isinstance(k, Tok) else k.toks)]
        return self._toks

    @property
    def nodes(self):
        return [k for k in self.kids if isinstance(k, Node) and k.cls != "AttributeInstance"]

    @property
    def words(self):
        """Text of the tokens directly under this node."""
        return [k.text for k in self.kids if isinstance(k, Tok)]

    @property
    def text(self):
        return code_text(self.toks)

    def walk(self):
        yield self
        for k in self.kids:
            if isinstance(k, Node):
                yield from k.walk()

    def find(self, cls):
        return [n for n in self.walk() if n.cls == cls]

    def child(self, cls):
        return next((n for n in self.nodes if n.cls == cls), None)


def code_text(toks, rename=None, verbatim=False):
    """Source text of some tokens: on one line, or verbatim with its layout and comments."""
    out = []
    for i, t in enumerate(toks):
        if verbatim:
            out.append("".join(s for k, s in t.lead
                               if k in ("Whitespace", "EndOfLine", "LineComment", "BlockComment")))
        elif t.lead and i:
            out.append(" ")
        text = t.text
        if rename and t.is_id and text in rename and not is_member(toks, i):
            text = rename[text]
            if i and toks[i - 1].text == "." and toks[i + 1].text != "(":
                text = f"{t.text}({text})"          # .state  ->  .state(renamed)
        out.append(text)
    return "".join(out)


def is_member(toks, i):
    """Is token i a port or field name rather than a signal?"""
    if i == 0 or toks[i - 1].text != ".":
        return False
    after_value = i > 1 and (toks[i - 2].is_id or toks[i - 2].text == "]")
    return after_value or (i + 1 < len(toks) and toks[i + 1].text == "(")


def names(node):
    """Identifiers a piece of code mentions."""
    toks = node.toks
    return {t.text for i, t in enumerate(toks) if t.is_id and not is_member(toks, i)}


def is_wildcard_connection(node):
    toks = node.toks
    return any(t.text == ".*" or t.text == "." and i + 1 < len(toks) and toks[i + 1].text == "*"
               for i, t in enumerate(toks))


# ------------------------------------------------------------------ statements
@dataclass(eq=False)
class Cond:
    """A condition: one expression, or a case subject compared with the items of one branch."""
    node: Node
    items: list | None = None
    mode: str = "case"                      # case, casez, casex or inside
    bound: dict = field(default_factory=dict)   # values already known for it

    @property
    def reads(self):
        out = names(self.node)
        for i in self.items or ():
            out |= names(i)
        return out


@dataclass(eq=False)
class Assign:
    lhs: Node
    rhs: Node
    nonblocking: bool

    def __post_init__(self):
        self.bases = lhs_bases(self.lhs)
        self.targets = set(self.bases or ())
        self.whole = self.lhs.cls == "IdentifierName"
        index_names = [t.text for t in self.lhs.toks if t.is_id]
        for b in self.bases or ():
            index_names.remove(b)
        self.lhs_reads = set(index_names)
        self.reads = names(self.rhs) | self.lhs_reads

    def text(self):
        return f"{self.lhs.text} {'<=' if self.nonblocking else '='} {self.rhs.text};"


@dataclass(eq=False)
class If:
    cond: Cond
    yes: list
    no: list


@dataclass(eq=False)
class Case:
    head: str                               # for example "unique case"
    subject: Node
    items: list                             # [(list of item nodes, or None for default, body)]
    mode: str


@dataclass(eq=False)
class Opaque:
    """A statement a chart cannot show, such as a for loop."""
    node: Node
    targets: set
    reads: set
    blocking: bool


@dataclass(eq=False)
class Loop(Opaque):
    """A for loop made only of assignments of one kind; a chart can show it as an action."""
    nonblocking: bool = True
    outer: str | None = None                # loop variable, if declared outside the loop
    whole: bool = False

    def action(self, text):
        """The loop as a chart action, with its variable declared in it."""
        if self.outer:
            text = re.sub(r"^for\s*\(\s*", "for (int ", text)
        return text


def lhs_bases(n):
    if n.cls in ("IdentifierName", "IdentifierSelectName", "ScopedName", "ElementSelectExpression"):
        first = n.toks[0]
        return [first.text] if first.is_id and "::" not in [t.text for t in n.toks] else None
    if n.cls == "ConcatenationExpression":
        parts = [lhs_bases(k) for k in n.nodes]
        return None if None in parts else [b for p in parts for b in p]
    return None


ASSIGNS = {"=", "<=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>=", "<<<=", ">>>="}


def assignments_in(node):
    """(base names, is blocking) for every assignment anywhere under a node."""
    out = []
    for n in node.walk():
        if n.cls == "BinaryExpression" and n.words and n.words[0] in ASSIGNS:
            out.append((lhs_bases(n.nodes[0]), n.words[0] != "<="))
        elif n.cls in ("PostfixUnaryExpression", "PrefixUnaryExpression") \
                and {"++", "--"} & set(n.words):
            out.append((lhs_bases(n.nodes[0]), True))
    return out


def statement_root_assign(node):
    """slang parses a <= b the same way in a statement and in a condition; this tells them apart."""
    n = node.nodes[0] if node.nodes else None
    if n is not None and n.cls == "BinaryExpression" and n.words[0] in ("=", "<="):
        return n
    return None


def make_opaque(node):
    local = {d.toks[0].text for d in node.find("Declarator")}
    targets, blocking = set(), False
    for stmt in node.find("ExpressionStatement"):
        for bases, is_blocking in assignments_in(stmt.nodes[0])[:1]:
            own = set(bases or ()) - local
            targets |= own
            blocking |= is_blocking and bool(own)
    return Opaque(node, targets, names(node) - local, blocking)


def make_loop(node):
    """A Loop if the statement is a for loop over plain assignments, else an Opaque."""
    start = node.nodes[0]
    stmts = [s.nodes[0] for s in node.find("ExpressionStatement")]
    found = [assignments_in(s)[:1] for s in stmts]
    kinds = {s.words[0] if s.cls == "BinaryExpression" else None for s in stmts}
    if not stmts or kinds not in ({"="}, {"<="}) or any(not f or f[0][0] is None for f in found):
        return make_opaque(node)
    local, outer = {d.toks[0].text for d in node.find("Declarator")}, None
    if start.cls == "BinaryExpression" and start.nodes[0].cls == "IdentifierName":
        outer = start.nodes[0].text
        local.add(outer)
    bases = [b for f in found for b in f[0][0]]
    if set(bases) & local:
        return make_opaque(node)
    toks = node.toks
    count = Counter(t.text for i, t in enumerate(toks) if t.is_id and not is_member(toks, i))
    count.subtract(bases)
    return Loop(node, set(bases), {n for n, k in count.items() if k > 0} - local, False,
                kinds == {"<="}, outer)


def lower(n):
    """Statement syntax to a list of statements."""
    if n.cls == "BlockStatement":
        inner = [k for k in n.nodes if k.cls != "NamedBlockClause"]
        if any("Declaration" in k.cls for k in inner):
            return [make_opaque(n)]
        return [s for k in inner for s in lower(k)]
    if n.cls == "EmptyStatement":
        return []
    if n.cls == "ForLoopStatement":
        return [make_loop(n)]
    if n.cls == "ConditionalStatement":
        cond = n.child("ConditionalPredicate")
        if not plain_predicate(cond):
            return [make_opaque(n)]
        body = [k for k in n.nodes if k is not cond]
        other = n.child("ElseClause")
        return [If(Cond(cond), lower(body[0]), lower(other.nodes[0]) if other else [])]
    if n.cls == "CaseStatement":
        words = n.words
        kind = next(w for w in words if w.startswith("case"))
        if "matches" in words or any(k.cls == "PatternCaseItem" for k in n.nodes):
            return [make_opaque(n)]
        items = []
        for k in n.nodes[1:]:
            if k.cls == "DefaultCaseItem":
                items.append((None, lower(k.nodes[0])))
            else:
                items.append((k.nodes[:-1], lower(k.nodes[-1])))
        head = " ".join(words[:words.index(kind) + 1])
        return [Case(head, n.nodes[0], items, "inside" if "inside" in words else kind)]
    if n.cls == "ExpressionStatement":
        a = statement_root_assign(n)
        if a is not None:
            rhs = a.nodes[1]
            if rhs.cls == "TimingControlExpression" and rhs.nodes[0].cls == "Delay":
                rhs = rhs.nodes[1]          # q <= #1 d: the delay means nothing to synthesis
            stmt = Assign(a.nodes[0], rhs, a.words[0] == "<=")
            if stmt.bases is not None:
                return [stmt]
        return [make_opaque(n)]
    return [make_opaque(n)]


def plain_predicate(n):
    return len(n.nodes) == 1 and len(n.nodes[0].nodes) == 1 and n.nodes[0].cls == "ConditionalPattern"


def flat(stmts):
    for s in stmts:
        yield s
        if isinstance(s, If):
            yield from flat(s.yes)
            yield from flat(s.no)
        elif isinstance(s, Case):
            for _, body in s.items:
                yield from flat(body)


def targets_of(stmts):
    return {t for s in flat(stmts) if isinstance(s, (Assign, Opaque)) for t in s.targets}


def reads_of(stmts):
    out = set()
    for s in flat(stmts):
        if isinstance(s, (Assign, Opaque)):
            out |= s.reads
        elif isinstance(s, If):
            out |= s.cond.reads
        else:
            out |= names(s.subject)
            for items, _ in s.items:
                for i in items or ():
                    out |= names(i)
    return out


def keep_targets(stmts, wanted):
    """The part of a statement list that assigns the wanted names."""
    out = []
    for s in stmts:
        if isinstance(s, (Assign, Opaque)):
            if s.targets & wanted:
                out.append(s)
        elif isinstance(s, If):
            yes, no = keep_targets(s.yes, wanted), keep_targets(s.no, wanted)
            if yes or no:
                out.append(If(s.cond, yes, no))
        else:
            items = [(i, keep_targets(b, wanted)) for i, b in s.items]
            if any(b for _, b in items):
                out.append(Case(s.head, s.subject, items, s.mode))
    return out


def write_statements(stmts, rename, depth=1):
    """Statements back to source text."""
    pad, out = "    " * depth, []

    def show(node):
        return code_text(node.toks, rename)

    for s in stmts:
        if isinstance(s, Assign):
            out.append(f"{pad}{show(s.lhs)} {'<=' if s.nonblocking else '='} {show(s.rhs)};")
        elif isinstance(s, Opaque):
            out.append(pad + show(s.node))
        elif isinstance(s, If):
            test = show(s.cond.node)
            out.append(f"{pad}if ({test if s.yes else f'!({test})'}) begin")
            out += write_statements(s.yes or s.no, rename, depth + 1)
            if s.yes and s.no:
                out.append(f"{pad}end else begin")
                out += write_statements(s.no, rename, depth + 1)
            out.append(f"{pad}end")
        else:
            inside = " inside" if s.mode == "inside" else ""
            head, items_ = s.head, s.items
            if not any(body for items, body in items_ if items is None):
                # nothing happens by default, so branches that do nothing can go
                items_ = [(i, b) for i, b in items_ if b]
                head = head.split()[-1]
            out.append(f"{pad}{head} ({show(s.subject)}){inside}")
            for items, body in items_:
                label = "default" if items is None else ", ".join(show(i) for i in items)
                out.append(f"{pad}    {label}: begin")
                out += write_statements(body, rename, depth + 2)
                out.append(f"{pad}    end")
            out.append(f"{pad}endcase")
    return out


# ------------------------------------------------------------------ module
@dataclass(eq=False)
class Decl:
    name: str
    member: int | None              # index in Module.members; None for an ANSI port
    direction: str = "internal"
    width: str | None = "1"         # None if the type is not a plain vector
    signed: bool = False
    array: str = ""                 # unpacked dimensions
    initial: bool = False

    @property
    def plain(self):
        return self.width is not None and not self.array


@dataclass(eq=False)
class Driver:
    kind: str                       # ff, comb, assign, init (wire x = ...), initial or other
    member: int
    body: list
    edges: list = field(default_factory=list)   # [("posedge", "clk"), ...]
    part: int = 0                   # which assignment or declarator of the member

    def __post_init__(self):
        self.targets, self.reads = targets_of(self.body), reads_of(self.body)


def load(paths, module=None, defines=(), incdirs=(), params=None):
    """Parse files and return (Module, names of all modules found).

    defines are NAME or NAME=VALUE; params gives parameters other values, as {name: SystemVerilog text}.
    """
    options = parsing.PreprocessorOptions()
    options.predefines = [d if "=" in d else d + "=1" for d in defines]
    options.additionalIncludePaths = [str(d) for d in incdirs]
    sources, bag = pyslang.SourceManager(), pyslang.Bag([options])
    trees = []
    for p in paths:
        if not Path(p).is_file():
            raise ConvertError(f"{p} does not exist")
        trees.append(syntax.SyntaxTree.fromFile(str(p), sources, bag))
    return load_trees(trees, module, params)


def load_text(text, module=None):
    return load_trees([syntax.SyntaxTree.fromText(text)], module)


def load_trees(trees, module, params=None):
    for t in trees:
        errors = [d for d in t.diagnostics if d.isError()]
        if errors:
            report = pyslang.DiagnosticEngine.reportAll(t.sourceManager, errors[:5])
            raise ConvertError("The file has syntax errors:\n" + report.strip())
    found = {}
    for t in trees:
        top = [t.root] if t.root.kind == syntax.SyntaxKind.ModuleDeclaration else \
            [m for m in getattr(t.root, "members", [])
             if m.kind == syntax.SyntaxKind.ModuleDeclaration]
        for m in top:
            found[m.header.name.valueText] = m
    if not found:
        raise ConvertError("No module was found")
    if module is None:
        module = next((n for n in found if len(found) == 1), None) or _most_state_like(found)
    if module not in found:
        raise ConvertError(f"There is no module '{module}'; found {', '.join(found)}")
    options = ast.CompilationOptions()
    options.topModules = {module}
    options.paramOverrides = [f"{name}={value}" for name, value in (params or {}).items()]
    compilation = ast.Compilation(pyslang.Bag([options]))
    for t in trees:
        compilation.addSyntaxTree(t)
    tops = [i for i in compilation.getRoot().topInstances if i.name == module]
    if not tops:
        raise ConvertError(f"Module '{module}' cannot be elaborated")
    result = Module(module, Node(found[module]), tops[0].body, params)
    result.keep = (compilation, trees)      # slang objects refer into these
    return result, list(found)


def _most_state_like(found):
    """With several modules and no choice made, prefer the one that looks most like an FSM."""
    def score(m):
        text = str(m)
        return len(re.findall(r"\bcase[xz]?\b", text)) + 5 * len(re.findall(r"\bstate\w*\s*<=", text))
    return max(found, key=lambda n: score(found[n]))


class Module:
    def __init__(self, name, node, body, params=None):
        self.name, self.body = name, body
        self.header = node.child("ModuleHeader")
        self.members = [k for k in node.nodes if k.cls not in ("ModuleHeader", "NamedBlockClause")]
        self.end = next(k for k in node.kids if isinstance(k, Tok) and k.text == "endmodule")
        self.decls, self.params, self.typedefs = {}, [], {}
        self.drivers, self.imports = [], []
        self._consts = {}
        for i, m in enumerate(self.members):
            if m.cls == "TypedefDeclaration":
                self.typedefs[m.words[1]] = (i, m.nodes[0])
        self._read_header()
        for i, m in enumerate(self.members):
            self._read_member(i, m)
        missing = [p for p in self.port_order if p not in self.decls]
        if missing:
            raise ConvertError(f"Port '{missing[0]}' has no declaration")
        self._set_parameters(params or {})
        for d in self.decls.values():
            d.width, d.array = d.width and self.settle(d.width), self.settle(d.array)

    def _set_parameters(self, values):
        known = {p[0] for p in self.params if not p[3]}
        for name in values:
            if name not in known:
                raise ConvertError(f"Module '{self.name}' has no parameter '{name}'")
        self.params = [(name, values.get(name, text) if not local else text, kind, local, member)
                       for name, text, kind, local, member in self.params]
        self.params = [(name, text if local else self.settle(text), kind, local, member)
                       for name, text, kind, local, member in self.params]

    # ---- names and types
    def const(self, name):
        """(value, width) of a parameter or enum member, or None."""
        if name not in self._consts:
            result, sym = None, self.body.lookupName(name)
            if sym is not None and sym.kind in (ast.SymbolKind.Parameter, ast.SymbolKind.EnumValue):
                try:
                    result = int(sym.value.value), sym.type.bitWidth
                except (TypeError, ValueError, AttributeError, RuntimeError):
                    result = None
            self._consts[name] = result
        return self._consts[name]

    def settle(self, text):
        """Replace constants that are not parameters of this module, such as a package's, by
        their values. A chart can only refer to its own parameters."""
        mine = {p[0] for p in self.params}

        def value(m):
            name = re.sub(r"\s", "", m[0])
            known = None if name in mine or name in KEYWORDS else self.const(name)
            if known is None:
                return m[0]
            number, width = known
            signed = self.body.lookupName(name).type.isSigned
            if signed and width == 32:
                return str(number) if number >= 0 else f"({number})"
            size = f"{width}'{'s' if signed else ''}d"
            return f"{size}{number}" if number >= 0 else f"(-{size}{-number})"
        return re.sub(r"(?<![\w$'`.:])[A-Za-z_]\w*(?:\s*::\s*\w+)?", value, text)

    def sem_type(self, name):
        sym = self.body.find(name) or self.body.lookupName(name)
        return getattr(sym, "type", None)

    def bits(self, name):
        t = self.sem_type(name)
        return t.bitWidth if t is not None and t.isIntegral else None

    def enum_members(self, name):
        t = self.sem_type(name)
        if t is None or not t.isEnum:
            return {}
        return {e.name: int(e.value.value) for e in t.canonicalType}

    def plain_type(self, n):
        """(width text, signed) of a type that is a plain vector, else None."""
        signed = "signed" in n.words
        dims = [k for k in n.nodes if k.cls == "VariableDimension"]
        if n.cls == "ImplicitType":
            return vector_width(dims), signed
        if n.cls == "IntegerType":
            fixed = {"byte": "8", "shortint": "16", "int": "32", "integer": "32", "longint": "64"}
            word = n.words[0]
            if word in fixed:
                return fixed[word], "unsigned" not in n.words
            return (vector_width(dims), signed) if word in ("reg", "logic", "bit") else None
        if n.cls == "NamedType" and not dims:
            name = n.text
            if name in self.typedefs:
                return self.plain_type(self.typedefs[name][1])
            return self._foreign_type(name)
        return None

    def _foreign_type(self, name):
        """A vector type from a package: only its size at the current parameter values is available."""
        sym = self.body.lookupName(name)
        try:
            t = sym.type.canonicalType if sym.kind != ast.SymbolKind.TypeAlias \
                else sym.targetType.type.canonicalType
            if t.kind == ast.SymbolKind.ScalarType:
                return "1", t.isSigned
            if t.kind == ast.SymbolKind.PackedArrayType and t.range.right == 0 \
                    and t.elementType.kind == ast.SymbolKind.ScalarType:
                return str(t.bitWidth), t.isSigned
        except AttributeError:
            pass
        return None

    # ---- header
    def _read_header(self):
        self.port_order = []
        for n in self.header.nodes:
            if n.cls == "PackageImportDeclaration":
                self.imports.append(n.text)
            elif n.cls == "ParameterPortList":
                local = False
                for p in n.nodes:
                    if p.cls != "ParameterDeclaration":
                        raise ConvertError("Type parameters are not supported")
                    if p.words and p.words[0] in ("parameter", "localparam"):
                        local = p.words[0] == "localparam"
                    self._read_parameters(p, local, None)
            elif n.cls == "AnsiPortList":
                self._read_ansi_ports(n)
            elif n.cls == "NonAnsiPortList":
                for p in n.nodes:
                    if p.cls != "ImplicitNonAnsiPort" or len(p.toks) != 1:
                        raise ConvertError(f"Port '{p.text}' is written in a form that is not supported")
                    self.port_order.append(p.text)
            elif n.cls == "WildcardPortList":
                raise ConvertError("Wildcard port lists are not supported")

    def _read_ansi_ports(self, n):
        direction, kind = "input", ("1", False)
        for p in n.nodes:
            if p.cls != "ImplicitAnsiPort":
                raise ConvertError(f"Port '{p.text}' is written in a form that is not supported")
            head, declarator = p.nodes[0], p.nodes[1]
            if head.cls not in ("VariablePortHeader", "NetPortHeader"):
                raise ConvertError(f"Interface port '{p.text}' is not supported")
            if head.toks:
                words = head.words
                given = next((w for w in words if w in ("input", "output", "inout", "ref")), None)
                direction = given or direction
                kind = self.plain_type(head.nodes[0])
            self._add_port(declarator, direction, kind, None)

    def _add_port(self, declarator, direction, kind, member):
        name = declarator.toks[0].text
        if direction not in ("input", "output"):
            raise ConvertError(f"'{name}' is an {direction} port, which charts do not support")
        if kind is None:
            raise ConvertError(f"Port '{name}' is not a plain vector or an array of them; enum and "
                               "struct ports are not supported")
        self.decls[name] = Decl(name, member, direction, *kind, array_size(declarator))
        if member is None:
            self.port_order.append(name)

    def _read_parameters(self, n, local, member):
        kind = n.nodes[0]
        for d in n.find("Declarator"):
            value = d.child("EqualsValueClause")
            if value is None or d.child("VariableDimension"):
                raise ConvertError(f"Parameter '{d.toks[0].text}' is in a form that is not supported")
            self.params.append((d.toks[0].text, value.nodes[0].text, kind, local, member))

    # ---- members
    def _read_member(self, i, m):
        if m.cls == "PortDeclaration":
            head = m.nodes[0]
            direction = next((w for w in head.words if w in ("input", "output", "inout")), "")
            for d in m.nodes[1:]:
                self._add_port(d, direction, self.plain_type(head.nodes[0]), i)
        elif m.cls in ("DataDeclaration", "NetDeclaration"):
            self._read_declaration(i, m)
        elif m.cls == "ParameterDeclarationStatement":
            p = m.nodes[0]
            if p.cls == "ParameterDeclaration":
                self._read_parameters(p, p.words[0] == "localparam", i)
        elif m.cls == "ContinuousAssign":
            exprs = [k for k in m.nodes if k.cls == "BinaryExpression"]
            simple = len(exprs) == len(m.nodes)
            for part, e in enumerate(exprs):
                a = Assign(e.nodes[0], e.nodes[1], False)
                body = [a] if simple and a.bases is not None else [make_assign_opaque(e)]
                self.drivers.append(Driver("assign", i, body, part=part))
        elif m.cls == "ProceduralBlock":
            self.drivers.append(self._read_process(i, m))
        elif m.cls not in ("TypedefDeclaration", "PackageImportDeclaration", "FunctionDeclaration"):
            # instances, generate blocks and so on: note what they might assign
            found = {b for bases, _ in assignments_in(m) for b in bases or ()}
            d = Driver("other", i, [])
            d.targets, d.reads = found, names(m)
            self.drivers.append(d)

    def _read_declaration(self, i, m):
        kind = next((k for k in m.nodes if k.cls != "Declarator"), None)
        plain = self.plain_type(kind) if kind is not None else ("1", False)
        for part, d in enumerate(k for k in m.nodes if k.cls == "Declarator"):
            name = d.toks[0].text
            value = d.child("EqualsValueClause")
            if name in self.decls:          # output q; reg [3:0] q;
                port = self.decls[name]
                if port.width == "1" and plain:
                    port.width = plain[0]
                port.signed |= bool(plain and plain[1])
                port.member = i
                port.initial = value is not None
                continue
            width, signed = plain or (None, False)
            self.decls[name] = Decl(name, i, "internal", width, signed,
                                    array_size(d),
                                    value is not None and m.cls == "DataDeclaration")
            if value is not None and m.cls == "NetDeclaration":
                target = Node.__new__(Node)
                target.cls, target.kids, target._toks = "IdentifierName", [d.toks[0]], None
                self.drivers.append(Driver("init", i, [Assign(target, value.nodes[0], False)],
                                           part=part))

    def _read_process(self, i, m):
        word = next(w for w in m.words if w in ("always", "always_comb", "always_ff", "always_latch",
                                                "initial", "final"))
        stmt = m.nodes[-1]
        if word == "always_comb":
            return Driver("comb", i, lower(stmt))
        if word == "initial":
            return Driver("initial", i, lower(stmt))
        if word in ("always", "always_ff") and stmt.cls == "TimingControlStatement":
            control, body = stmt.nodes[0], stmt.nodes[1]
            if control.cls == "ImplicitEventControl":
                return Driver("comb", i, lower(body))
            events = control.find("SignalEventExpression")
            edges = [(e.words[0] if e.words else "", e.nodes[0].text) for e in events]
            if events and not control.find("IffEventClause"):
                if all(e in ("posedge", "negedge") for e, _ in edges):
                    return Driver("ff", i, lower(body), edges)
                if not any(e for e, _ in edges):
                    return Driver("comb", i, lower(body))       # always @(a or b)
        return Driver("other", i, [make_opaque(stmt)])

    def member_text(self, i, rename):
        """Source of a member with its own comments, but not its neighbours'."""
        toks = self.members[i].toks
        after = self.members[i + 1].toks[0] if i + 1 < len(self.members) else self.end
        lead = toks[0].lead
        ends = [k for k, (kind, _) in enumerate(lead) if kind == "EndOfLine"]
        own = lead[ends[0] + 1:] if ends else []        # before that is the last member's comment
        tail = list(takewhile(lambda t: t[0] != "EndOfLine", after.lead))
        first = Tok.__new__(Tok)
        first.text, first.is_id, first.lead = toks[0].text, toks[0].is_id, own
        text = code_text([first, *toks[1:]], rename, verbatim=True)
        if any(k.endswith("Comment") for k, _ in tail):
            text += "".join(s for k, s in tail if k != "Directive")
        return text.strip("\n").rstrip()


def make_assign_opaque(expr):
    bases = [b for b in (lhs_bases(expr.nodes[0]) or [])]
    if not bases:
        bases = [t.text for t in expr.nodes[0].toks if t.is_id]
    return Opaque(expr, set(bases), names(expr), True)


def array_size(declarator):
    return "".join(d.text for d in declarator.nodes if d.cls == "VariableDimension")


def vector_width(dims):
    """Width text for the Signals table, or [a:b] copied as it is when bit 0 is not the last."""
    if not dims:
        return "1"
    whole = "".join(d.text for d in dims)
    sel = dims[0].find("RangeSelect")
    if len(dims) != 1 or not sel:
        return whole
    left, right = sel[0].nodes[:2]
    if right.text != "0" or left.text == "0":
        return whole
    if left.text.isdigit():
        return str(int(left.text) + 1)
    if left.cls == "BinaryExpression" and left.words == ["-"] and left.nodes[1].text == "1":
        text = left.nodes[0].text
        return text[1:-1] if left.nodes[0].cls == "ParenthesizedExpression" else text
    return whole
