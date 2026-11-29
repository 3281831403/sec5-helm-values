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


def _kind(value: Any) -> str:
    """Distinct structural/scalar kinds used for type conflict detection.

    ``bool`` is checked before ``int`` because ``True`` is also an ``int``.
    """
    if isinstance(value, Mapping):
        return "map"
    if isinstance(value, list):
        return "list"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    return "null"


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
    if text[:1] in ("'", '"'):
        if len(text) < 2 or text[-1] != text[0]:
            raise ValuesError("bad-string")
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
        body = line.lstrip(" \t")
        indent_text = line[: len(line) - len(body)]
        if "\t" in indent_text:
            raise ValuesError("tab-indent", "line %d" % number)
        if body.startswith("#"):
            continue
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
        if key in parent:
            raise ValuesError("duplicate-key", "line %d" % number)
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
    return tuple(str(entry) for entry in (options.get("sensitive_keys") or ()))


def _is_sensitive(path: str, sensitive: Sequence[str]) -> bool:
    """Case sensitive exact match or match of a parent path."""
    for entry in sensitive:
        text = str(entry)
        if path == text or path.startswith(text + "."):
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


def _split_set_chunks(text: str) -> List[str]:
    """Split a --set expression on commas, ignoring commas inside quotes."""
    chunks: List[str] = []
    start = 0
    quote = ""
    index = 0
    while index < len(text):
        character = text[index]
        if quote == '"':
            if character == "\\":
                index += 2
                continue
            if character == '"':
                quote = ""
        elif quote == "'":
            if character == "'":
                quote = ""
        elif character in ('"', "'"):
            quote = character
        elif character == ",":
            chunks.append(text[start:index])
            start = index + 1
        index += 1
    if quote:
        raise ValuesError("bad-string")
    chunks.append(text[start:])
    return chunks


def _parse_set(text: str) -> Dict[str, Any]:
    """Parse a comma separated ``path=value`` expression into a nested mapping."""
    result: Dict[str, Any] = {}
    seen_paths: set = set()
    for chunk in _split_set_chunks(text):
        stripped = chunk.strip()
        if not stripped:
            continue
        if "=" not in stripped:
            raise ValuesError("bad-set")
        path_text, _, raw = stripped.partition("=")
        path_text = path_text.strip()
        segments = path_text.split(".")
        if any(not segment or not _KEY_RE.match(segment) for segment in segments):
            raise ValuesError("bad-set", path_text)
        value_text = raw.strip()
        if not value_text:
            raise ValuesError("bad-set", path_text)
        value = _scalar(value_text)
        dotted = ".".join(segments)
        if dotted in seen_paths:
            raise ValuesError("duplicate-key", dotted)
        seen_paths.add(dotted)
        node = result
        for segment in segments[:-1]:
            existing = node.get(segment)
            if isinstance(existing, dict):
                node = existing
            elif existing is None:
                child: Dict[str, Any] = {}
                node[segment] = child
                node = child
            else:
                raise ValuesError("bad-set", dotted)
        last = segments[-1]
        if last in node:
            raise ValuesError("bad-set", dotted)
        node[last] = value
    return result


def _assert_within_depth(
    value: Mapping[str, Any], depth: int, path: str, max_depth: int
) -> None:
    if depth > max_depth:
        raise ValuesError("depth-exceeded", path)
    for key in sorted(value, key=lambda item: str(item)):
        child = value[key]
        child_path = key if not path else path + "." + key
        if isinstance(child, Mapping):
            _assert_within_depth(child, depth + 1, child_path, max_depth)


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
        path = key if not prefix else prefix + "." + key
        if not isinstance(key, str) or not key or not _KEY_RE.match(key):
            raise ValuesError("bad-key", path)
        if depth > max_depth:
            raise ValuesError("depth-exceeded", path)
        if value is None:
            # null means delete: remove thoroughly, never write a null back.
            target.pop(key, None)
            continue
        if _is_sensitive(path, sensitive):
            raise ValuesError("sensitive-blocked", path)
        if key in target and target[key] is not None:
            if _kind(target[key]) != _kind(value):
                if not allow_type_change:
                    raise ValuesError("type-conflict", path)
        if isinstance(value, Mapping):
            existing = target.get(key)
            child = _copy(existing) if isinstance(existing, Mapping) else {}
            _merge_into(
                child,
                value,
                path,
                depth + 1,
                sensitive,
                max_depth,
                allow_type_change,
            )
            target[key] = child
        else:
            # Arrays are replaced wholesale; scalars simply overwrite.
            target[key] = _copy(value)
    return target


def merge(
    base: Optional[Mapping[str, Any]],
    override: Any,
    policy: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Merge ``override`` onto a copy of ``base`` without mutating either."""
    options = dict(policy or {})
    sensitive = _sensitive_keys(options)
    if "max_depth" in options and options["max_depth"] is not None:
        max_depth = int(options["max_depth"])
    else:
        max_depth = DEFAULT_MAX_DEPTH
    allow_type_change = bool(options.get("allow_type_change", False))
    if isinstance(override, str):
        override = _parse_set(override)
    if not isinstance(override, Mapping):
        raise TypeError("override must be a mapping or a --set expression")
    if base is not None and not isinstance(base, Mapping):
        raise TypeError("base must be a mapping")
    result = _copy(dict(base or {}))
    _assert_within_depth(result, 1, "", max_depth)
    _merge_into(
        result, override, "", 1, sensitive, max_depth, allow_type_change
    )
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


def _collect_leaves(
    value: Mapping[str, Any], prefix: str, leaves: List[Tuple[str, Any]]
) -> None:
    for key in value:
        if not isinstance(key, str) or not key or not _KEY_RE.match(key):
            raise ValuesError("bad-key", str(key))
        path = key if not prefix else prefix + "." + key
        item = value[key]
        if isinstance(item, Mapping):
            _collect_leaves(item, path, leaves)
        else:
            leaves.append((path, item))


def render_plan(values: Mapping[str, Any]) -> List[str]:
    """Render values as sorted ``path=value`` lines for a release plan."""
    if not isinstance(values, Mapping):
        raise TypeError("values must be a mapping")
    leaves: List[Tuple[str, Any]] = []
    _collect_leaves(values, "", leaves)
    return [path + "=" + _render_value(item) for path, item in sorted(leaves)]


def batch_merge(items: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Merge several independent layers, each with its own base and policy."""
    results: List[Dict[str, Any]] = []
    for item in items:
        try:
            merged = merge(
                item.get("base"),
                item.get("override"),
                item.get("policy"),
            )
        except ValuesError as error:
            results.append({"ok": False, "reason": error.code})
            continue
        results.append({"ok": True, "reason": "ok", "values": merged})
    return results
