"""Parsing, merging and rendering of Helm style values documents.

A values document is a small subset of YAML: two space indentation steps,
scalars only on the right hand side, whole line comments.  Overrides may also be
written as a comma separated ``path=value`` expression, as used by ``--set``.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

DEFAULT_MAX_DEPTH = 8

_KEY_RE = re.compile(r"^[A-Za-z0-9_/-]+$")
_INT_RE = re.compile(r"^-?\d+$")
_ESCAPES = {"\\": "\\", '"': '"', "n": "\n", "t": "\t"}


class ValuesError(ValueError):
    """Raised when a values document or an override expression is malformed."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        message = code if not detail else code + ": " + detail
        super().__init__(message)


def _copy(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _copy(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_copy(item) for item in value]
    return value


def _unescape(body: str) -> str:
    out: List[str] = []
    index = 0
    while index < len(body):
        character = body[index]
        if character != "\\":
            out.append(character)
            index += 1
            continue
        index += 1
        if index >= len(body):
            raise ValuesError("bad-string")
        marker = body[index]
        if marker not in _ESCAPES:
            raise ValuesError("bad-string")
        out.append(_ESCAPES[marker])
        index += 1
    return "".join(out)


def _scalar(text: str) -> Any:
    """Turn the right hand side of an entry into a Python value."""
    if text in ("null", "~"):
        return None
    if text == "true":
        return True
    if text == "false":
        return False
    if _INT_RE.match(text):
        return int(text)
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        body = text[1:-1]
        if text[0] == '"':
            return _unescape(body)
        return body
    return text


def _entries(text: str) -> List[Tuple[int, str, int]]:
    """Split a document into ``(indent, body, line number)`` triples."""
    entries: List[Tuple[int, str, int]] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.rstrip()
        if not line.strip():
            continue
        if line.lstrip().startswith("#"):
            continue
        body = line.lstrip(" ")
        indent_text = line[: len(line) - len(body)]
        if "\t" in indent_text:
            raise ValuesError("tab-indent", "line %d" % number)
        entries.append((len(indent_text), body, number))
    return entries


def parse_values(text: str) -> Dict[str, Any]:
    """Parse a values document into nested dictionaries."""
    if not isinstance(text, str):
        raise TypeError("values document must be text")
    entries = _entries(text)
    root: Dict[str, Any] = {}
    stack: List[Tuple[int, Dict[str, Any]]] = [(-1, root)]
    for position, (indent, body, number) in enumerate(entries):
        if indent % 2:
            raise ValuesError("bad-indent", "line %d" % number)
        depth = indent // 2
        if depth > stack[-1][0] + 1:
            raise ValuesError("bad-indent", "line %d" % number)
        while stack[-1][0] >= depth:
            stack.pop()
        if not stack:
            raise ValuesError("bad-indent", "line %d" % number)
        parent = stack[-1][1]
        if ":" not in body:
            raise ValuesError("bad-line", "line %d" % number)
        key, _, rest = body.partition(":")
        key = key.strip()
        if not key or not _KEY_RE.match(key):
            raise ValuesError("bad-key", "line %d" % number)
        rest = rest.strip()
        if rest:
            parent[key] = _scalar(rest)
            continue
        deeper = position + 1 < len(entries) and entries[position + 1][0] > indent
        if deeper:
            child: Dict[str, Any] = {}
            parent[key] = child
            stack.append((depth, child))
        else:
            parent[key] = None
    return root


def _sensitive_keys(options: Mapping[str, Any]) -> Tuple[str, ...]:
    return tuple(str(entry) for entry in (options.get("secret_keys") or ()))


def _is_sensitive(path: str, sensitive: Sequence[str]) -> bool:
    lowered = path.lower()
    for entry in sensitive:
        text = str(entry).lower()
        if lowered == text or lowered.startswith(text + "."):
            return True
    return False


def check_sensitive(
    keys: Sequence[str], policy: Optional[Mapping[str, Any]] = None
) -> Dict[str, Any]:
    """Report which of ``keys`` fall under a sensitive path."""
    options = dict(policy or {})
    sensitive = _sensitive_keys(options)
    blocked: List[str] = []
    for key in keys:
        text = str(key)
        if _is_sensitive(text, sensitive):
            blocked.append(text)
    return {
        "ok": not blocked,
        "reason": "ok" if not blocked else "sensitive-blocked",
        "blocked": sorted(blocked),
    }


def _parse_set(text: str) -> Dict[str, Any]:
    """Parse a comma separated ``path=value`` expression into a mapping."""
    result: Dict[str, Any] = {}
    for chunk in text.split(","):
        if not chunk.strip():
            continue
        if "=" not in chunk:
            raise ValuesError("bad-set", chunk.strip())
        path, _, raw = chunk.partition("=")
        segments = path.strip().split(".")
        if not segments or any(not _KEY_RE.match(segment or "") for segment in segments):
            raise ValuesError("bad-set", path.strip())
        value = _scalar(raw.strip())
        path = ".".join(segments)
        if path in result:
            raise ValuesError("duplicate-key", path)
        result[path] = value
    return result


def _merge_into(
    target: Dict[str, Any],
    source: Mapping[str, Any],
    prefix: str,
    depth: int,
    sensitive: Sequence[str],
    max_depth: int,
    allow_type_change: bool,
) -> Dict[str, Any]:
    for key, value in source.items():
        if not isinstance(key, str) or not key:
            raise ValuesError("bad-key", str(key))
        path = key if not prefix else prefix + "." + key
        if depth > max_depth + 1:
            raise ValuesError("depth-exceeded", path)
        if value is None:
            target[key] = target.get(key)
            continue
        if _is_sensitive(path, sensitive):
            raise ValuesError("sensitive-blocked", path + "=" + str(value))
        existing = target.get(key)
        if isinstance(value, Mapping):
            if isinstance(existing, dict):
                child = _copy(existing)
            else:
                child = {}
            _merge_into(
                child,
                dict(value),
                path,
                depth + 1,
                sensitive,
                max_depth,
                allow_type_change,
            )
            target[key] = child
            continue
        if isinstance(existing, list) and isinstance(value, list):
            merged_items = _copy(existing)
            for item in value:
                if item not in merged_items:
                    merged_items.append(_copy(item))
            target[key] = merged_items
            continue
        if (
            not allow_type_change
            and isinstance(existing, (str, int, float, bool))
            and isinstance(value, (str, int, float, bool))
            and type(existing) is not type(value)
        ):
            raise ValuesError("type-conflict", path)
        target[key] = _copy(value)
    return target


def merge(
    base: Optional[Mapping[str, Any]],
    override: Any,
    policy: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Merge ``override`` onto a copy of ``base``."""
    options = dict(policy or {})
    sensitive = _sensitive_keys(options)
    max_depth = int(options.get("max_depth") or DEFAULT_MAX_DEPTH)
    allow_type_change = bool(options.get("allow_type_change", False))
    if isinstance(override, str):
        override = _parse_set(override)
    if not isinstance(override, Mapping):
        raise TypeError("override must be a mapping or a --set expression")
    if base is not None and not isinstance(base, Mapping):
        raise TypeError("base must be a mapping")
    result = _copy(dict(base or {}))
    _merge_into(result, dict(override), "", 1, sensitive, max_depth, allow_type_change)
    return result


def _render_value(value: Any) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        escaped = (
            value.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\n", "\\n")
            .replace("\t", "\\t")
        )
        return '"' + escaped + '"'
    raise ValuesError("bad-value")


def _render_into(values: Mapping[str, Any], prefix: str, lines: List[str]) -> None:
    for key in sorted(values):
        if not isinstance(key, str) or not key:
            raise ValuesError("bad-key", str(key))
        path = key if not prefix else prefix + "." + key
        value = values[key]
        if isinstance(value, Mapping):
            _render_into(value, path, lines)
            continue
        lines.append(path + "=" + _render_value(value))


def render_plan(values: Mapping[str, Any]) -> List[str]:
    """Render values as sorted ``path=value`` lines for a release plan."""
    if not isinstance(values, Mapping):
        raise TypeError("values must be a mapping")
    lines: List[str] = []
    _render_into(values, "", lines)
    return lines


def batch_merge(items: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Merge several independent layers, each with its own base and policy."""
    results: List[Dict[str, Any]] = []
    shared = _copy(items[0].get("base") if items else {})
    for item in items:
        try:
            merged = merge(
                shared,
                item.get("override"),
                item.get("policy"),
            )
        except ValuesError as error:
            results.append({"ok": False, "reason": error.code})
            continue
        results.append({"ok": True, "reason": "ok", "values": merged})
    return results