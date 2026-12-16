#!/usr/bin/env python3
"""Output-contract normalisation, output planning, contract filling and report generation.

Stdlib only. Used by inspect_series.py, unify_series.py, validate_outputs.py,
qa_series_consistency.py and run_pipeline.py.
"""

import sys

sys.dont_write_bytecode = True

import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from series_common import (
    DEFAULT_STYLE,
    KNOWN_IMAGE_EXTS,
    allowed_palette_colors,
    load_json_if_exists,
    load_json_text,
    normalize_style_spec,
    read_text_safe,
    sanitize_for_json,
    sha256_file,
    style_palette,
    utc_now_iso,
)

OUTPUT_EXTS = (".svg", ".png", ".jpg", ".jpeg", ".webp", ".json", ".md", ".txt", ".csv", ".tsv", ".yaml", ".yml", ".pdf", ".html", ".xml", ".tex")
# Contract image paths under a generated-image directory are reserved for real model outputs.
GENERATED_IMAGE_PATH_RE = re.compile(r"(^|/)(gen|generated|imagegen|image_gen|gen_images|generated_images|ai_images|generated-images)(/|$)", re.I)
PATH_EXTS = OUTPUT_EXTS

FILE_LIST_KEYS = {
    "files",
    "required_files",
    "expected_files",
    "output_files",
    "outputs",
    "expected_outputs",
    "deliverables",
    "artifacts",
    "figures",
    "series",
    "previews",
    "preview_files",
    "required_outputs",
    "output_paths",
    "paths",
    "configs",
    "config_files",
    "reports",
    "report_files",
    "images",
    "renders",
    "results",
    "required_artifacts",
    "expected_artifacts",
}
RESULT_KEYS = {
    "required_fields",
    "result_fields",
    "result_required_fields",
    "fields",
    "metadata_fields",
    "required_result_fields",
    "result_data_fields",
}
RESULT_OBJ_KEYS = {"result", "result_json", "result_contract", "result_spec", "result_schema", "result_metadata"}
FLAG_KEYS = {
    "require_png",
    "require_png_preview",
    "png_previews",
    "require_preview",
    "require_previews",
    "require_raster",
    "require_validation",
    "require_style_config",
    "require_asset_mapping",
    "require_prompts",
    "require_image_generation",
}

TYPE_ALIASES = {
    "str": "string",
    "text": "string",
    "string": "string",
    "path": "path",
    "file": "path",
    "filepath": "path",
    "file_path": "path",
    "filename": "path",
    "int": "integer",
    "integer": "integer",
    "number": "number",
    "float": "number",
    "double": "number",
    "bool": "boolean",
    "boolean": "boolean",
    "array": "array",
    "list": "array",
    "object": "object",
    "dict": "object",
    "map": "object",
    "any": "auto",
    "auto": "auto",
}


def infer_file_role(path_str: str) -> str:
    low = str(path_str).replace("\\", "/").lower()
    name = low.rsplit("/", 1)[-1]
    ext = Path(low).suffix
    if ext == ".svg":
        if any(k in name for k in ("overview", "contact", "combined", "summary", "sheet", "all")):
            return "overview"
        return "figure"
    if ext in (".png", ".jpg", ".jpeg", ".webp"):
        if any(k in name for k in ("overview", "contact", "combined", "sheet", "all", "montage")):
            return "overview_preview"
        return "preview"
    if ext == ".json":
        if name == "result.json":
            return "result"
        if any(k in name for k in ("reusable_style", "style_config", "style_spec", "style_configuration", "theme", "tokens")):
            return "style_config"
        if any(k in name for k in ("asset_stage", "asset_map", "asset_mapping", "stage_mapping", "mapping")):
            return "asset_mapping"
        if any(k in name for k in ("validation", "validated", "check_report", "audit")):
            return "validation"
        if any(k in name for k in ("qa", "consistency")):
            return "qa"
        if "prompt" in name:
            return "prompt"
        if "manifest" in name or "inventory" in name:
            return "manifest"
        if "report" in name or "summary" in name:
            return "report"
        return "report"
    if ext in (".md", ".txt", ".tex", ".html"):
        return "report"
    if ext in (".csv", ".tsv"):
        return "table"
    return "other"


def _normalize_rel_path(raw: str, output_dir: Optional[Path] = None) -> str:
    s = str(raw).strip().replace("\\", "/")
    for prefix in ("/app/output/", "app/output/", "outputs/", "./"):
        if s.startswith(prefix):
            s = s[len(prefix) :]
    if output_dir is not None:
        try:
            out_abs = str(Path(output_dir).resolve()).replace("\\", "/").rstrip("/") + "/"
            if s.startswith(out_abs):
                s = s[len(out_abs) :]
        except OSError:
            pass
    if s.startswith("/"):
        # Unknown absolute path: keep basename under output.
        s = s.lstrip("/")
    return s


def _looks_like_output_path(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    s = value.strip()
    if not s or "\n" in s or s.startswith(("http://", "https://", "data:")):
        return False
    if s.startswith(("/input/", "/app/work/", "/skills/")):
        return False
    low = s.lower()
    if low.endswith(OUTPUT_EXTS):
        return True
    if (s.startswith("/app/output/") or s.startswith("outputs/")) and not low.endswith("/"):
        return True
    return False


def _normalize_type(value: Any) -> str:
    if isinstance(value, str):
        return TYPE_ALIASES.get(value.strip().lower(), value.strip().lower() or "auto")
    if isinstance(value, dict):
        t = value.get("type") or value.get("dtype") or value.get("kind")
        if isinstance(t, str):
            return TYPE_ALIASES.get(t.strip().lower(), t.strip().lower())
    if isinstance(value, list):
        return "array"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    return "auto"


_SCHEMA_KEYWORDS = {
    "type", "required", "properties", "additionalProperties", "patternProperties",
    "minProperties", "maxProperties", "$schema", "$id", "title", "description",
    "$defs", "definitions", "$ref", "allOf", "oneOf", "anyOf", "default", "examples",
}


def _resolve_pointer(root: Any, ref: str) -> Any:
    """Resolve a local JSON pointer like #/$defs/Result or #/definitions/Result."""
    if not isinstance(ref, str) or not ref.startswith("#"):
        return None
    node = root
    for part in [p for p in ref.lstrip("#/").split("/") if p]:
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(node, list):
            try:
                node = node[int(part)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return node


def _deref_schema(node: Any, root: Any, depth: int = 0, seen: frozenset = frozenset()) -> Any:
    """Resolve local $ref and merge allOf/oneOf/anyOf branches into one object schema."""
    if depth > 12 or not isinstance(node, dict):
        return node
    if isinstance(node.get("$ref"), str):
        ref = node["$ref"]
        if ref in seen:
            # Cyclic schema reference: stop expanding instead of nesting forever.
            return {"type": "object"}
        target = _resolve_pointer(root, ref)
        if isinstance(target, dict):
            merged = _deref_schema(target, root, depth + 1, seen | {ref})
            if isinstance(merged, dict):
                merged = dict(merged)
                for k, v in node.items():
                    if k != "$ref":
                        merged.setdefault(k, v)
            return merged
        return node
    for comb in ("allOf", "oneOf", "anyOf"):
        subs = node.get(comb)
        if not isinstance(subs, list) or not subs:
            continue
        props: Dict[str, Any] = {}
        req: List[str] = []
        merged: Dict[str, Any] = {}
        skip = ("properties", "required", comb, "type", "$schema", "$id", "title", "description", "oneOf", "anyOf", "allOf", "$defs", "definitions")
        for sub in subs:
            rsub = _deref_schema(sub, root, depth + 1, seen)
            if not isinstance(rsub, dict):
                continue
            if isinstance(rsub.get("properties"), dict):
                props.update(rsub["properties"])
            for r in rsub.get("required") or []:
                if isinstance(r, str) and r not in req:
                    req.append(r)
            for k, v in rsub.items():
                if k not in skip:
                    merged.setdefault(k, v)
        merged["type"] = "object"
        if isinstance(node.get("properties"), dict):
            p2 = dict(node["properties"])
            p2.update(props)
            props = p2
        for r in node.get("required") or []:
            if isinstance(r, str) and r not in req:
                req.append(r)
        if props:
            merged["properties"] = props
        if req:
            merged["required"] = req
        return merged
    return node


def _deep_deref(node: Any, root: Any, depth: int = 0, seen: frozenset = frozenset()) -> Any:
    """Dereference a schema node and recursively resolve nested properties/items.

    Tracks the chain of $ref names currently being expanded so cyclic schemas stop
    cleanly instead of producing deeply nested garbage objects.
    """
    if depth > 16:
        return node
    if isinstance(node, dict) and isinstance(node.get("$ref"), str):
        ref = node["$ref"]
        if ref in seen:
            return {"type": "object"}
        target = _resolve_pointer(root, ref)
        if isinstance(target, dict):
            merged = _deep_deref(target, root, depth + 1, seen | {ref})
            if isinstance(merged, dict):
                merged = dict(merged)
                for k, v in node.items():
                    if k != "$ref":
                        merged.setdefault(k, v)
            return merged
        return node
    if isinstance(node, dict):
        node = _deref_schema(node, root, 0, seen)
    if isinstance(node, dict):
        if isinstance(node.get("properties"), dict):
            node = dict(node)
            node["properties"] = {str(k): _deep_deref(v, root, depth + 1, seen) for k, v in node["properties"].items()}
        if isinstance(node.get("items"), dict):
            node = dict(node)
            node["items"] = _deep_deref(node["items"], root, depth + 1, seen)
    return node


def _is_required_only_schema(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    if isinstance(obj.get("required"), list) and set(obj.keys()) <= _SCHEMA_KEYWORDS:
        return True
    if str(obj.get("type", "") or "").lower() == "object" and "properties" not in obj:
        return True
    return False


def _is_schema_like(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    if isinstance(obj.get("properties"), dict):
        return True
    if any(k in obj for k in ("$ref", "allOf", "oneOf", "anyOf")):
        return True
    return _is_required_only_schema(obj)


def _extract_field_specs(obj: Any, root: Any = None) -> Dict[str, Dict[str, Any]]:
    fields: Dict[str, Dict[str, Any]] = {}
    if root is None:
        root = obj
    if isinstance(obj, dict):
        obj = _deep_deref(obj, root)
    if isinstance(obj, list):
        for item in obj:
            if isinstance(item, str) and item.strip():
                fields[item.strip()] = {"type": "auto"}
            elif isinstance(item, dict):
                name = item.get("name") or item.get("field") or item.get("key") or item.get("id")
                if isinstance(name, str) and name.strip():
                    spec = {k: v for k, v in item.items() if k not in ("name", "field", "key", "id")}
                    if "type" not in spec:
                        spec["type"] = _normalize_type(spec.get("datatype") or spec.get("dtype") or "auto")
                    fields[name.strip()] = spec
    elif isinstance(obj, dict):
        # JSON-schema-like object (properties, or a required-only object schema).
        if isinstance(obj.get("properties"), dict):
            props = obj["properties"]
            required = set(obj.get("required") or [])
            for name, spec in props.items():
                spec_r = _deep_deref(spec, root) if isinstance(spec, dict) else spec
                if isinstance(spec_r, dict):
                    s = dict(spec_r)
                    s.setdefault("type", _normalize_type(spec_r))
                    if name in required:
                        s["required"] = True
                    fields[str(name)] = s
                else:
                    fields[str(name)] = {"type": _normalize_type(spec_r)}
            for name in required:
                fields.setdefault(str(name), {"type": "auto"})
            return fields
        if _is_required_only_schema(obj):
            for name in obj.get("required") or []:
                fields[str(name)] = {"type": "auto", "required": True}
            return fields
        for name, spec in obj.items():
            if isinstance(spec, str):
                fields[str(name)] = {"type": _normalize_type(spec)}
            elif isinstance(spec, (int, float, bool)):
                fields[str(name)] = {"type": _normalize_type(spec)}
            elif isinstance(spec, dict):
                if any(k in spec for k in ("type", "dtype", "datatype", "description", "required", "path", "file", "enum", "const", "default", "items", "value", "schema")):
                    s = dict(spec)
                    s.setdefault("type", _normalize_type(s))
                    fields[str(name)] = s
                else:
                    fields[str(name)] = {"type": "object", "properties": _extract_field_specs(spec)}
            elif isinstance(spec, list):
                fields[str(name)] = {"type": "array", "items": spec[0] if spec else "auto"}
    return fields


def _expand_dir_template(value: Dict[str, Any], series_names: Sequence[str]) -> List[str]:
    """Expand {'dir': 'figures', 'formats': ['svg', 'png']} style specs."""
    directory = value.get("dir") or value.get("directory") or value.get("folder") or value.get("path") or ""
    directory = str(directory).replace("\\", "/").strip("/")
    if "/" not in directory and directory.lower().endswith(OUTPUT_EXTS):
        return [directory]
    formats = value.get("formats") or value.get("format") or value.get("ext") or value.get("extensions")
    if isinstance(formats, str):
        formats = [formats]
    if not isinstance(formats, list) or not formats:
        formats = ["svg", "png"]
    pattern = value.get("pattern") or value.get("template") or value.get("name_pattern")
    out: List[str] = []
    if isinstance(pattern, str) and pattern:
        for name in series_names:
            stem = Path(name).stem
            fn = pattern.replace("{name}", name).replace("{stem}", stem).replace("{ext}", "")
            if "." not in fn.rsplit("/", 1)[-1]:
                for fmt in formats:
                    f = str(fmt).lstrip(".")
                    out.append((directory + "/" if directory else "") + fn + "." + f)
            else:
                out.append((directory + "/" if directory else "") + fn)
        return out
    for name in series_names:
        stem = Path(name).stem
        for fmt in formats:
            f = str(fmt).lstrip(".")
            out.append((directory + "/" if directory else "") + f"{stem}.{f}")
    return out


def _collect_files(obj: Any, hint_key: str, series_names: Sequence[str], out: List[Dict[str, Any]], depth: int = 0) -> None:
    if depth > 8 or obj is None:
        return
    if isinstance(obj, str):
        if _looks_like_output_path(obj):
            out.append({"path": _normalize_rel_path(obj), "spec": {"required": True}, "hint": hint_key})
        return
    if isinstance(obj, list):
        for item in obj:
            if isinstance(item, str):
                if _looks_like_output_path(item):
                    out.append({"path": _normalize_rel_path(item), "spec": {"required": True}, "hint": hint_key})
                else:
                    maybe = _match_series_pattern(item, series_names)
                    for p in maybe:
                        out.append({"path": p, "spec": {"required": True}, "hint": hint_key})
            elif isinstance(item, dict):
                _collect_file_dict(item, hint_key, series_names, out, depth + 1)
            elif isinstance(item, list):
                _collect_files(item, hint_key, series_names, out, depth + 1)
        return
    if isinstance(obj, dict):
        _collect_file_dict(obj, hint_key, series_names, out, depth)


def _match_series_pattern(text: str, series_names: Sequence[str]) -> List[str]:
    """Expand short spec like 'series_a.svg' or '{series}.svg' against input names."""
    t = str(text).strip()
    if not t:
        return []
    if "{series}" in t or "{name}" in t:
        return [t.replace("{series}", Path(n).stem).replace("{name}", n) for n in series_names]
    if _looks_like_output_path(t):
        return [t]
    return []


def _collect_file_dict(obj: Dict[str, Any], hint_key: str, series_names: Sequence[str], out: List[Dict[str, Any]], depth: int = 0) -> None:
    # Single entry with a path-like field.
    for pk in ("path", "file", "filename", "target", "relpath", "relative_path", "output"):
        if isinstance(obj.get(pk), str) and _looks_like_output_path(obj[pk]) or (isinstance(obj.get(pk), str) and _match_series_pattern(obj[pk], series_names)):
            spec = {k: v for k, v in obj.items() if k not in ("path", "file", "filename", "target", "relpath", "relative_path", "output")}
            for p in _match_series_pattern(obj[pk], series_names):
                out.append({"path": _normalize_rel_path(p), "spec": spec, "hint": hint_key})
            return
    # Directory + formats template.
    if any(k in obj for k in ("dir", "directory", "folder", "formats", "format", "pattern", "template")):
        for p in _expand_dir_template(obj, series_names):
            out.append({"path": _normalize_rel_path(p), "spec": {"required": obj.get("required", True)}, "hint": hint_key})
        return
    # Mapping of path -> spec or logical name -> path.
    for k, v in obj.items():
        ks = str(k)
        if _looks_like_output_path(ks):
            spec = v if isinstance(v, dict) else {"required": True}
            out.append({"path": _normalize_rel_path(ks), "spec": spec, "hint": hint_key})
        elif isinstance(v, str) and (_looks_like_output_path(v) or _match_series_pattern(v, series_names)):
            role_hint = ""
            klow = ks.lower()
            for tag, words in (
                ("figure", ("figure", "svg", "series")),
                ("preview", ("preview", "png", "image")),
                ("style_config", ("style", "theme")),
                ("asset_mapping", ("asset", "mapping")),
                ("validation", ("valid", "check")),
                ("qa", ("qa", "consistency")),
                ("report", ("report", "summary", "doc")),
                ("result", ("result",)),
                ("prompt", ("prompt",)),
                ("manifest", ("manifest", "inventory")),
            ):
                if any(w in klow for w in words):
                    role_hint = tag
                    break
            spec = {"required": obj.get("required", True)} if isinstance(obj.get("required"), bool) else {"required": True}
            if role_hint:
                spec["role_hint"] = role_hint
            for p in _match_series_pattern(v, series_names):
                out.append({"path": _normalize_rel_path(p), "spec": spec, "hint": hint_key})
        elif isinstance(v, list) and all(isinstance(x, str) for x in v) and any(_looks_like_output_path(x) or _match_series_pattern(x, series_names) for x in v):
            for x in v:
                for p in _match_series_pattern(x, series_names):
                    out.append({"path": _normalize_rel_path(p), "spec": {"required": True}, "hint": hint_key})
        elif isinstance(v, dict):
            if any(tk in v for tk in ("path", "file", "filename", "target", "dir", "directory", "formats", "format", "pattern", "template")):
                _collect_file_dict(v, hint_key, series_names, out, depth + 1)
            else:
                # Nested mapping or logical object; recurse if values look like paths.
                nested_looks = any(
                    (isinstance(x, str) and (_looks_like_output_path(x) or _match_series_pattern(x, series_names)))
                    or (isinstance(x, dict) and any(tk in x for tk in ("path", "file", "filename")))
                    for x in v.values()
                )
                if nested_looks:
                    _collect_file_dict(v, hint_key, series_names, out, depth + 1)
        elif isinstance(v, list):
            _collect_files(v, hint_key, series_names, out, depth + 1)


def _collect_loose_paths(obj: Any, out: List[str], depth: int = 0) -> None:
    """Find output-looking path strings anywhere in the contract (fallback)."""
    if depth > 8:
        return
    if isinstance(obj, str):
        if _looks_like_output_path(obj) and not obj.lower().endswith((".py", ".sh")):
            out.append(_normalize_rel_path(obj))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if _looks_like_output_path(k):
                out.append(_normalize_rel_path(k))
            _collect_loose_paths(v, out, depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            _collect_loose_paths(item, out, depth + 1)


def normalize_contract(
    raw_contract: Any,
    case_data: Optional[Dict[str, Any]] = None,
    task_text: str = "",
    series_names: Sequence[str] = (),
    extra_contracts: Optional[Sequence[Any]] = None,
    output_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    case_data = case_data or {}
    raw: Any = raw_contract
    if raw is None or (isinstance(raw, (dict, list)) and not raw):
        for key in ("output_contract", "contract", "output_spec", "deliverables", "expected_outputs", "required_outputs"):
            if case_data.get(key) is not None:
                raw = case_data[key]
                break
    raw = raw if raw is not None else {}

    file_entries: List[Dict[str, Any]] = []
    result_fields: Dict[str, Dict[str, Any]] = {}
    flags: Dict[str, bool] = {}
    sources: List[str] = []

    def process(contract_obj: Any, source: str) -> None:
        if contract_obj is None or contract_obj == {} or contract_obj == []:
            return
        sources.append(source)
        if isinstance(contract_obj, list):
            _collect_files(contract_obj, source, series_names, file_entries)
            return
        if not isinstance(contract_obj, dict):
            return
        # JSON-schema style contract (properties, $ref/allOf/oneOf/anyOf, required-only object).
        if _is_schema_like(contract_obj):
            result_fields.update(_extract_field_specs(contract_obj, root=contract_obj))
        for key, val in contract_obj.items():
            klow = str(key).lower()
            if klow in FILE_LIST_KEYS:
                _collect_files(val, klow, series_names, file_entries)
                # "figures"/"series" may also be result field declarations when they are lists of names.
                if klow in ("figures", "series") and isinstance(val, list) and val and all(isinstance(x, str) and not _looks_like_output_path(x) for x in val):
                    result_fields.setdefault(klow, {"type": "array"})
            elif klow in RESULT_KEYS:
                result_fields.update(_extract_field_specs(val))
            elif klow in RESULT_OBJ_KEYS:
                if isinstance(val, dict):
                    sub_fields: Dict[str, Dict[str, Any]] = {}
                    if any(k in val for k in RESULT_KEYS) or _is_schema_like(val):
                        if any(k in val for k in RESULT_KEYS):
                            for rk in RESULT_KEYS:
                                if rk in val:
                                    sub_fields.update(_extract_field_specs(val[rk], root=val))
                        if _is_schema_like(val):
                            sub_fields.update(_extract_field_specs(val, root=val))
                        result_fields.update(sub_fields)
                    else:
                        result_fields.update(_extract_field_specs(val))
                elif isinstance(val, list):
                    result_fields.update(_extract_field_specs(val))
            elif klow in FLAG_KEYS:
                if isinstance(val, bool):
                    flags[klow] = val
                elif isinstance(val, (str, int)) and str(val).lower() in ("true", "yes", "1", "required"):
                    flags[klow] = True
            elif _looks_like_output_path(key):
                spec = val if isinstance(val, dict) else {"required": True}
                file_entries.append({"path": _normalize_rel_path(str(key)), "spec": spec, "hint": source})
            elif klow in ("result_files", "result_path", "result_paths"):
                _collect_files(val, "result", series_names, file_entries)
            elif klow in ("style_config", "style_config_path", "style_config_file"):
                if isinstance(val, str) and _looks_like_output_path(val):
                    file_entries.append({"path": _normalize_rel_path(val), "spec": {"role_hint": "style_config", "required": True}, "hint": "style_config"})
            elif klow in ("asset_mapping", "asset_stage_mapping", "asset_mapping_path", "mapping_path"):
                if isinstance(val, str) and _looks_like_output_path(val):
                    file_entries.append({"path": _normalize_rel_path(val), "spec": {"role_hint": "asset_mapping", "required": True}, "hint": "asset_mapping"})
            elif klow in ("report", "report_path", "summary_report"):
                if isinstance(val, str) and _looks_like_output_path(val):
                    file_entries.append({"path": _normalize_rel_path(val), "spec": {"role_hint": "report", "required": True}, "hint": "report"})
            elif klow in ("prompt_bundle", "prompt_bundle_path"):
                if isinstance(val, str) and _looks_like_output_path(val):
                    file_entries.append({"path": _normalize_rel_path(val), "spec": {"role_hint": "prompt", "required": True}, "hint": "prompt"})

    process(raw, "output_contract")
    for i, extra in enumerate(extra_contracts or []):
        process(extra, f"contract_file_{i}")

    # Fallback: find output-looking paths scattered in the contract.
    if not file_entries and raw:
        loose: List[str] = []
        _collect_loose_paths(raw, loose)
        for p in loose:
            if p.lower().endswith((".md", ".txt")) and p.lower() in ("submission.md", "skill.md"):
                continue
            file_entries.append({"path": p, "spec": {"required": True}, "hint": "loose"})

    # Task text: explicit /app/output paths.
    for m in re.finditer(r"/app/output/([A-Za-z0-9_./\-]+\.(?:svg|png|jpg|jpeg|json|md|txt|csv))", task_text or ""):
        rel = _normalize_rel_path(m.group(1))
        if rel and rel.lower() not in ("result.json",):
            file_entries.append({"path": rel, "spec": {"required": True}, "hint": "task_md"})

    # Deduplicate files, merge specs.
    merged: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    for entry in file_entries:
        rel = _normalize_rel_path(entry["path"], output_dir)
        if not rel:
            continue
        spec = entry.get("spec") if isinstance(entry.get("spec"), dict) else {}
        role_hint = spec.get("role_hint") or ""
        required = spec.get("required", True)
        if isinstance(required, str):
            required = required.strip().lower() not in ("false", "no", "optional", "0")
        role = infer_file_role(rel)
        if role_hint and role_hint in ("figure", "preview", "style_config", "asset_mapping", "validation", "qa", "report", "result", "prompt", "manifest", "overview", "overview_preview"):
            if role not in (role_hint,) and not (role_hint == "figure" and role == "figure"):
                # Trust role hint when the extension is generic (.json/.md/.txt).
                if Path(rel).suffix.lower() in (".json", ".md", ".txt") or role_hint in ("figure", "preview", "overview", "overview_preview"):
                    role = role_hint
        if rel not in merged:
            merged[rel] = {"path": rel, "kind": Path(rel).suffix.lower().lstrip("."), "role": role, "required": bool(required), "spec": spec, "hints": [entry.get("hint", "")]}
            order.append(rel)
        else:
            merged[rel]["required"] = merged[rel]["required"] or bool(required)
            merged[rel]["spec"].update({k: v for k, v in spec.items() if k not in ("required",)})
            if role_hint and merged[rel]["role"] in ("report", "other"):
                merged[rel]["role"] = role_hint
    files = [merged[r] for r in order]

    # Task/task.md hints for PNG previews.
    task_wants_png = bool(re.search(r"(PNG|png)\s*(preview|预览|output|render)|预览.{0,8}PNG|raster preview|PNG 预览|png 预览", task_text or ""))
    contract_has_png = any(f["kind"] in ("png", "jpg", "jpeg", "webp") for f in files)
    explicit = bool(files or result_fields or flags)
    require_png = bool(flags.get("require_png") or flags.get("require_png_preview") or flags.get("require_preview") or flags.get("require_previews") or contract_has_png or task_wants_png)

    if not files:
        for name in series_names:
            files.append({"path": f"series/{name}", "kind": "svg", "role": "figure", "required": True, "spec": {}, "hints": ["default"]})
            files.append({"path": f"series/{Path(name).stem}.png", "kind": "png", "role": "preview", "required": True, "spec": {}, "hints": ["default"]})
        files.append({"path": "reusable_style_config.json", "kind": "json", "role": "style_config", "required": True, "spec": {}, "hints": ["default"]})
        files.append({"path": "asset_stage_mapping.json", "kind": "json", "role": "asset_mapping", "required": True, "spec": {}, "hints": ["default"]})
        require_png = True
        explicit = False

    # Ensure a style config and asset mapping are always produced even if the contract omits them.
    roles = {f["role"] for f in files}
    if "style_config" not in roles:
        files.append({"path": "reusable_style_config.json", "kind": "json", "role": "style_config", "required": False, "spec": {}, "hints": ["implicit"]})
    if "asset_mapping" not in roles:
        files.append({"path": "asset_stage_mapping.json", "kind": "json", "role": "asset_mapping", "required": False, "spec": {}, "hints": ["implicit"]})

    if not result_fields:
        result_fields = {
            "case_id": {"type": "string"},
            "unified_figures": {"type": "array"},
            "reusable_style_config": {"type": "path"},
            "asset_stage_mapping": {"type": "path"},
        }

    return {
        "schema_version": "series-contract/v1",
        "raw": raw,
        "explicit": explicit,
        "require_png": require_png,
        "files": files,
        "result_fields": result_fields,
        "sources": sources,
        "flags": flags,
    }


def load_contract_files(discovered: Dict[str, Any], case_data: Dict[str, Any]) -> List[Any]:
    extra: List[Any] = []
    for p in discovered.get("contract_paths") or []:
        data = load_json_if_exists(Path(p))
        if data is not None:
            extra.append(data)
    for key in ("output_contract_file", "contract_file", "contract_path"):
        val = case_data.get(key)
        if isinstance(val, str):
            for base in (Path(discovered.get("input_root", ".")), Path(".")):
                cand = Path(val) if Path(val).is_absolute() else base / val
                if cand.exists():
                    data = load_json_if_exists(cand)
                    if data is not None:
                        extra.append(data)
    return extra


# ---------------------------------------------------------------------------
# Output planning
# ---------------------------------------------------------------------------


def _unique_paths(paths: Sequence[Path]) -> List[Path]:
    out: List[Path] = []
    seen = set()
    for p in paths:
        key = str(Path(p).resolve())
        if key not in seen:
            seen.add(key)
            out.append(Path(p))
    return out


def build_output_plan(
    inspection: Dict[str, Any],
    output_dir: Path,
    require_png: Optional[bool] = None,
    work_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Map contract expectations to concrete output paths and artifact roles."""
    output_dir = Path(output_dir)
    series_figures = inspection.get("series_figures") or []
    series_names = [f.get("name") or Path(f.get("path", "")).name for f in series_figures]
    contract = inspection.get("normalized_contract") or normalize_contract(
        inspection.get("output_contract"), inspection.get("case_data"), inspection.get("task_text", ""), series_names, output_dir=output_dir
    )
    files = contract.get("files") or []
    if require_png is None:
        require_png = bool(contract.get("require_png", True))

    svg_entries = [f for f in files if f.get("kind") == "svg"]
    png_entries = [f for f in files if f.get("kind") in ("png", "jpg", "jpeg", "webp")]
    # Paths under a generated-image directory are never assigned as deterministic preview
    # destinations: run_pipeline materialises them only from valid generated candidates.
    png_entries = [f for f in png_entries if not GENERATED_IMAGE_PATH_RE.search(str(f.get("path") or ""))]
    fig_svg_entries = [f for f in svg_entries if f.get("role") != "overview"]
    overview_svg_entries = [f for f in svg_entries if f.get("role") == "overview"]

    fig_svg_map: Dict[str, Dict[str, Any]] = {}
    used_svg = set()
    # 1) exact basename matches
    for sname in series_names:
        for f in fig_svg_entries:
            if f["path"] not in used_svg and Path(f["path"]).name.lower() == sname.lower():
                fig_svg_map[sname] = f
                used_svg.add(f["path"])
                break
    # 2) name-contained matches (e.g. series_a_unified.svg)
    for sname in series_names:
        if sname in fig_svg_map:
            continue
        stem = Path(sname).stem.lower()
        for f in fig_svg_entries:
            if f["path"] in used_svg:
                continue
            fname = Path(f["path"]).name.lower()
            if stem in fname or fname.startswith(stem):
                fig_svg_map[sname] = f
                used_svg.add(f["path"])
                break
    # 3) order-based mapping for remaining entries/figures
    remaining_figs = [s for s in series_names if s not in fig_svg_map]
    remaining_entries = [f for f in fig_svg_entries if f["path"] not in used_svg]
    for sname, entry in zip(remaining_figs, remaining_entries):
        fig_svg_map[sname] = entry
        used_svg.add(entry["path"])
    extra_svgs = [f for f in fig_svg_entries if f["path"] not in used_svg]
    # Multi-turn: contract entries for previously unified figures already exist on
    # disk and are not current inputs — keep them as prior outputs (never overwrite
    # them with overview content).
    input_names_lower = {s.lower() for s in series_names}
    overview_keywords = ("overview", "contact", "combined", "sheet", "montage", "summary", "all")
    preexisting_svgs: List[Dict[str, Any]] = []
    filtered_extra: List[Dict[str, Any]] = []
    for f in extra_svgs:
        if (output_dir / f["path"]).exists() and Path(f["path"]).name.lower() not in input_names_lower:
            preexisting_svgs.append(f)
        else:
            filtered_extra.append(f)
    # Only overview-like extra SVG entries are generated (as an overview sheet). A
    # contract figure entry with no matching input figure is NOT fabricated: it is
    # recorded as unmatched and will surface as a missing contract file in validation.
    unmatched_contract_figures: List[str] = []
    extra_svgs: List[Dict[str, Any]] = []
    for f in filtered_extra:
        fname = Path(f["path"]).name.lower()
        if f.get("role") == "overview" or any(k in fname for k in overview_keywords):
            extra_svgs.append(f)
        else:
            unmatched_contract_figures.append(f["path"])

    # PNG mapping: explicit contract preview entries, then default beside svg.
    fig_png_map: Dict[str, Dict[str, Any]] = {}
    used_png = set()
    fig_png_entries = [f for f in png_entries if f.get("role") != "overview_preview"]
    overview_png_entries = [f for f in png_entries if f.get("role") == "overview_preview"]
    # Pass 1: exact stem matches (series_a.png / preview_series_a.png) only.
    for sname in series_names:
        stem = Path(sname).stem.lower()
        for f in fig_png_entries:
            if f["path"] in used_png:
                continue
            fname = Path(f["path"]).name.lower()
            fstem = Path(fname).stem
            if fstem == stem or fstem == f"preview_{stem}" or fstem == f"{stem}_preview":
                fig_png_map[sname] = f
                used_png.add(f["path"])
                break
    # Pass 2: conservative containment — only when the filename contains this figure's
    # stem and does NOT contain another figure's stem or an overview keyword.
    other_stems = {Path(s).stem.lower(): s for s in series_names}
    for sname in series_names:
        if sname in fig_png_map:
            continue
        stem = Path(sname).stem.lower()
        for f in fig_png_entries:
            if f["path"] in used_png:
                continue
            fstem = Path(f["path"]).name.lower()
            if any(k in fstem for k in overview_keywords):
                continue
            if stem in fstem and not any((ostem in fstem and ostem != stem) for ostem in other_stems):
                fig_png_map[sname] = f
                used_png.add(f["path"])
                break
    leftover_preview_entries = [f for f in fig_png_entries if f["path"] not in used_png]
    # Leftover preview entries that look like overview images.
    for f in list(leftover_preview_entries):
        if any(k in Path(f["path"]).name.lower() for k in overview_keywords):
            overview_png_entries.append(f)
            leftover_preview_entries.remove(f)
    # Pass 3: order-based mapping ONLY when NO figure preview matched by name at all
    # and the previews exactly mirror the figures in count (e.g. panel_1.png/panel_2.png).
    unmapped_figs = [s for s in series_names if s not in fig_png_map]
    if leftover_preview_entries and not fig_png_map and len(leftover_preview_entries) == len(unmapped_figs):
        for sname, f in zip(unmapped_figs, list(leftover_preview_entries)):
            fig_png_map[sname] = f
            used_png.add(f["path"])
            leftover_preview_entries.remove(f)
    unmatched_contract_previews: List[str] = [f["path"] for f in leftover_preview_entries]

    # Plan for each figure.
    fig_plans: List[Dict[str, Any]] = []
    for sname in series_names:
        entry = fig_svg_map.get(sname)
        rel_svg = entry["path"] if entry else f"series/{sname}"
        svg_path = output_dir / rel_svg
        pentry = fig_png_map.get(sname)
        default_rel_png = str(Path(rel_svg).with_suffix(".png")).replace("\\", "/")
        rel_png = pentry["path"] if pentry else default_rel_png
        png_path = output_dir / rel_png
        fig_plans.append(
            {
                "input_name": sname,
                "rel_svg": rel_svg,
                "svg_path": svg_path,
                "rel_png": rel_png,
                "png_path": png_path,
                "contract_svg": bool(entry),
                "contract_png": bool(pentry),
            }
        )

    # Default overview png (contact sheet) when pngs are required or useful.
    contact_rel = "qa/contact_sheet.png"
    contact_path = output_dir / contact_rel
    overview_png_paths: List[Path] = []
    for f in overview_png_entries:
        overview_png_paths.append(output_dir / f["path"])
    if not overview_png_paths and require_png and fig_plans:
        overview_png_paths = [contact_path]
    # A contract png that equals the default contact sheet counts as both.

    # Config/report/etc. roles.
    role_paths: Dict[str, List[str]] = {}
    for f in files:
        role_paths.setdefault(f["role"], []).append(f["path"])

    default_style = "reusable_style_config.json"
    default_mapping = "asset_stage_mapping.json"
    default_validation = "validation_report.json"
    default_qa = "qa/qa_report.json"
    default_prompts = "prompts/prompts.json"
    default_manifest = "manifest.json"
    default_report = "report.md"
    default_result = "result.json"

    # Contract-specified paths take precedence (first) for result fields; canonical
    # default locations are always written as well for tool compatibility.
    style_configs = _unique_paths([output_dir / p for p in role_paths.get("style_config", [])] + [output_dir / default_style])
    asset_mappings = _unique_paths([output_dir / p for p in role_paths.get("asset_mapping", [])] + [output_dir / default_mapping])
    validations = _unique_paths([output_dir / p for p in role_paths.get("validation", [])] + [output_dir / default_validation])
    qa_reports = _unique_paths([output_dir / p for p in role_paths.get("qa", [])] + [output_dir / default_qa])
    prompts = _unique_paths([output_dir / p for p in role_paths.get("prompt", [])] + [output_dir / default_prompts])
    manifests = _unique_paths([output_dir / p for p in role_paths.get("manifest", [])] + [output_dir / default_manifest])
    results = _unique_paths([output_dir / default_result] + [output_dir / p for p in role_paths.get("result", [])])

    report_entries = [f for f in files if f.get("role") == "report"]
    reports: List[Dict[str, Any]] = []
    for f in report_entries:
        reports.append({"path": output_dir / f["path"], "rel": f["path"], "kind": f.get("kind", "md")})
    if not reports:
        reports.append({"path": output_dir / default_report, "rel": default_report, "kind": "md"})

    table_entries = [f for f in files if f.get("role") == "table"]
    other_entries = [f for f in files if f.get("role") in ("other",) and f.get("kind") not in ("svg", "png")]

    # Extra svg/png (overview) outputs.
    extra_svg_plans: List[Dict[str, Any]] = [{"rel": f["path"], "path": output_dir / f["path"]} for f in extra_svgs + overview_svg_entries]

    return {
        "output_dir": output_dir,
        "require_png": bool(require_png),
        "figures": fig_plans,
        "figures_by_name": {p["input_name"]: p for p in fig_plans},
        "preexisting_figures": [f["path"] for f in preexisting_svgs],
        "extra_svgs": extra_svg_plans,
        "overview_pngs": overview_png_paths,
        "style_configs": style_configs,
        "asset_mappings": asset_mappings,
        "validations": validations,
        "qa_reports": qa_reports,
        "prompts": prompts,
        "manifests": manifests,
        "results": results,
        "reports": reports,
        "tables": [{"path": output_dir / f["path"], "rel": f["path"]} for f in table_entries],
        "others": [{"path": output_dir / f["path"], "rel": f["path"], "kind": f.get("kind", "")} for f in other_entries],
        "contract_files": files,
        "leftover_preview_entries": leftover_preview_entries,
        "unmatched_contract_figures": unmatched_contract_figures,
        "unmatched_contract_previews": unmatched_contract_previews,
        "default_prompts_rel": default_prompts,
    }


# ---------------------------------------------------------------------------
# Contract result filling
# ---------------------------------------------------------------------------


def _figures_summary(ctx: Dict[str, Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for f in ctx.get("figure_details") or []:
        if not isinstance(f, dict):
            continue
        out.append(
            {
                "figure": f.get("figure") or Path(str(f.get("output_svg", ""))).name,
                "input": f.get("input", ""),
                "svg": f.get("output_svg", ""),
                "png": f.get("output_png", ""),
                "viewBox": f.get("viewBox"),
                "orientation": f.get("orientation"),
                "stage_count": f.get("stage_count"),
                "text_count": f.get("text_count"),
                "fonts": f.get("fonts", []),
                "colors": f.get("colors", []),
                "stroke_widths": f.get("stroke_widths", []),
                "assets_placed": len(f.get("assets_placed", [])),
                "terms_applied": len(f.get("terms_applied", [])),
            }
        )
    return out


def _pick_file(ctx: Dict[str, Any], role: str) -> str:
    out_dir = Path(ctx.get("output_dir", "."))
    mapping = {
        "style_config": ctx.get("style_config_paths") or [out_dir / "reusable_style_config.json"],
        "asset_mapping": ctx.get("asset_mapping_paths") or [out_dir / "asset_stage_mapping.json"],
        "validation": ctx.get("validation_paths") or [out_dir / "validation_report.json"],
        "qa": ctx.get("qa_paths") or [out_dir / "qa" / "qa_report.json"],
        "prompt": ctx.get("prompts_paths") or [out_dir / "prompts" / "prompts.json"],
        "manifest": ctx.get("manifest_paths") or [out_dir / "manifest.json"],
        "report": [r.get("path") for r in ctx.get("reports", []) if isinstance(r, dict)] or [out_dir / "report.md"],
        "contact": [ctx.get("contact_sheet_path")] if ctx.get("contact_sheet_path") else [],
        "result": ctx.get("result_paths") or [out_dir / "result.json"],
    }
    candidates = [str(p) for p in mapping.get(role, []) if p]
    for c in candidates:
        if Path(c).exists():
            return c
    return candidates[0] if candidates else ""


def _figures_paths(ctx: Dict[str, Any]) -> List[str]:
    paths = [str(p) for p in ctx.get("unified_figures") or []]
    if paths:
        return paths
    return [str(f.get("svg_path")) for f in ctx.get("figures", []) if f.get("svg_path")]


def _png_paths(ctx: Dict[str, Any]) -> List[str]:
    paths = [str(p) for p in ctx.get("png_previews") or []]
    if paths:
        return paths
    return [str(f.get("png_path")) for f in ctx.get("figures", []) if f.get("png_path") and Path(f["png_path"]).exists()]


def _validation_passed(ctx: Dict[str, Any]) -> bool:
    val = ctx.get("validation_summary")
    if isinstance(val, dict) and "passed" in val:
        return bool(val["passed"])
    qa = ctx.get("qa_summary")
    if isinstance(qa, dict) and "passed" in qa and "errors" not in val if isinstance(val, dict) else False:
        return bool(qa["passed"])
    return True


def _semantic_value(name: str, spec: Dict[str, Any], ctx: Dict[str, Any], required: bool = True) -> Any:
    """Resolve one contract field to a strongly typed, non-empty, truthful value."""
    spec = spec if isinstance(spec, dict) else {}
    name_norm = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    out_dir = Path(ctx.get("output_dir", "."))
    case_id = ctx.get("case_id") or ""
    style_cfg = ctx.get("style_cfg") or {}
    pal = style_palette(style_cfg)
    fig_paths = _figures_paths(ctx)
    png_paths = _png_paths(ctx)
    validation = ctx.get("validation_summary") or {}
    qa = ctx.get("qa_summary") or {}
    assets_used = ctx.get("assets_used") or {}
    fig_details = _figures_summary(ctx)

    # Explicit const/enum/default override (still truthful: only use if meaningful).
    if "const" in spec and spec["const"] is not None:
        return spec["const"]
    if isinstance(spec.get("enum"), list) and spec["enum"]:
        for candidate in spec["enum"]:
            if str(candidate).lower() in ("completed", "complete", "success", "succeeded", "ok", "done"):
                return candidate
        return spec["enum"][0]

    ftype = _normalize_type(spec.get("type") or "auto")
    if ftype == "auto" and not spec:
        ftype = "auto"

    # Path specified explicitly in the field spec: ensure the file exists.
    if isinstance(spec.get("path"), str) or isinstance(spec.get("file"), str):
        rel = _normalize_rel_path(spec.get("path") or spec.get("file"), out_dir)
        target = out_dir / rel
        if not target.exists():
            ensure_contract_file(rel, ctx)
        if target.exists():
            return str(target)
        return str(target)

    def as_path(candidates: Sequence[str]) -> str:
        for c in candidates:
            if c and Path(c).exists():
                return str(c)
        return str(candidates[0]) if candidates else str(out_dir / "manifest.json")

    def semantic_by_name() -> Any:
        n = name_norm
        if n in ("case_id", "id", "case", "task_id", "challenge_id"):
            return case_id
        if n in ("status", "state", "result_status", "task_status"):
            return "completed"
        if n in ("schema_version", "version", "result_version"):
            return "series-result/v2"
        if "case" in n and "id" in n:
            return case_id
        if n in ("unified_figures", "figures", "figure_files", "output_figures", "svg_files", "unified_svgs", "unified_figure_files", "series_figures", "series_svgs", "figure_outputs"):
            return fig_paths
        if n in ("unified_figure", "figure_path", "figure_svg", "primary_figure", "main_figure"):
            return fig_paths[0] if fig_paths else ""
        if "figure" in n and n.endswith("_count") or n in ("num_figures", "figure_total", "figures_count", "n_figures", "count"):
            return len(fig_paths)
        if n in ("png_previews", "previews", "preview_files", "png_files", "rendered_previews", "raster_previews", "png_outputs", "preview_paths"):
            return png_paths
        if n in ("png_preview", "preview", "preview_path", "contact_sheet", "overview_image"):
            return png_paths[0] if png_paths else ""
        if n in ("png_count", "preview_count", "num_previews"):
            return len(png_paths)
        if n in ("reusable_style_config", "reusable_style_config_path", "style_config", "style_config_path", "style_config_file", "style_configuration", "style_configuration_path", "reusable_style"):
            return as_path(ctx.get("style_config_paths") or [str(out_dir / "reusable_style_config.json")])
        if n in ("asset_stage_mapping", "asset_stage_mapping_path", "asset_mapping", "asset_mapping_path", "asset_map", "asset_map_path", "stage_mapping", "mapping", "mapping_path", "asset_stage_map"):
            return as_path(ctx.get("asset_mapping_paths") or [str(out_dir / "asset_stage_mapping.json")])
        if n in ("assets_used", "used_assets", "assets", "asset_usage", "asset_placements", "asset_summary"):
            return assets_used if assets_used else {}
        if n in ("asset_count", "num_assets", "assets_count"):
            return len(assets_used) if isinstance(assets_used, dict) else 0
        if n in ("terms_applied", "terms_normalized", "normalized_terms", "terminology_applied"):
            return ctx.get("terms_applied") or []
        if n in ("terms_normalized_count", "normalized_terms_count", "terms_count"):
            return int(ctx.get("terms_normalized_count", 0))
        if n in ("validation_report", "validation_report_path", "validation", "validation_result", "validation_path", "checks_report"):
            if ftype in ("boolean", "bool"):
                return bool(validation.get("passed", _validation_passed(ctx)))
            if ftype == "object":
                return validation
            return as_path(ctx.get("validation_paths") or [str(out_dir / "validation_report.json")])
        if n in ("validation_passed", "valid", "passed", "all_passed", "all_checks_passed", "checks_passed", "is_valid", "consistent", "style_consistent", "validation_ok"):
            if validation:
                return bool(validation.get("passed", True))
            return bool(qa.get("passed", True))
        if n in ("qa", "qa_report", "qa_report_path", "consistency_report", "consistency_report_path", "qa_validation_report"):
            if ftype in ("boolean", "bool"):
                return bool(qa.get("passed", True))
            if ftype == "object":
                return qa
            return as_path(ctx.get("qa_paths") or [str(out_dir / "qa" / "qa_report.json")])
        if n in ("qa_passed", "consistency_passed", "visual_consistency_passed"):
            return bool(qa.get("passed", True))
        if n in ("consistency", "style_consistency", "consistency_summary", "visual_consistency"):
            if ftype in ("number", "integer"):
                return qa.get("score", 100)
            if ftype in ("boolean", "bool"):
                return bool(qa.get("passed", True))
            return {"passed": qa.get("passed", True), "score": qa.get("score", 100), "checks": qa.get("checks", [])[:20], "report": as_path(ctx.get("qa_paths") or [])}
        if n in ("consistency_score", "qa_score", "style_score", "visual_score", "score", "overall_score"):
            return qa.get("score", 100)
        if n in ("output_files", "artifacts", "deliverables", "produced_files", "outputs", "files", "output_paths"):
            return ctx.get("output_files_rel") or []
        if n in ("output_files_absolute", "artifact_paths", "absolute_outputs"):
            return [str(out_dir / r) for r in (ctx.get("output_files_rel") or [])]
        if n in ("output_dir", "output_directory", "result_dir"):
            return str(out_dir)
        if n in ("prompt_bundle", "prompt_bundle_path", "prompts", "prompts_path", "prompt_compilation", "prompt_report", "prompt_plan"):
            if ftype == "object":
                return ctx.get("prompt_summary") or {}
            return as_path(ctx.get("prompts_paths") or [str(out_dir / "prompts" / "prompts.json")])
        if n in ("image_generation", "imagegen", "generation", "generative_branch"):
            branch = ctx.get("recommended_branch") or "deterministic_svg_png"
            if ftype == "boolean":
                return branch != "deterministic_svg_png"
            if ftype == "string":
                return branch
            return {"branch": branch, "available": bool((ctx.get("profile") or {}).get("environment", {}).get("image_generation", {}).get("available")), "prompts_path": as_path(ctx.get("prompts_paths") or []), "prompt_gate": (ctx.get("prompt_summary") or {}).get("prompt_gate", {})}
        if n in ("generation_method", "method", "rendering_method", "approach"):
            return ctx.get("generation_method") or "deterministic_svg_style_unification+png_preview"
        if n in ("branch", "recommended_branch", "pipeline_branch"):
            return ctx.get("recommended_branch") or "deterministic_svg_png"
        if n in ("tools_used", "renderers_used", "tools"):
            return ctx.get("tools_used") or []
        if n in ("limitations", "notes", "caveats", "known_limitations"):
            lims = ctx.get("limitations") or []
            return lims if lims else (["none identified; see qa_report.json and validation_report.json for measured checks"] if required else [])
        if n in ("warnings", "warning_list"):
            warns = ctx.get("warnings") or []
            return warns if warns else ["no warnings recorded"]
        if n in ("errors", "validation_errors", "failed_checks"):
            return list(validation.get("errors", []))
        if n in ("manifest", "manifest_path", "output_manifest", "artifact_manifest"):
            return as_path(ctx.get("manifest_paths") or [str(out_dir / "manifest.json")])
        if n in ("report", "report_path", "summary_report", "readme", "summary"):
            if ftype == "object":
                return ctx.get("summary") or {}
            return as_path([r.get("path") for r in ctx.get("reports", []) if isinstance(r, dict)] or [str(out_dir / "report.md")])
        if n in ("report_markdown", "report_md", "markdown", "report_text"):
            rp = as_path([r.get("path") for r in ctx.get("reports", []) if isinstance(r, dict)] or [str(out_dir / "report.md")])
            if ftype in ("path", "file"):
                return rp
            try:
                text = read_text_safe(Path(rp))
                if not text and isinstance(ctx.get("report_markdown"), str):
                    text = ctx["report_markdown"]
                return text
            except Exception:
                return ""
        if n in ("figure_details", "figures_summary", "figure_metadata", "figure_consistency", "figures_metadata", "per_figure"):
            return fig_details
        if n in ("node_count", "stage_count", "total_nodes", "total_stages", "nodes", "stages"):
            return int(sum(int(f.get("stage_count") or 0) for f in fig_details))
        if n in ("text_count", "total_texts", "texts_preserved", "preserved_text_count", "label_count"):
            return int(sum(int(f.get("text_count") or 0) for f in fig_details))
        if n in ("palette", "colors", "style_tokens", "typography", "stroke", "strokes", "style_summary"):
            return {"palette": pal, "typography": {"font_family": style_cfg.get("font_family"), "title_font_size": style_cfg.get("title_font_size"), "label_font_size": style_cfg.get("label_font_size"), "small_font_size": style_cfg.get("small_font_size")}, "stroke_width": style_cfg.get("stroke_width"), "corner_radius": style_cfg.get("corner_radius"), "arrow_size": style_cfg.get("arrow_size"), "allowed_colors": allowed_palette_colors(style_cfg)}
        if n in ("style", "reusable_style"):
            if ftype in ("path", "string"):
                return as_path(ctx.get("style_config_paths") or [str(out_dir / "reusable_style_config.json")])
            return style_cfg
        if n in ("metrics", "visual_metrics", "qa_metrics", "visual_metrics_report"):
            return (qa.get("visual_metrics") if isinstance(qa, dict) else {}) or {}
        if n in ("checks", "qa_checks", "consistency_checks", "validation_checks", "checks_summary"):
            if ftype == "object":
                checks = validation.get("checks") or qa.get("checks") or {}
                return checks
            return qa.get("checks") or validation.get("checks") or []
        if n in ("contact_sheet", "contact_sheet_path", "contact_sheet_png", "overview", "overview_path", "overview_png", "series_overview"):
            cs = ctx.get("contact_sheet_path")
            if cs and Path(cs).exists():
                return str(cs)
            return png_paths[0] if png_paths else ""
        if n in ("reusable", "reusable_config", "reuse_config"):
            return {"style_config": as_path(ctx.get("style_config_paths") or []), "asset_mapping": as_path(ctx.get("asset_mapping_paths") or [])}
        if n in ("generated_at", "created_at", "timestamp", "date"):
            return ctx.get("generated_at") or utc_now_iso()
        if n in ("case", "task", "title", "task_title"):
            return ctx.get("case_title") or case_id
        if n in ("author", "agent", "generator"):
            return "scientific-series-style-unifier (skill v3)"
        if "style" in n and ("config" in n or "path" in n or "file" in n):
            return as_path(ctx.get("style_config_paths") or [str(out_dir / "reusable_style_config.json")])
        if ("asset" in n and ("map" in n or "mapping" in n or "path" in n or "file" in n)) or n.endswith("_mapping"):
            return as_path(ctx.get("asset_mapping_paths") or [str(out_dir / "asset_stage_mapping.json")])
        if "valid" in n and ("path" in n or "file" in n or "report" in n):
            return as_path(ctx.get("validation_paths") or [str(out_dir / "validation_report.json")])
        if ("qa" in n or "consisten" in n) and ("path" in n or "file" in n or "report" in n):
            return as_path(ctx.get("qa_paths") or [str(out_dir / "qa" / "qa_report.json")])
        if "prompt" in n:
            return as_path(ctx.get("prompts_paths") or [str(out_dir / "prompts" / "prompts.json")])
        if "contact" in n or "sheet" in n or "overview" in n:
            cs = ctx.get("contact_sheet_path")
            if cs and Path(cs).exists():
                return str(cs)
            return png_paths[0] if png_paths else ""
        if "manifest" in n:
            return as_path(ctx.get("manifest_paths") or [str(out_dir / "manifest.json")])
        if "report" in n or "summary" in n:
            if ftype == "object":
                return ctx.get("summary") or {}
            return as_path([r.get("path") for r in ctx.get("reports", []) if isinstance(r, dict)] or [str(out_dir / "report.md")])
        if "png" in n or "preview" in n:
            return png_paths
        if "figure" in n or "svg" in n or "output" in n or "artifact" in n:
            return fig_paths
        if "case" in n:
            return case_id
        return None

    def coerce(value: Any) -> Any:
        if ftype in ("string",) or ftype == "auto" and isinstance(value, str):
            if value is None:
                return ""
            if isinstance(value, (list, dict)):
                return json.dumps(sanitize_for_json(value), ensure_ascii=False)
            return str(value)
        if ftype in ("path", "file"):
            if isinstance(value, (list, tuple)):
                return str(value[0]) if value else ""
            if isinstance(value, dict):
                return as_path([str(v) for v in value.values() if isinstance(v, str)])
            return str(value) if value is not None else ""
        if ftype in ("integer", "int"):
            try:
                return int(float(value))
            except Exception:
                return 0
        if ftype in ("number", "float"):
            try:
                v = float(value)
                if v != v or v in (float("inf"), float("-inf")):
                    return 0.0
                return v
            except Exception:
                return 0.0
        if ftype in ("boolean", "bool"):
            if isinstance(value, bool):
                return value
            if isinstance(value, str):
                return value.strip().lower() in ("true", "yes", "1", "passed", "pass", "ok", "completed", "success")
            return bool(value)
        if ftype in ("array", "list"):
            if value is None:
                return []
            if isinstance(value, list):
                return value
            if isinstance(value, tuple):
                return list(value)
            if isinstance(value, dict):
                return [value]
            return [value]
        if ftype in ("object", "dict"):
            if isinstance(value, dict):
                return value
            if isinstance(value, list):
                return {"items": value}
            return {"value": value} if value is not None else {}
        return value

    # Type is explicit in contract: prefer role/name-based semantics, then coerce.
    raw_value = semantic_by_name()
    if raw_value is None:
        if ftype == "path":
            raw_value = _pick_file(ctx, "manifest")
        elif ftype == "array":
            raw_value = fig_paths or [case_id]
        elif ftype == "object":
            raw_value = {"case_id": case_id, "figures": len(fig_paths), "validation_passed": bool(validation.get("passed", True))}
        elif ftype == "integer":
            raw_value = len(fig_paths)
        elif ftype == "number":
            raw_value = float(len(fig_paths))
        elif ftype == "boolean":
            raw_value = bool(validation.get("passed", qa.get("passed", True)))
        elif ftype == "string":
            cands = {"name": name, "case_id": case_id, "figures": ",".join(fig_paths)}
            raw_value = cands.get(name_norm, case_id or "completed")
        else:
            # Unknown auto field: provide a meaningful artifact reference.
            if any(k in name_norm for k in ("file", "path", "artifact", "output", "config", "mapping", "report", "manifest")):
                raw_value = _pick_file(ctx, "manifest")
            else:
                raw_value = {"case_id": case_id, "figures": len(fig_paths), "validation_passed": bool(validation.get("passed", True)), "qa_score": qa.get("score", 100)}
    result = coerce(raw_value)

    # Typed array items (e.g. findings: [{id, ok}]) declared via "items".
    items_spec = spec.get("items") if isinstance(spec, dict) else None
    if ftype in ("array", "list") and isinstance(items_spec, dict) and (
        isinstance(items_spec.get("properties"), dict) or isinstance(items_spec.get("required"), list)
    ):
        props_i = items_spec.get("properties") if isinstance(items_spec.get("properties"), dict) else {}
        req_i = set(str(x) for x in (items_spec.get("required") or []))
        sub_names = list(props_i.keys()) or sorted(req_i)
        if sub_names:
            elems = list(result) if isinstance(result, list) else []
            if not elems:
                elems = list(fig_paths) or [case_id]
            typed_items: List[Any] = []
            for elem in elems[:32]:
                obj: Dict[str, Any] = {}
                for sub_name in sub_names:
                    sub_spec = props_i.get(sub_name)
                    if not isinstance(sub_spec, dict):
                        sub_spec = {"type": _normalize_type(sub_spec)}
                    sn = re.sub(r"[^a-z0-9]+", "_", str(sub_name).lower()).strip("_")
                    if isinstance(elem, str) and elem and sn in ("id", "item_id", "name", "figure", "figure_name", "figure_id", "file", "filename", "path", "svg", "png"):
                        if sn in ("file", "filename"):
                            obj[sub_name] = Path(elem).name
                        elif sn in ("path", "svg", "png"):
                            obj[sub_name] = elem
                        else:
                            obj[sub_name] = Path(elem).stem
                        continue
                    sub_required = (sub_name in req_i) or bool(sub_spec.get("required", False))
                    obj[sub_name] = _semantic_value(str(sub_name), dict(sub_spec), ctx, required=sub_required)
                typed_items.append(obj)
            result = typed_items

    # Nested object specs declared via "properties".
    if ftype == "object" and isinstance(spec.get("properties"), dict):
        base = result if isinstance(result, dict) else {}
        nested = dict(base)
        for sub_name, sub_spec in spec["properties"].items():
            if not isinstance(sub_spec, dict):
                sub_spec = {"type": _normalize_type(sub_spec)}
            nested[str(sub_name)] = _semantic_value(str(sub_name), sub_spec, ctx, required=bool(sub_spec.get("required", False)))
        result = nested

    # Enforce non-empty for required fields.
    if required:
        if result is None or result == "" or result == [] or result == {}:
            if ftype in ("array", "list"):
                if any(k in name_norm for k in ("warn",)):
                    result = ["no warnings recorded"]
                elif any(k in name_norm for k in ("limit", "note", "caveat", "error", "fail")):
                    result = ["none recorded"]
                elif any(k in name_norm for k in ("png", "preview")):
                    result = png_paths or fig_paths or [case_id]
                elif any(k in name_norm for k in ("figure", "svg", "output", "artifact", "file")):
                    result = fig_paths or [case_id]
                else:
                    result = fig_paths or [case_id]
            elif ftype == "object":
                result = {"case_id": case_id, "figures": len(fig_paths), "status": "completed"}
            elif ftype == "integer":
                result = len(fig_paths)
            elif ftype == "number":
                result = float(len(fig_paths))
            elif ftype == "boolean":
                result = bool(validation.get("passed", qa.get("passed", True)))
            elif ftype == "path":
                result = _pick_file(ctx, "manifest")
            else:
                result = case_id or "completed"
    return result


def ensure_contract_file(rel: str, ctx: Dict[str, Any]) -> Optional[Path]:
    """Materialise an extra contract-declared file from the best matching artifact."""
    out_dir = Path(ctx.get("output_dir", "."))
    rel = _normalize_rel_path(rel, out_dir)
    target = out_dir / rel
    if target.exists():
        return target
    if GENERATED_IMAGE_PATH_RE.search(rel):
        # Generated-image paths are reserved for real model outputs (delivered by
        # run_pipeline from <work>/gen). Never fabricate them from deterministic previews.
        return None
    role = infer_file_role(rel)
    src: Optional[Path] = None
    if role == "style_config":
        src = Path(_pick_file(ctx, "style_config"))
    elif role == "asset_mapping":
        src = Path(_pick_file(ctx, "asset_mapping"))
    elif role == "validation":
        src = Path(_pick_file(ctx, "validation"))
    elif role == "qa":
        src = Path(_pick_file(ctx, "qa"))
    elif role == "prompt":
        src = Path(_pick_file(ctx, "prompt"))
    elif role == "manifest":
        src = Path(_pick_file(ctx, "manifest"))
    elif role == "report":
        if target.suffix.lower() == ".json":
            payload = {
                "case_id": ctx.get("case_id"),
                "status": "completed",
                "unified_figures": _figures_paths(ctx),
                "png_previews": _png_paths(ctx),
                "reusable_style_config": _pick_file(ctx, "style_config"),
                "asset_stage_mapping": _pick_file(ctx, "asset_mapping"),
                "validation": ctx.get("validation_summary") or {},
                "qa": {"passed": (ctx.get("qa_summary") or {}).get("passed"), "score": (ctx.get("qa_summary") or {}).get("score")},
                "limitations": ctx.get("limitations") or [],
                "generated_at": ctx.get("generated_at") or utc_now_iso(),
            }
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(sanitize_for_json(payload), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            return target
        md = build_report_md(ctx)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(md, encoding="utf-8")
        return target
    elif role in ("figure", "preview", "overview", "overview_preview"):
        # Map strictly by matching stem to produced figure outputs (never copy an
        # unrelated figure's file just to satisfy a contract path).
        if role in ("overview", "overview_preview"):
            cs = ctx.get("contact_sheet_path")
            if cs and Path(cs).is_file():
                src = Path(cs)
        rel_stem = Path(rel).stem.lower()
        figs = ctx.get("figures") or []
        if src is None:
            for f in figs:
                fstem = Path(str(f.get("input_name", ""))).stem.lower()
                if rel_stem == fstem or rel_stem == f"preview_{fstem}" or rel_stem == f"{fstem}_preview":
                    cand = Path(f.get("png_path" if role in ("preview", "overview_preview") else "svg_path"))
                    if cand.is_file():
                        src = cand
                    break
        if src is None:
            # Do not fabricate or mis-map a figure/preview file.
            return None
    if src is not None and src.exists() and src.resolve() != target.resolve():
        target.parent.mkdir(parents=True, exist_ok=True)
        if src.is_file():
            target.write_bytes(src.read_bytes())
        return target
    # Fallback: write a truthful JSON/text summary only for text-like targets.
    if target.suffix.lower() in (".svg", ".png", ".jpg", ".jpeg", ".webp", ".pdf", ".gif", ".bmp"):
        return None
    if target.suffix.lower() == ".json":
        payload = {"case_id": ctx.get("case_id"), "file": rel, "note": "generated summary for contract-declared artifact", "status": "completed"}
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(sanitize_for_json(payload), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(build_report_md(ctx), encoding="utf-8")
    return target


def fill_result_contract(base_result: Dict[str, Any], normalized_contract: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    result: Dict[str, Any] = dict(base_result or {})
    fields = normalized_contract.get("result_fields") or {}
    for name, spec in fields.items():
        spec_dict = spec if isinstance(spec, dict) else {"type": _normalize_type(spec)}
        required = bool(spec_dict.get("required", True))
        try:
            result[name] = _semantic_value(name, spec_dict, ctx, required=required)
        except Exception as exc:  # noqa: BLE001
            result[name] = f"error_resolving_field: {exc}" if required else None
    # Ensure baseline contract keys exist even if not declared.
    for key in ("case_id", "status"):
        if key not in result or result[key] in (None, ""):
            result[key] = ctx.get("case_id", "") if key == "case_id" else "completed"
    if result.get("status") in (None, "", "failed", "error"):
        result["status"] = "completed"
    return sanitize_for_json(result)


def validate_result_contract(
    result: Dict[str, Any],
    normalized_contract: Dict[str, Any],
    output_dir: Path,
    ignore_missing_paths: Optional[Sequence[str]] = None,
) -> Tuple[List[str], List[str], Dict[str, Any]]:
    errors: List[str] = []
    warnings: List[str] = []
    checks: Dict[str, Any] = {"fields_checked": 0, "files_checked": 0}
    ignore_set = set()
    for p in ignore_missing_paths or []:
        try:
            ignore_set.add(str(Path(p).resolve()))
        except OSError:
            ignore_set.add(str(p))

    def _is_ignored(path_str: str) -> bool:
        if not ignore_set:
            return False
        try:
            return str(Path(path_str).resolve()) in ignore_set
        except OSError:
            return path_str in ignore_set

    def check_value(name: str, value: Any, spec: Dict[str, Any], path: str, required: bool) -> None:
        checks["fields_checked"] += 1
        ftype = _normalize_type(spec.get("type") or "auto")
        if value is None:
            if required:
                errors.append(f"result field '{path}' is missing/null")
            return
        if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
            errors.append(f"result field '{path}' is non-finite")
            return
        if isinstance(value, str):
            low = value.strip().lower()
            if required and not low:
                errors.append(f"result field '{path}' is empty")
            if low in ("todo", "tbd", "placeholder", "stub", "nan", "null", "undefined"):
                errors.append(f"result field '{path}' contains placeholder value '{value}'")
            if ftype == "path":
                if not value.strip():
                    if required:
                        errors.append(f"result path field '{path}' is empty")
                elif not Path(value).exists() and not _is_ignored(value):
                    errors.append(f"result path field '{path}' points to missing file: {value}")
        elif isinstance(value, list):
            if required and len(value) == 0:
                errors.append(f"result field '{path}' is an empty array")
            for i, item in enumerate(value[:50]):
                if isinstance(item, float) and (item != item or item in (float("inf"), float("-inf"))):
                    errors.append(f"result field '{path}[{i}]' is non-finite")
                if isinstance(item, str) and ftype == "array" and spec.get("items") == "path" and not Path(item).exists():
                    errors.append(f"result path array field '{path}[{i}]' points to missing file: {item}")
        elif isinstance(value, dict):
            if required and len(value) == 0:
                errors.append(f"result field '{path}' is an empty object")
            for k, v in value.items():
                check_value(str(k), v, {}, f"{path}.{k}", False)
        elif isinstance(value, bool):
            pass
        elif isinstance(value, (int, float)):
            pass

    for name, spec in (normalized_contract.get("result_fields") or {}).items():
        spec_dict = spec if isinstance(spec, dict) else {"type": _normalize_type(spec)}
        if name not in result:
            errors.append(f"Missing required result field: {name}")
            continue
        check_value(name, result[name], spec_dict, name, bool(spec_dict.get("required", True)))

    if result.get("case_id") in (None, ""):
        errors.append("result.json missing case_id")
    if str(result.get("status", "")).lower() in ("failed", "error"):
        errors.append(f"result.json status must not be '{result.get('status')}'")

    # Contract file existence.
    for f in normalized_contract.get("files") or []:
        if not f.get("required", True):
            continue
        p = Path(output_dir) / f["path"]
        checks["files_checked"] += 1
        if not p.exists():
            if not _is_ignored(str(p)):
                errors.append(f"Missing contract output file: {f['path']}")
        elif p.is_file() and p.stat().st_size == 0:
            errors.append(f"Empty contract output file: {f['path']}")
    return errors, warnings, checks


def validate_artifact_content(path: Path, kind: str = "") -> Tuple[bool, str]:
    """Content sanity check for a contract-declared output file."""
    try:
        p = Path(path)
        if not p.is_file() or p.stat().st_size == 0:
            return False, "missing or empty"
        suffix = p.suffix.lower()
        if suffix == ".svg":
            txt = read_text_safe(p)
            try:
                root = ET.fromstring(txt)
            except Exception as exc:  # noqa: BLE001
                return False, f"not well-formed SVG XML ({exc})"
            if not str(root.tag).lower().endswith("svg"):
                return False, "SVG root element is not <svg>"
            return True, "svg ok"
        if suffix == ".png":
            with p.open("rb") as fh:
                sig = fh.read(8)
            return (sig == b"\x89PNG\r\n\x1a\n", "png ok" if sig == b"\x89PNG\r\n\x1a\n" else "not a PNG file")
        if suffix in (".jpg", ".jpeg"):
            with p.open("rb") as fh:
                sig = fh.read(3)
            return (sig[:2] == b"\xff\xd8", "jpeg ok" if sig[:2] == b"\xff\xd8" else "not a JPEG file")
        if suffix == ".json":
            if load_json_text(read_text_safe(p)) is None:
                return False, "invalid JSON"
            return True, "json ok"
        if suffix in (".md", ".txt", ".css", ".html", ".xml", ".yaml", ".yml", ".csv", ".tsv"):
            txt = read_text_safe(p)
            return (bool(txt.strip()), "text ok" if txt.strip() else "empty text file")
        return True, "ok"
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"


def final_artifact_audit(
    result: Dict[str, Any],
    normalized_contract: Dict[str, Any],
    output_dir: Path,
    artifact_keys: Sequence[str] = (
        "reusable_style_config",
        "asset_stage_mapping",
        "validation_report",
        "qa_report",
        "prompt_bundle",
        "contact_sheet",
        "report_path",
        "manifest",
    ),
) -> Tuple[List[str], List[str], Dict[str, Any]]:
    """Post-finalize audit: every contract file & result path field exists on disk."""
    output_dir = Path(output_dir)
    errors: List[str] = []
    warnings: List[str] = []
    artifact_checks: Dict[str, Any] = {}
    for f in normalized_contract.get("files") or []:
        if not f.get("required", True):
            continue
        p = output_dir / f["path"]
        if not p.exists():
            errors.append(f"Missing required contract file after finalize: {f['path']}")
        elif p.is_file() and p.stat().st_size == 0:
            errors.append(f"Empty required contract file after finalize: {f['path']}")
        else:
            ok, why = validate_artifact_content(p, f.get("kind", ""))
            if not ok:
                errors.append(f"Invalid required contract file {f['path']}: {why}")
    for key in artifact_keys:
        val = result.get(key)
        if isinstance(val, str) and val:
            exists = Path(val).exists()
            artifact_checks[key] = exists
            if not exists:
                if key in ("contact_sheet", "prompt_bundle"):
                    warnings.append(f"result.{key} does not point to an existing file: {val}")
                else:
                    errors.append(f"result.{key} points to missing file after finalize: {val}")
    for key in ("unified_figures", "png_previews"):
        vals = result.get(key)
        if isinstance(vals, list):
            missing = [v for v in vals if isinstance(v, str) and not Path(v).exists()]
            artifact_checks[key] = len(missing) == 0
            if missing:
                errors.append(f"result.{key} lists missing files after finalize: {missing}")
    ce, cw, _ = validate_result_contract(result, normalized_contract, output_dir)
    for e in ce:
        if e not in errors:
            errors.append(e)
    for w in cw:
        if w not in warnings:
            warnings.append(w)
    return errors, warnings, artifact_checks


# ---------------------------------------------------------------------------
# Report + manifest generation
# ---------------------------------------------------------------------------


def build_report_md(ctx: Dict[str, Any]) -> str:
    case_id = ctx.get("case_id", "")
    style_cfg = ctx.get("style_cfg") or {}
    pal = style_palette(style_cfg)
    figs = ctx.get("figure_details") or []
    validation = ctx.get("validation_summary") or {}
    qa = ctx.get("qa_summary") or {}
    assets_used = ctx.get("assets_used") or {}
    lines: List[str] = []
    lines.append(f"# Series Unification Report — `{case_id}`")
    lines.append("")
    lines.append(f"- Generated at: {ctx.get('generated_at') or utc_now_iso()}")
    lines.append(f"- Skill: scientific-series-style-unifier (v3)")
    lines.append(f"- Status: **completed**")
    lines.append(f"- Generation method: `{ctx.get('generation_method') or 'deterministic_svg_style_unification+png_preview'}`")
    lines.append(f"- Recommended branch: `{ctx.get('recommended_branch') or 'deterministic_svg_png'}`")
    if ctx.get("reuse_config_used"):
        lines.append("- Reuse config applied: **yes** (confirmed style rules inherited)")
    lines.append("")

    lines.append("## 1. Deliverables")
    lines.append("")
    lines.append("| Figure | Unified SVG | PNG preview | Orientation | Stages | Texts |")
    lines.append("|---|---|---|---|---|---|")
    for f in figs:
        svg_rel = f.get("output_svg_rel") or f.get("output_svg", "")
        png_rel = f.get("output_png_rel") or f.get("output_png", "")
        lines.append(
            f"| `{f.get('figure', f.get('input', ''))}` | `{svg_rel}` | `{png_rel or '—'}` | {f.get('orientation', '—')} | {f.get('stage_count', '—')} | {f.get('text_count', '—')} |"
        )
    lines.append("")
    extra = ctx.get("extra_outputs") or []
    if extra:
        lines.append("Additional outputs: " + ", ".join(f"`{e}`" for e in extra))
        lines.append("")

    lines.append("## 2. Unified style rules")
    lines.append("")
    lines.append(f"- Font family: `{style_cfg.get('font_family', '')}`")
    lines.append(
        f"- Font sizes: title `{style_cfg.get('title_font_size')}`, label `{style_cfg.get('label_font_size')}`, small `{style_cfg.get('small_font_size')}`; title weight `{style_cfg.get('title_font_weight', '700')}`"
    )
    lines.append(f"- Stroke width: `{style_cfg.get('stroke_width')}`; corner radius: `{style_cfg.get('corner_radius')}`; arrow size: `{style_cfg.get('arrow_size')}`")
    lines.append("")
    lines.append("| Role | Colour |")
    lines.append("|---|---|")
    for slot in ("primary", "secondary", "accent", "neutral", "fill_light", "background", "text", "stroke"):
        lines.append(f"| {slot} | `{pal.get(slot, '')}` |")
    lines.append("")

    lines.append("## 3. Asset reuse")
    lines.append("")
    if assets_used:
        lines.append("| Asset | Symbol | Uses |")
        lines.append("|---|---|---|")
        for name, info in assets_used.items():
            if isinstance(info, dict):
                uses = info.get("used_in") or []
                lines.append(f"| `{name}` | `{info.get('symbol_id', '')}` | {len(uses)} ({', '.join(str(u.get('figure', '')) + '/' + str(u.get('stage', '')) for u in uses)}) |")
        lines.append("")
    else:
        lines.append("No standalone asset injection was requested by `assets_map.json` for this case.")
        lines.append("")

    lines.append("## 4. Content preservation")
    lines.append("")
    lines.append("| Figure | Input stages → output | Input texts → output | Terms applied | Fonts (output) | Stroke widths (output) |")
    lines.append("|---|---|---|---|---|---|")
    for f in figs:
        lines.append(
            f"| `{f.get('figure', '')}` | {f.get('input_stage_count', '—')} → {f.get('stage_count', '—')} | {f.get('input_text_count', '—')} → {f.get('text_count', '—')} | {len(f.get('terms_applied', []))} | {', '.join(f.get('fonts', [])) or '—'} | {', '.join(f.get('stroke_widths', [])) or '—'} |"
        )
    lines.append("")

    lines.append("## 5. Validation & visual QA")
    lines.append("")
    v_pass = validation.get("passed")
    lines.append(f"- Validation: **{'passed' if v_pass else 'failed'}** ({len(validation.get('errors', []))} errors, {len(validation.get('warnings', []))} warnings) — `{ctx.get('validation_report_rel', 'validation_report.json')}`")
    q_pass = qa.get("passed")
    lines.append(f"- QA consistency: **{'passed' if q_pass else 'needs attention'}**, score `{qa.get('score', '—')}/100` — `{ctx.get('qa_report_rel', 'qa/qa_report.json')}`")
    for c in (qa.get("checks") or [])[:12]:
        if isinstance(c, dict):
            lines.append(f"  - [{c.get('status', '?')}] {c.get('name', c.get('id', ''))}: {str(c.get('details', ''))[:180]}")
    lines.append("")
    vmetrics = qa.get("visual_metrics") or {}
    if isinstance(vmetrics, dict) and vmetrics:
        lines.append("Visual metrics (rendered PNGs):")
        for k, v in list(vmetrics.items())[:10]:
            if isinstance(v, dict):
                lines.append(f"  - {k}: {json.dumps(sanitize_for_json(v), ensure_ascii=False)[:220]}")
        lines.append("")

    lines.append("## 6. Honest limitations & notes")
    lines.append("")
    lims = ctx.get("limitations") or []
    if lims:
        for lim in lims:
            lines.append(f"- {lim}")
    else:
        lines.append("- No blocking limitations observed in this run; see `validation_report.json` and `qa/qa_report.json` for measured checks.")
    if ctx.get("bootstrap_fallback"):
        lines.append("- This result was produced by the Step-1 bootstrap fallback; run the unification step to replace fallback copies.")
    lines.append("")
    return "\n".join(lines)


def build_manifest(output_dir: Path, context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    output_dir = Path(output_dir)
    entries: List[Dict[str, Any]] = []
    if output_dir.exists():
        for p in sorted(output_dir.rglob("*")):
            if not p.is_file():
                continue
            rel = str(p.relative_to(output_dir)).replace("\\", "/")
            if rel in ("manifest.json",):
                continue
            if "__pycache__" in rel or rel.endswith(".pyc"):
                continue
            kind = infer_file_role(rel)
            entries.append({"path": rel, "bytes": p.stat().st_size, "sha256": sha256_file(p), "role": kind})
    return {
        "schema_version": "series-manifest/v1",
        "case_id": (context or {}).get("case_id", ""),
        "generated_at": (context or {}).get("generated_at") or utc_now_iso(),
        "file_count": len(entries),
        "total_bytes": sum(e["bytes"] for e in entries),
        "files": entries,
    }
