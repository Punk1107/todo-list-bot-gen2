"""
native_flow/sandbox.py — Strict Whitelist Pure-Python AST Expression & Formula Sandbox
(Gen 6.0 Feature 77).

Supports n8n-style inline expressions:
  - ``{{ $json.priority * 2 }}``
  - ``{{ $node["FetchTasks"].json.count }}``
  - ``{{ $trigger.user_id }}``
  - ``{{ $vars.sla_hours }}``
  - ``{{ $now.add_days(3) }}``
  - Safe built-in functions:
      Math:   round, min, max, abs, clamp, erf, log, sqrt, floor, ceil
      String: lower, upper, strip, slice, replace, regex_match, regex_find, split, join
      Date:   format_tz, diff_hours, iso_now
      Array:  len, sum, unique, first, last, sorted_vals

Security Guarantees:
  - NEVER calls eval() or exec()
  - Strictly blocks dunder / private attribute access (``__class__``, ``__subclasses__``, ``_...``)
  - Rejects any expression exceeding 200 AST nodes or 20 ms evaluation wall-time
  - Strictly whitelists safe AST node types and callable symbols
"""
from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import math
import operator
import re
import time
from typing import Any, Mapping, Optional

import pytz

MAX_AST_NODES = 200
MAX_EVAL_TIME_MS = 20.0
MAX_EXPR_LEN = 1000

_TEMPLATE_RE = re.compile(r"\{\{(.*?)\}\}", re.DOTALL)
_DOLLAR_VAR_RE = re.compile(r"\$(json|node|trigger|vars|now|workflow)\b")


class SandboxSecurityError(ValueError):
    """Raised when an expression violates AST sandbox rules."""


class SandboxTimeoutError(TimeoutError):
    """Raised when expression evaluation exceeds the 20ms safety budget."""


class _SafeAttrDict(dict):
    """Read-only dot-accessible dictionary wrapper blocking dunder/private attribute traversal."""

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise SandboxSecurityError(f"Access to private/dunder attribute '{name}' is forbidden.")
        val = self.get(name)
        return _wrap_safe(val)

    def __getitem__(self, key: Any) -> Any:
        return _wrap_safe(super().get(key) if isinstance(key, str) else super().__getitem__(key))


class _SafeNowProxy:
    """Safe datetime helper exposed as ``$now`` inside sandbox expressions."""

    def __init__(self, dt: Optional[datetime] = None) -> None:
        base = dt or datetime.now(timezone.utc)
        self._dt = base if base.tzinfo else base.replace(tzinfo=timezone.utc)

    @property
    def iso(self) -> str:
        return self._dt.isoformat()

    @property
    def date(self) -> str:
        return self._dt.strftime("%Y-%m-%d")

    @property
    def timestamp(self) -> float:
        return round(self._dt.timestamp(), 3)

    def add_days(self, days: float) -> str:
        return (self._dt + timedelta(days=float(days))).isoformat()

    def add_hours(self, hours: float) -> str:
        return (self._dt + timedelta(hours=float(hours))).isoformat()

    def add_minutes(self, minutes: float) -> str:
        return (self._dt + timedelta(minutes=float(minutes))).isoformat()

    def format_tz(self, tz_name: str = "Asia/Bangkok", fmt: str = "%Y-%m-%d %H:%M") -> str:
        try:
            tz = pytz.timezone(str(tz_name))
        except Exception:
            tz = pytz.utc
        return self._dt.astimezone(tz).strftime(str(fmt))


_SAFE_NOW_METHODS = frozenset({"add_days", "add_hours", "add_minutes", "format_tz"})
_SAFE_NOW_PROPS = frozenset({"iso", "date", "timestamp"})


def _wrap_safe(val: Any) -> Any:
    if isinstance(val, _SafeAttrDict):
        return val
    if isinstance(val, Mapping):
        return _SafeAttrDict({k: _wrap_safe(v) for k, v in val.items()})
    if isinstance(val, list):
        return [_wrap_safe(v) for v in val]
    if isinstance(val, tuple):
        return tuple(_wrap_safe(v) for v in val)
    return val


def _unwrap_safe(val: Any) -> Any:
    if isinstance(val, _SafeAttrDict):
        return {k: _unwrap_safe(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_unwrap_safe(v) for v in val]
    if isinstance(val, tuple):
        return [_unwrap_safe(v) for v in val]
    return val


# ── Safe Built-in Function Registry ───────────────────────────────────────────

def _fn_clamp(val: float, lo: float, hi: float) -> float:
    return max(float(lo), min(float(hi), float(val)))


def _fn_log(val: float, base: Optional[float] = None) -> float:
    v = float(val)
    if v <= 0.0:
        raise ValueError("log() requires positive input")
    return math.log(v) if base is None else math.log(v, float(base))


def _fn_slice(text: Any, start: int = 0, end: Optional[int] = None) -> Any:
    seq = text if isinstance(text, (str, list, tuple)) else str(text)
    return seq[int(start) : (int(end) if end is not None else None)]


_MAX_STRING_OUTPUT = 10_000
_MAX_REGEX_PATTERN_LEN = 200
_MAX_REGEX_INPUT_LEN = 2_000
_NESTED_QUANTIFIER_RE = re.compile(
    r"\([^()]*([+*]|\{\d+,\d*\})[^()]*\)\s*([+*]|\{\d+,\d*\})"
)


def validate_safe_regex(pattern: Any, text: Any) -> tuple[str, str]:
    pat = str(pattern or "")
    txt = str(text or "")
    if len(pat) > _MAX_REGEX_PATTERN_LEN:
        raise SandboxSecurityError("Regex pattern too long (>200 chars).")
    if len(txt) > _MAX_REGEX_INPUT_LEN:
        raise SandboxSecurityError("Regex input too long (>2000 chars).")
    if _NESTED_QUANTIFIER_RE.search(pat):
        raise SandboxSecurityError("Unsafe nested quantifier regex pattern blocked.")
    return pat, txt


def _fn_replace(s: Any, a: Any, b: Any) -> str:
    src = str(s or "")
    old = str(a)
    new = str(b)
    if old == "":
        est_len = len(src) + (len(src) + 1) * len(new)
        if est_len > _MAX_STRING_OUTPUT:
            raise SandboxSecurityError(f"replace() output exceeds {_MAX_STRING_OUTPUT} chars.")
    elif len(new) > len(old):
        occurrences = src.count(old)
        est_len = len(src) + occurrences * (len(new) - len(old))
        if est_len > _MAX_STRING_OUTPUT:
            raise SandboxSecurityError(f"replace() output exceeds {_MAX_STRING_OUTPUT} chars.")
    res = src.replace(old, new)
    if len(res) > _MAX_STRING_OUTPUT:
        raise SandboxSecurityError(f"replace() output exceeds {_MAX_STRING_OUTPUT} chars.")
    return res


def _fn_join(sep: Any, arr: Any) -> str:
    sep_s = str(sep)
    parts: list[str] = []
    total = 0
    for idx, x in enumerate(arr or []):
        part = str(x)
        total += len(part) + (len(sep_s) if idx > 0 else 0)
        if total > _MAX_STRING_OUTPUT:
            raise SandboxSecurityError(f"join() output exceeds {_MAX_STRING_OUTPUT} chars.")
        parts.append(part)
    return sep_s.join(parts)


def _fn_regex_match(pattern: str, text: Any) -> bool:
    pat, txt = validate_safe_regex(pattern, text)
    return bool(re.search(pat, txt))


def _fn_regex_find(pattern: str, text: Any) -> list[str]:
    pat, txt = validate_safe_regex(pattern, text)
    return [str(m) for m in re.findall(pat, txt)[:50]]


def _fn_format_tz(iso_val: Any, tz_name: str = "Asia/Bangkok", fmt: str = "%Y-%m-%d %H:%M") -> str:
    raw = str(iso_val or "").strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        tz = pytz.timezone(str(tz_name))
    except Exception:
        tz = pytz.utc
    return dt.astimezone(tz).strftime(str(fmt))


def _fn_diff_hours(iso_a: Any, iso_b: Any) -> float:
    def _p(v: Any) -> datetime:
        if isinstance(v, datetime):
            return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
        s = str(v or "").strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        d = datetime.fromisoformat(s)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)

    return round((_p(iso_a) - _p(iso_b)).total_seconds() / 3600.0, 3)


def _fn_unique(items: Any) -> list[Any]:
    if not isinstance(items, (list, tuple)):
        return [items]
    out: list[Any] = []
    for x in items:
        if x not in out:
            out.append(x)
    return out


SAFE_FUNCTIONS: dict[str, Any] = {
    # Math
    "round": round,
    "min": min,
    "max": max,
    "abs": abs,
    "clamp": _fn_clamp,
    "erf": math.erf,
    "log": _fn_log,
    "sqrt": math.sqrt,
    "floor": math.floor,
    "ceil": math.ceil,
    "int": int,
    "float": float,
    "str": str,
    "bool": bool,
    # String
    "lower": lambda s: str(s or "").lower(),
    "upper": lambda s: str(s or "").upper(),
    "strip": lambda s: str(s or "").strip(),
    "slice": _fn_slice,
    "replace": _fn_replace,
    "regex_match": _fn_regex_match,
    "regex_find": _fn_regex_find,
    "split": lambda s, sep=",": str(s or "").split(str(sep)),
    "join": _fn_join,
    "contains": lambda container, needle: str(needle).lower() in str(container or "").lower(),
    # Date
    "format_tz": _fn_format_tz,
    "diff_hours": _fn_diff_hours,
    # Array
    "len": lambda x: len(x) if x is not None else 0,
    "sum": lambda arr: sum(float(x) for x in (arr or []) if x is not None),
    "unique": _fn_unique,
    "first": lambda arr: (arr[0] if arr else None),
    "last": lambda arr: (arr[-1] if arr else None),
}

_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: lambda a, b: a ** min(float(b), 12.0),  # guard against DoS giant exponents
}

_UNARY_OPS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
    ast.Not: operator.not_,
}

_CMP_OPS = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b if b is not None else False,
    ast.NotIn: lambda a, b: a not in b if b is not None else True,
    ast.Is: operator.is_,
    ast.IsNot: operator.is_not,
}

_ALLOWED_AST_NODES = (
    ast.Expression, ast.Constant, ast.Name, ast.Load,
    ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare, ast.IfExp,
    ast.Subscript, ast.Slice, ast.Attribute, ast.Call,
    ast.List, ast.Tuple, ast.Dict, ast.Set,
    ast.And, ast.Or,
    ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow,
    ast.UAdd, ast.USub, ast.Not,
    ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.In, ast.NotIn, ast.Is, ast.IsNot,
)

_FORBIDDEN_NAMES = frozenset({
    "eval", "exec", "compile", "__import__", "open", "globals", "locals",
    "vars", "dir", "getattr", "setattr", "delattr", "type", "object", "breakpoint",
})


def _preprocess_expr(expr: str) -> str:
    """Translate ``$json`` / ``$node`` / ``$trigger`` / ``$vars`` / ``$now`` / ``$workflow`` to valid Python identifiers."""
    clean = (expr or "").strip()
    if len(clean) > MAX_EXPR_LEN:
        raise SandboxSecurityError(f"Expression exceeds max length ({MAX_EXPR_LEN} chars).")
    # Map JSON-style lowercase booleans/null when used as standalone words
    clean = _DOLLAR_VAR_RE.sub(r"__nf_\1", clean)
    clean = re.sub(r"\bnull\b", "None", clean)
    clean = re.sub(r"\btrue\b", "True", clean)
    clean = re.sub(r"\bfalse\b", "False", clean)
    return clean


def validate_expression_ast(expr: str) -> ast.Expression:
    """Parse and statically validate an expression against strict AST security whitelist."""
    py_expr = _preprocess_expr(expr)
    try:
        tree = ast.parse(py_expr, mode="eval")
    except SyntaxError as exc:
        raise SandboxSecurityError(f"Syntax error in expression '{expr}': {exc.msg}") from exc

    node_count = 0
    for node in ast.walk(tree):
        node_count += 1
        if node_count > MAX_AST_NODES:
            raise SandboxSecurityError(f"Expression AST exceeds {MAX_AST_NODES} nodes.")
        if not isinstance(node, _ALLOWED_AST_NODES):
            raise SandboxSecurityError(f"Disallowed AST construct: {type(node).__name__}")
        if isinstance(node, ast.Name):
            if node.id in _FORBIDDEN_NAMES or (node.id.startswith("_") and not node.id.startswith("__nf_")):
                raise SandboxSecurityError(f"Access to forbidden identifier '{node.id}'.")
        if isinstance(node, ast.Attribute):
            if node.attr.startswith("_"):
                raise SandboxSecurityError(f"Access to private/dunder attribute '{node.attr}' is forbidden.")
    return tree


def _eval_node(node: ast.AST, env: dict[str, Any], deadline: float) -> Any:
    if time.perf_counter() > deadline:
        raise SandboxTimeoutError(f"Expression evaluation exceeded {MAX_EVAL_TIME_MS}ms budget.")

    if isinstance(node, ast.Expression):
        return _eval_node(node.body, env, deadline)
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in env:
            return env[node.id]
        if node.id in SAFE_FUNCTIONS:
            return SAFE_FUNCTIONS[node.id]
        return None
    if isinstance(node, ast.List):
        return [_eval_node(el, env, deadline) for el in node.elts]
    if isinstance(node, ast.Tuple):
        return tuple(_eval_node(el, env, deadline) for el in node.elts)
    if isinstance(node, ast.Set):
        return {_eval_node(el, env, deadline) for el in node.elts}
    if isinstance(node, ast.Dict):
        return {
            _eval_node(k, env, deadline): _eval_node(v, env, deadline)
            for k, v in zip(node.keys, node.values)
            if k is not None
        }
    if isinstance(node, ast.UnaryOp):
        fn = _UNARY_OPS[type(node.op)]
        return fn(_eval_node(node.operand, env, deadline))
    if isinstance(node, ast.BinOp):
        left = _eval_node(node.left, env, deadline)
        right = _eval_node(node.right, env, deadline)
        fn = _BIN_OPS[type(node.op)]
        if isinstance(node.op, ast.Mult):
            seq, mult = None, None
            if isinstance(left, (str, list, tuple)) and isinstance(right, int):
                seq, mult = left, right
            elif isinstance(right, (str, list, tuple)) and isinstance(left, int):
                seq, mult = right, left
            if seq is not None and mult is not None:
                if mult > 200 or len(seq) * max(0, mult) > 10_000:
                    raise SandboxSecurityError("Sequence repetition factor or resulting length exceeds safety cap (max 200x / 10,000 items).")
        return fn(left, right)
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            val: Any = True
            for v in node.values:
                val = _eval_node(v, env, deadline)
                if not val:
                    return val
            return val
        val = False
        for v in node.values:
            val = _eval_node(v, env, deadline)
            if val:
                return val
        return val
    if isinstance(node, ast.Compare):
        left = _eval_node(node.left, env, deadline)
        for op, comp in zip(node.ops, node.comparators):
            right = _eval_node(comp, env, deadline)
            if not _CMP_OPS[type(op)](left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.IfExp):
        cond = _eval_node(node.test, env, deadline)
        return _eval_node(node.body if cond else node.orelse, env, deadline)
    if isinstance(node, ast.Subscript):
        obj = _eval_node(node.value, env, deadline)
        if obj is None:
            return None
        if isinstance(node.slice, ast.Slice):
            lo = _eval_node(node.slice.lower, env, deadline) if node.slice.lower else None
            hi = _eval_node(node.slice.upper, env, deadline) if node.slice.upper else None
            st = _eval_node(node.slice.step, env, deadline) if node.slice.step else None
            return obj[slice(lo, hi, st)]
        idx = _eval_node(node.slice, env, deadline)
        if isinstance(obj, _SafeAttrDict):
            return obj[idx]
        if isinstance(obj, Mapping):
            return _wrap_safe(obj.get(idx))
        if isinstance(obj, (list, tuple, str)) and isinstance(idx, int):
            return obj[idx] if -len(obj) <= idx < len(obj) else None
        return None
    if isinstance(node, ast.Attribute):
        attr = node.attr
        if attr.startswith("_"):
            raise SandboxSecurityError(f"Access to private/dunder attribute '{attr}' is forbidden.")
        obj = _eval_node(node.value, env, deadline)
        if obj is None:
            return None
        if isinstance(obj, _SafeNowProxy):
            if attr in _SAFE_NOW_PROPS:
                return getattr(obj, attr)
            if attr in _SAFE_NOW_METHODS:
                return getattr(obj, attr)
            raise SandboxSecurityError(f"Unsupported $now attribute '{attr}'.")
        if isinstance(obj, _SafeAttrDict):
            return getattr(obj, attr)
        if isinstance(obj, Mapping):
            return _wrap_safe(obj.get(attr))
        raise SandboxSecurityError(f"Attribute access '.{attr}' is not allowed on type {type(obj).__name__}.")
    if isinstance(node, ast.Call):
        func_val = _eval_node(node.func, env, deadline)
        # Allow ONLY whitelisted SAFE_FUNCTIONS or bound _SafeNowProxy methods
        is_allowed_builtin = any(func_val is fn for fn in SAFE_FUNCTIONS.values())
        is_allowed_now = (
            getattr(func_val, "__self__", None).__class__ is _SafeNowProxy
            and getattr(func_val, "__name__", "") in _SAFE_NOW_METHODS
        )
        if not (is_allowed_builtin or is_allowed_now):
            raise SandboxSecurityError("Calling non-whitelisted functions is forbidden.")
        args = [_eval_node(a, env, deadline) for a in node.args]
        kwargs = {kw.arg: _eval_node(kw.value, env, deadline) for kw in node.keywords if kw.arg}
        return func_val(*args, **kwargs)
    raise SandboxSecurityError(f"Unsupported AST node: {type(node).__name__}")


def evaluate_expression(
    expr: str,
    *,
    item: Optional[Mapping[str, Any]] = None,
    nodes: Optional[Mapping[str, list[dict[str, Any]]]] = None,
    trigger: Optional[Mapping[str, Any]] = None,
    variables: Optional[Mapping[str, Any]] = None,
    static_data: Optional[Mapping[str, Any]] = None,
    now_utc: Optional[datetime] = None,
) -> Any:
    """Evaluate a single sandbox expression string (without outer ``{{ }}``)."""
    tree = validate_expression_ast(expr)

    # Build $node["X"] proxy supporting .json (first item) and .items (all items)
    node_proxies: dict[str, Any] = {}
    for nid, n_items in (nodes or {}).items():
        first_item = n_items[0] if n_items else {}
        node_proxies[str(nid)] = _SafeAttrDict({
            "json": _wrap_safe(first_item),
            "items": _wrap_safe(n_items),
            "count": len(n_items),
        })

    env: dict[str, Any] = {
        "__nf_json": _wrap_safe(item or {}),
        "__nf_node": _SafeAttrDict(node_proxies),
        "__nf_trigger": _wrap_safe(trigger or {}),
        "__nf_vars": _wrap_safe(variables or {}),
        "__nf_now": _SafeNowProxy(now_utc),
        "__nf_workflow": _SafeAttrDict({"staticData": _wrap_safe(static_data or {})}),
    }
    deadline = time.perf_counter() + (MAX_EVAL_TIME_MS / 1000.0)
    return _unwrap_safe(_eval_node(tree, env, deadline))


def render_sandbox_value(
    value: Any,
    *,
    item: Optional[Mapping[str, Any]] = None,
    nodes: Optional[Mapping[str, list[dict[str, Any]]]] = None,
    trigger: Optional[Mapping[str, Any]] = None,
    variables: Optional[Mapping[str, Any]] = None,
    static_data: Optional[Mapping[str, Any]] = None,
    now_utc: Optional[datetime] = None,
) -> Any:
    """
    Resolve ``{{ ... }}`` expressions inside strings, lists, or dicts.
    If a string is purely ``{{ expr }}``, preserves the typed result (int/float/bool/list/dict).
    If interpolated inside text, converts evaluated values to string.
    """
    if isinstance(value, str):
        stripped = value.strip()
        full_match = _TEMPLATE_RE.fullmatch(stripped)
        if full_match:
            return evaluate_expression(
                full_match.group(1),
                item=item, nodes=nodes, trigger=trigger,
                variables=variables, static_data=static_data, now_utc=now_utc,
            )
        if "{{" not in value:
            return value

        def _sub(m: re.Match[str]) -> str:
            res = evaluate_expression(
                m.group(1),
                item=item, nodes=nodes, trigger=trigger,
                variables=variables, static_data=static_data, now_utc=now_utc,
            )
            return "" if res is None else str(res)

        return _TEMPLATE_RE.sub(_sub, value)

    if isinstance(value, list):
        return [
            render_sandbox_value(
                v, item=item, nodes=nodes, trigger=trigger,
                variables=variables, static_data=static_data, now_utc=now_utc,
            )
            for v in value
        ]
    if isinstance(value, dict):
        return {
            k: render_sandbox_value(
                v, item=item, nodes=nodes, trigger=trigger,
                variables=variables, static_data=static_data, now_utc=now_utc,
            )
            for k, v in value.items()
        }
    return value


def extract_expressions(obj: Any) -> list[str]:
    """Recursively find all ``{{ ... }}`` expression strings inside a node config for static validation."""
    found: list[str] = []
    if isinstance(obj, str):
        for m in _TEMPLATE_RE.finditer(obj):
            found.append(m.group(1).strip())
    elif isinstance(obj, list):
        for el in obj:
            found.extend(extract_expressions(el))
    elif isinstance(obj, dict):
        for v in obj.values():
            found.extend(extract_expressions(v))
    return found
