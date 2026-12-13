"""
search_recommendation/boolean_parser.py — Multi-Tag Boolean & Attribute Search Parser.

Implements a recursive descent parser that compiles complex boolean queries with
tag and attribute filters into SQL-injection safe, parameterized PostgreSQL expressions.

Supported Syntax:
  - Boolean Operators: AND, OR, NOT, (), and implicit AND between terms.
  - Attributes:
      tag:backend / tags:urgent
      priority:p6 / priority:7 / priority:>=5 / priority:critical
      status:completed / status:pending / status:in_progress
      assignee:@123 / assignee:alice
      due:<=today / due:<tomorrow / due:>today / due:2026-11-10
      has:attachment / has:checklist / has:subtasks
      project:42 / project:"Core Engine"
  - Free text keywords: login, "database connection"
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum, auto
from typing import Any, Optional


class TokenType(Enum):
    AND = auto()
    OR = auto()
    NOT = auto()
    LPAREN = auto()
    RPAREN = auto()
    ATTR = auto()
    WORD = auto()
    EOF = auto()


@dataclass
class Token:
    type: TokenType
    value: str


def tokenize(text: str) -> list[Token]:
    """Tokenizes a search query string into lexical tokens."""
    tokens: list[Token] = []
    i = 0
    n = len(text)

    while i < n:
        ch = text[i]

        if ch.isspace():
            i += 1
            continue

        if ch == "(":
            tokens.append(Token(TokenType.LPAREN, "("))
            i += 1
            continue

        if ch == ")":
            tokens.append(Token(TokenType.RPAREN, ")"))
            i += 1
            continue

        # Quoted string
        if ch in ('"', "'"):
            quote_char = ch
            start = i + 1
            i += 1
            while i < n and text[i] != quote_char:
                i += 1
            val = text[start:i]
            if i < n and text[i] == quote_char:
                i += 1
            tokens.append(Token(TokenType.WORD, val))
            continue

        # Extract continuous word/token (preserving quoted attribute values like project:"Core Engine")
        start = i
        in_quote: Optional[str] = None
        while i < n:
            c = text[i]
            if in_quote is not None:
                if c == in_quote:
                    in_quote = None
                i += 1
                continue
            if c.isspace() or c in ("(", ")"):
                break
            if c in ('"', "'") and ":" in text[start:i]:
                in_quote = c
            i += 1
        raw = text[start:i]
        upper = raw.upper()

        if upper == "AND":
            tokens.append(Token(TokenType.AND, "AND"))
        elif upper == "OR":
            tokens.append(Token(TokenType.OR, "OR"))
        elif upper == "NOT":
            tokens.append(Token(TokenType.NOT, "NOT"))
        elif ":" in raw:
            tokens.append(Token(TokenType.ATTR, raw))
        else:
            tokens.append(Token(TokenType.WORD, raw))

    tokens.append(Token(TokenType.EOF, ""))
    return tokens


# ─────────────────────────────────────────────────────────────────────────────
# AST Nodes
# ─────────────────────────────────────────────────────────────────────────────

class ASTNode:
    """Base class for Boolean Search AST nodes."""
    def to_sql(self, params: list[Any]) -> str:
        raise NotImplementedError


class AndNode(ASTNode):
    def __init__(self, left: ASTNode, right: ASTNode) -> None:
        self.left = left
        self.right = right

    def to_sql(self, params: list[Any]) -> str:
        return f"({self.left.to_sql(params)} AND {self.right.to_sql(params)})"


class OrNode(ASTNode):
    def __init__(self, left: ASTNode, right: ASTNode) -> None:
        self.left = left
        self.right = right

    def to_sql(self, params: list[Any]) -> str:
        return f"({self.left.to_sql(params)} OR {self.right.to_sql(params)})"


class NotNode(ASTNode):
    def __init__(self, child: ASTNode) -> None:
        self.child = child

    def to_sql(self, params: list[Any]) -> str:
        return f"(NOT COALESCE({self.child.to_sql(params)}, FALSE))"


class TermNode(ASTNode):
    def __init__(self, sql_template: str, val: Any) -> None:
        self.sql_template = sql_template
        self.val = val

    def to_sql(self, params: list[Any]) -> str:
        params.append(self.val)
        idx = len(params)
        return self.sql_template.replace("?", f"${idx}")


class RawConditionNode(ASTNode):
    def __init__(self, sql_str: str) -> None:
        self.sql_str = sql_str

    def to_sql(self, params: list[Any]) -> str:
        return self.sql_str


# ─────────────────────────────────────────────────────────────────────────────
# Recursive Descent Parser
# ─────────────────────────────────────────────────────────────────────────────

class BooleanSearchParser:
    """
    Parses token stream into an AST:
      Expr     := OrExpr
      OrExpr   := AndExpr ( 'OR' AndExpr )*
      AndExpr  := NotExpr ( 'AND'? NotExpr )*
      NotExpr  := 'NOT' NotExpr | Primary
      Primary  := '(' Expr ')' | Term
    """

    MAX_DEPTH = 16
    MAX_TERMS = 20
    MAX_SUBQUERY_TERMS = 5
    _MAX_INT32 = 2_147_483_647

    def __init__(self, tokens: list[Token]) -> None:
        self.tokens = tokens
        self.pos = 0
        self._depth = 0
        self._term_count = 0
        self._subquery_count = 0

    def _bump_term(self, *, subquery: bool = False) -> None:
        self._term_count += 1
        if self._term_count > self.MAX_TERMS:
            raise ValueError(f"Search query exceeds maximum of {self.MAX_TERMS} terms")
        if subquery:
            self._subquery_count += 1
            if self._subquery_count > self.MAX_SUBQUERY_TERMS:
                raise ValueError(
                    f"Search query exceeds maximum of {self.MAX_SUBQUERY_TERMS} relational filters"
                )

    def current(self) -> Token:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else Token(TokenType.EOF, "")

    def advance(self) -> Token:
        tok = self.current()
        if self.pos < len(self.tokens):
            self.pos += 1
        return tok

    def parse(self) -> Optional[ASTNode]:
        if self.current().type == TokenType.EOF:
            return None
        return self.parse_expr()

    def parse_expr(self) -> ASTNode:
        self._depth += 1
        if self._depth > self.MAX_DEPTH:
            raise ValueError(f"Search query nesting exceeds maximum depth of {self.MAX_DEPTH}")
        try:
            return self.parse_or()
        finally:
            self._depth -= 1

    def parse_or(self) -> ASTNode:
        node = self.parse_and()
        while self.current().type == TokenType.OR:
            self.advance()  # consume OR
            right = self.parse_and()
            node = OrNode(node, right)
        return node

    def parse_and(self) -> ASTNode:
        node = self.parse_not()
        while self.current().type in (TokenType.AND, TokenType.ATTR, TokenType.WORD, TokenType.NOT, TokenType.LPAREN):
            if self.current().type == TokenType.AND:
                self.advance()  # consume explicit AND
            right = self.parse_not()
            node = AndNode(node, right)
        return node

    def parse_not(self) -> ASTNode:
        negated = False
        not_count = 0
        while self.current().type == TokenType.NOT:
            self.advance()  # consume NOT iteratively
            not_count += 1
            if not_count > self.MAX_DEPTH:
                raise ValueError(f"Excessive NOT nesting (max {self.MAX_DEPTH})")
            negated = not negated
        child = self.parse_primary()
        return NotNode(child) if negated else child

    def parse_primary(self) -> ASTNode:
        tok = self.current()

        if tok.type == TokenType.LPAREN:
            self.advance()  # consume '('
            node = self.parse_expr()
            if self.current().type == TokenType.RPAREN:
                self.advance()  # consume ')'
            return node

        if tok.type == TokenType.ATTR:
            self.advance()
            return self._parse_attr_term(tok.value)

        if tok.type == TokenType.WORD:
            self.advance()
            self._bump_term()
            val = f"%{tok.value}%"
            # Matches against title or description
            return TermNode("(t.task ILIKE ? OR (t.description IS NOT NULL AND t.description ILIKE ?))", val)

        # Fallback for unexpected token
        self.advance()
        return RawConditionNode("TRUE")

    def _parse_attr_term(self, raw: str) -> ASTNode:
        key, val = raw.split(":", 1)
        key = key.lower()
        val = val.strip().strip('"\'')

        # 1. Tag / Tags
        if key in ("tag", "tags"):
            self._bump_term()
            return TermNode("t.tags ILIKE ?", f"%{val}%")

        # 2. Priority
        if key == "priority":
            self._bump_term()
            p_val = _parse_priority_val(val)
            op = "="
            if val.startswith((">=", "<=", ">", "<")):
                op = re.match(r"(>=|<=|>|<)", val).group(1)
            return TermNode(f"t.priority {op} ?", p_val)

        # 3. Status
        if key == "status":
            self._bump_term()
            s_map = {
                "pending": "Pending",
                "in_progress": "In_Progress",
                "in-progress": "In_Progress",
                "progress": "In_Progress",
                "in_review": "In_Review",
                "in-review": "In_Review",
                "review": "In_Review",
                "blocked": "Blocked",
                "completed": "Completed",
                "done": "Completed",
                "cancelled": "Cancelled",
            }
            mapped_status = s_map.get(val.lower(), val.capitalize())
            return TermNode("t.status = ?", mapped_status)

        # 4. Assignee / Owner
        if key == "owner":
            self._bump_term()
            cleaned_id = re.sub(r"[<@!>]", "", val)
            return TermNode("t.owner_id = ?", cleaned_id)
        if key == "assignee":
            self._bump_term(subquery=True)
            cleaned_id = re.sub(r"[<@!>]", "", val)
            return OrNode(
                TermNode("t.owner_id = ?", cleaned_id),
                OrNode(
                    TermNode("EXISTS (SELECT 1 FROM task_assignees ta WHERE ta.task_id = t.task_id AND ta.user_id = ?)", cleaned_id),
                    TermNode("EXISTS (SELECT 1 FROM task_assignments ta2 WHERE ta2.task_id = t.task_id AND ta2.user_id = ?)", cleaned_id),
                ),
            )

        # 5. Due (Deadline)
        if key in ("due", "deadline"):
            self._bump_term()
            return _parse_due_term(val)

        # 6. Has (attachment, checklist, subtasks)
        if key == "has":
            h_val = val.lower()
            if h_val in ("attachment", "attachments", "file"):
                self._bump_term(subquery=True)
                return RawConditionNode("EXISTS (SELECT 1 FROM task_attachments a WHERE a.task_id = t.task_id)")
            elif h_val in ("checklist", "checklists", "dod"):
                self._bump_term(subquery=True)
                return RawConditionNode("EXISTS (SELECT 1 FROM task_checklists c WHERE c.task_id = t.task_id)")
            elif h_val in ("subtask", "subtasks"):
                self._bump_term(subquery=True)
                return RawConditionNode("EXISTS (SELECT 1 FROM tasks st WHERE st.parent_task_id = t.task_id AND st.is_deleted = FALSE)")

        # 7. Project
        if key == "project":
            if val.isascii() and val.isdigit():
                pid = int(val)
                if 0 < pid <= self._MAX_INT32:
                    self._bump_term()
                    return TermNode("t.project_id = ?", pid)
                raise ValueError("Invalid project ID range")
            else:
                self._bump_term(subquery=True)
                return TermNode("EXISTS (SELECT 1 FROM projects p WHERE p.project_id = t.project_id AND p.name ILIKE ?)", f"%{val}%")

        # Fallback: treat as free text
        self._bump_term()
        return TermNode("(t.task ILIKE ? OR (t.description IS NOT NULL AND t.description ILIKE ?))", f"%{raw}%")


def _parse_priority_val(raw_val: str) -> int:
    val_clean = re.sub(r"^[<>=!]+", "", raw_val).strip().lower()
    p_map = {
        "p0": 0, "p1": 1, "p2": 2, "p3": 3, "p4": 4, "p5": 5, "p6": 6, "p7": 7,
        "low": 1, "medium": 3, "high": 5, "critical": 7, "urgent": 7,
    }
    if val_clean in p_map:
        return p_map[val_clean]
    try:
        return max(0, min(7, int(val_clean)))
    except ValueError:
        return 0


def _parse_due_term(val: str) -> ASTNode:
    op = "<="
    match_op = re.match(r"^(<=|>=|<|>|=)", val)
    if match_op:
        op = match_op.group(1)
        val = val[len(op):].strip()

    now_utc = datetime.now(timezone.utc)
    val_low = val.lower()
    is_date_only = False
    if val_low == "today":
        day_start = now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = now_utc.replace(hour=23, minute=59, second=59, microsecond=999999)
        is_date_only = True
    elif val_low == "tomorrow":
        tmrw = now_utc + timedelta(days=1)
        day_start = tmrw.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = tmrw.replace(hour=23, minute=59, second=59, microsecond=999999)
        is_date_only = True
    elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", val):
        try:
            d = datetime.fromisoformat(val).replace(tzinfo=timezone.utc)
            day_start = d.replace(hour=0, minute=0, second=0, microsecond=0)
            day_end = d.replace(hour=23, minute=59, second=59, microsecond=999999)
            is_date_only = True
        except Exception:
            day_start = now_utc
            day_end = now_utc
    else:
        try:
            target = datetime.fromisoformat(val)
            if target.tzinfo is None:
                target = target.replace(tzinfo=timezone.utc)
        except Exception:
            target = now_utc
        day_start = target
        day_end = target

    if op == "=" and is_date_only:
        return AndNode(
            TermNode("t.deadline >= ?", day_start.isoformat()),
            TermNode("t.deadline <= ?", day_end.isoformat()),
        )
    if op in ("<", "<="):
        bound = day_start if (op == "<" and is_date_only) else day_end
        return AndNode(
            RawConditionNode("NULLIF(TRIM(t.deadline), '') IS NOT NULL"),
            TermNode(f"t.deadline {op} ?", bound.isoformat()),
        )
    bound = day_end if (op == ">" and is_date_only) else day_start
    return TermNode(f"t.deadline {op} ?", bound.isoformat())


def compile_boolean_query(query_text: str, base_params: Optional[list[Any]] = None) -> tuple[str, list[Any]]:
    """
    Parses a boolean query string and compiles it into a parameterized SQL condition.
    Returns: (sql_condition_string, params_list)
    """
    tokens = tokenize(query_text)
    parser = BooleanSearchParser(tokens)
    ast = parser.parse()

    params = list(base_params) if base_params else []
    if not ast:
        return "TRUE", params

    sql_cond = ast.to_sql(params)
    return sql_cond, params

