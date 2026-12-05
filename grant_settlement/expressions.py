"""Canonical expression model and a small safe parser.

The backend accepts expressions as canonical JSON dictionaries.  A tiny DSL is
also accepted for convenience and tests; it is parsed with a hand-written
recursive-descent parser and never passed to ``eval``.

Supported expression grammar::

    expr   := term (('+' | '-') term)*
    term   := NUMBER | '(' expr ')' | SUM '(' ref ')'
    ref    := path '[' row ':' row ']' ('@' mode (':' version_id)?)?
    path   := IDENT ('.' IDENT)*

A one-part path is a field in the version currently being evaluated.  A
two-part path is ``org_id.form_key`` with the field inherited from the host
cell.  A three-part path is ``org_id.form_key.field``.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from dataclasses import dataclass
from typing import Any, Iterator


class ExpressionError(ValueError):
    """Raised when an expression cannot be canonicalized."""


_INT_RE = re.compile(r"^-?[0-9]+$")
_TOKEN_RE = re.compile(
    r"""
    (?P<WS>\s+)
  | (?P<NUMBER>[0-9]+)
  | (?P<IDENT>[A-Za-z0-9_][A-Za-z0-9_-]*)
  | (?P<LPAREN>\()
  | (?P<RPAREN>\))
  | (?P<LBRACK>\[)
  | (?P<RBRACK>\])
  | (?P<COLON>:)
  | (?P<COMMA>,)
  | (?P<AT>@)
  | (?P<DOT>\.)
  | (?P<PLUS>\+)
  | (?P<MINUS>-)
""",
    re.VERBOSE,
)

def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def fingerprint(value: Any) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def new_ref_id() -> str:
    return "ref_" + secrets.token_hex(8)


def _as_int(value: Any, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ExpressionError(f"{what} must be an integer")
    return value


def _canonical_target(raw: Any, *, assign_ref: bool) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ExpressionError("sum_range.target must be an object")

    org_id = raw.get("org_id") or raw.get("org")
    form_key = raw.get("form_key") or raw.get("form")
    field = raw.get("field")
    start = raw.get("start_row", raw.get("start"))
    end = raw.get("end_row", raw.get("end"))
    mode = raw.get("mode", "follow")
    version_id = raw.get("version_id", raw.get("version"))

    if org_id is not None and not isinstance(org_id, str):
        raise ExpressionError("target.org_id must be a string")
    if form_key is not None and not isinstance(form_key, str):
        raise ExpressionError("target.form_key must be a string")
    if field is not None and not isinstance(field, str):
        raise ExpressionError("target.field must be a string")
    if not isinstance(mode, str) or mode not in ("fixed", "follow"):
        raise ExpressionError("target.mode must be 'fixed' or 'follow'")

    start_i = _as_int(start, "target.start_row")
    end_i = _as_int(end, "target.end_row")
    if start_i < 1 or end_i < start_i:
        raise ExpressionError("row range must satisfy 1 <= start_row <= end_row")

    if mode == "fixed":
        if not isinstance(version_id, str) or not version_id:
            raise ExpressionError("fixed target requires version_id")
    elif version_id is not None:
        # Follow intentionally has no pinned version in the request.
        version_id = None

    target: dict[str, Any] = {
        "org_id": org_id,
        "form_key": form_key,
        "field": field,
        "start_row": start_i,
        "end_row": end_i,
        "mode": mode,
        "version_id": version_id,
    }
    return target


def canonicalize_expression(value: Any, *, _depth: int = 0) -> dict[str, Any]:
    """Return the canonical AST for *value*.

    Integers become constants.  Strings are parsed as the safe DSL.  Dicts may
    use either the canonical ``kind`` names or a few friendly aliases.
    """
    if _depth > 64:
        raise ExpressionError("expression nesting is too deep")

    if isinstance(value, bool):
        raise ExpressionError("boolean is not an integer expression")
    if isinstance(value, int):
        return {"kind": "integer", "value": value}
    if isinstance(value, str):
        text = value.strip()
        if _INT_RE.match(text):
            return {"kind": "integer", "value": int(text)}
        return parse_dsl(text)

    if not isinstance(value, dict):
        raise ExpressionError("expression must be an integer, string, or object")

    kind = value.get("kind") or value.get("type") or value.get("op")
    if kind in ("integer", "constant", "const"):
        return {"kind": "integer", "value": _as_int(value.get("value"), "constant value")}

    if kind in ("add", "plus", "+"):
        terms = value.get("terms")
        if terms is None and "args" in value:
            terms = value["args"]
        if not isinstance(terms, list) or not terms:
            # Friendly binary form {"op":"+","left":..,"right":..}
            if "left" in value and "right" in value:
                return {
                    "kind": "add",
                    "terms": [
                        canonicalize_expression(value["left"], _depth=_depth + 1),
                        canonicalize_expression(value["right"], _depth=_depth + 1),
                    ],
                }
            raise ExpressionError("add expression requires non-empty terms")
        return {
            "kind": "add",
            "terms": [canonicalize_expression(t, _depth=_depth + 1) for t in terms],
        }

    if kind in ("sub", "minus", "-"):
        if "left" not in value or "right" not in value:
            raise ExpressionError("sub expression requires left and right")
        return {
            "kind": "sub",
            "left": canonicalize_expression(value["left"], _depth=_depth + 1),
            "right": canonicalize_expression(value["right"], _depth=_depth + 1),
        }

    if kind in ("sum_range", "sum", "range_sum"):
        target_raw = value.get("target")
        if target_raw is None:
            target_raw = {
                key: value.get(key)
                for key in (
                    "org_id",
                    "org",
                    "form_key",
                    "form",
                    "field",
                    "start_row",
                    "start",
                    "end_row",
                    "end",
                    "mode",
                    "version_id",
                    "version",
                )
                if key in value
            }
        node: dict[str, Any] = {
            "kind": "sum_range",
            "ref_id": value.get("ref_id") or new_ref_id(),
            "target": _canonical_target(target_raw, assign_ref=True),
        }
        if not isinstance(node["ref_id"], str) or not node["ref_id"]:
            raise ExpressionError("ref_id must be a non-empty string")
        return node

    raise ExpressionError(f"unsupported expression kind: {kind!r}")


def iter_refs(expr: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Yield every sum_range node in an AST."""
    kind = expr.get("kind")
    if kind == "sum_range":
        yield expr
    elif kind == "add":
        for term in expr.get("terms", []):
            yield from iter_refs(term)
    elif kind == "sub":
        yield from iter_refs(expr["left"])
        yield from iter_refs(expr["right"])


def refs_in_expression(expr: dict[str, Any]) -> list[dict[str, Any]]:
    return list(iter_refs(expr))


def assign_unique_ref_ids(expr: dict[str, Any], used: set[str] | None = None) -> set[str]:
    """Ensure every range node in *expr* has a unique, non-empty ref_id."""
    if used is None:
        used = set()
    for node in refs_in_expression(expr):
        ref_id = node.get("ref_id")
        if not isinstance(ref_id, str) or not ref_id or ref_id in used:
            ref_id = new_ref_id()
            node["ref_id"] = ref_id
        used.add(ref_id)
    return used


# ---------------------------------------------------------------------------
# Minimal DSL parser
# ---------------------------------------------------------------------------


@dataclass
class Token:
    kind: str
    value: str
    pos: int


def _tokenize(text: str) -> list[Token]:
    tokens: list[Token] = []
    pos = 0
    while pos < len(text):
        match = _TOKEN_RE.match(text, pos)
        if not match:
            raise ExpressionError(f"unexpected character at position {pos}: {text[pos:pos+10]!r}")
        kind = match.lastgroup or "UNKNOWN"
        value = match.group()
        if kind != "WS":
            tokens.append(Token(kind, value, pos))
        pos = match.end()
    tokens.append(Token("EOF", "", len(text)))
    return tokens


class _Parser:
    def __init__(self, text: str):
        self.text = text
        self.tokens = _tokenize(text)
        self.idx = 0

    def peek(self) -> Token:
        return self.tokens[self.idx]

    def next(self) -> Token:
        tok = self.tokens[self.idx]
        if tok.kind == "EOF":
            raise ExpressionError("unexpected end of expression")
        self.idx += 1
        return tok

    def expect(self, kind: str) -> Token:
        tok = self.peek()
        if tok.kind != kind:
            raise ExpressionError(f"expected {kind}, got {tok.kind}:{tok.value!r}")
        return self.next()

    def parse(self) -> dict[str, Any]:
        expr = self.parse_expr()
        if self.peek().kind != "EOF":
            raise ExpressionError(f"trailing tokens near {self.peek().value!r}")
        return expr

    def parse_expr(self) -> dict[str, Any]:
        left = self.parse_term()
        while self.peek().kind in ("PLUS", "MINUS"):
            op = self.next().kind
            right = self.parse_term()
            if op == "PLUS":
                left = {"kind": "add", "terms": [left, right]}
            else:
                left = {"kind": "sub", "left": left, "right": right}
        return left

    def parse_term(self) -> dict[str, Any]:
        tok = self.peek()
        if tok.kind == "NUMBER":
            self.next()
            return {"kind": "integer", "value": int(tok.value)}
        if tok.kind == "MINUS":
            self.next()
            return {"kind": "sub", "left": {"kind": "integer", "value": 0}, "right": self.parse_term()}
        if tok.kind == "LPAREN":
            self.next()
            expr = self.parse_expr()
            self.expect("RPAREN")
            return expr
        if tok.kind == "IDENT" and tok.value.upper() == "SUM":
            return self.parse_sum()
        raise ExpressionError(f"unexpected token {tok.kind}:{tok.value!r}")

    def parse_sum(self) -> dict[str, Any]:
        self.next()  # SUM
        self.expect("LPAREN")
        parts = [self.expect("IDENT").value]
        while self.peek().kind == "DOT":
            self.next()
            parts.append(self.expect("IDENT").value)

        self.expect("LBRACK")
        start = int(self.expect("NUMBER").value)
        if self.peek().kind == "COLON":
            self.next()
            end = int(self.expect("NUMBER").value)
        else:
            end = start
        self.expect("RBRACK")

        mode = "follow"
        version_id = None
        if self.peek().kind == "AT":
            self.next()
            mode_tok = self.expect("IDENT")
            mode = mode_tok.value.lower()
            if mode not in ("fixed", "follow"):
                raise ExpressionError("DSL source mode must be fixed or follow")
            if self.peek().kind == "COLON":
                self.next()
                version_id = self.expect("IDENT").value
            elif mode == "fixed":
                raise ExpressionError("fixed DSL reference requires @fixed:version_id")

        self.expect("RPAREN")

        if len(parts) == 1:
            target = {"org_id": None, "form_key": None, "field": parts[0]}
        elif len(parts) == 2:
            target = {"org_id": parts[0], "form_key": parts[1], "field": None}
        elif len(parts) == 3:
            target = {"org_id": parts[0], "form_key": parts[1], "field": parts[2]}
        else:
            raise ExpressionError("reference path must be field, org.form, or org.form.field")

        target.update(
            {
                "start_row": start,
                "end_row": end,
                "mode": mode,
                "version_id": version_id,
            }
        )
        return {"kind": "sum_range", "ref_id": new_ref_id(), "target": target}


def parse_dsl(text: str) -> dict[str, Any]:
    try:
        return _Parser(text).parse()
    except ExpressionError:
        raise
    except Exception as exc:  # pragma: no cover - defensive parser boundary
        raise ExpressionError(f"could not parse expression: {exc}") from exc
