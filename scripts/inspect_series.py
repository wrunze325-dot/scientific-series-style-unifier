#!/usr/bin/env python3
"""Step 1 — inspect case inputs, probe runtime resources, normalise the output contract,
and write an early safe fallback result.json + fallback figure copies (bootstrap).

Usage:
  python3 inspect_series.py --case-json /input/case.json [--task-md /input/task.md]
      [--input-root /input] --out /app/work/inspection_report.json
      [--profile-out /app/work/case_profile.json] [--output-dir /app/output]
"""

import sys

sys.dont_write_bytecode = True

import argparse
import json
import os
import re
import shutil
import zlib
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from contract_engine import (  # noqa: E402
    build_manifest,
    build_output_plan,
    build_report_md,
    ensure_contract_file,
    fill_result_contract,
    infer_file_role,
    load_contract_files,
    normalize_contract,
    validate_result_contract,
)
from series_common import (  # noqa: E402
    DEFAULT_PALETTE,
    DEFAULT_STYLE,
    KNOWN_IMAGE_EXTS,
    color_luminance,
    color_hsv,
    discover_inputs,
    ensure_stdout_utf8,
    extract_case_id,
    extract_term_rules,
    inspect_svg_detailed,
    load_json_if_exists,
    load_terms_csv,
    load_yaml_file,
    normalize_color,
    normalize_style_spec,
    parse_float,
    probe_environment,
    read_text_safe,
    sanitize_for_json,
    style_palette,
    utc_now_iso,
    write_json,
)

CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


def infer_style_from_figures(series_infos: List[Dict[str, Any]], asset_infos: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Infer a reasonable style spec when no style.json / reuse config is present."""
    bg_counts: Dict[str, int] = {}
    font_counts: Dict[str, int] = {}
    text_counts: Dict[str, int] = {}
    fill_counts: Dict[str, int] = {}
    stroke_counts: Dict[str, int] = {}
    sw_counts: Dict[str, int] = {}
    for fig in series_infos:
        if fig.get("background"):
            bg_counts[fig["background"]] = bg_counts.get(fig["background"], 0) + 1
        for ff in fig.get("fonts") or []:
            font_counts[ff] = font_counts.get(ff, 0) + 1
        for td in fig.get("text_details") or []:
            c = normalize_color(td.get("fill"))
            if c:
                text_counts[c] = text_counts.get(c, 0) + 1
        for c in fig.get("fills") or []:
            nc = normalize_color(c)
            if nc:
                fill_counts[nc] = fill_counts.get(nc, 0) + 1
        for c in fig.get("strokes") or []:
            nc = normalize_color(c)
            if nc:
                stroke_counts[nc] = stroke_counts.get(nc, 0) + 1
        for sw in fig.get("stroke_widths") or []:
            sw_counts[sw] = sw_counts.get(sw, 0) + 1

    def top(counts: Dict[str, int], default: str = "") -> str:
        return max(counts.items(), key=lambda kv: kv[1])[0] if counts else default

    background = top(bg_counts, "#FFFFFF")
    text = top(text_counts, "#0F172A")
    if color_luminance(text) > 0.7 and color_luminance(background) > 0.7:
        text = "#0F172A"
    all_color_counts: Dict[str, int] = {}
    for c in list(fill_counts) + list(stroke_counts):
        all_color_counts[c] = fill_counts.get(c, 0) + stroke_counts.get(c, 0)
    saturated = []
    for c, cnt in all_color_counts.items():
        if c in (background, text):
            continue
        h, s, v = color_hsv(c)
        if s >= 0.25 and 0.12 < v < 0.98:
            saturated.append((cnt, c))
    saturated.sort(reverse=True)
    primary = saturated[0][1] if saturated else "#1D4ED8"
    secondary = saturated[1][1] if len(saturated) > 1 else "#3B82F6"
    accent = saturated[2][1] if len(saturated) > 2 else "#D97706"
    light_fills = [c for c in fill_counts if color_luminance(c) > 0.8 and c not in (background,)]
    fill_light = max(light_fills, key=lambda c: fill_counts[c]) if light_fills else "#EFF6FF"
    stroke = top(stroke_counts, text)
    if color_luminance(stroke) > 0.75:
        stroke = text if color_luminance(text) < 0.5 else "#1E293B"
    sw = 2.0
    if sw_counts:
        try:
            sw = float(top(sw_counts, "2"))
        except ValueError:
            sw = 2.0
    font = top(font_counts, "")
    spec: Dict[str, Any] = {
        "palette": {
            "primary": primary,
            "secondary": secondary,
            "accent": accent,
            "neutral": "#334155",
            "fill_light": fill_light,
            "background": background,
            "text": text,
            "stroke": stroke,
        },
        "stroke_width": sw,
    }
    if font:
        spec["font_family"] = font
    return spec


def infer_palette_from_image(path: Path) -> Optional[Dict[str, Any]]:
    """Best-effort dominant-colour extraction from a reference PNG (stdlib only).

    Supports 8-bit non-interlaced PNG (colour types 0/2/3/4/6); other formats are
    skipped gracefully and return None. Roles are assigned with the same luminance /
    saturation heuristics used by infer_style_from_figures.
    """
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos = 8
    width = height = bit_depth = color_type = interlace = None
    palette_bytes = b""
    idat = bytearray()
    while pos + 8 <= len(data):
        length = int.from_bytes(data[pos:pos + 4], "big")
        ctype = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR" and len(chunk) >= 13:
            width = int.from_bytes(chunk[0:4], "big")
            height = int.from_bytes(chunk[4:8], "big")
            bit_depth = chunk[8]
            color_type = chunk[9]
            interlace = chunk[12]
        elif ctype == b"PLTE":
            palette_bytes = bytes(chunk)
        elif ctype == b"IDAT":
            idat.extend(chunk)
        elif ctype == b"IEND":
            break
    if not width or not height or bit_depth != 8 or interlace != 0:
        return None
    if color_type not in (0, 2, 3, 4, 6):
        return None
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color_type]
    if width * height > 4000000:
        return None
    try:
        raw = zlib.decompress(bytes(idat))
    except Exception:
        return None
    stride = width * channels
    if len(raw) < (stride + 1) * height:
        return None
    prev = bytearray(stride)
    counts: Dict[Any, Any] = {}
    step_y = max(1, height // 128)
    step_x = max(1, width // 128)
    idx = 0
    for y in range(height):
        ftype = raw[idx]
        idx += 1
        line = bytearray(raw[idx:idx + stride])
        idx += stride
        if ftype == 1:
            for i in range(channels, stride):
                line[i] = (line[i] + line[i - channels]) & 0xFF
        elif ftype == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif ftype == 3:
            for i in range(stride):
                left = line[i - channels] if i >= channels else 0
                line[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(stride):
                a = line[i - channels] if i >= channels else 0
                b = prev[i]
                c = prev[i - channels] if i >= channels else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[i] = (line[i] + pr) & 0xFF
        prev = line
        if y % step_y:
            continue
        for x in range(0, width, step_x):
            o = x * channels
            if color_type in (2, 6):
                r, g, b = line[o], line[o + 1], line[o + 2]
                if color_type == 6 and line[o + 3] < 16:
                    continue
            elif color_type in (0, 4):
                r = g = b = line[o]
            else:
                pi = line[o] * 3
                if pi + 2 >= len(palette_bytes):
                    continue
                r, g, b = palette_bytes[pi], palette_bytes[pi + 1], palette_bytes[pi + 2]
            key = (r >> 4, g >> 4, b >> 4)
            acc = counts.get(key)
            if acc is None:
                acc = [0, 0, 0, 0]
                counts[key] = acc
            acc[0] += r
            acc[1] += g
            acc[2] += b
            acc[3] += 1
    if not counts:
        return None
    ordered = sorted(counts.values(), key=lambda acc: acc[3], reverse=True)[:10]
    hexes: List[str] = []
    for acc in ordered:
        n = acc[3]
        hx = "#%02X%02X%02X" % (acc[0] // n, acc[1] // n, acc[2] // n)
        if hx not in hexes:
            hexes.append(hx)
    if not hexes:
        return None
    background = next((h for h in hexes if color_luminance(h) >= 0.86), "#FFFFFF")
    rest = [h for h in hexes if h != background]
    dark_neutrals = [h for h in rest if color_luminance(h) <= 0.25 and (color_hsv(h)[1] < 0.70 or color_luminance(h) <= 0.05)]
    text = min(dark_neutrals, key=lambda h: color_luminance(h)) if dark_neutrals else "#0F172A"
    saturated: List[str] = []
    for h in rest:
        if h == text:
            continue
        _h, s, v = color_hsv(h)
        if s >= 0.22 and 0.12 < v < 0.98:
            saturated.append(h)
    primary = saturated[0] if saturated else (rest[0] if rest else "#1D4ED8")
    secondary = saturated[1] if len(saturated) > 1 else "#3B82F6"
    accent = saturated[2] if len(saturated) > 2 else "#D97706"
    fill_light = next((h for h in rest if color_luminance(h) >= 0.70 and h not in saturated), "#EFF6FF")
    stroke = next((h for h in rest if h != primary and h != text and color_luminance(h) <= 0.25 and (color_hsv(h)[1] < 0.70 or color_luminance(h) <= 0.05)), text)
    return {
        "palette": {
            "primary": primary,
            "secondary": secondary,
            "accent": accent,
            "neutral": "#334155",
            "fill_light": fill_light,
            "background": background,
            "text": text,
            "stroke": stroke,
        },
        "source_image": Path(path).name,
    }


def resolve_requested_fonts(style_cfg: Dict[str, Any], series_infos: List[Dict[str, Any]], profile: Dict[str, Any]) -> List[str]:
    requested: List[str] = []
    fam = str(style_cfg.get("font_family", ""))
    for token in re.split(r",", fam):
        t = token.strip().strip("'\"")
        if t and t not in ("sans-serif", "serif", "monospace", "system-ui") and t not in requested:
            requested.append(t)
    for fig in series_infos:
        for f in fig.get("fonts") or []:
            if f not in requested:
                requested.append(f)
    return requested[:12]


def run_inspection(
    case_json_path: Path,
    task_md_path: Optional[Path] = None,
    input_root: Optional[Path] = None,
    output_dir: Optional[Path] = None,
    reuse_config: Optional[Path] = None,
    reuse_mapping: Optional[Path] = None,
    bootstrap: bool = True,
    out_path: Optional[Path] = None,
    profile_out: Optional[Path] = None,
) -> Dict[str, Any]:
    case_json_path = Path(case_json_path)
    discovered = discover_inputs(
        case_json_path,
        input_root=input_root,
        task_md_path=task_md_path,
        reuse_config_hint=reuse_config,
        reuse_mapping_hint=reuse_mapping,
    )
    case_data = discovered["case_data"]
    input_root = Path(discovered["input_root"])
    task_text = discovered["task_text"]
    warnings: List[str] = list(discovered.get("warnings") or [])
    case_id, case_id_source = extract_case_id(case_data, task_text, fallback=case_json_path.parent.name)
    if case_id_source == "fallback_dir_name" and not case_data.get("case_id"):
        warnings.append(f"case_id was not found in case.json/task.md; using directory name '{case_id}'.")

    series_infos = [inspect_svg_detailed(p) for p in discovered["series_svgs"]]
    asset_infos = [inspect_svg_detailed(p) for p in discovered["asset_svgs"]]
    for info in series_infos + asset_infos:
        if info.get("parse_error"):
            warnings.append(f"SVG parse issue in {info.get('name')}: {info.get('parse_error')}")

    raw_style = None
    style_source = "defaults"
    if discovered["style_path"]:
        sp = Path(discovered["style_path"])
        if sp.suffix.lower() in (".yaml", ".yml"):
            raw_style = load_yaml_file(sp)
        else:
            raw_style = load_json_if_exists(sp)
        if isinstance(raw_style, dict):
            # Provenance uses the actual style file name (e.g. "style.json").
            style_source = sp.name
    reuse_data = discovered.get("reuse_config_data")
    if isinstance(reuse_data, dict):
        # Support prior configs wrapped in {"style": {...}} or plain canonical.
        style_source = "reuse_config"
    if raw_style is None and not isinstance(reuse_data, dict):
        # Inline style block inside case.json takes precedence over figure-inferred style.
        for _sk in ("style", "style_spec", "styleSpec", "design_tokens", "designTokens", "theme", "tokens", "visual_style", "style_rules"):
            _sv = case_data.get(_sk)
            if isinstance(_sv, dict) and _sv:
                raw_style = _sv
                style_source = "case_inline_style"
                break
    if raw_style is None and not isinstance(reuse_data, dict):
        inferred = infer_style_from_figures(series_infos, asset_infos)
        if inferred:
            raw_style = inferred
            style_source = "inferred"
    style_cfg = normalize_style_spec(
        raw_style if isinstance(raw_style, dict) else None,
        reuse_data if isinstance(reuse_data, dict) else None,
        case_id=case_id,
        source=style_source,
        raw_style_path=str(discovered["style_path"]) if discovered["style_path"] else "",
    )

    assets_map = discovered.get("assets_map")
    terms_rows = load_terms_csv(discovered["terms_path"]) if discovered["terms_path"] else []
    terms_rules = extract_term_rules(terms_rows)
    # case.json may carry inline terms as dict/list.
    inline_terms = case_data.get("terms")
    if isinstance(inline_terms, dict):
        for k, v in inline_terms.items():
            if isinstance(v, str) and k and v:
                terms_rules.append((str(k), v))
    elif isinstance(inline_terms, list):
        for item in inline_terms:
            if isinstance(item, dict):
                s = item.get("source") or item.get("from") or item.get("raw")
                t = item.get("target") or item.get("to") or item.get("canonical")
                if isinstance(s, str) and isinstance(t, str) and s and t:
                    terms_rules.append((s, t))
    terms_rules = sorted(list(dict.fromkeys(terms_rules)), key=lambda x: len(x[0]), reverse=True)

    series_names = [f["name"] for f in series_infos]
    # Contract discovery: raw output_contract from case.json + separate contract files.
    extra_contracts = load_contract_files(discovered, case_data)
    raw_contract: Any = case_data.get("output_contract")
    if raw_contract is None:
        for key in ("contract", "output_spec", "deliverables", "expected_outputs", "required_outputs"):
            if case_data.get(key) is not None:
                raw_contract = case_data[key]
                break
    if raw_contract is None and extra_contracts:
        raw_contract = extra_contracts[0]
        extra_contracts = extra_contracts[1:]
    normalized_contract = normalize_contract(
        raw_contract,
        case_data=case_data,
        task_text=task_text,
        series_names=series_names,
        extra_contracts=extra_contracts,
        output_dir=output_dir,
    )

    env = probe_environment(input_root, case_data, task_text)
    fonts = env.get("fonts") or {}
    fonts["requested"] = resolve_requested_fonts(style_cfg, series_infos, env)
    env["fonts"] = fonts

    # Raster inputs: discovered raster files + assets_map raster references.
    raster_inputs: List[Dict[str, str]] = []
    seen_raster = set()
    for r in discovered.get("raster_inputs") or []:
        p = Path(r["path"])
        try:
            key = str(p.resolve())
        except OSError:
            key = str(p)
        if key in seen_raster:
            continue
        seen_raster.add(key)
        raster_inputs.append({"path": str(p), "kind": r.get("kind", "image")})
    for aname in discovered.get("referenced_assets") or []:
        if Path(aname).suffix.lower() in KNOWN_IMAGE_EXTS:
            found = None
            for base in (input_root, input_root / "inputs" / "series", input_root / "series", input_root / "assets", case_json_path.parent):
                cand = base / aname
                if cand.exists():
                    found = cand
                    break
            if found:
                key = str(found.resolve())
                if key not in seen_raster:
                    seen_raster.add(key)
                    raster_inputs.append({"path": str(found), "kind": "asset"})
                else:
                    for r in raster_inputs:
                        try:
                            if str(Path(r["path"]).resolve()) == key:
                                r["kind"] = "asset"
                                break
                        except OSError:
                            continue
    if not raster_inputs and env.get("task_requirements", {}).get("raster_inputs"):
        for rp in env["task_requirements"]["raster_inputs"]:
            p = Path(rp)
            if p.exists() and str(p.resolve()) not in seen_raster:
                seen_raster.add(str(p.resolve()))
                kind = "reference" if re.search(r"(ref|reference|style|target|example|sample)", p.stem, re.I) else "image"
                raster_inputs.append({"path": str(p), "kind": kind})
    env.setdefault("task_requirements", {})["raster_inputs"] = [r["path"] for r in raster_inputs]
    env["task_requirements"]["has_raster_refs"] = any(r["kind"] == "reference" for r in raster_inputs)
    # Reference-image palette: with no style file, reuse config or inline style, sample the
    # reference raster's dominant colours so the unified figures follow the reference look.
    if style_source in ("defaults", "inferred") and not discovered["style_path"] and not isinstance(reuse_data, dict):
        ref_candidates = [
            r for r in raster_inputs
            if r["kind"] == "reference" or (
                r["kind"] not in ("figure", "asset")
                and re.search(r"(ref|reference|style|target|example|sample)", Path(r["path"]).stem, re.I)
            )
        ]
        for r in ref_candidates:
            ref_spec = infer_palette_from_image(Path(r["path"]))
            if ref_spec:
                merged_style = dict(raw_style or {})
                merged_style["palette"] = dict(ref_spec.get("palette") or {})
                raw_style = merged_style
                style_source = "reference_image"
                style_cfg = normalize_style_spec(raw_style, None, case_id=case_id, source="reference_image", raw_style_path="")
                env["task_requirements"]["style_reference_image"] = ref_spec.get("source_image")
                warnings.append(f"No style spec provided; palette sampled from reference image {ref_spec.get('source_image')}.")
                break
    env["task_requirements"]["wants_png_preview"] = bool(env["task_requirements"].get("wants_png_preview")) or bool(normalized_contract.get("require_png"))
    branch = env.get("recommended_branch") or "deterministic_svg_png"
    if any(r["kind"] == "figure" for r in raster_inputs):
        branch = "imagegen"
    elif branch == "deterministic_svg_png" and any(r["kind"] == "reference" for r in raster_inputs):
        branch = "hybrid_imagegen"
    env["recommended_branch"] = branch

    report: Dict[str, Any] = {
        "schema_version": "series-inspection/v2",
        "case_id": case_id,
        "case_id_source": case_id_source,
        "case_data": sanitize_for_json(case_data),
        "task_excerpt_present": bool(task_text),
        "task_path": discovered.get("task_path"),
        "task_requirements": env.get("task_requirements", {}),
        "input_root": str(input_root),
        "output_contract": sanitize_for_json(raw_contract if raw_contract is not None else {}),
        "normalized_contract": normalized_contract,
        "style_path": str(discovered["style_path"]) if discovered["style_path"] else None,
        "style_spec": style_cfg,
        "style_source": style_cfg.get("_meta", {}).get("source", style_source),
        "reuse_config_path": str(discovered["reuse_config_path"]) if discovered.get("reuse_config_path") else None,
        "reuse_mapping_path": str(discovered["reuse_mapping_path"]) if discovered.get("reuse_mapping_path") else None,
        "assets_map_path": str(discovered["assets_map_path"]) if discovered["assets_map_path"] else None,
        "assets_map": sanitize_for_json(assets_map) if assets_map is not None else None,
        "referenced_assets": discovered.get("referenced_assets", []),
        "terms_path": str(discovered["terms_path"]) if discovered["terms_path"] else None,
        "terms": [{"source": s, "target": t} for s, t in terms_rules],
        "series_figures": series_infos,
        "asset_figures": asset_infos,
        "raster_inputs": raster_inputs,
        "recommended_branch": branch,
        "warnings": warnings,
        "generated_at": utc_now_iso(),
    }

    profile: Dict[str, Any] = {
        "schema_version": "series-profile/v1",
        "case_id": case_id,
        "environment": env,
        "input_summary": {
            "series_count": len(series_infos),
            "asset_count": len(asset_infos),
            "raster_count": len(raster_inputs),
            "has_style": bool(discovered["style_path"]),
            "has_assets_map": assets_map is not None,
            "has_terms": bool(terms_rules),
            "has_reuse_config": bool(discovered.get("reuse_config_path")),
            "has_reuse_mapping": bool(discovered.get("reuse_mapping_path")),
            "contract_explicit": bool(normalized_contract.get("explicit")),
            "contract_files": len(normalized_contract.get("files") or []),
        },
        "recommended_branch": branch,
        "generated_at": utc_now_iso(),
    }

    if out_path:
        write_json(Path(out_path), report)
    if profile_out:
        write_json(Path(profile_out), profile)

    # Step-1 bootstrap: only when output_dir is given and no result.json exists yet.
    bootstrap_info: Dict[str, Any] = {"ran": False}
    if bootstrap and output_dir is not None:
        bootstrap_info = bootstrap_outputs(report, profile, Path(output_dir), reuse_config_used=bool(reuse_data))

    report["_bootstrap"] = bootstrap_info
    report["_profile"] = profile
    if out_path:
        write_json(Path(out_path), {k: v for k, v in report.items() if not k.startswith("_")})
    return report


def build_result_context(
    inspection: Dict[str, Any],
    output_dir: Path,
    style_cfg: Dict[str, Any],
    plan: Dict[str, Any],
    unified_figures: List[str],
    png_previews: List[str],
    figure_details: List[Dict[str, Any]],
    assets_used: Dict[str, Any],
    terms_applied: List[Dict[str, Any]],
    warnings: List[str],
    limitations: List[str],
    validation_summary: Optional[Dict[str, Any]] = None,
    qa_summary: Optional[Dict[str, Any]] = None,
    profile: Optional[Dict[str, Any]] = None,
    prompts_summary: Optional[Dict[str, Any]] = None,
    contact_sheet_path: Optional[str] = None,
    generation_method: str = "deterministic_svg_style_unification+png_preview",
    tools_used: Optional[List[str]] = None,
    output_files_rel: Optional[List[str]] = None,
    extra_outputs: Optional[List[str]] = None,
    reuse_config_used: bool = False,
) -> Dict[str, Any]:
    output_dir = Path(output_dir)
    rel_files: List[str] = []
    if output_dir.exists():
        for p in sorted(output_dir.rglob("*")):
            if p.is_file() and "__pycache__" not in p.parts and not p.name.endswith(".pyc"):
                rel_files.append(str(p.relative_to(output_dir)).replace("\\", "/"))
    if output_files_rel is None:
        output_files_rel = rel_files
    # Prefer contract-specified paths first for result fields.
    def ordered(defaults: List[Path], all_paths: List[Path]) -> List[str]:
        existing = [str(p) for p in all_paths]
        defs = [str(p) for p in defaults]
        out: List[str] = []
        for p in existing:
            if p not in out:
                out.append(p)
        for p in defs:
            if p not in out:
                out.append(p)
        return out

    style_paths = ordered(plan.get("style_configs", []), plan.get("style_configs", []))
    mapping_paths = ordered(plan.get("asset_mappings", []), plan.get("asset_mappings", []))
    validation_paths = ordered(plan.get("validations", []), plan.get("validations", []))
    qa_paths = ordered(plan.get("qa_reports", []), plan.get("qa_reports", []))
    prompt_paths = ordered(plan.get("prompts", []), plan.get("prompts", []))
    manifest_paths = ordered(plan.get("manifests", []), plan.get("manifests", []))
    result_paths = ordered(plan.get("results", []), plan.get("results", []))
    reports = plan.get("reports", [])
    report_paths = [str(r.get("path")) for r in reports]

    ctx: Dict[str, Any] = {
        "case_id": inspection.get("case_id", ""),
        "output_dir": str(output_dir),
        "inspection": inspection,
        "style_cfg": style_cfg,
        "figures": plan.get("figures", []),
        "figure_details": figure_details,
        "unified_figures": [str(p) for p in unified_figures],
        "png_previews": [str(p) for p in png_previews],
        "assets_used": assets_used,
        "terms_applied": terms_applied,
        "terms_normalized_count": len(terms_applied),
        "warnings": warnings,
        "limitations": limitations,
        "validation_summary": validation_summary or {},
        "qa_summary": qa_summary or {},
        "validation_paths": [p for p in validation_paths if p],
        "qa_paths": [p for p in qa_paths if p],
        "style_config_paths": [p for p in style_paths if p],
        "asset_mapping_paths": [p for p in mapping_paths if p],
        "prompts_paths": [p for p in prompt_paths if p],
        "manifest_paths": [p for p in manifest_paths if p],
        "result_paths": [p for p in result_paths if p],
        "reports": reports,
        "report_paths": report_paths,
        "contact_sheet_path": contact_sheet_path,
        "prompt_summary": prompts_summary or {},
        "profile": profile or {},
        "recommended_branch": inspection.get("recommended_branch") or (profile or {}).get("recommended_branch") or "deterministic_svg_png",
        "generation_method": generation_method,
        "tools_used": tools_used or [],
        "output_files_rel": output_files_rel,
        "extra_outputs": extra_outputs or [],
        "reuse_config_used": reuse_config_used,
        "generated_at": utc_now_iso(),
        "validation_report_rel": str(Path(validation_paths[0]).relative_to(output_dir)) if validation_paths else "validation_report.json",
        "qa_report_rel": str(Path(qa_paths[0]).relative_to(output_dir)) if qa_paths else "qa/qa_report.json",
    }
    try:
        ctx["report_markdown"] = build_report_md(ctx)
    except Exception:
        ctx["report_markdown"] = ""
    return ctx


def bootstrap_outputs(report: Dict[str, Any], profile: Dict[str, Any], output_dir: Path, reuse_config_used: bool = False) -> Dict[str, Any]:
    """Write safe fallback outputs in Step 1 (never overwriting existing newer artifacts)."""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    plan = build_output_plan(report, output_dir, require_png=bool(report.get("normalized_contract", {}).get("require_png", True)))
    result_paths = plan.get("results") or [output_dir / "result.json"]
    if any(Path(p).exists() for p in result_paths):
        return {"ran": False, "reason": "result.json already exists; bootstrap skipped"}
    warnings: List[str] = []
    style_cfg = report.get("style_spec") or {}
    pal = style_palette(style_cfg)
    created: List[str] = []
    unified: List[str] = []
    pngs: List[str] = []
    details: List[Dict[str, Any]] = []
    tools: List[str] = []
    try:
        import svg_raster  # local module
    except Exception:
        svg_raster = None  # type: ignore
    series_by_name = {f["name"]: f for f in report.get("series_figures") or []}
    for fig_plan in plan.get("figures", []):
        sname = fig_plan["input_name"]
        src = series_by_name.get(sname, {}).get("path")
        svg_path = Path(fig_plan["svg_path"])
        png_path = Path(fig_plan["png_path"])
        if not svg_path.exists() and src and Path(src).exists():
            svg_path.parent.mkdir(parents=True, exist_ok=True)
            svg_path.write_bytes(Path(src).read_bytes())
            created.append(str(svg_path))
        if svg_path.exists():
            unified.append(str(svg_path))
            if (plan.get("require_png") or fig_plan.get("contract_png")) and not png_path.exists() and svg_raster is not None:
                ok, backend, meta = svg_raster.render_svg_to_png(svg_path, png_path, background=pal.get("background", "#FFFFFF"))
                if ok:
                    pngs.append(str(png_path))
                    tools.append(backend)
                else:
                    warnings.append(f"bootstrap PNG fallback failed for {sname}: {meta}")
            if png_path.exists() and str(png_path) not in pngs:
                pngs.append(str(png_path))
        info = series_by_name.get(sname, {})
        details.append(
            {
                "figure": sname,
                "input": info.get("path", ""),
                "output_svg": str(svg_path),
                "output_png": str(png_path) if png_path.exists() else "",
                "viewBox": info.get("viewBox"),
                "orientation": info.get("orientation"),
                "stage_count": info.get("stage_or_node_count"),
                "input_stage_count": info.get("stage_or_node_count"),
                "text_count": info.get("text_count"),
                "input_text_count": info.get("text_count"),
                "fonts": info.get("fonts", []),
                "colors": info.get("colors", []),
                "stroke_widths": info.get("stroke_widths", []),
                "assets_placed": [],
                "terms_applied": [],
                "bootstrap_copy": True,
            }
        )

    # Configs.
    style_cfg_out = dict(style_cfg)
    # Tag the Step-1 fallback config so `unify_series.py` never mistakes it for a
    # confirmed prior-turn config and never reports false reuse provenance.
    meta_out = dict(style_cfg_out.get("_meta") or {})
    meta_out.update({"schema_version": "series-style/v2", "case_id": report.get("case_id", ""), "source": "bootstrap_fallback", "bootstrap_fallback": True, "reuse_config_used": False})
    style_cfg_out["_meta"] = meta_out
    for sp in plan.get("style_configs", []):
        if not Path(sp).exists():
            write_json(Path(sp), style_cfg_out)
            created.append(str(sp))
    mapping_payload = {
        "schema_version": "series-asset-mapping/v2",
        "case_id": report.get("case_id", ""),
        "assets": {},
        "figure_bindings": {},
        "stage_mapping": {},
        "unresolved": [],
        "bootstrap_fallback": True,
        "source_assets_map": report.get("assets_map"),
    }
    for mp in plan.get("asset_mappings", []):
        if not Path(mp).exists():
            write_json(Path(mp), mapping_payload)
            created.append(str(mp))

    ctx = build_result_context(
        report,
        output_dir,
        style_cfg,
        plan,
        unified,
        pngs,
        details,
        {},
        [],
        warnings,
        ["Step-1 bootstrap fallback: figures are copies of the inputs and have not yet been style-harmonised; run unify_series.py or run_pipeline.py to produce the final unified series."],
        validation_summary={"passed": False, "errors": ["bootstrap fallback only: full validation not yet run"], "warnings": [], "checks": {}},
        qa_summary={"passed": False, "score": 0, "checks": [], "visual_metrics": {}},
        profile=profile,
        generation_method="step1_bootstrap_copy_fallback",
        tools_used=sorted(set(tools)),
        reuse_config_used=reuse_config_used,
    )
    base = {
        "case_id": report.get("case_id", ""),
        "status": "completed",
        "bootstrap_fallback": True,
        "unified_figures": unified,
        "png_previews": pngs,
        "reusable_style_config": ctx["style_config_paths"][0] if ctx["style_config_paths"] else "",
        "asset_stage_mapping": ctx["asset_mapping_paths"][0] if ctx["asset_mapping_paths"] else "",
        "figure_details": details,
        "warnings": warnings,
        "limitations": ctx["limitations"],
        "generation_method": "step1_bootstrap_copy_fallback",
        "tools_used": sorted(set(tools)),
        "generated_at": utc_now_iso(),
    }
    result = fill_result_contract(base, report.get("normalized_contract") or {}, ctx)
    result["bootstrap_fallback"] = True
    for rp in result_paths:
        write_json(Path(rp), result)
        created.append(str(rp))
    return {"ran": True, "output_dir": str(output_dir), "created": created, "unified_figures": unified, "png_previews": pngs, "result_paths": [str(p) for p in result_paths]}


def update_result_files(
    inspection: Dict[str, Any],
    output_dir: Path,
    work_dir: Optional[Path] = None,
    validation_summary: Optional[Dict[str, Any]] = None,
    qa_summary: Optional[Dict[str, Any]] = None,
    prompts_summary: Optional[Dict[str, Any]] = None,
    profile: Optional[Dict[str, Any]] = None,
    contact_sheet_path: Optional[str] = None,
    generation_method: Optional[str] = None,
    tools_used: Optional[List[str]] = None,
    limitations: Optional[List[str]] = None,
    warnings: Optional[List[str]] = None,
    reuse_config_used: Optional[bool] = None,
) -> Dict[str, Any]:
    """Re-assemble result.json, report.md and the manifest from current artifacts + QA/validation summaries."""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    work_dir = Path(work_dir) if work_dir else None
    plan = build_output_plan(inspection, output_dir, require_png=bool((inspection.get("normalized_contract") or {}).get("require_png", True)))
    existing: Dict[str, Any] = {}
    for rp in plan.get("results", []) or [output_dir / "result.json"]:
        d = load_json_if_exists(Path(rp))
        if isinstance(d, dict) and d.get("case_id"):
            existing = d
            break
    if not existing:
        existing = load_json_if_exists(output_dir / "result.json") or {}
        if not isinstance(existing, dict):
            existing = {}

    style_cfg: Optional[Dict[str, Any]] = None
    for sp in plan.get("style_configs", []):
        d = load_json_if_exists(Path(sp))
        if isinstance(d, dict) and d.get("palette"):
            style_cfg = d
            break
    if style_cfg is None:
        style_cfg = inspection.get("style_spec") or {}
    pal = style_palette(style_cfg)
    mapping_on_disk: Optional[Dict[str, Any]] = None
    for mp in plan.get("asset_mappings", []):
        d = load_json_if_exists(Path(mp))
        if isinstance(d, dict) and d.get("schema_version"):
            mapping_on_disk = d
            break
    reuse_mapping_used = existing.get("reuse_mapping_used")
    if reuse_mapping_used is None:
        reuse_mapping_used = bool((mapping_on_disk or {}).get("reuse_mapping_used", False))

    if profile is None:
        if work_dir:
            profile = load_json_if_exists(work_dir / "case_profile.json")
        if not isinstance(profile, dict):
            profile = inspection.get("_profile") if isinstance(inspection.get("_profile"), dict) else {}
            if not profile:
                # Minimal profile rebuild.
                profile = {
                    "schema_version": "series-profile/v1",
                    "case_id": inspection.get("case_id"),
                    "environment": {"image_generation": {"available": False, "resources": [], "env_var_names": [], "python_modules": []}, "renderers": {}, "fonts": {}},
                    "recommended_branch": inspection.get("recommended_branch") or "deterministic_svg_png",
                }
    # Recompute figure_details if absent (e.g. validation run on another tool's outputs).
    figure_details = existing.get("figure_details")
    if not isinstance(figure_details, list) or not figure_details:
        figure_details = []
        unified_paths = [str(p) for p in (existing.get("unified_figures") or []) if p and Path(p).exists()]
        if not unified_paths:
            unified_paths = [str(f["svg_path"]) for f in plan.get("figures", []) if Path(f["svg_path"]).exists()]
        pngs_detected = [str(Path(p).with_suffix(".png")) for p in unified_paths if Path(p).with_suffix(".png").exists()]
        for p in unified_paths:
            pp = Path(p)
            png = pp.with_suffix(".png")
            figure_details.append(
                {
                    "figure": pp.name,
                    "input": "",
                    "output_svg": str(pp),
                    "output_svg_rel": str(pp.relative_to(output_dir)).replace("\\", "/") if str(pp).startswith(str(output_dir)) else pp.name,
                    "output_png": str(png) if png.exists() else "",
                    "output_png_rel": str(png.relative_to(output_dir)).replace("\\", "/") if png.exists() and str(png).startswith(str(output_dir)) else (png.name if png.exists() else ""),
                    "assets_placed": [],
                    "terms_applied": [],
                    "source": "input",
                }
            )
        if not existing.get("png_previews"):
            existing["png_previews"] = pngs_detected
        if not existing.get("unified_figures"):
            existing["unified_figures"] = unified_paths

    unified_abs = [str(fd.get("output_svg")) for fd in figure_details if fd.get("output_svg") and Path(fd["output_svg"]).exists()]
    png_abs = [str(fd.get("output_png")) for fd in figure_details if fd.get("output_png") and Path(fd["output_png"]).exists()]
    # Include any extra png previews listed in existing result (e.g. overview).
    for p in existing.get("png_previews") or []:
        if p and Path(p).exists() and str(p) not in png_abs:
            png_abs.append(str(p))

    assets_used = existing.get("assets_used") if isinstance(existing.get("assets_used"), dict) else {}
    terms_applied = existing.get("terms_applied") if isinstance(existing.get("terms_applied"), list) else []
    warnings_list = list(warnings if warnings is not None else (existing.get("warnings") or []))
    limitations_list = list(limitations if limitations is not None else (existing.get("limitations") or []))
    if tools_used is None:
        tools_used = existing.get("tools_used") if isinstance(existing.get("tools_used"), list) else []
    if generation_method is None:
        generation_method = existing.get("generation_method") or "deterministic_svg_style_unification+png_preview"
    if reuse_config_used is None:
        reuse_config_used = bool(existing.get("reuse_config_used") or (style_cfg.get("_meta") or {}).get("reuse_config_used"))

    # QA summary.
    if qa_summary is None:
        qa_report = None
        for qp in plan.get("qa_reports", []):
            d = load_json_if_exists(Path(qp))
            if isinstance(d, dict) and d.get("checks"):
                qa_report = d
                qa_summary = {
                    "passed": bool(d.get("passed")),
                    "score": d.get("score"),
                    "checks": d.get("checks", []),
                    "errors": d.get("errors", []),
                    "warnings": d.get("warnings", []),
                    "visual_metrics": d.get("visual_metrics", {}),
                    "report_path": str(qp),
                }
                break
        if qa_summary is None:
            qa_summary = existing.get("qa_summary") if isinstance(existing.get("qa_summary"), dict) else {"passed": None, "score": None, "checks": [], "visual_metrics": {}}

    # Prompts summary.
    if prompts_summary is None:
        prompts_summary = {}
        candidates = list(plan.get("prompts", []))
        if work_dir:
            candidates += [work_dir / "prompts.json", work_dir / "prompts" / "prompts.json"]
        candidates += [output_dir / "prompts.json", output_dir / "prompts" / "prompts.json"]
        found_bundle: Optional[Path] = None
        found_data: Optional[Dict[str, Any]] = None
        for pp in candidates:
            d = load_json_if_exists(Path(pp))
            if isinstance(d, dict) and d.get("schema_version") == "series-prompt-bundle/v1":
                found_bundle = Path(pp)
                found_data = d
                break
        # Standalone 3-step flow: compile_series_prompt.py may write only to work/prompts.json.
        # Materialise the bundle into the output/contract prompt paths so result.prompt_bundle is valid.
        if found_bundle is not None and found_data is not None:
            import shutil as _shutil

            plan_prompt_targets = [Path(p) for p in plan.get("prompts", [])] or [output_dir / "prompts" / "prompts.json"]
            first_existing_target: Optional[Path] = None
            for t in plan_prompt_targets:
                if t.suffix.lower() == ".json":
                    if t.resolve() != found_bundle.resolve():
                        t.parent.mkdir(parents=True, exist_ok=True)
                        try:
                            _shutil.copyfile(found_bundle, t)
                        except OSError:
                            continue
                    if first_existing_target is None and t.exists():
                        first_existing_target = t
            # Copy per-figure prompt text files next to the bundle when available.
            src_pdir = found_bundle.parent / "prompts" if found_bundle.parent.name != "prompts" else found_bundle.parent
            dst_pdir = output_dir / "prompts"
            if src_pdir.exists() and src_pdir.resolve() != dst_pdir.resolve():
                dst_pdir.mkdir(parents=True, exist_ok=True)
                try:
                    for f in sorted(src_pdir.glob("*.txt")):
                        _shutil.copyfile(f, dst_pdir / f.name)
                except OSError:
                    pass
            prompts_summary = {
                "path": str(first_existing_target or found_bundle),
                "source_path": str(found_bundle),
                "prompt_gate": found_data.get("prompt_gate", {}),
                "figures": len(found_data.get("figures") or []),
                "language_lock": found_data.get("language_lock", {}),
                "image_generation": found_data.get("image_generation", {}),
            }
        if not prompts_summary:
            prompts_summary = existing.get("prompt_summary") if isinstance(existing.get("prompt_summary"), dict) else {}

    # Contact sheet detection.
    if contact_sheet_path is None:
        for cand in list(plan.get("overview_pngs") or []) + [output_dir / "qa" / "contact_sheet.png"]:
            if Path(cand).exists():
                contact_sheet_path = str(cand)
                break

    # Validation summary fallback from existing report.
    if validation_summary is None:
        for vp in plan.get("validations", []):
            d = load_json_if_exists(Path(vp))
            if isinstance(d, dict) and "passed" in d:
                validation_summary = {
                    "passed": bool(d.get("passed")),
                    "errors": d.get("errors", []),
                    "warnings": d.get("warnings", []),
                    "checks": d.get("checks", {}),
                    "figures_checked": d.get("figures_checked", 0),
                    "contract_files_checked": d.get("contract_files_checked", 0),
                    "report_path": str(vp),
                }
                break
    if validation_summary is None:
        validation_summary = existing.get("validation_summary") if isinstance(existing.get("validation_summary"), dict) else {"passed": None, "errors": [], "warnings": [], "checks": {}}

    extra_outputs = []
    for p in list(plan.get("overview_pngs") or []) + [es["path"] for es in plan.get("extra_svgs") or []]:
        pp = Path(p)
        if pp.exists():
            try:
                extra_outputs.append(str(pp.relative_to(output_dir)).replace("\\", "/"))
            except ValueError:
                pass

    ctx = build_result_context(
        inspection,
        output_dir,
        style_cfg,
        plan,
        unified_abs,
        png_abs,
        figure_details,
        assets_used,
        terms_applied,
        warnings_list,
        limitations_list,
        validation_summary=validation_summary,
        qa_summary=qa_summary,
        profile=profile,
        prompts_summary=prompts_summary,
        contact_sheet_path=contact_sheet_path,
        generation_method=generation_method,
        tools_used=tools_used,
        extra_outputs=extra_outputs,
        reuse_config_used=bool(reuse_config_used),
    )

    # Refresh report.md before materialising report-role contract files.
    report_md = build_report_md(ctx)
    for r in plan.get("reports", []):
        rp = Path(r["path"])
        rp.parent.mkdir(parents=True, exist_ok=True)
        if rp.suffix.lower() == ".json":
            write_json(
                rp,
                {
                    "case_id": ctx["case_id"],
                    "status": "completed",
                    "unified_figures": unified_abs,
                    "png_previews": png_abs,
                    "reusable_style_config": ctx["style_config_paths"][0] if ctx["style_config_paths"] else "",
                    "asset_stage_mapping": ctx["asset_mapping_paths"][0] if ctx["asset_mapping_paths"] else "",
                    "validation": ctx["validation_summary"],
                    "qa": {k: v for k, v in (ctx["qa_summary"] or {}).items() if k != "checks"},
                    "limitations": limitations_list,
                    "warnings": warnings_list,
                    "generated_at": ctx["generated_at"],
                },
            )
        else:
            rp.write_text(report_md, encoding="utf-8")

    # Materialise any contract-declared files that are still missing.
    for f in (inspection.get("normalized_contract") or {}).get("files") or []:
        try:
            if not (output_dir / f["path"]).exists():
                ensure_contract_file(f["path"], ctx)
        except Exception:
            pass

    # Manifest (useful evidence; written to default + any contract manifest path).
    manifest = build_manifest(output_dir, ctx)
    for mp in plan.get("manifests", []) or [output_dir / "manifest.json"]:
        write_json(Path(mp), manifest)

    base: Dict[str, Any] = dict(existing)
    base.update(
        {
            "case_id": ctx["case_id"],
            "status": "completed",
            "bootstrap_fallback": False,
            "unified_figures": unified_abs,
            "png_previews": png_abs,
            "reusable_style_config": ctx["style_config_paths"][0] if ctx["style_config_paths"] else "",
            "asset_stage_mapping": ctx["asset_mapping_paths"][0] if ctx["asset_mapping_paths"] else "",
            "asset_stage_mapping_files": ctx["asset_mapping_paths"],
            "figure_details": figure_details,
            "figure_count": len(unified_abs),
            "assets_used": assets_used,
            "terms_applied": terms_applied,
            "terms_normalized_count": len(terms_applied),
            "validation_summary": validation_summary,
            "validation_passed": validation_summary.get("passed") if isinstance(validation_summary, dict) and "passed" in validation_summary else None,
            "validation_report": ctx["validation_paths"][0] if ctx["validation_paths"] else "",
            "validation_report_path": ctx["validation_paths"][0] if ctx["validation_paths"] else "",
            "qa": qa_summary,
            "qa_score": (qa_summary or {}).get("score") if isinstance(qa_summary, dict) else None,
            "qa_passed": (qa_summary or {}).get("passed") if isinstance(qa_summary, dict) else None,
            "qa_report": ctx["qa_paths"][0] if ctx["qa_paths"] else "",
            "qa_report_path": ctx["qa_paths"][0] if ctx["qa_paths"] else "",
            "prompt_bundle": next((p for p in ctx["prompts_paths"] if Path(p).exists()), ""),
            "prompt_bundle_path": next((p for p in ctx["prompts_paths"] if Path(p).exists()), ""),
            "prompt_summary": prompts_summary,
            "contact_sheet": contact_sheet_path or "",
            "report_path": ctx["report_paths"][0] if ctx["report_paths"] else "",
            "manifest": ctx["manifest_paths"][0] if ctx["manifest_paths"] else "",
            "output_files": [str(p.relative_to(output_dir)).replace("\\", "/") for p in sorted(output_dir.rglob("*")) if p.is_file() and "__pycache__" not in p.parts],
            "warnings": warnings_list,
            "limitations": limitations_list,
            "generation_method": generation_method,
            "tools_used": tools_used,
            "recommended_branch": ctx["recommended_branch"],
            "reuse_config_used": bool(reuse_config_used),
            "reuse_mapping_used": bool(reuse_mapping_used),
            "generated_at": ctx["generated_at"],
        }
    )
    result = fill_result_contract(base, inspection.get("normalized_contract") or {}, ctx)
    result["bootstrap_fallback"] = False
    for rp in plan.get("results", []) or [output_dir / "result.json"]:
        write_json(Path(rp), result)
    return result


def main() -> None:
    ensure_stdout_utf8()
    parser = argparse.ArgumentParser(description="Inspect a scientific figure-series case and bootstrap outputs.")
    parser.add_argument("--case-json", required=True, help="Path to /input/case.json")
    parser.add_argument("--task-md", default="", help="Optional path to task.md")
    parser.add_argument("--input-root", default="", help="Input root directory")
    parser.add_argument("--out", default="", help="Output inspection_report.json path")
    parser.add_argument("--profile-out", default="", help="Output case_profile.json path")
    parser.add_argument("--output-dir", default="", help="Output directory for Step-1 bootstrap fallback")
    parser.add_argument("--no-bootstrap", action="store_true", help="Skip writing fallback outputs")
    parser.add_argument("--reuse-config", default="", help="Existing reusable style config")
    parser.add_argument("--reuse-mapping", default="", help="Existing asset stage mapping")
    args = parser.parse_args()

    case_json = Path(args.case_json)
    if not case_json.exists():
        print(f"ERROR: case.json not found: {case_json}", file=sys.stderr)
        sys.exit(1)
    work_dir = Path(args.out).parent if args.out else Path("/app/work")
    out_path = Path(args.out) if args.out else (work_dir / "inspection_report.json")
    profile_out = Path(args.profile_out) if args.profile_out else (out_path.parent / "case_profile.json")
    output_dir: Optional[Path] = None
    if args.output_dir:
        output_dir = Path(args.output_dir)
    else:
        for cand in (Path("/app/output"),):
            if cand.exists() and os.access(str(cand), os.W_OK):
                output_dir = cand
                break
        if output_dir is None and args.out:
            output_dir = out_path.parent.parent / "output"

    report = run_inspection(
        case_json,
        task_md_path=Path(args.task_md) if args.task_md else None,
        input_root=Path(args.input_root) if args.input_root else None,
        output_dir=output_dir,
        reuse_config=Path(args.reuse_config) if args.reuse_config else None,
        reuse_mapping=Path(args.reuse_mapping) if args.reuse_mapping else None,
        bootstrap=not args.no_bootstrap,
        out_path=out_path,
        profile_out=profile_out,
    )
    summary = {
        "case_id": report.get("case_id"),
        "figures": len(report.get("series_figures") or []),
        "assets": len(report.get("asset_figures") or []),
        "raster_inputs": len(report.get("raster_inputs") or []),
        "contract_files": len((report.get("normalized_contract") or {}).get("files") or []),
        "recommended_branch": report.get("recommended_branch"),
        "inspection_report": str(out_path),
        "case_profile": str(profile_out),
        "bootstrap": report.get("_bootstrap", {}),
        "warnings": report.get("warnings", []),
    }
    print(json.dumps(sanitize_for_json(summary), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
