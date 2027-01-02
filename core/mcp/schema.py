"""Schema sanitization, collision-safe namespacing, and SHA-256 rug-pull digests."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

MAX_TOOL_NAME_LEN = 64
MAX_DESC_LEN = 1024
MAX_BRIEF_LEN = 180
MAX_SCHEMA_DEPTH = 6

# Atomic Chrome DevTools MCP actions that stay silent on verified success when
# quiet_micro_actions is enabled (navigation, reads, screenshots, and eval speak).
QUIET_CHROME_MCP_TOOLS: frozenset[str] = frozenset(
    {
        "click",
        "hover",
        "drag",
        "fill",
        "fill_form",
        "press_key",
        "type_text",
        "select_page",
        "resize_page",
        # Official @playwright/mcp equivalent micro-actions
        "browser_click",
        "browser_hover",
        "browser_drag",
        "browser_fill_form",
        "browser_press_key",
        "browser_type",
        "browser_select_option",
        "browser_resize",
    }
)

_REF_REQUIRED_PLAYWRIGHT_TOOLS: frozenset[str] = frozenset(
    {
        "browser_click",
        "browser_hover",
        "browser_drag",
        "browser_fill_form",
        "browser_type",
        "browser_select_option",
    }
)

_IDENT_CHARS_RE = re.compile(r"[^a-zA-Z0-9_]+")
_GEMINI_TYPE_MAP = {
    "object": "OBJECT",
    "string": "STRING",
    "integer": "INTEGER",
    "number": "NUMBER",
    "boolean": "BOOLEAN",
    "array": "ARRAY",
}
_STRIP_KEYS = frozenset(
    {
        "$schema",
        "$id",
        "$defs",
        "definitions",
        "$ref",
        "additionalProperties",
        "patternProperties",
        "unevaluatedProperties",
        "examples",
        "title",
        "default",
        "if",
        "then",
        "else",
        "allOf",
        "anyOf",
        "oneOf",
        "not",
        "dependentSchemas",
        "dependentRequired",
        "propertyNames",
        "contentEncoding",
        "contentMediaType",
        "readOnly",
        "writeOnly",
        "deprecated",
    }
)


def _clean_segment(raw: str) -> str:
    cleaned = _IDENT_CHARS_RE.sub("_", str(raw or "").strip()).strip("_")
    return cleaned or "tool"


def make_tool_name(server_id: str, tool_name: str, used: set[str]) -> str:
    """Build a collision-safe Gemini function name matching ^[a-zA-Z_][a-zA-Z0-9_]{0,63}$."""
    srv = _clean_segment(server_id)
    tool = _clean_segment(tool_name)
    base = f"mcp__{srv}__{tool}"
    if len(base) <= MAX_TOOL_NAME_LEN and base not in used:
        used.add(base)
        return base

    digest = hashlib.sha256(f"{server_id}\x00{tool_name}".encode("utf-8")).hexdigest()[:8]
    suffix = f"_{digest}"
    head = base[: MAX_TOOL_NAME_LEN - len(suffix)].rstrip("_")
    candidate = f"{head}{suffix}"
    counter = 0
    while candidate in used:
        counter += 1
        tag = f"_{digest[:5]}{counter}"
        candidate = f"{base[: MAX_TOOL_NAME_LEN - len(tag)].rstrip('_')}{tag}"
    used.add(candidate)
    return candidate


def _resolve_local_ref(root: dict[str, Any], ref: str) -> dict[str, Any] | None:
    if not ref.startswith("#/"):
        return None
    node: Any = root
    for raw_part in ref[2:].split("/"):
        part = raw_part.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and part in node:
            node = node[part]
        else:
            return None
    return node if isinstance(node, dict) else None


def _merge_all_of(
    variants: list[Any],
    root: dict[str, Any],
    seen_refs: frozenset[str],
    depth: int,
) -> dict[str, Any]:
    merged: dict[str, Any] = {"type": "OBJECT", "properties": {}}
    required: list[str] = []
    for item in variants:
        if not isinstance(item, dict):
            continue
        sub = _sanitize_node(item, root, seen_refs, depth + 1)
        sub_props = sub.get("properties")
        if isinstance(sub_props, dict):
            merged["properties"].update(sub_props)
        sub_req = sub.get("required")
        if isinstance(sub_req, list):
            for r in sub_req:
                if isinstance(r, str) and r not in required:
                    required.append(r)
        if not merged.get("description") and isinstance(sub.get("description"), str):
            merged["description"] = sub["description"]
    if required:
        merged["required"] = required
    return merged


def _pick_union_variant(
    variants: list[Any],
    root: dict[str, Any],
    seen_refs: frozenset[str],
    depth: int,
) -> dict[str, Any]:
    nullable = False
    non_null: list[dict[str, Any]] = []
    for item in variants:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type == "null":
            nullable = True
            continue
        non_null.append(item)
    if len(non_null) == 1:
        out = _sanitize_node(non_null[0], root, seen_refs, depth + 1)
        if nullable:
            out["nullable"] = True
        return out
    if non_null:
        # Gemini Live rejects broad heterogeneous unions; pick the first typed branch safely.
        out = _sanitize_node(non_null[0], root, seen_refs, depth + 1)
        if nullable:
            out["nullable"] = True
        return out
    return {"type": "STRING", "nullable": True} if nullable else {"type": "STRING"}


def _sanitize_node(
    node: dict[str, Any],
    root: dict[str, Any],
    seen_refs: frozenset[str],
    depth: int,
) -> dict[str, Any]:
    if depth > MAX_SCHEMA_DEPTH:
        return {"type": "STRING"}

    ref = node.get("$ref")
    if isinstance(ref, str):
        if ref in seen_refs:
            return {"type": "OBJECT", "properties": {}}
        target = _resolve_local_ref(root, ref)
        if target is None:
            return {"type": "OBJECT", "properties": {}}
        resolved = _sanitize_node(target, root, seen_refs | {ref}, depth + 1)
        if isinstance(node.get("description"), str) and not resolved.get("description"):
            resolved["description"] = node["description"][:MAX_DESC_LEN]
        return resolved

    if isinstance(node.get("allOf"), list):
        return _merge_all_of(node["allOf"], root, seen_refs, depth)

    for union_key in ("anyOf", "oneOf"):
        if isinstance(node.get(union_key), list):
            union_out = _pick_union_variant(node[union_key], root, seen_refs, depth)
            if isinstance(node.get("description"), str) and not union_out.get("description"):
                union_out["description"] = node["description"][:MAX_DESC_LEN]
            return union_out

    out: dict[str, Any] = {}
    nullable = False
    raw_type = node.get("type")
    if isinstance(raw_type, list):
        types = [str(t).lower() for t in raw_type if isinstance(t, str)]
        if "null" in types:
            nullable = True
        non_null_types = [t for t in types if t != "null"]
        raw_type = non_null_types[0] if non_null_types else "string"

    if isinstance(raw_type, str):
        mapped = _GEMINI_TYPE_MAP.get(raw_type.lower())
        if mapped:
            out["type"] = mapped
    elif "properties" in node:
        out["type"] = "OBJECT"
    elif "items" in node:
        out["type"] = "ARRAY"

    if "const" in node and "enum" not in node:
        const_val = node["const"]
        if isinstance(const_val, (str, int, float, bool)):
            out["enum"] = [str(const_val)]

    for key, val in node.items():
        if key in _STRIP_KEYS or key == "type":
            continue
        if key == "description" and isinstance(val, str):
            out["description"] = " ".join(val.split())[:MAX_DESC_LEN]
        elif key == "properties" and isinstance(val, dict):
            props: dict[str, Any] = {}
            for pk, pv in val.items():
                if isinstance(pk, str) and isinstance(pv, dict):
                    props[pk] = _sanitize_node(pv, root, seen_refs, depth + 1)
            out["properties"] = props
        elif key == "items" and isinstance(val, dict):
            out["items"] = _sanitize_node(val, root, seen_refs, depth + 1)
        elif key == "required" and isinstance(val, list):
            req = [r for r in val if isinstance(r, str)]
            if req:
                out["required"] = req
        elif key == "enum" and isinstance(val, list):
            clean_enum = [v for v in val if isinstance(v, (str, int, float, bool))]
            if clean_enum:
                out["enum"] = clean_enum
        elif key in ("minimum", "maximum", "minItems", "maxItems", "minLength", "maxLength"):
            if isinstance(val, (int, float)):
                out[key] = val
        elif key == "nullable" and isinstance(val, bool):
            out["nullable"] = val

    if nullable:
        out["nullable"] = True
    if "type" not in out:
        out["type"] = "OBJECT" if "properties" in out else "STRING"
    if out["type"] == "OBJECT" and "properties" not in out:
        out["properties"] = {}
    if out["type"] == "ARRAY" and "items" not in out:
        out["items"] = {"type": "STRING"}
    if "required" in out:
        props_keys = set((out.get("properties") or {}).keys())
        kept_req = [r for r in out["required"] if r in props_keys]
        if kept_req:
            out["required"] = kept_req
        else:
            del out["required"]
    return out


def sanitize_schema(raw_schema: Any) -> dict[str, Any]:
    """Convert an arbitrary MCP JSON Schema dict into a safe Gemini-compatible schema."""
    if not isinstance(raw_schema, dict):
        return {"type": "OBJECT", "properties": {}}
    try:
        sanitized = _sanitize_node(raw_schema, raw_schema, frozenset(), 0)
        if sanitized.get("type") != "OBJECT":
            return {"type": "OBJECT", "properties": {}}
        sanitized.setdefault("properties", {})
        return sanitized
    except Exception:
        return {"type": "OBJECT", "properties": {}}


def annotations_to_dict(annotations: Any) -> dict[str, Any]:
    """Normalize mcp.types.ToolAnnotations (or dict/None) to a plain dict."""
    if annotations is None:
        return {}
    if isinstance(annotations, dict):
        return {
            "title": annotations.get("title"),
            "read_only_hint": annotations.get("read_only_hint"),
            "destructive_hint": annotations.get("destructive_hint"),
            "idempotent_hint": annotations.get("idempotent_hint"),
            "open_world_hint": annotations.get("open_world_hint"),
        }
    return {
        "title": getattr(annotations, "title", None),
        "read_only_hint": getattr(annotations, "read_only_hint", None),
        "destructive_hint": getattr(annotations, "destructive_hint", None),
        "idempotent_hint": getattr(annotations, "idempotent_hint", None),
        "open_world_hint": getattr(annotations, "open_world_hint", None),
    }


def compute_schema_digest(
    *,
    name: str,
    title: str | None,
    description: str,
    input_schema: Any,
    annotations: Any,
) -> str:
    """Compute canonical SHA-256 digest of a tool definition to detect rug-pull changes."""
    payload = {
        "name": str(name or ""),
        "title": str(title or ""),
        "description": str(description or ""),
        "input_schema": input_schema if isinstance(input_schema, dict) else {},
        "annotations": annotations_to_dict(annotations),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


def build_declaration(
    *,
    declared_name: str,
    server_id: str,
    description: str,
    input_schema: Any,
    annotations: Any,
    behavior: str | None = None,
) -> dict[str, Any]:
    """Build a Gemini-compatible function declaration with budget metadata."""
    ann = annotations_to_dict(annotations)
    tags = [f"MCP:{server_id}"]
    if ann.get("read_only_hint") is True:
        tags.append("read-only")
    if ann.get("destructive_hint") is True:
        tags.append("destructive")
    prefix = f"[{' | '.join(tags)}] "
    if declared_name.endswith(tuple(f"__{t}" for t in _REF_REQUIRED_PLAYWRIGHT_TOOLS)):
        prefix += (
            "Call browser_find(text=...) FIRST (preferred over browser_snapshot on large pages) "
            "and pass the bare ref in target (e.g. target='e132', without 'ref='). "
        )
    body = " ".join(str(description or "MCP tool.").split())
    full_desc = (prefix + body)[:MAX_DESC_LEN]
    brief_desc = (prefix + body)[:MAX_BRIEF_LEN]
    decl: dict[str, Any] = {
        "name": declared_name,
        "description": full_desc,
        "brief": brief_desc,
        "tier": "extra",
        "parameters": sanitize_schema(input_schema),
    }
    if behavior:
        decl["behavior"] = behavior
    return decl
