"""Tokenizer and expression parser for VB6 source text.

The parser builds a small tree of tuples that the C# writer walks:

    ("num", text)            ("str", value)          ("bool", True/False)
    ("nothing",)             ("date", text)          ("me",)
    ("id", name)             ("with", name)          (a ".name" inside With)
    ("mem", base, name)      ("call", target, args)  (args: list of node or None)
    ("bin", OP, a, b)        ("un", OP, a)           ("paren", a)
    ("named", name, a)       ("new", type)           ("typeof", a, type)
    ("addressof", name)
"""
from __future__ import annotations

import re

_TOKEN = re.compile(
    r"""
    (?P<ws>[ \t]+)
   |(?P<str>"(?:[^"]|"")*")
   |(?P<date>\#[0-9/:\-.APMapm ]+\#)
   |(?P<num>&[Hh][0-9A-Fa-f]+&?|&[Oo][0-7]+&?|(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?[%&!#@]?)
   |(?P<id>\[[^\]]+\]|[A-Za-z_][A-Za-z0-9_]*(?:\$|[%!#@](?![\w"(])|&(?=\s*(?:$|[,)])))?)
   |(?P<op>:=|<>|<=|>=|=<|=>|[-+*/\\^&=<>(),.:!;\#])
    """,
    re.X,
)

KEYWORD_OPS = {"AND", "OR", "XOR", "NOT", "MOD", "EQV", "IMP", "LIKE", "IS"}

PREC = {
    "IMP": 1, "EQV": 2, "XOR": 3, "OR": 4, "AND": 5,
    "=": 7, "<>": 7, "<": 7, ">": 7, "<=": 7, ">=": 7, "LIKE": 7, "IS": 7,
    "&": 8, "+": 9, "-": 9, "MOD": 10, "\\": 11, "*": 12, "/": 12, "^": 14,
}
PREC_NOT = 6
PREC_NEG = 13


class ParseError(Exception):
    pass


class Token:
    __slots__ = ("kind", "text", "space_before")

    def __init__(self, kind: str, text: str, space_before: bool):
        self.kind, self.text, self.space_before = kind, text, space_before

    @property
    def up(self) -> str:
        return self.text.upper()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"{self.kind}:{self.text}"


def tokenize(text: str) -> list[Token]:
    out: list[Token] = []
    pos, space = 0, False
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if not m:
            raise ParseError(f"unexpected character {text[pos]!r} in: {text}")
        kind = m.lastgroup
        pos = m.end()
        if kind == "ws":
            space = True
            continue
        tok = m.group(kind)
        if kind == "id" and tok.startswith("["):
            tok = tok[1:-1]
        elif kind == "id" and tok.upper() in KEYWORD_OPS:
            kind = "op"
        out.append(Token(kind, tok, space))
        space = False
    return out


def split_comment(line: str) -> tuple[str, str | None]:
    """Split ``code ' comment`` (quotes inside strings are left alone)."""
    in_str = False
    for i, ch in enumerate(line):
        if ch == '"':
            in_str = not in_str
        elif ch == "'" and not in_str:
            return line[:i].rstrip(), line[i + 1:]
    stripped = line.lstrip()
    if re.match(r"(?i)rem(\s|$)", stripped):
        return "", stripped[4:]
    return line.rstrip(), None


def split_statements(code: str) -> list[str]:
    """Split ``a: b`` on colons outside strings (a leading ``label:`` stays whole)."""
    parts, cur, in_str = [], [], False
    for ch in code:
        if ch == '"':
            in_str = not in_str
        if ch == ":" and not in_str:
            parts.append("".join(cur))
            cur = []
            continue
        cur.append(ch)
    parts.append("".join(cur))
    # ':=' (named argument) was split by mistake: glue it back
    merged: list[str] = []
    for p in parts:
        if merged and p.startswith("="):
            merged[-1] += ":" + p
        else:
            merged.append(p)
    return [p.strip() for p in merged if p.strip()]


class Parser:
    def __init__(self, tokens: list[Token]):
        self.t = tokens
        self.i = 0

    # ---- token helpers ------------------------------------------------------------
    def peek(self, k: int = 0) -> Token | None:
        j = self.i + k
        return self.t[j] if j < len(self.t) else None

    def at_end(self) -> bool:
        return self.i >= len(self.t)

    def next(self) -> Token:
        if self.at_end():
            raise ParseError("unexpected end of statement")
        tok = self.t[self.i]
        self.i += 1
        return tok

    def accept(self, text: str) -> bool:
        tok = self.peek()
        if tok is not None and tok.up == text.upper() and tok.kind != "str":
            self.i += 1
            return True
        return False

    def expect(self, text: str) -> None:
        if not self.accept(text):
            got = self.peek()
            raise ParseError(f"expected {text!r}, got {got.text if got else 'end'!r}")

    def ident(self) -> str:
        tok = self.next()
        if tok.kind != "id":
            raise ParseError(f"expected a name, got {tok.text!r}")
        return tok.text

    def rest_text(self) -> str:
        return " ".join(t.text for t in self.t[self.i:])

    # ---- expressions -----------------------------------------------------------------
    def expr(self, min_prec: int = 0):
        left = self.unary()
        while True:
            tok = self.peek()
            if tok is None or tok.kind not in ("op",):
                break
            op = tok.up
            if op == "=<":
                op = "<="
            elif op == "=>":
                op = ">="
            prec = PREC.get(op)
            if prec is None or prec < min_prec:
                break
            self.i += 1
            right = self.expr(prec + 1)
            left = ("bin", op, left, right)
        return left

    def unary(self):
        tok = self.peek()
        if tok is not None and tok.kind == "op":
            if tok.up == "NOT":
                self.i += 1
                return ("un", "NOT", self.expr(PREC_NOT + 1))
            if tok.text == "-":
                self.i += 1
                return ("un", "-", self.expr(PREC_NEG + 1))
            if tok.text == "+":
                self.i += 1
                return self.expr(PREC_NEG + 1)
        return self.postfix(self.primary())

    def primary(self):
        tok = self.next()
        if tok.kind == "num":
            return ("num", tok.text)
        if tok.kind == "str":
            return ("str", tok.text[1:-1].replace('""', '"'))
        if tok.kind == "date":
            return ("date", tok.text[1:-1].strip())
        if tok.text == "(":
            e = self.expr()
            self.expect(")")
            return ("paren", e)
        if tok.text == "." or tok.text == "!":
            return ("with", self.ident())
        if tok.kind == "id":
            up = tok.up
            if up == "TRUE":
                return ("bool", True)
            if up == "FALSE":
                return ("bool", False)
            if up in ("NOTHING", "NULL", "EMPTY"):
                return ("nothing",)
            if up == "ME":
                return ("me",)
            if up == "NEW":
                return ("new", self.ident())
            if up == "ADDRESSOF":
                return ("addressof", self.ident())
            if up == "TYPEOF":
                obj = self.postfix(self.primary())
                self.expect("Is")
                return ("typeof", obj, self.ident())
            return ("id", tok.text)
        raise ParseError(f"unexpected {tok.text!r}")

    def postfix(self, node):
        while True:
            tok = self.peek()
            if tok is None:
                return node
            if tok.text == "." and not tok.space_before:
                self.i += 1
                node = ("mem", node, self.ident())
            elif tok.text == "!" and not tok.space_before:
                self.i += 1
                node = ("call", node, [("str", self.ident())])
            elif tok.text == "(" and not tok.space_before:
                self.i += 1
                node = ("call", node, self.args(")"))
            else:
                return node

    def args(self, close: str | None) -> list:
        """Comma list up to ``close`` (consumed) or end of statement."""
        out: list = []
        if close and self.accept(close):
            return out
        while True:
            tok = self.peek()
            if tok is None or (close and tok.text == close) or tok.text == ",":
                out.append(None)
            elif tok.kind == "id" and self.peek(1) is not None and self.peek(1).text == ":=":
                name = self.ident()
                self.i += 1
                out.append(("named", name, self.expr()))
            else:
                out.append(self.expr())
            if self.accept(","):
                continue
            if close:
                self.expect(close)
            return out


def parse_expression(text: str):
    p = Parser(tokenize(text))
    e = p.expr()
    if not p.at_end():
        raise ParseError(f"unexpected {p.peek().text!r} in: {text}")
    return e
