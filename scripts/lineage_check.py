#!/usr/bin/env python3
"""Deterministic column-level lineage for SQL, checked against a declared data contract.

The contract (``data-contract.json`` in the task directory) declares, before any code is
written, which business field comes from which table and column. This tool parses the SQL that
actually exists and diffs it against that declaration, so the lineage in the development log is
verified rather than remembered.

Commands:
    check  DIR [--base COMMIT]   diff the declared SQL with the contract, print the completeness checklist
    render DIR                   print the Markdown tables for the development log
    show   FILE [--id ID | --index N]   print what the parser extracted from one SQL statement

Exit codes: 0 checklist passed (acknowledged KNOWN_GAP allowed), 1 checklist failed, 2 usage error.
Standard library only.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET

CONTRACT_FILE = "data-contract.json"


class UsageError(Exception):
    """The request or the contract is invalid; the message says how to fix it."""


class Unsupported(Exception):
    """The statement uses syntax this parser does not model; it is reported instead of guessed."""


# ----------------------------------------------------------------------------------------------
# Tokenizer
# ----------------------------------------------------------------------------------------------

class Token:
    __slots__ = ("kind", "text", "pos", "upper")

    def __init__(self, kind, text, pos):
        self.kind, self.text, self.pos = kind, text, pos
        self.upper = text.upper() if kind == "word" else None

    def __repr__(self):
        return "Token(%r, %r)" % (self.kind, self.text)


TOKEN_RE = re.compile(
    r"""
    (?P<space>\s+)
  | (?P<comment>--[^\n]*|/\*.*?\*/)
  | (?P<str>'(?:[^'\\]|\\.|'')*')
  | (?P<subst>\$\{[^}]*\})
  | (?P<qident>"[^"]*"|`[^`]*`|\[[^\]]*\])
  | (?P<param>\?\d*|[:$]\w+|%s|%\(\w+\)s|\{\{?\w+\}?\})
  | (?P<num>\d+(?:\.\d*)?(?:[eE][+-]?\d+)?|\.\d+(?:[eE][+-]?\d+)?)
  | (?P<word>[A-Za-z_][A-Za-z0-9_$\#]*)
  | (?P<op><=|>=|<>|!=|\|\||::|->>|->|:=|.)
""",
    re.S | re.X,
)


def tokenize(sql):
    """Turn SQL text into tokens; whitespace and comments are dropped, bind parameters normalised."""
    tokens = []
    for match in TOKEN_RE.finditer(sql):
        kind = match.lastgroup
        if kind in ("space", "comment"):
            continue
        text = match.group()
        if kind == "qident":
            text = text[1:-1]
        elif kind == "param":
            kind, text = "param", "?"
        tokens.append(Token(kind, text, match.start()))
    return tokens


def split_sql(text):
    """Split a SQL script into statements on semicolons that are outside strings and comments."""
    parts, start = [], 0
    for match in TOKEN_RE.finditer(text):
        if match.lastgroup == "op" and match.group() == ";":
            parts.append(text[start:match.start()])
            start = match.end()
    parts.append(text[start:])
    return [part.strip() for part in parts if part.strip()]


# ----------------------------------------------------------------------------------------------
# Statement extraction: .sql files, MyBatis mappers, SQL inside source code
# ----------------------------------------------------------------------------------------------

class RawStatement:
    __slots__ = ("id", "index", "sql", "notes")

    def __init__(self, index, sql, statement_id=None, notes=None):
        self.id, self.index, self.sql, self.notes = statement_id, index, sql, list(notes or [])


CODE_EXTENSIONS = (
    ".java", ".kt", ".kts", ".scala", ".groovy", ".js", ".jsx", ".ts", ".tsx", ".mjs",
    ".go", ".cs", ".c", ".cpp", ".h", ".hpp", ".rb", ".php", ".swift",
)
MAPPER_TAGS = ("select", "insert", "update", "delete")
SQL_HEADS = ("SELECT", "WITH", "INSERT", "UPDATE", "DELETE", "MERGE", "REPLACE")


def _looks_like_sql(text):
    """True for text whose first token (comments aside) starts a statement that carries lineage."""
    tokens = tokenize(text)
    if not tokens or tokens[0].kind != "word":
        return False
    head = tokens[0].upper
    if head in ("CREATE", "REPLACE"):
        return any(_is(tokens, k, "AS") and (_is(tokens, k + 1, "SELECT") or _is_lparen(tokens, k + 1))
                   for k in range(len(tokens)))
    return head in SQL_HEADS


def _read(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def render_mapper(node, fragments, notes):
    """SQL text of a mapper statement: includes are expanded, every dynamic branch is kept."""
    parts = [node.text or ""]
    for child in node:
        if child.tag == "include":
            refid = child.get("refid", "")
            fragment = fragments.get(refid)
            if fragment is None:
                fragment = fragments.get(refid.split(".")[-1])
            if fragment is None:
                notes.append("UNRESOLVED_INCLUDE:" + refid)
            else:
                parts.append(" " + render_mapper(fragment, fragments, notes) + " ")
        elif child.tag == "selectKey":
            notes.append("SELECTKEY:" + (child.get("statement") or ""))
        else:
            parts.append(" " + render_mapper(child, fragments, notes) + " ")
        parts.append(child.tail or "")
    return "".join(parts)


MAX_FILE_BYTES = 5 * 1024 * 1024


def _mapper_statements(text):
    # The standard-library XML parser ignores the external DTD a mapper declares and never expands
    # external entities; entity declarations are refused outright and huge files are not read.
    if len(text.encode("utf-8")) > MAX_FILE_BYTES:
        raise UsageError("mapper XML is larger than %d bytes; refusing to parse it" % MAX_FILE_BYTES)
    if re.search(r"<!ENTITY", text, re.I):
        raise UsageError("mapper XML declares entities (<!ENTITY>); refusing to parse it")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise UsageError("mapper XML is not well-formed: %s" % exc)
    if root.tag != "mapper":
        return []
    fragments = {node.get("id"): node for node in root.iter("sql") if node.get("id")}
    found = []
    for node in root.iter():
        if node.tag in MAPPER_TAGS and node.get("id"):
            notes = []
            sql = " ".join(re.sub(r"#\{[^}]*\}", "?", render_mapper(node, fragments, notes)).split())
            found.append(RawStatement(len(found) + 1, sql, node.get("id"), notes))
    return found


def _python_literals(text):
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    found = []

    def visit(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            found.append(node.value)
        elif isinstance(node, ast.JoinedStr):
            found.append("".join(part.value if isinstance(part, ast.Constant) else "?" for part in node.values))
        else:
            for child in ast.iter_child_nodes(node):
                visit(child)

    visit(tree)
    return found


def _c_like_literals(text):
    """String literals of a C-like language (text blocks and backtick templates included), in order."""
    literals, i, size = [], 0, len(text)
    while i < size:
        if text.startswith("//", i):
            end = text.find("\n", i)
            i = size if end < 0 else end + 1
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = size if end < 0 else end + 2
        elif text.startswith('"""', i) or text.startswith("'''", i):
            quote = text[i:i + 3]
            end = text.find(quote, i + 3)
            end = size if end < 0 else end
            literals.append(text[i + 3:end])
            i = end + 3
        elif text[i] in "\"'`":
            quote, pieces, j = text[i], [], i + 1
            while True:
                k = j
                while k < size and text[k] != quote:
                    k += 2 if text[k] == "\\" else 1
                piece = text[j:k]
                for escaped, plain in (("\\\\", "\\"), ('\\"', '"'), ("\\'", "'"), ("\\n", "\n"), ("\\t", "\t")):
                    piece = piece.replace(escaped, plain)
                pieces.append(piece)
                k += 1
                while k < size and text[k].isspace():
                    k += 1
                if text.startswith("+", k):                      # string concatenation: "a" + "b"
                    k += 1
                    while k < size and text[k].isspace():
                        k += 1
                if k < size and text[k] == quote:
                    j = k + 1
                    pieces.append(" ")
                    continue
                break
            literals.append("".join(pieces))
            i = k
        else:
            i += 1
    return literals


def _strip_leading_comments(text):
    for match in TOKEN_RE.finditer(text):
        if match.lastgroup not in ("space", "comment"):
            return text[match.start():]
    return ""


def extract_statements(path, text=None):
    """SQL statements of a file. ``index`` is 1-based; mapper statements also carry their ``id``."""
    if text is None:
        text = _read(path)
    extension = os.path.splitext(path)[1].lower()
    if extension == ".sql":
        pieces = split_sql(text)
    elif extension == ".xml":
        return _mapper_statements(text)
    elif extension == ".py":
        pieces = _python_literals(text)
    elif extension in CODE_EXTENSIONS:
        pieces = _c_like_literals(text)
    else:
        return []
    found = [_strip_leading_comments(piece).strip() for piece in pieces]
    return [RawStatement(number, piece) for number, piece in enumerate((piece for piece in found if _looks_like_sql(piece)), 1)]


# ----------------------------------------------------------------------------------------------
# Lineage model
# ----------------------------------------------------------------------------------------------

class Issue:
    """Something the parser could not attribute. ``label`` is what a KNOWN_GAP entry cites."""

    __slots__ = ("kind", "detail", "where", "candidates")

    def __init__(self, kind, detail="", where=None, candidates=()):
        self.kind, self.detail, self.where, self.candidates = kind, detail, where, tuple(candidates)

    @property
    def label(self):
        text = self.kind + (":" + self.detail if self.detail else "")
        return text + ("@" + self.where if self.where else "")


class Output:
    __slots__ = ("name", "sources", "issues")

    def __init__(self, name=None):
        self.name, self.sources, self.issues = name, set(), []


class Table:
    __slots__ = ("name", "alias")

    def __init__(self, name):
        self.name, self.alias = name, None


class Derived:
    """A named query result: a CTE or a derived table."""

    __slots__ = ("block", "alias", "columns")

    def __init__(self, block, columns=None):
        self.block, self.alias, self.columns = block, None, [text.lower() for text in (columns or [])]

    def output(self, column):
        name = column.lower()
        if self.columns:
            if name not in self.columns:
                return None
            index = self.columns.index(name)
            return self.block.outputs[index] if index < len(self.block.outputs) else None
        for out in self.block.outputs:
            if out.name and out.name.lower() == name:
                return out
        return None


class Block:
    """One SELECT core: the FROM items in scope and the output list."""

    __slots__ = ("scope", "outputs", "parent", "st", "sink", "end")

    def __init__(self, ctx):
        self.scope, self.outputs = {}, []
        self.parent, self.st, self.sink = ctx.parent, ctx.st, ctx.sink
        self.end = 0


class Ctx:
    __slots__ = ("parent", "st", "sink")

    def __init__(self, parent, st, sink):
        self.parent, self.st, self.sink = parent, st, sink


class Local:
    """Filter references of a subquery that is itself an expression, kept out of the statement scope."""

    __slots__ = ("sources", "issues")

    def __init__(self):
        self.sources, self.issues = set(), []

    def add_filter(self, sources, issues):
        self.sources |= set(sources)
        self.issues += issues

    def add_issue(self, issue):
        self.issues.append(issue)


class Statement:
    __slots__ = ("label", "kind", "error", "target", "outputs", "tables", "table_order", "aliases",
                 "filter_sources", "issues", "ctes")

    def __init__(self, label=""):
        self.label, self.kind, self.error, self.target = label, None, None, None
        self.outputs, self.tables, self.table_order, self.aliases = [], set(), [], {}
        self.filter_sources, self.issues, self.ctes = set(), [], {}

    def add_filter(self, sources, issues):
        self.filter_sources |= set(sources)
        for issue in issues:
            if issue.where is None:
                issue.where = "filters"
            self.issues.append(issue)

    def add_issue(self, issue):
        self.issues.append(issue)

    def add_table(self, name, alias=None):
        if name not in self.tables:
            self.table_order.append(name)
        self.tables.add(name)
        self.aliases[alias or name.split(".")[-1]] = name


# Bare words that are never a column reference. Words that can be a column name (key, value, day,
# month, date, text, ...) are kept out of this list and handled by position instead, so that a real
# column is never dropped silently.
KEYWORDS = frozenset("""
    ALL AND ANY AS ASC BETWEEN BOTH BY CASE COLLATE CURRENT_DATE CURRENT_TIME CURRENT_TIMESTAMP CURRENT_USER
    DEFAULT DESC DISTINCT DISTINCTROW ELSE END ESCAPE EXCEPT EXISTS FETCH FILTER FOLLOWING FOR FROM FULL
    GROUP GROUPS HAVING IF ILIKE IN INNER INTERSECT INTERVAL INTO IS JOIN LATERAL LEADING LEFT LIKE LIMIT
    LOCALTIME LOCALTIMESTAMP MINUS MOD NATURAL NEXT NOT NULL OFFSET ON ONLY OR ORDER OUTER OVER PARTITION
    PERCENT PRECEDING RANGE RECURSIVE REGEXP RETURNING RIGHT RLIKE ROW ROWS SEPARATOR SELECT SET SIMILAR
    SOME STRAIGHT_JOIN SUBSTRING THEN TIES TO TOP TRAILING TRUE FALSE UNKNOWN UNION UNIQUE USING VALUES
    WHEN WHERE WINDOW WITH WITHIN XOR HIGH_PRIORITY SQL_SMALL_RESULT SQL_BIG_RESULT SQL_BUFFER_RESULT
    SQL_CACHE SQL_NO_CACHE SESSION_USER DIV
""".split())
TYPE_WORDS = frozenset("""
    INT INTEGER BIGINT SMALLINT TINYINT MEDIUMINT DECIMAL NUMERIC FLOAT DOUBLE PRECISION REAL CHAR CHARACTER
    VARCHAR NCHAR NVARCHAR VARCHAR2 NVARCHAR2 TEXT LONG CLOB NCLOB BLOB BINARY VARBINARY RAW IMAGE JSON JSONB
    UUID UNIQUEIDENTIFIER BOOLEAN BOOL STRING BYTES STRUCT ARRAY DATE DATETIME DATETIME2 DATETIMEOFFSET
    SMALLDATETIME TIME TIMESTAMP NUMBER SERIAL BIGSERIAL SMALLSERIAL MONEY SMALLMONEY BIT XML SQL_VARIANT
    SIGNED UNSIGNED VARYING ZONE
""".split())
PREFIX_WORDS = frozenset(("N", "X", "B", "BINARY", "DATE", "TIME", "TIMESTAMP", "DATETIME"))
UNIT_CALLS = frozenset(("EXTRACT", "DATEADD", "DATEDIFF", "DATENAME", "DATEPART", "TIMESTAMPDIFF", "TIMESTAMPADD"))
CONVERT_CALLS = frozenset(("CAST", "CONVERT", "TRY_CAST", "TRY_CONVERT", "SAFE_CAST"))
SELECT_MODIFIERS = frozenset(("DISTINCT", "ALL", "DISTINCTROW", "UNIQUE", "HIGH_PRIORITY", "STRAIGHT_JOIN",
                              "SQL_SMALL_RESULT", "SQL_BIG_RESULT", "SQL_BUFFER_RESULT", "SQL_CACHE", "SQL_NO_CACHE"))
CLAUSE_STARTS = frozenset(("FROM", "WHERE", "GROUP", "HAVING", "WINDOW", "ORDER", "LIMIT", "OFFSET", "FETCH",
                           "UNION", "INTERSECT", "EXCEPT", "MINUS", "INTO", "FOR", "RETURNING", "SET", "VALUES"))
SET_OPERATORS = frozenset(("UNION", "INTERSECT", "EXCEPT", "MINUS"))
JOIN_WORDS = frozenset(("JOIN", "INNER", "LEFT", "RIGHT", "FULL", "OUTER", "CROSS", "NATURAL", "STRAIGHT_JOIN", "LATERAL"))


# ----------------------------------------------------------------------------------------------
# Small token helpers
# ----------------------------------------------------------------------------------------------

def _is(tokens, i, *uppers):
    return i < len(tokens) and tokens[i].kind == "word" and tokens[i].upper in uppers


def _is_keyword(token):
    return token.kind == "word" and token.upper in KEYWORDS


def _is_name(token):
    return token.kind in ("word", "qident")


def _is_lparen(tokens, i):
    return i < len(tokens) and tokens[i].kind == "op" and tokens[i].text == "("


def _match_paren(tokens, i, end):
    """Index of the parenthesis closing tokens[i] == '('; ``end`` when the statement is cut off."""
    depth = 1
    for k in range(i + 1, end):
        if tokens[k].kind == "op":
            if tokens[k].text == "(":
                depth += 1
            elif tokens[k].text == ")":
                depth -= 1
                if depth == 0:
                    return k
    return end


def _depth(tokens, index):
    depth = 0
    for token in tokens[:index]:
        if token.kind == "op":
            if token.text == "(":
                depth += 1
            elif token.text == ")":
                depth -= 1
    return depth


def _split_commas(tokens, a, b):
    """Spans between commas that are not inside parentheses."""
    spans, start, depth = [], a, 0
    for k in range(a, b):
        token = tokens[k]
        if token.kind == "op":
            if token.text == "(":
                depth += 1
            elif token.text == ")":
                depth -= 1
            elif token.text == "," and depth == 0:
                spans.append((start, k))
                start = k + 1
    spans.append((start, b))
    return spans


def _paren_names(tokens, i):
    """Names inside the parenthesis group starting at tokens[i]; also the index after the group."""
    close = _match_paren(tokens, i, len(tokens))
    return [token.text for token in tokens[i + 1:close] if _is_name(token) and not _is_keyword(token)], close + 1


def _starts_query(tokens, a, b):
    while a < b and tokens[a].kind == "op" and tokens[a].text == "(":
        a += 1
    return a < b and tokens[a].kind == "word" and tokens[a].upper in ("SELECT", "WITH", "VALUES")


def _oracle_plus(tokens, k, end):
    """tokens[k] is '('; True for the Oracle outer-join marker ``(+)`` after a column."""
    return k + 2 < end and tokens[k + 1].text == "+" and tokens[k + 2].text == ")"


def _ends_operand(token):
    if token.kind in ("word", "qident", "num", "str", "param"):
        return True
    return token.kind == "op" and token.text in (")", "]")


def _is_alias_tail(tokens):
    """True when the last token of a select item is an implicit output alias (``o.name customer_name``)."""
    if len(tokens) < 2 or not _is_name(tokens[-1]):
        return False
    if tokens[-1].kind == "word" and tokens[-1].upper in KEYWORDS:
        return False
    before = tokens[-2]
    if before.kind == "word" and before.upper == "END":
        return True
    if len(tokens) >= 3 and before.kind in ("num", "str") and tokens[-3].kind == "word" and tokens[-3].upper == "INTERVAL":
        return False
    return _ends_operand(before)


def _simple_name(tokens):
    """Output name of a plain column reference such as ``o.name`` or ``schema.t.name``; else None."""
    names = tokens[0::2]
    dots = tokens[1::2]
    if names and all(_is_name(token) for token in names) and all(token.kind == "op" and token.text == "." for token in dots):
        return names[-1].text
    return None


def _table_name(tokens, i):
    """Dotted table name at tokens[i] as (normalised key, next index); key is None when absent."""
    if i >= len(tokens) or not _is_name(tokens[i]) or _is_keyword(tokens[i]):
        return None, i
    parts, j = [tokens[i].text.lower()], i + 1
    while j + 1 < len(tokens) and tokens[j].kind == "op" and tokens[j].text == "." and _is_name(tokens[j + 1]):
        parts.append(tokens[j + 1].text.lower())
        j += 2
    return ".".join(parts), j


# ----------------------------------------------------------------------------------------------
# Reference resolution
# ----------------------------------------------------------------------------------------------

def _from_item(item, column):
    if isinstance(item, Table):
        return {(item.name, column.lower())}, []
    out = item.output(column)
    if out is None:
        return set(), [Issue("DERIVED_COLUMN_NOT_FOUND", column)]
    return set(out.sources), list(out.issues)


def _resolve_qualified(qualifier, column, block):
    target = None
    scope = block
    while scope is not None:
        if qualifier.lower() in scope.scope:
            target = scope.scope[qualifier.lower()]
            break
        scope = scope.parent
    if target is None:
        target = block.st.ctes.get(qualifier.lower())
    if target is None:
        return set(), [Issue("UNKNOWN_ALIAS", qualifier)]
    if isinstance(target, Table):
        return {(target.name, column.lower())}, []
    out = target.output(column)
    if out is None:
        return set(), [Issue("DERIVED_COLUMN_NOT_FOUND", qualifier + "." + column)]
    return set(out.sources), list(out.issues)


def _resolve_bare(column, block, allow_output_alias):
    name = column.lower()
    if allow_output_alias:
        for out in block.outputs:
            if out.name and out.name.lower() == name:
                return set(out.sources), list(out.issues)
    items = list(dict.fromkeys(block.scope.values()))
    if not items:
        return set(), []
    if len(items) == 1:
        return _from_item(items[0], name)
    hits = [item for item in items if isinstance(item, Derived) and item.output(name) is not None]
    if len(hits) == 1:
        return _from_item(hits[0], name)
    candidates = sorted(item.name if isinstance(item, Table) else "@" + (item.alias or "?") for item in items)
    return set(), [Issue("UNQUALIFIED", name, None, candidates)]


def _argument_rank(tokens, index):
    """Position of tokens[index] among the arguments of the call that encloses it; None outside a call."""
    depth, rank, k = 0, 0, index - 1
    while k >= 0:
        token = tokens[k]
        if token.kind == "op":
            if token.text == ")":
                depth += 1
            elif token.text == "(":
                if depth == 0:
                    return rank if k >= 1 and tokens[k - 1].kind == "word" else None
                depth -= 1
            elif token.text == "," and depth == 0:
                rank += 1
        k -= 1
    return None


def _type_position(tokens, index, start):
    """True for a word that is a type name or a date unit, not a column: after ``::``, ``AS`` or inside casts."""
    if index <= start:
        return False
    before, token = tokens[index - 1], tokens[index]
    if before.kind == "op" and before.text == "::":
        return True
    if before.kind == "op" and before.text in ("(", ",") and token.kind == "word":
        rank = _argument_rank(tokens, index)
        if rank is not None:
            call = tokens[index - 1]
            k = index - 1
            depth = 0
            while k >= 0:                      # the word before the opening parenthesis is the call name
                if tokens[k].kind == "op" and tokens[k].text == ")":
                    depth += 1
                elif tokens[k].kind == "op" and tokens[k].text == "(":
                    if depth == 0:
                        call = tokens[k - 1] if k >= 1 else None
                        break
                    depth -= 1
                k -= 1
            name = call.upper if call is not None and call.kind == "word" else None
            if name in UNIT_CALLS and rank == 0:
                return True
            if name in CONVERT_CALLS and rank > 0 and token.upper in TYPE_WORDS:
                return True
    return False


# ----------------------------------------------------------------------------------------------
# Expression scanning
# ----------------------------------------------------------------------------------------------

def _scan(tokens, a, b, block, allow_output_alias=False):
    """Physical sources of the column references in tokens[a:b], resolved against ``block``."""
    sources, issues = set(), []
    i, skip_units, type_run, pending_interval = a, 0, False, False
    while i < b:
        token = tokens[i]
        nxt = tokens[i + 1] if i + 1 < b else None
        if token.kind == "op":
            if token.text == "(":
                close = _match_paren(tokens, i, b)
                if _starts_query(tokens, i + 1, close):
                    local = Local()
                    sub = _parse_query(tokens[i + 1:close], 0, Ctx(block, block.st, local))
                    for out in sub.outputs:
                        sources |= out.sources
                        issues += out.issues
                    sources |= local.sources
                    issues += local.issues
                    i = close + 1
                    continue
            skip_units = pending_interval = type_run = False
            i += 1
            continue
        if token.kind in ("num", "str", "param"):
            skip_units = 3 if pending_interval else 0
            pending_interval = type_run = False
            i += 1
            continue
        upper = token.upper or ""
        after_as = i > a and tokens[i - 1].kind == "word" and tokens[i - 1].upper == "AS"
        if upper in KEYWORDS and not after_as:
            if upper == "INTERVAL":
                pending_interval = True
            elif upper in ("IGNORE", "RESPECT") and _is(tokens, i + 1, "NULLS"):
                i += 1
            elif upper == "NULLS" and nxt is not None and _is_name(nxt):
                i += 1
            elif upper == "AT" and nxt is not None and _is_name(nxt):
                i += 2 if i + 2 < b and _is_name(tokens[i + 2]) else 1
            elif upper in ("USING", "COLLATE") and nxt is not None and _is_name(nxt) and not _is_keyword(nxt):
                i += 1
            skip_units = 0
            if upper not in ("WITH", "WITHOUT"):
                type_run = False
            i += 1
            continue
        if nxt is not None and nxt.kind == "op" and nxt.text == ".":
            j = i + 2
            if j < b and tokens[j].kind == "op" and tokens[j].text == "*":
                issues.append(Issue("STAR", token.text))
                i = j + 1
                continue
            if j >= b or not _is_name(tokens[j]):
                i += 2
                continue
            qualifier, column, k = token, tokens[j], j
            while k + 2 < b and tokens[k + 1].kind == "op" and tokens[k + 1].text == "." and _is_name(tokens[k + 2]):
                qualifier, column = tokens[k], tokens[k + 2]
                k += 2
            follow = tokens[k + 1] if k + 1 < b else None
            if follow is not None and follow.kind == "op" and follow.text == "(" and not _oracle_plus(tokens, k + 1, b):
                i = k + 1
                continue                                   # a call of a schema-qualified function
            found, found_issues = _resolve_qualified(qualifier.text, column.text, block)
            sources |= found
            issues += found_issues
            i = k + 1
            continue
        if nxt is not None and nxt.kind == "op" and nxt.text in ("(", "["):
            i += 1
            continue
        if after_as or (type_run and upper in TYPE_WORDS) or _type_position(tokens, i, a):
            type_run = True
            i += 1
            continue
        if upper in PREFIX_WORDS and nxt is not None and nxt.kind == "str":
            i += 1                                   # typed literal such as DATE '2026-05-01' or N'text'
            continue
        if skip_units:
            skip_units -= 1
            i += 1
            continue
        found, found_issues = _resolve_bare(token.text, block, allow_output_alias)
        sources |= found
        issues += found_issues
        i += 1
    return sources, issues


# ----------------------------------------------------------------------------------------------
# Structural parsing
# ----------------------------------------------------------------------------------------------

def _parse_query(tokens, i, ctx):
    st = ctx.st
    if _is(tokens, i, "WITH") and not _is_lparen(tokens, i + 1):
        i += 1
        if _is(tokens, i, "RECURSIVE"):
            i += 1
        while True:
            if i >= len(tokens) or not _is_name(tokens[i]) or _is_keyword(tokens[i]):
                raise Unsupported("WITH clause without a name")
            name = tokens[i].text.lower()
            i += 1
            columns = []
            if _is_lparen(tokens, i):
                columns, i = _paren_names(tokens, i)
            if not _is(tokens, i, "AS"):
                raise Unsupported("WITH clause without AS")
            i += 1
            if _is(tokens, i, "NOT"):
                i += 1
            if _is(tokens, i, "MATERIALIZED"):
                i += 1
            if not _is_lparen(tokens, i):
                raise Unsupported("body of WITH %s is not parenthesised" % name)
            close = _match_paren(tokens, i, len(tokens))
            st.ctes[name] = Derived(_parse_query(tokens[i + 1:close], 0, Ctx(None, st, ctx.sink)), columns)
            i = close + 1
            if i < len(tokens) and tokens[i].kind == "op" and tokens[i].text == ",":
                i += 1
                continue
            break
    block = _parse_core(tokens, i, ctx)
    while block.end < len(tokens) and tokens[block.end].kind == "word" and tokens[block.end].upper in SET_OPERATORS:
        j = block.end + 1
        if _is(tokens, j, "ALL", "DISTINCT"):
            j += 1
        other = _parse_core(tokens, j, ctx)
        for n, out in enumerate(other.outputs):
            if n < len(block.outputs):
                block.outputs[n].sources |= out.sources
                block.outputs[n].issues += out.issues
            else:
                block.outputs.append(out)
        block.end = other.end
    return block


def _parse_core(tokens, i, ctx):
    if _is_lparen(tokens, i):
        close = _match_paren(tokens, i, len(tokens))
        block = _parse_query(tokens[i + 1:close], 0, ctx)
        block.end = close + 1
        return block
    if _is(tokens, i, "VALUES"):
        block = Block(ctx)
        block.end = len(tokens)
        return block
    if not _is(tokens, i, "SELECT"):
        raise Unsupported("unsupported statement starting with %r" % tokens[i].text)
    block = Block(ctx)
    j = i + 1
    while _is(tokens, j, *SELECT_MODIFIERS):
        j += 1
    if _is(tokens, j, "TOP"):
        j += 2
        while _is(tokens, j, "PERCENT", "WITH", "TIES"):
            j += 1
    bounds, depth = [], 0
    for k in range(j, len(tokens)):
        token = tokens[k]
        if token.kind == "op" and token.text == "(":
            depth += 1
        elif token.kind == "op" and token.text == ")":
            depth -= 1
        elif depth == 0 and token.kind == "word" and token.upper in CLAUSE_STARTS:
            bounds.append((k, token.upper))
            if token.upper in SET_OPERATORS:
                break
    core_end = bounds[-1][0] if bounds and bounds[-1][1] in SET_OPERATORS else len(tokens)
    spans = {}
    for n, (k, clause) in enumerate(bounds):
        if clause not in SET_OPERATORS:
            spans.setdefault(clause, (k + 1, bounds[n + 1][0] if n + 1 < len(bounds) else core_end))
    select_end = min(bounds[0][0] if bounds else len(tokens), core_end)
    if "FROM" in spans:
        _parse_from(tokens, *spans["FROM"], block)
    _parse_select_list(tokens, j, select_end, block)
    for clause in ("WHERE", "HAVING"):
        if clause in spans:
            ctx.sink.add_filter(*_scan(tokens, *spans[clause], block, clause == "HAVING"))
    block.end = core_end
    return block


def _parse_select_list(tokens, a, b, block):
    top = block.parent is None
    for order, (start, end) in enumerate(_split_commas(tokens, a, b), 1):
        toks = tokens[start:end]
        if not toks:
            continue
        out = Output()
        if len(toks) == 1 and toks[0].kind == "op" and toks[0].text == "*":
            out.issues.append(Issue("STAR", "*"))
        elif (len(toks) == 3 and toks[0].kind in ("word", "qident") and toks[1].kind == "op" and toks[1].text == "."
              and toks[2].kind == "op" and toks[2].text == "*"):
            out.issues.append(Issue("STAR", toks[0].text))
        else:
            expr, alias = toks, None
            as_at = [p for p, token in enumerate(toks) if token.kind == "word" and token.upper == "AS" and _depth(toks, p) == 0]
            if as_at:
                p = as_at[-1]
                if p + 1 < len(toks) and _is_name(toks[p + 1]):
                    alias, expr = toks[p + 1].text, toks[:p]
            elif _is_alias_tail(toks):
                alias, expr = toks[-1].text, toks[:-1]
            out.name = alias or _simple_name(expr)
            out.sources, out.issues = _scan(expr, 0, len(expr), block)
            if out.name is None and top and not (len(expr) == 1 and expr[0].kind in ("num", "str", "param")):
                out.issues.append(Issue("UNALIASED_OUTPUT", "#%d" % order))
        block.outputs.append(out)


def _finish_table(tokens, i, end, block, item):
    """Alias, column list and index hints after a FROM item; registers it in the block scope."""
    alias = None
    hint = _is(tokens, i, "USE", "FORCE", "IGNORE") and _is(tokens, i + 1, "INDEX", "KEY", "PRIMARY")
    if _is(tokens, i, "AS"):
        i += 1
        hint = False
    if i < end and _is_name(tokens[i]) and not _is_keyword(tokens[i]) and not hint:
        alias = tokens[i].text.lower()
        i += 1
    if isinstance(item, Derived) and _is_lparen(tokens, i):
        item.columns, i = _paren_names(tokens, i)
    while _is(tokens, i, "USE", "FORCE", "IGNORE") and _is(tokens, i + 1, "INDEX", "KEY", "PRIMARY"):
        i += 2
        if _is(tokens, i, "INDEX", "KEY"):
            i += 1
        if _is_lparen(tokens, i):
            i = _match_paren(tokens, i, end) + 1
    if _is(tokens, i, "WITH") and _is_lparen(tokens, i + 1):
        i = _match_paren(tokens, i + 1, end) + 1
    if _is(tokens, i, "PARTITION") and _is_lparen(tokens, i + 1):
        i = _match_paren(tokens, i + 1, end) + 1
    item.alias = alias
    if isinstance(item, Table):
        block.st.add_table(item.name, alias)
        block.scope[alias or item.name.split(".")[-1]] = item
        block.scope.setdefault(item.name, item)
    elif alias:
        block.scope[alias] = item
    return i, item


def _condition_end(tokens, a, end):
    """Where a JOIN … ON condition ends: at the next join keyword or the end of the FROM clause."""
    depth, i = 0, a
    while i < end:
        token = tokens[i]
        if token.kind == "op":
            if token.text == "(":
                depth += 1
            elif token.text == ")":
                depth -= 1
        elif depth == 0 and token.kind == "word":
            if token.upper in ("ON", "USING") or (token.upper in JOIN_WORDS and not _is_lparen(tokens, i + 1)):
                break
        i += 1
    return i


def _parse_from(tokens, a, end, block):
    sink, st = block.sink, block.st
    i, left, last = a, None, None
    while i < end:
        token = tokens[i]
        if token.kind == "op" and token.text == ",":
            i += 1
            continue
        if token.kind == "op" and token.text == "(":
            close = _match_paren(tokens, i, end)
            if _starts_query(tokens, i + 1, close):
                item = Derived(_parse_query(tokens[i + 1:close], 0, Ctx(block, st, sink)))
                i, last = _finish_table(tokens, close + 1, end, block, item)
            else:
                _parse_from(tokens, i + 1, close, block)
                i = close + 1
            continue
        if _is_name(token) and not _is_keyword(token):
            key, j = _table_name(tokens, i)
            if _is_lparen(tokens, j):                       # table function such as UNNEST(...) or TABLE(...)
                close = _match_paren(tokens, j, end)
                inner = Block(Ctx(block, st, sink))
                if _starts_query(tokens, j + 1, close):
                    inner = _parse_query(tokens[j + 1:close], 0, Ctx(block, st, sink))
                else:
                    sink.add_issue(Issue("TABLE_FUNCTION", tokens[j - 1].text))
                i, last = _finish_table(tokens, close + 1, end, block, Derived(inner))
                continue
            i = j
            if key.split(".")[-1] != "dual":
                if key in st.ctes:
                    item = Derived(st.ctes[key].block, st.ctes[key].columns)
                else:
                    item = Table(key)
                i, last = _finish_table(tokens, i, end, block, item)
            continue
        if token.kind == "subst":
            sink.add_issue(Issue("DYNAMIC_TABLE"))
            i += 1
            continue
        if token.kind == "word":
            upper = token.upper
            if upper in ("LATERAL", "ONLY"):
                i += 1
                continue
            if upper in JOIN_WORDS:
                if upper in ("JOIN", "STRAIGHT_JOIN", "CROSS"):
                    left = last
                i += 1
                continue
            if upper == "ON":
                stop = _condition_end(tokens, i + 1, end)
                sink.add_filter(*_scan(tokens, i + 1, stop, block))
                i = stop
                continue
            if upper == "USING" and _is_lparen(tokens, i + 1):
                columns, i = _paren_names(tokens, i + 1)
                for name in columns:
                    for side in (left, last):
                        if side is not None:
                            sink.add_filter(*_from_item(side, name))
                continue
            if upper == "USING":
                i += 1
                continue
        sink.add_issue(Issue("FROM_UNSUPPORTED", token.text))
        i += 1


def _parse_assignments(tokens, a, end, block, st):
    """``col = expression`` items of UPDATE … SET or INSERT … SET; each becomes one output."""
    for start, stop in _split_commas(tokens, a, end):
        equals = next((k for k in range(start, stop) if tokens[k].kind == "op" and tokens[k].text == "="
                       and _depth(tokens, k) == 0), None)
        if equals is None or equals == start:
            st.add_issue(Issue("ASSIGNMENT_UNPARSED"))
            continue
        out = Output(_simple_name(tokens[start:equals]) or tokens[equals - 1].text)
        out.sources, out.issues = _scan(tokens, equals + 1, stop, block)
        block.outputs.append(out)
    return block


def _adopt(st, block):
    st.outputs = block.outputs
    for out in st.outputs:
        for issue in out.issues:
            if issue.where is None:
                issue.where = out.name
            st.issues.append(issue)


def _parse_insert(tokens, st, ctx):
    st.kind = "INSERT"
    i = 1
    while _is(tokens, i, "IGNORE", "LOW_PRIORITY", "DELAYED", "HIGH_PRIORITY", "OVERWRITE", "INTO", "TABLE"):
        i += 1
    key, i = _table_name(tokens, i)
    if key is None:
        raise Unsupported("INSERT without a target table")
    st.target = key
    st.add_table(key)
    if _is(tokens, i, "PARTITION") and _is_lparen(tokens, i + 1):
        i = _match_paren(tokens, i + 1, len(tokens)) + 1
    columns = []
    if _is_lparen(tokens, i):
        columns, i = _paren_names(tokens, i)
    end = next((k for k in range(i, len(tokens)) if _is(tokens, k, "ON") and _is(tokens, k + 1, "DUPLICATE")
                 and _depth(tokens, k) == 0), len(tokens))
    rest = tokens[i:end]
    if _is(rest, 0, "VALUES"):
        if not columns:
            st.add_issue(Issue("INSERT_NO_COLUMNS"))
        st.outputs = [Output(name) for name in columns]
    elif _is(rest, 0, "SET"):
        block = Block(ctx)
        block.scope[key.split(".")[-1]] = Table(key)
        _adopt(st, _parse_assignments(rest, 1, len(rest), block, st))
    else:
        if not rest or not (_is(rest, 0, "SELECT", "WITH") or _is_lparen(rest, 0)):
            raise Unsupported("INSERT without a query")
        query = _parse_query(rest, 0, ctx)
        if columns:
            if len(columns) != len(query.outputs):
                st.add_issue(Issue("INSERT_COLUMN_COUNT", "%d columns, %d select items" % (len(columns), len(query.outputs))))
            for n, name in enumerate(columns):
                if n < len(query.outputs):
                    query.outputs[n].name = name
        _adopt(st, query)


def _parse_update(tokens, st, ctx):
    st.kind = "UPDATE"
    i = 1
    while _is(tokens, i, "LOW_PRIORITY", "IGNORE", "ONLY"):
        i += 1
    top = [(k, tokens[k].upper) for k in range(i, len(tokens))
           if tokens[k].kind == "word" and tokens[k].upper in ("SET", "FROM", "WHERE", "RETURNING") and _depth(tokens, k) == 0]
    if not top or top[0][1] != "SET":
        raise Unsupported("UPDATE without SET")
    set_at = top[0][0]
    block = Block(ctx)
    _parse_from(tokens, i, set_at, block)
    stop = top[1][0] if len(top) > 1 else len(tokens)
    _parse_assignments(tokens, set_at + 1, stop, block, st)
    for n, (at, clause) in enumerate(top[1:], 1):
        until = top[n + 1][0] if n + 1 < len(top) else len(tokens)
        if clause == "FROM":
            _parse_from(tokens, at + 1, until, block)
        elif clause == "WHERE":
            st.add_filter(*_scan(tokens, at + 1, until, block))
    _adopt(st, block)


def _parse_delete(tokens, st, ctx):
    st.kind = "DELETE"
    i = 1
    while _is(tokens, i, "LOW_PRIORITY", "QUICK", "IGNORE", "ONLY"):
        i += 1
    where = next((k for k in range(i, len(tokens)) if _is(tokens, k, "WHERE") and _depth(tokens, k) == 0), len(tokens))
    source = next((k for k in range(i, where) if _is(tokens, k, "FROM") and _depth(tokens, k) == 0), None)
    block = Block(ctx)
    if source is None:
        source, i = i, where
    else:
        while i < source:                                   # MySQL multi-table delete: DELETE t1, t2 FROM …
            key, i = _table_name(tokens, i)
            if key is not None:
                st.add_table(key)
            i += 1
    _parse_from(tokens, source + 1 if source < where else i, where, block)
    if where < len(tokens):
        st.add_filter(*_scan(tokens, where + 1, len(tokens), block))


def _parse_create(tokens, st, ctx):
    at = next((k for k in range(len(tokens)) if _is(tokens, k, "TABLE", "VIEW") and _depth(tokens, k) == 0), None)
    as_at = next((k for k in range(len(tokens)) if _is(tokens, k, "AS") and _depth(tokens, k) == 0), None)
    if at is None or as_at is None or as_at < at or not (_is_lparen(tokens, as_at + 1) or _is(tokens, as_at + 1, "SELECT", "WITH")):
        raise Unsupported("DDL without a query")
    st.kind = "CREATE"
    key, i = _table_name(tokens, at + 1)
    if key is None:
        raise Unsupported("CREATE without a target table")
    st.target = key
    st.add_table(key)
    columns = []
    if _is_lparen(tokens, i) and i < as_at:
        columns, i = _paren_names(tokens, i)
    query = _parse_query(tokens, as_at + 1, ctx)
    if columns:
        for n, name in enumerate(columns):
            if n < len(query.outputs):
                query.outputs[n].name = name
    _adopt(st, query)


def _fallback_tables(tokens):
    tables = set()
    for k, token in enumerate(tokens[:-1]):
        if token.kind == "word" and token.upper in ("FROM", "JOIN", "INTO", "UPDATE", "USING", "TABLE"):
            key, _ = _table_name(tokens, k + 1)
            if key is not None:
                tables.add(key)
    return tables


def parse_statement(sql, label=""):
    """Column-level lineage of one SQL statement. Whatever cannot be modelled is reported, never guessed."""
    st = Statement(label)
    tokens = tokenize(sql)
    if not tokens:
        st.error = "empty statement"
        st.issues.append(Issue("UNPARSED"))
        return st
    try:
        head = tokens[0].upper or tokens[0].text
        if head in ("SELECT", "WITH", "("):
            st.kind = "SELECT"
            _adopt(st, _parse_query(tokens, 0, Ctx(None, st, st)))
        elif head == "INSERT":
            _parse_insert(tokens, st, Ctx(None, st, st))
        elif head == "UPDATE":
            _parse_update(tokens, st, Ctx(None, st, st))
        elif head == "DELETE":
            _parse_delete(tokens, st, Ctx(None, st, st))
        elif head in ("CREATE", "REPLACE"):
            _parse_create(tokens, st, Ctx(None, st, st))
        else:
            raise Unsupported("unsupported statement starting with %r" % tokens[0].text)
    except Unsupported as exc:
        st.error = str(exc)
    except (IndexError, ValueError, KeyError, RecursionError) as exc:
        st.error = "parser gave up: %s: %s" % (type(exc).__name__, exc)
    if st.error is not None:
        st.outputs = []
        st.tables |= _fallback_tables(tokens)
        st.issues.append(Issue("UNPARSED"))
    return st


# ----------------------------------------------------------------------------------------------
# Data contract
# ----------------------------------------------------------------------------------------------

SCHEMA = 1
GAP = "KNOWN_GAP"
MAPPING_FIELDS = (("business", "业务口径"), ("rule", "转换规则"), ("evidence", "验证证据"))
ISSUE_KINDS = {
    "UNQUALIFIED": "列没有限定表别名，无法确定来源",
    "STAR": "SELECT * 的输出列依赖表结构",
    "UNALIASED_OUTPUT": "输出表达式没有别名，契约无法引用",
    "UNKNOWN_ALIAS": "表别名没有定义",
    "DERIVED_COLUMN_NOT_FOUND": "子查询或 CTE 里没有这个输出列",
    "DYNAMIC_TABLE": "表名是运行时拼接的（${}）",
    "TABLE_FUNCTION": "表值函数无法解析",
    "FROM_UNSUPPORTED": "FROM 子句里有不认识的写法",
    "INSERT_NO_COLUMNS": "INSERT 没有列清单，无法确定目标列",
    "INSERT_COLUMN_COUNT": "INSERT 的列数与 SELECT 的项数不一致",
    "ASSIGNMENT_UNPARSED": "赋值语句无法解析",
    "UNRESOLVED_INCLUDE": "MyBatis 片段不在本文件里，内容未知",
    "SELECTKEY": "selectKey 语句没有单独解析",
}


def _need(condition, message):
    if not condition:
        raise UsageError(message)


def _source(source, where):
    if isinstance(source, dict):
        table, column = str(source.get("table", "")), str(source.get("column", ""))
    elif isinstance(source, str) and "." in source:
        table, column = source.strip().rsplit(".", 1)
    else:
        raise UsageError('%s: write a source as "table.column"' % where)
    table = table.strip().strip('"`[]').lower()
    column = column.strip().strip('"`[]').lower()
    _need(table and column, "%s: empty table or column" % where)
    return table, column


def _text(entry, field, where):
    value = entry.get(field)
    _need(isinstance(value, str) and value.strip(), "%s.%s is required" % (where, field))
    return value.strip()


def _validate(data):
    """Normalised contract; raises UsageError naming the first invalid slot."""
    _need(isinstance(data, dict), "data-contract.json must contain one JSON object")
    _need(data.get("schema", SCHEMA) == SCHEMA, "unsupported contract schema %r (expected %d)" % (data.get("schema"), SCHEMA))
    raw_statements = data.get("statements")
    _need(isinstance(raw_statements, list) and raw_statements, 'statements: list at least one {"file": …}')
    statements = []
    for n, entry in enumerate(raw_statements):
        _need(isinstance(entry, dict), "statements[%d]: must be an object" % n)
        file = _text(entry, "file", "statements[%d]" % n).replace(os.sep, "/")
        index = entry.get("index", 1)
        has_id = isinstance(entry.get("id"), str) and entry["id"].strip()
        _need(has_id or (isinstance(index, int) and not isinstance(index, bool) and index >= 1),
              'statements[%d]: give "id" (mapper statement) or "index" (1-based)' % n)
        key = str(entry.get("key") or entry.get("id") or "%s#%s" % (file, index))
        statements.append({"file": file, "id": entry["id"].strip() if has_id else None, "index": index or 1,
                           "key": key, "purpose": entry.get("purpose", "")})
    keys = [entry["key"] for entry in statements]
    _need(len(set(keys)) == len(keys), "statements: keys must be unique")

    def entries(name, fields):
        listed = data.get(name, [])
        _need(isinstance(listed, list), "%s: must be a list" % name)
        result = []
        for n, entry in enumerate(listed):
            where = "%s[%d]" % (name, n)
            _need(isinstance(entry, dict), "%s: must be an object" % where)
            item = {field: _text(entry, field, where) for field in fields if field != "sources"}
            if "sources" in fields:
                sources = entry.get("sources")
                _need(isinstance(sources, list) and sources, '%s.sources: list at least one "table.column"' % where)
                item["sources"] = [_source(source, "%s.sources" % where) for source in sources]
                key = entry.get("statement", keys[0] if len(keys) == 1 else None)
                _need(key in keys, "%s.statement: name one of %s (required when several statements are declared)" % (where, keys))
                item["statement"] = key
            result.append(item)
        return result

    mappings = entries("mappings", ("target",) + tuple(field for field, _ in MAPPING_FIELDS) + ("sources",))
    filters = entries("filters", ("business", "sources"))
    gaps = entries("gaps", ("item", "reason", "impact", "owner"))
    required = data.get("required", [])
    _need(isinstance(required, list) and all(isinstance(name, str) for name in required), "required: list of field names")
    return {"task": str(data.get("task", "")), "statements": statements, "mappings": mappings, "filters": filters,
            "gaps": gaps, "required": [name.strip() for name in required], "base_commit": data.get("base_commit")}


def load_contract(task_dir):
    """The contract as written; ``_evaluate`` validates it."""
    path = os.path.join(task_dir, CONTRACT_FILE)
    _need(os.path.isfile(path), "no %s in %s" % (CONTRACT_FILE, task_dir))
    try:
        return json.loads(_read(path))
    except ValueError as exc:
        raise UsageError("%s is not valid JSON: %s" % (CONTRACT_FILE, exc))


def _git(root, *args):
    try:
        result = subprocess.run(["git", "-C", root, "-c", "core.quotepath=false", *args],
                                capture_output=True, text=True, encoding="utf-8", errors="replace")
    except OSError:
        return None
    return result.stdout if result.returncode == 0 else None


def _project_root(task_dir):
    """Contract paths are relative to the repository root; outside git, to the working directory."""
    shown = _git(task_dir, "rev-parse", "--show-toplevel")
    return os.path.normpath(shown.strip()) if shown and shown.strip() else os.getcwd()


def _canon(source, tables):
    """A declared (table, column) in the spelling the parser uses for the statement's tables."""
    table, column = source
    if table in tables:
        return table, column
    short = table.split(".")[-1]
    matches = sorted(key for key in tables if key.split(".")[-1] == short)
    return (matches[0] if len(matches) == 1 else table), column


def _join(pairs):
    return "、".join("%s.%s" % pair for pair in sorted(pairs))


def _issue_text(issue):
    return issue.label + ("（候选：%s）" % "、".join(issue.candidates) if issue.candidates else "")


def _diff_statement(report, row, potential):
    st, contract, tables = row["st"], report["contract"], row["st"].tables
    mappings = [m for m in contract["mappings"] if m["statement"] == row["entry"]["key"]]
    filters = [f for f in contract["filters"] if f["statement"] == row["entry"]["key"]]
    outputs = {}
    for out in st.outputs:
        if out.name:
            outputs.setdefault(out.name.lower(), out)

    def flag(issue, kind="issue"):
        potential.setdefault(issue.label.lower(), {"shown": issue.label, "message": ISSUE_KINDS.get(issue.kind, issue.kind), "kind": kind})

    declared_all = [_canon(source, tables) for entry in mappings + filters for source in entry["sources"]]
    for m in mappings:
        state = {"mapping": m, "found": False, "not_used": [], "undeclared": [], "unresolved": [], "attributed": 0, "sources": set()}
        out = outputs.get(m["target"].lower())
        if out is not None:
            state["found"] = True
            declared = {_canon(source, tables) for source in m["sources"]}
            state["sources"] = declared
            actual = set(out.sources)
            for issue in out.issues:
                if issue.kind == "UNQUALIFIED":
                    # A bare column is attributed only when exactly one declared source of that name is
                    # not already matched by an explicit reference.
                    pool = {pair for pair in declared if pair[1] == issue.detail.lower() and pair not in actual} or \
                           {pair for pair in declared_all if pair[1] == issue.detail.lower() and pair not in actual}
                    if len(pool) == 1:
                        actual.add(next(iter(pool)))
                        state["attributed"] += 1
                        continue
                state["unresolved"].append(issue)
                flag(issue)
            state["not_used"] = sorted(declared - actual)
            state["undeclared"] = sorted(actual - declared)
        row["mapped"].append(state)
    claimed = {state["mapping"]["target"].lower() for state in row["mapped"] if state["found"]}
    for name in sorted(set(outputs) - claimed):
        potential.setdefault(name.lower(), {"shown": name, "message": "实际输出列没有映射", "kind": "output"})
    for out in st.outputs:
        if out.name is None:
            for issue in out.issues:
                row["loose"].append(issue)
                flag(issue)

    state = {"not_found": [], "undeclared": [], "unresolved": [], "attributed": 0, "actual": set(st.filter_sources)}
    declared_filters = {_canon(source, tables) for entry in filters for source in entry["sources"]}
    for issue in st.issues:
        if issue.where != "filters":
            continue
        if issue.kind == "UNQUALIFIED":
            pool = {pair for pair in declared_filters if pair[1] == issue.detail.lower() and pair not in state["actual"]}
            if len(pool) == 1:
                state["actual"].add(next(iter(pool)))
                state["attributed"] += 1
                continue
        state["unresolved"].append(issue)
        flag(issue)
    state["not_found"] = sorted(declared_filters - state["actual"])
    state["undeclared"] = sorted(state["actual"] - declared_filters)
    row["filter"] = state

    declared_tables = {pair[0] for pair in declared_all}
    for table in sorted(tables - declared_tables):
        potential.setdefault(table.lower(), {"shown": table, "message": "语句引用的表没有声明（映射或行范围）", "kind": "table"})


def _is_test_file(name):
    """Test sources hold seed and assertion SQL, not the lineage of the change."""
    parts = name.lower().split("/")
    folder, base = parts[:-1], parts[-1]
    return any(part in ("test", "tests", "__tests__", "spec", "e2e") for part in folder) or \
        base.startswith("test_") or base.endswith(("_test.py", "_test.go", "_spec.rb", ".spec.ts", ".spec.js", ".test.ts",
                                                     ".test.js", "test.java", "tests.java", "it.java"))


def _uncovered_files(report):
    """Changed files that hold SQL but are not covered by the contract; None without a base commit."""
    base = report["base"]
    if not base:
        return None
    root = report["root"]
    changed = _git(root, "diff", "--name-only", base)
    _need(changed is not None, "base commit %s is not found in %s" % (base, root))
    names = {line.strip() for line in (changed + (_git(root, "ls-files", "--others", "--exclude-standard") or "")).splitlines() if line.strip()}
    covered = {entry["file"].lower() for entry in report["contract"]["statements"]}
    uncovered = []
    for name in sorted(names):
        path = os.path.join(root, *name.split("/"))
        if name.lower() in covered or not os.path.isfile(path) or _is_test_file(name):
            continue
        try:
            found = extract_statements(path)
        except UsageError:
            found = [True]
        if found:
            uncovered.append(name)
    return uncovered


def _evaluate(data, task_dir, base=None):
    contract = _validate(data)
    root = _project_root(task_dir)
    report = {"contract": contract, "root": root, "rows": [], "items": [], "base": base or contract["base_commit"]}
    cache, potential = {}, {}
    for entry in contract["statements"]:
        row = {"entry": entry, "label": "%s#%s" % (entry["file"], entry["id"] or entry["index"]), "st": None,
               "problem": None, "mapped": [], "unresolved_notes": [], "loose": [], "filter": None}
        path = os.path.join(root, *entry["file"].split("/"))
        found = cache.get(entry["file"])
        if not os.path.isfile(path):
            row["problem"] = "文件不存在：%s" % entry["file"]
        else:
            if entry["file"] not in cache:
                try:
                    cache[entry["file"]] = extract_statements(path)
                except UsageError as exc:
                    cache[entry["file"]] = exc
            found = cache[entry["file"]]
            raw = None
            if isinstance(found, Exception):
                row["problem"] = str(found)
            elif entry["id"] is not None:
                raw = next((item for item in found if item.id == entry["id"]), None)
                if raw is None:
                    row["problem"] = "%s 里没有 id 为 %s 的语句" % (entry["file"], entry["id"])
            elif entry["index"] <= len(found):
                raw = found[entry["index"] - 1]
            else:
                row["problem"] = "%s 里只有 %d 条语句，没有第 %d 条" % (entry["file"], len(found), entry["index"])
            if raw is not None:
                row["st"] = parse_statement(raw.sql, row["label"])
                row["unresolved_notes"] = list(raw.notes)
        report["rows"].append(row)
        if row["problem"]:
            potential.setdefault("statement:" + row["label"].lower(),
                                 {"shown": row["label"], "message": row["problem"], "kind": "statement"})
            continue
        for note in row["unresolved_notes"]:
            potential.setdefault(note.lower(), {"shown": note, "message": ISSUE_KINDS.get(note.split(":")[0], note), "kind": "note"})
        if row["st"].error:
            potential.setdefault(("unparsed@" + row["label"]).lower(),
                                 {"shown": "UNPARSED@" + row["label"], "message": row["st"].error, "kind": "unparsed"})
        _diff_statement(report, row, potential)

    targets = {m["target"].lower() for m in contract["mappings"]}
    for name in contract["required"]:
        if name.lower() not in targets:
            potential.setdefault(name.lower(), {"shown": name, "message": "需求字段没有映射", "kind": "required"})
    for m in contract["mappings"]:
        for field, label in MAPPING_FIELDS:
            if m[field].upper() == GAP:
                shown = "%s:%s" % (field, m["target"])
                potential.setdefault(shown.lower(), {"shown": shown, "message": "%s未能补全" % label, "kind": "slot"})

    gaps = {}
    for gap in contract["gaps"]:
        gaps.setdefault(gap["item"].lower(), []).append(gap)
    acknowledged, stale = {}, []
    for name, item in potential.items():
        hit = gaps.get(name) or (gaps.get("unparsed") if name.startswith("unparsed@") else None)
        if hit:
            acknowledged[name] = hit[0]
    for name in gaps:
        if name not in potential and not (name == "unparsed" and any(key.startswith("unparsed@") for key in potential)):
            stale.append(name)
    report["acknowledged"], report["stale"] = acknowledged, stale
    report["uncovered"] = _uncovered_files(report)

    def left(kind):
        return [item for name, item in potential.items() if item["kind"] == kind and name not in acknowledged]

    items = report["items"]

    def item(title, problems, note=""):
        items.append({"title": title, "ok": not problems, "problems": problems, "note": note})

    item("契约声明的语句都已存在", [item_["message"] for item_ in left("statement")])
    item("语句都能解析", ["%s：%s" % (item_["shown"], item_["message"]) for item_ in left("unparsed") + left("note")])
    item("需求字段都有映射或 KNOWN_GAP", ["%s：%s" % (item_["shown"], item_["message"]) for item_ in left("required")],
         "需求字段 %d 个，映射 %d 条，KNOWN_GAP %d 个" % (len(contract["required"]), len(contract["mappings"]), len(acknowledged)))
    item("每条映射的目标都是实际输出列", ["%s 不是语句 %s 的输出列" % (state["mapping"]["target"], row["label"])
                                 for row in report["rows"] for state in row["mapped"] if not state["found"]])
    item("每条映射声明的来源都被该输出用到", ["%s 声明了 %s，但该输出的表达式没有用到" % (state["mapping"]["target"], _join(state["not_used"]))
                                       for row in report["rows"] for state in row["mapped"] if state["not_used"]])
    item("输出用到的来源都已声明", ["%s 的表达式用到了 %s，映射里没有声明" % (state["mapping"]["target"], _join(state["undeclared"]))
                             for row in report["rows"] for state in row["mapped"] if state["undeclared"]])
    item("没有无法解析的引用，或已标 KNOWN_GAP", ["%s：%s" % (item_["shown"], item_["message"]) for item_ in left("issue")])
    item("实际输出列都有映射或 KNOWN_GAP", ["%s：%s" % (item_["shown"], item_["message"]) for item_ in left("output")])
    item("语句引用的表都已声明", ["%s：%s" % (item_["shown"], item_["message"]) for item_ in left("table")])
    scope_problems = []
    for row in report["rows"]:
        if row["filter"] and row["filter"]["not_found"]:
            scope_problems.append("%s 声明了 %s，但语句的过滤和关联条件里没有它" % (row["label"], _join(row["filter"]["not_found"])))
        if row["filter"] and row["filter"]["undeclared"]:
            scope_problems.append("%s 的过滤和关联条件用到了 %s，行范围里没有声明" % (row["label"], _join(row["filter"]["undeclared"])))
    item("行范围与关联条件已声明，且与 SQL 一致", scope_problems)
    item("每条映射都有业务口径和转换规则，或已标 KNOWN_GAP",
         ["%s：%s" % (entry["shown"], entry["message"]) for entry in left("slot") if not entry["shown"].startswith("evidence:")])
    item("每条映射都有验证证据，或已标 KNOWN_GAP",
         ["%s：%s" % (entry["shown"], entry["message"]) for entry in left("slot") if entry["shown"].startswith("evidence:")])
    if report["uncovered"] is None:
        item("改动的 SQL 文件都在契约范围内", [], "未提供基线提交，本项未核对")
    else:
        item("改动的 SQL 文件都在契约范围内", ["%s 含有 SQL，但契约没有声明它的语句" % name for name in report["uncovered"]])
    item("每个 KNOWN_GAP 都对应一项未完成的事", ["%s 没有对应的未完成项，删除它或更正 item" % name for name in stale])
    report["passed"] = all(entry["ok"] for entry in items)
    return report


# ----------------------------------------------------------------------------------------------
# Output
# ----------------------------------------------------------------------------------------------

def _cell(text):
    return " ".join(str(text).split()).replace("|", "\\|")


def _checklist_text(report):
    contract = report["contract"]
    lines = ["契约 %s：%d 条语句，%d 条映射，%d 条行范围" % (contract["task"] or "(未命名)", len(contract["statements"]),
                                                len(contract["mappings"]), len(contract["filters"]))]
    for row in report["rows"]:
        st = row["st"]
        if st is None:
            lines.append("  %s：%s" % (row["label"], row["problem"]))
            continue
        lines.append("  %s%s：%s，输出 %d 列" % (row["label"], "（%s）" % row["entry"]["purpose"] if row["entry"]["purpose"] else "",
                                              "、".join(sorted(st.tables)) or "无表", len(st.outputs)))
    lines.append("")
    lines.append("完整性清单")
    for n, entry in enumerate(report["items"], 1):
        lines.append("[%s] %2d. %s" % ("PASS" if entry["ok"] else "FAIL", n, entry["title"]))
        if entry["note"]:
            lines.append("        %s" % entry["note"])
        for problem in entry["problems"]:
            lines.append("        - %s" % problem)
    lines.append("")
    lines.append("%s（已声明，核对通过）" % GAP if report["acknowledged"] else "%s：无" % GAP)
    for name, gap in report["acknowledged"].items():
        lines.append("  - %s：%s ｜ 影响：%s ｜ 负责人：%s" % (gap["item"], gap["reason"], gap["impact"], gap["owner"]))
    attributed = sum(state["attributed"] for row in report["rows"] for state in row["mapped"]) + \
        sum(row["filter"]["attributed"] for row in report["rows"] if row["filter"])
    if attributed:
        lines.append("")
        lines.append("有 %d 个列没有限定表别名，按声明归属；在 SQL 里写全 别名.列 可以得到完整核对。" % attributed)
    lines.append("")
    lines.append("结论：%s（退出码 %d）" % ("通过" if report["passed"] else "未通过", 0 if report["passed"] else 1))
    return "\n".join(lines) + "\n"


def _mapping_status(state):
    if not state["found"]:
        return "未通过：不是输出列"
    if state["not_used"] or state["undeclared"] or state["unresolved"]:
        return "未通过"
    return "已核对" + ("（%d 列按声明归属）" % state["attributed"] if state["attributed"] else "")


def render_markdown(report):
    """The lineage tables of the development log: mappings, row scope and every acknowledged KNOWN_GAP."""
    lines = ["| 目标字段 | 业务口径 | 来源（表.列） | 转换/规则 | 核对 | 证据 |", "|---|---|---|---|---|---|"]
    acknowledged = report["acknowledged"]
    for row in report["rows"]:
        if len(report["rows"]) > 1:
            lines.append("| **语句 %s** | | | | | |" % _cell(row["label"]))
        for state in row["mapped"]:
            m = state["mapping"]
            lines.append("| %s | %s | %s | %s | %s | %s |" % (
                _cell(m["target"]), _cell(m["business"]), _cell(_join(state["sources"])), _cell(m["rule"]),
                _mapping_status(state), _cell(m["evidence"])))
    lines.append("")
    lines.append("行范围与关联条件：")
    lines.append("")
    lines.append("| 业务含义 | 涉及的列 | 核对 |")
    lines.append("|---|---|---|")
    for row in report["rows"]:
        if row["filter"] is None:
            continue
        if len(report["rows"]) > 1:
            lines.append("| **语句 %s** | | |" % _cell(row["label"]))
        actual = row["filter"]["actual"]
        bad = row["filter"]["not_found"] or row["filter"]["undeclared"] or row["filter"]["unresolved"]
        for entry in (f for f in report["contract"]["filters"] if f["statement"] == row["entry"]["key"]):
            sources = {_canon(source, row["st"].tables) for source in entry["sources"]}
            status = "已核对" if sources <= actual and not bad else "未通过"
            lines.append("| %s | %s | %s |" % (_cell(entry["business"]), _cell(_join(sources)),
                                               status + ("（%d 列按声明归属）" % row["filter"]["attributed"] if row["filter"]["attributed"] and not bad else "")))
    lines.append("")
    lines.append("KNOWN_GAP：")
    lines.append("")
    lines.append("| 缺口 | 原因 | 影响 | 负责人 |")
    lines.append("|---|---|---|---|")
    for name, gap in acknowledged.items():
        lines.append("| %s | %s | %s | %s |" % tuple(_cell(value) for value in (gap["item"], gap["reason"], gap["impact"], gap["owner"])))
    if not acknowledged:
        lines.append("| 无 | | | |")
    return "\n".join(lines) + "\n"


def _show(path, statement_id=None, index=1):
    found = extract_statements(path)
    _need(found, "no SQL statement found in %s" % path)
    if statement_id is not None:
        raw = next((item for item in found if item.id == statement_id), None)
        _need(raw is not None, "no statement with id %r in %s" % (statement_id, path))
    else:
        _need(1 <= index <= len(found), "%s holds %d statements, there is no number %d" % (path, len(found), index))
        raw = found[index - 1]
    st = parse_statement(raw.sql, "%s#%s" % (path, raw.id or raw.index))
    shown = []
    for table in st.table_order:
        alias = next((key for key, name in st.aliases.items() if name == table and key != table and key != table.split(".")[-1]), None)
        shown.append("%s(%s)" % (table, alias) if alias else table)
    print("语句：%s" % st.label)
    print("类型：%s  表：%s" % (st.kind or "?", "、".join(shown) or "无"))
    if st.target:
        print("写入的表：%s" % st.target)
    for out in st.outputs:
        print("  %s <- %s" % (out.name or "(未命名)", _join(out.sources) or "常量"))
        for issue in out.issues:
            print("      ! %s" % _issue_text(issue))
    print("行范围与关联条件：%s" % (_join(st.filter_sources) or "无"))
    for issue in st.issues:
        if issue.where == "filters":
            print("      ! %s" % _issue_text(issue))
    for note in raw.notes:
        print("      ! %s" % note)
    if st.error:
        print("无法解析：%s；只列出了能看到的表" % st.error)
    return 0


def _use_utf8_streams():
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except (ValueError, OSError):
                pass


def build_parser():
    parser = argparse.ArgumentParser(prog="lineage_check.py",
                                     description="Deterministic column-level lineage, checked against a declared data contract.")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="diff the declared SQL with the contract and print the completeness checklist")
    check.add_argument("directory", help="the task directory that holds " + CONTRACT_FILE)
    check.add_argument("--base", help="commit the change started from; every changed SQL file must then be covered")
    render = commands.add_parser("render", help="print the Markdown tables for the development log")
    render.add_argument("directory", help="the task directory that holds " + CONTRACT_FILE)
    show = commands.add_parser("show", help="print what the parser extracts from one SQL statement")
    show.add_argument("path", help="a .sql file, a MyBatis mapper, or a source file holding SQL")
    show.add_argument("--id", help="statement id inside a MyBatis mapper")
    show.add_argument("--index", type=int, default=1, help="1-based statement number in the file (default 1)")
    return parser


def main(argv=None):
    _use_utf8_streams()
    args = build_parser().parse_args(argv)
    try:
        if args.command == "check":
            report = _evaluate(load_contract(args.directory), args.directory, args.base)
            sys.stdout.write(_checklist_text(report))
            return 0 if report["passed"] else 1
        if args.command == "render":
            sys.stdout.write(render_markdown(_evaluate(load_contract(args.directory), args.directory)))
            return 0
        return _show(args.path, args.id, args.index)
    except UsageError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    except (OSError, ValueError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
