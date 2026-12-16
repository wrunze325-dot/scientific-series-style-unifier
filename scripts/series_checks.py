#!/usr/bin/env python3
"""Shared structural + visual consistency checks for QA and validation.

`compute_checks()` inspects the produced /app/output artifacts against the case
inspection report and returns a structured result consumed by both
`qa_series_consistency.py` (scored QA report + contact sheet) and
`validate_outputs.py` (hard validation gate).
"""

import sys

sys.dont_write_bytecode = True

import json
import math
import re
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from contract_engine import (
    build_output_plan,
    infer_file_role,
    validate_result_contract,
)
from series_common import (
    SvgStyleContext,
    allowed_palette_colors,
    apply_terms_to_text,
    bbox_overlap,
    color_distance,
    color_luminance,
    element_bbox,
    estimate_text_bbox,
    extract_term_rules,
    iter_elements,
    load_json_if_exists,
    normalize_text_key,
    parse_float,
    parse_number_string,
    parse_svg_tree,
    parse_viewbox,
    style_palette,
    normalize_color,
)
from unify_series import (
    collect_asset_bindings,
    detect_stage_boxes,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class CheckList:
    def __init__(self) -> None:
        self.checks: List[Dict[str, Any]] = []
        self.errors: List[str] = []
        self.warnings: List[str] = []

    def add(self, cid: str, name: str, status: str, details: Any, category: str = "structural", message: Optional[str] = None) -> None:
        self.checks.append({"id": cid, "name": name, "status": status, "details": details, "category": category})
        if status == "fail":
            msg = message or f"{name}: {details}"
            if msg not in self.errors:
                self.errors.append(msg)
        elif status == "warn":
            msg = message or f"{name}: {details}"
            if msg not in self.warnings:
                self.warnings.append(msg)


def _count_image_tags(path: Path) -> int:
    root, _, _ = parse_svg_tree(path)
    if root is None:
        return 0
    return sum(1 for e in iter_elements(root) if str(e.tag).split("}")[-1].lower() == "image")


def _raw_hex_colors(path: Path) -> List[str]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    # Strip embedded raster data, url(#id) references and href fragments before scanning.
    text = re.sub(r"data:[A-Za-z0-9.+/;-]+;base64,[A-Za-z0-9+/=]+", " ", text)
    text = re.sub(r"url\(#[^)]+\)", " ", text)
    text = re.sub(r'href="#[^"]*"', " ", text)
    text = re.sub(r'xlink:href="#[^"]*"', " ", text)
    found: List[str] = []
    for m in re.finditer(r"#([0-9a-fA-F]{6}|[0-9a-fA-F]{3})\b", text):
        h = m.group(1)
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        hx = "#" + h.upper()
        if hx not in found:
            found.append(hx)
    return found


def _raw_font_families(path: Path) -> List[str]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    text = re.sub(r"data:[A-Za-z0-9.+/;-]+;base64,[A-Za-z0-9+/=]+", " ", text)
    fams: List[str] = []
    for m in re.finditer(r"font-family\s*[:=]\s*[\"']?([^;\"'>]+)", text):
        v = re.sub(r"\s+", " ", m.group(1)).strip()
        if v and v not in fams:
            fams.append(v)
    return fams


def _collect_output_figures(inspection: Dict[str, Any], result: Dict[str, Any], plan: Dict[str, Any], output_dir: Path) -> List[Dict[str, Any]]:
    input_by_name = {f.get("name"): f for f in inspection.get("series_figures") or []}
    entries: List[Dict[str, Any]] = []
    seen: set = set()

    def add_entry(p: Path, png: Optional[Path], name: str, source: str, detail: Optional[Dict[str, Any]] = None) -> None:
        try:
            key = str(p.resolve())
        except OSError:
            key = str(p)
        if key in seen:
            return
        seen.add(key)
        inp = input_by_name.get(name)
        entries.append(
            {
                "figure": name,
                "path": p,
                "png_path": png if png and png.exists() else None,
                "source": source,
                "detail": detail or {},
                "input_info": inp,
            }
        )

    for fd in result.get("figure_details") or []:
        svg_s = fd.get("output_svg") or ""
        if not svg_s:
            continue
        p = Path(svg_s) if Path(svg_s).is_absolute() else output_dir / svg_s
        png_s = fd.get("output_png") or ""
        png = Path(png_s) if png_s and Path(png_s).is_absolute() else (output_dir / png_s if png_s else p.with_suffix(".png"))
        add_entry(p, png, fd.get("figure") or p.name, fd.get("source", "input"), fd)

    # Fallback: result unified_figures / plan figures not covered by figure_details.
    for u in result.get("unified_figures") or []:
        p = Path(u) if Path(u).is_absolute() else output_dir / u
        png = p.with_suffix(".png")
        add_entry(p, png, p.name, "input", None)
    for fp in plan.get("figures", []):
        p = Path(fp["svg_path"])
        png = Path(fp["png_path"])
        add_entry(p, png, fp["input_name"], "input", None)
    return entries


def _figure_png_from_result(result: Dict[str, Any], figure_name: str, output_dir: Path) -> Optional[Path]:
    for fd in result.get("figure_details") or []:
        if (fd.get("figure") == figure_name) and fd.get("output_png"):
            p = Path(fd["output_png"])
            if p.exists():
                return p
    return None


def _stage_asset_geometry(path: Path) -> Dict[str, Any]:
    """Return stage boxes, per-stage text boxes, and asset placements from an output SVG."""
    root, _, err = parse_svg_tree(path)
    if root is None:
        return {"stages": [], "placements": [], "error": err}
    ctx = SvgStyleContext(root)
    stages = detect_stage_boxes(root, ctx)
    stage_by_elem = {id(s["elem"]): s for s in stages}
    stage_text_boxes: Dict[str, List[Tuple[float, float, float, float]]] = {}
    for s in stages:
        boxes = []
        for te in s.get("text_elems") or []:
            try:
                boxes.append(estimate_text_bbox(te, ctx))
            except Exception:
                continue
        stage_text_boxes[s["name"]] = boxes
    placements: List[Dict[str, Any]] = []
    for elem in iter_elements(root):
        reused = elem.attrib.get("data-reused-asset")
        if not reused:
            continue
        cur = ctx.parent_map.get(elem)
        stage = None
        while cur is not None:
            if id(cur) in stage_by_elem:
                stage = stage_by_elem[id(cur)]
                break
            cur = ctx.parent_map.get(cur)
        bb = element_bbox(elem, ctx, include_children=False)
        placements.append(
            {
                "asset": reused,
                "kind": elem.attrib.get("data-asset-kind", "svg"),
                "tag": str(elem.tag).split("}")[-1].lower(),
                "symbol": elem.attrib.get("data-asset-symbol", ""),
                "stage": stage["name"] if stage else "",
                "stage_id": stage.get("id", "") if stage else "",
                "bbox": bb,
            }
        )
    return {"stages": stages, "stage_text_boxes": stage_text_boxes, "placements": placements, "error": err}


def _png_metrics(png_path: Path, palette: Dict[str, str], allowed: Sequence[str]) -> Dict[str, Any]:
    metrics: Dict[str, Any] = {"path": str(png_path), "exists": png_path.exists()}
    if not png_path.exists():
        return metrics
    metrics["bytes"] = png_path.stat().st_size
    try:
        with png_path.open("rb") as f:
            sig = f.read(8)
        metrics["png_signature"] = sig == b"\x89PNG\r\n\x1a\n"
    except OSError:
        metrics["png_signature"] = False
    try:
        from PIL import Image
    except Exception as exc:  # noqa: BLE001
        metrics["pil_available"] = False
        metrics["error"] = f"PIL unavailable: {exc}"
        return metrics
    metrics["pil_available"] = True
    try:
        with Image.open(png_path) as im:
            w, h = im.size
            metrics["width"] = w
            metrics["height"] = h
            metrics["mode"] = im.mode
            rgb = im.convert("RGB")
            if w * h > 2_000_000:
                f = math.sqrt(2_000_000.0 / (w * h))
                rgb = rgb.resize((max(1, int(w * f)), max(1, int(h * f))), Image.LANCZOS)
            color_list = rgb.getcolors(maxcolors=4_000_000)
    except Exception as exc:  # noqa: BLE001
        metrics["error"] = f"PIL open failed: {exc}"
        return metrics
    if not color_list:
        metrics["error"] = "empty image"
        return metrics

    def dist_rgb(p: Tuple[int, int, int], hexc: str) -> float:
        c = hexc.lstrip("#")
        q = (int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16))
        return math.dist(p, q)

    pal_hexes = [palette.get(s, "") for s in ("primary", "secondary", "accent", "neutral", "fill_light", "background", "text", "stroke") if palette.get(s)]
    total = sum(cnt for cnt, _ in color_list)
    bg_count, bg_rgb = max(color_list, key=lambda x: x[0])
    thresh_bg = 22.0 * math.sqrt(3)
    non_bg_count = 0
    matched = 0
    near_primary = near_secondary = near_accent = near_text = near_fill = 0
    ink = 0
    for cnt, p in color_list:
        if cnt <= 0:
            continue
        if color_luminance("#%02X%02X%02X" % p) < 0.4:
            ink += cnt
        if math.dist(p, bg_rgb) <= thresh_bg:
            continue
        non_bg_count += cnt
        dmin = min(dist_rgb(p, hx) for hx in pal_hexes)
        if dmin <= 75.0:
            matched += cnt
        if palette.get("primary") and dist_rgb(p, palette["primary"]) <= 80:
            near_primary += cnt
        if palette.get("secondary") and dist_rgb(p, palette["secondary"]) <= 80:
            near_secondary += cnt
        if palette.get("accent") and dist_rgb(p, palette["accent"]) <= 80:
            near_accent += cnt
        if palette.get("text") and dist_rgb(p, palette["text"]) <= 80:
            near_text += cnt
        if palette.get("fill_light") and dist_rgb(p, palette["fill_light"]) <= 60:
            near_fill += cnt
    top_colors = sorted(color_list, key=lambda x: -x[0])[:6]
    metrics.update(
        {
            "background_rgb": "#%02X%02X%02X" % bg_rgb,
            "bg_fraction": round(bg_count / total, 4),
            "non_bg_fraction": round(non_bg_count / total, 5),
            "distinct_colors": len(color_list),
            "dominant_colors": [{"hex": "#%02X%02X%02X" % c, "share": round(n / total, 4)} for n, c in top_colors],
            "palette_match_ratio": round(matched / non_bg_count, 4) if non_bg_count else 0.0,
            "ink_fraction": round(ink / total, 5),
            "primary_fraction": round(near_primary / total, 5),
            "secondary_fraction": round(near_secondary / total, 5),
            "accent_fraction": round(near_accent / total, 5),
            "text_fraction": round(near_text / total, 5),
            "fill_light_fraction": round(near_fill / total, 5),
        }
    )
    return metrics


def _asset_crop_metrics(png_path: Path, bbox: Tuple[float, float, float, float], view_box: Sequence[float], palette: Dict[str, str]) -> Dict[str, Any]:
    try:
        from PIL import Image
    except Exception:
        return {"checked": False, "reason": "PIL unavailable"}
    try:
        with Image.open(png_path) as im:
            im = im.convert("RGB")
            w, h = im.size
    except Exception as exc:  # noqa: BLE001
        return {"checked": False, "reason": f"open failed: {exc}"}
    vb_x, vb_y, vb_w, vb_h = (list(view_box) + [0, 0, 1, 1])[:4]
    if not vb_w or not vb_h:
        return {"checked": False, "reason": "missing viewBox"}
    sx = w / vb_w
    sy = h / vb_h
    x0 = int(max(0, math.floor((bbox[0] - vb_x) * sx)))
    y0 = int(max(0, math.floor((bbox[1] - vb_y) * sy)))
    x1 = int(min(w, math.ceil((bbox[0] + bbox[2] - vb_x) * sx)))
    y1 = int(min(h, math.ceil((bbox[1] + bbox[3] - vb_y) * sy)))
    if x1 - x0 < 3 or y1 - y0 < 3:
        return {"checked": False, "reason": "crop too small"}
    crop = im.crop((x0, y0, x1, y1))
    cw, ch = crop.size
    if cw * ch > 60000:
        f = math.sqrt(60000.0 / (cw * ch))
        crop = crop.resize((max(1, int(cw * f)), max(1, int(ch * f))))
    color_list = crop.getcolors(maxcolors=1_000_000)
    if not color_list:
        return {"checked": False, "reason": "empty crop"}
    total = sum(cnt for cnt, _ in color_list)
    bg_count, bg = max(color_list, key=lambda x: x[0])

    def near(hexc: str, p: Tuple[int, int, int], tol: float = 85.0) -> bool:
        if not hexc:
            return False
        c = hexc.lstrip("#")
        return math.dist(p, (int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16))) <= tol

    non_bg = 0
    colored = 0
    for cnt, p in color_list:
        if math.dist(p, bg) > 20.0:
            non_bg += cnt
            if any(near(palette.get(k, ""), p) for k in ("primary", "secondary", "accent", "text", "stroke")):
                colored += cnt
    return {
        "checked": True,
        "crop_px": [x0, y0, x1 - x0, y1 - y0],
        "non_bg_fraction": round(non_bg / total, 4) if total else 0.0,
        "colored_fraction": round(colored / total, 4) if total else 0.0,
        "is_blank": (non_bg / total) < 0.004 if total else True,
        "has_icon_colors": (colored / total) >= 0.0008 if total else False,
    }


# ---------------------------------------------------------------------------
# Main check computation
# ---------------------------------------------------------------------------


def compute_checks(
    inspection: Dict[str, Any],
    result: Dict[str, Any],
    output_dir: Path,
    style_cfg: Optional[Dict[str, Any]] = None,
    plan: Optional[Dict[str, Any]] = None,
    profile: Optional[Dict[str, Any]] = None,
    work_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    output_dir = Path(output_dir)
    cl = CheckList()
    if plan is None:
        plan = build_output_plan(inspection, output_dir, require_png=bool((inspection.get("normalized_contract") or {}).get("require_png", True)))
    if style_cfg is None:
        for sp in plan.get("style_configs", []):
            d = load_json_if_exists(Path(sp))
            if isinstance(d, dict) and d.get("palette"):
                style_cfg = d
                break
        if style_cfg is None:
            style_cfg = inspection.get("style_spec") or {}
    style_cfg = style_cfg or {}
    pal = style_palette(style_cfg)
    allowed = allowed_palette_colors(style_cfg)
    allowed_set = set(allowed)
    canonical_font = str(style_cfg.get("font_family", ""))
    canonical_sw = parse_number_string(style_cfg.get("stroke_width", 2.0))
    canonical_sizes = {round(float(style_cfg.get("title_font_size", 16)), 2), round(float(style_cfg.get("label_font_size", 12)), 2), round(float(style_cfg.get("small_font_size", 10)), 2)}
    contract = inspection.get("normalized_contract") or {}
    terms = inspection.get("terms") or []
    term_rules = [(t["source"], t["target"]) for t in terms if isinstance(t, dict) and t.get("source") and t.get("target")]
    assets_map = inspection.get("assets_map")
    require_png = bool(contract.get("require_png", False)) or any(f.get("kind") in ("png", "jpg", "jpeg", "webp") and f.get("required", True) for f in contract.get("files") or [])

    # --- 1. Result / contract integrity -------------------------------------
    try:
        result_raw_text = (output_dir / "result.json").read_text(encoding="utf-8") if (output_dir / "result.json").exists() else ""
    except OSError:
        result_raw_text = ""
    integrity_issues: List[str] = []
    if not result:
        integrity_issues.append("result.json is missing or unreadable")
    # Only JSON *values* count: a string value such as "no NaN/Inf ok" must not trip this.
    if re.search(r"(?<=[:\[,])\s*(?:NaN|-?Infinity)\s*(?=[,\]\}])", result_raw_text):
        integrity_issues.append("result.json contains non-finite tokens")
    if str(result.get("status", "")).lower() in ("failed", "error"):
        integrity_issues.append(f"result.json status is '{result.get('status')}' (must not be failed)")
    if result.get("bootstrap_fallback"):
        integrity_issues.append("result.json is still the Step-1 bootstrap fallback; unification did not run")
    if result.get("case_id") != inspection.get("case_id"):
        integrity_issues.append(f"case_id mismatch: result '{result.get('case_id')}' vs inspection '{inspection.get('case_id')}'")
    if integrity_issues:
        cl.add("result_integrity", "result.json integrity", "fail", "; ".join(integrity_issues))
    else:
        cl.add("result_integrity", "result.json integrity", "pass", "case_id/status/non-finite tokens ok")

    # Artifacts that are produced by the validation/finalize gates themselves are
    # treated as pending here (they are verified in the final audit pass).
    pending_paths: List[str] = []
    for f in contract.get("files") or []:
        if f.get("role") in ("validation", "qa") or f.get("kind") == "validation":
            pending_paths.append(str(output_dir / f["path"]))
    for p in plan.get("validations", []) or []:
        pending_paths.append(str(p))
    for p in plan.get("manifests", []) or []:
        pending_paths.append(str(p))
    contract_errors, contract_warnings, contract_stats = validate_result_contract(result, contract, output_dir, ignore_missing_paths=pending_paths)
    # Missing validation-role contract files are pending, not errors, at this stage.
    filtered_errors = []
    for e in contract_errors:
        if e.startswith("Missing contract output file:"):
            rel = e.split(":", 1)[1].strip()
            if any(Path(p).name == Path(rel).name or str(p).replace("\\", "/").endswith(rel) for p in pending_paths):
                continue
        filtered_errors.append(e)
    contract_errors = filtered_errors
    for e in contract_errors:
        cl.add("contract_fields", "output_contract fields & files", "fail", e)
    if not contract_errors:
        cl.add("contract_fields", "output_contract fields & files", "pass", f"{contract_stats.get('fields_checked', 0)} fields, {contract_stats.get('files_checked', 0)} files verified")
    for w in contract_warnings:
        cl.add("contract_warn", "output_contract warnings", "warn", w)

    # --- 2. Collect and inspect output figures ------------------------------
    figs = _collect_output_figures(inspection, result, plan, output_dir)
    for f in figs:
        p = Path(f["path"])
        info = None
        if p.exists() and p.stat().st_size > 0:
            from series_common import inspect_svg_detailed

            info = inspect_svg_detailed(p)
        f["info"] = info
        f["exists"] = p.exists()
    missing_figs = [f["figure"] for f in figs if not f.get("exists") or not f.get("info") or f["info"].get("parse_error")]
    if not figs:
        cl.add("figure_outputs", "Unified SVG figures exist & parse", "fail", "no unified figures listed in result.json")
    elif missing_figs:
        cl.add("figure_outputs", "Unified SVG figures exist & parse", "fail", f"missing/unparseable: {missing_figs}")
    else:
        cl.add("figure_outputs", "Unified SVG figures exist & parse", "pass", f"{len(figs)} SVG figures present and parseable")

    # Count expected input figures (excluding prior merged).
    current_figs = [f for f in figs if f.get("input_info") is not None]
    if len(current_figs) < len(inspection.get("series_figures") or []):
        cl.add("figure_coverage", "All input figures processed", "fail", f"{len(current_figs)} of {len(inspection.get('series_figures') or [])} input figures present")
    else:
        cl.add("figure_coverage", "All input figures processed", "pass", f"{len(current_figs)} input figures + {len(figs) - len(current_figs)} reused/prior figures")

    # --- 3. Cross-figure style consistency ----------------------------------
    font_off: Dict[str, List[str]] = {}
    size_off: Dict[str, List[float]] = {}
    color_off: Dict[str, List[str]] = {}
    raw_color_off: Dict[str, List[str]] = {}
    raw_font_off: Dict[str, List[str]] = {}
    sw_off: Dict[str, List[str]] = {}
    marker_off: Dict[str, List[str]] = {}
    bg_bad: Dict[str, str] = {}
    text_fill_off: Dict[str, List[str]] = {}

    for f in figs:
        info = f.get("info") or {}
        name = f["figure"]
        fonts = info.get("fonts") or []
        bad_fonts = [x for x in fonts if canonical_font and x != canonical_font]
        if bad_fonts or (info.get("text_count", 0) > 0 and canonical_font and canonical_font not in fonts):
            font_off[name] = fonts
        raw_f = _raw_font_families(Path(f["path"]))
        bad_raw_f = [x for x in raw_f if canonical_font and x != canonical_font]
        if bad_raw_f:
            raw_font_off[name] = bad_raw_f
        # font sizes on <text> elements.
        text_sizes = sorted({round(float(td.get("font_size", 0)), 2) for td in info.get("text_details") or []})
        bad_sizes = [s for s in text_sizes if all(abs(s - c) > 0.06 for c in canonical_sizes)]
        if bad_sizes:
            size_off[name] = bad_sizes
        # palette colors.
        colors = list(info.get("fills") or []) + list(info.get("strokes") or [])
        bad_colors = [c for c in colors if c.startswith("#") and c.upper() not in allowed_set]
        if bad_colors:
            color_off[name] = sorted(set(bad_colors))
        raw_colors = _raw_hex_colors(Path(f["path"]))
        bad_raw_colors = [c for c in raw_colors if c.upper() not in allowed_set]
        if bad_raw_colors:
            raw_color_off[name] = bad_raw_colors
        # stroke widths.
        sws = info.get("stroke_widths") or []
        bad_sw = [s for s in sws if s != canonical_sw]
        if bad_sw:
            sw_off[name] = sws
        # markers.
        markers = info.get("markers") or []
        bad_m = [m for m in markers if "unified_arrow" not in m]
        if bad_m:
            marker_off[name] = bad_m
        # background.
        bg = info.get("background")
        if bg and bg.upper() != pal["background"].upper():
            bg_bad[name] = bg
        # text fill colours.
        tf_off = []
        for td in info.get("text_details") or []:
            c = normalize_color(td.get("fill"))
            if c and c.upper() not in (pal["text"].upper(), pal["accent"].upper()):
                tf_off.append(c)
        if tf_off:
            text_fill_off[name] = sorted(set(tf_off))

    if not figs:
        pass
    elif font_off or raw_font_off:
        cl.add("font_family_consistency", "Cross-figure font family consistency", "fail", {"figure_fonts": font_off, "raw_font_families": raw_font_off}, message=f"Off-canonical fonts: {font_off or raw_font_off}")
    else:
        cl.add("font_family_consistency", "Cross-figure font family consistency", "pass", f"all figures use '{canonical_font}'")
    if size_off:
        cl.add("font_size_hierarchy", "Typography hierarchy consistency", "fail", {"off_canonical": size_off, "allowed": sorted(canonical_sizes)}, message=f"Off-canonical font sizes: {size_off}")
    else:
        cl.add("font_size_hierarchy", "Typography hierarchy consistency", "pass", f"text sizes within canonical set {sorted(canonical_sizes)}")
    if color_off or raw_color_off:
        cl.add("palette_compliance", "Palette compliance", "fail", {"off_palette_attrs": color_off, "off_palette_raw_hex": raw_color_off}, message=f"Off-palette colours: {color_off or raw_color_off}")
    else:
        cl.add("palette_compliance", "Palette compliance", "pass", f"all colours within canonical palette ({len(pal)} roles)")
    if sw_off:
        cl.add("stroke_width_consistency", "Cross-figure stroke width consistency", "fail", {"off_canonical": sw_off, "canonical": canonical_sw}, message=f"Off-canonical stroke widths: {sw_off}")
    else:
        cl.add("stroke_width_consistency", "Cross-figure stroke width consistency", "pass", f"all stroked elements use width {canonical_sw}")
    if marker_off:
        cl.add("marker_consistency", "Arrow marker consistency", "fail", marker_off, message=f"Non-unified arrow markers: {marker_off}")
    else:
        cl.add("marker_consistency", "Arrow marker consistency", "pass", "all referenced markers use url(#unified_arrow)")
    if bg_bad:
        cl.add("background_consistency", "Background colour consistency", "fail", bg_bad, message=f"Background mismatch: {bg_bad}")
    else:
        cl.add("background_consistency", "Background colour consistency", "pass", f"background = {pal['background']}")
    if text_fill_off:
        cl.add("text_color_contrast", "Text colour / contrast consistency", "warn", text_fill_off, message=f"Unexpected text fill colours: {text_fill_off}")
    else:
        cl.add("text_color_contrast", "Text colour / contrast consistency", "pass", f"text fill within {{{pal['text']}, {pal['accent']}}}")

    # --- 4. Content & layout preservation -----------------------------------
    preserve_errors: List[str] = []
    preserve_warnings: List[str] = []
    preserve_details: List[Dict[str, Any]] = []
    for f in figs:
        inp = f.get("input_info")
        info = f.get("info") or {}
        if not inp:
            continue
        name = f["figure"]
        det: Dict[str, Any] = {"figure": name}
        if inp.get("orientation") and info.get("orientation") != inp.get("orientation"):
            preserve_errors.append(f"{name}: orientation changed {inp.get('orientation')} -> {info.get('orientation')}")
        if inp.get("viewBox") and info.get("viewBox"):
            iv, ov = inp["viewBox"], info["viewBox"]
            if any(abs(float(a) - float(b)) > 0.5 for a, b in zip(iv, ov)):
                preserve_errors.append(f"{name}: viewBox changed {iv} -> {ov}")
        in_stage_count = int(inp.get("stage_or_node_count") or 0)
        out_stage_count = int(info.get("stage_or_node_count") or 0)
        det["stages"] = [in_stage_count, out_stage_count]
        if out_stage_count < in_stage_count:
            preserve_errors.append(f"{name}: stage/node count dropped {in_stage_count} -> {out_stage_count}")
        in_stage_ids = list(inp.get("stage_ids") or [])
        out_stage_ids = list(info.get("stage_ids") or [])
        missing_ids = [sid for sid in in_stage_ids if sid not in out_stage_ids]
        if missing_ids:
            preserve_warnings.append(f"{name}: input stage ids not found in output stage ids: {missing_ids}")
        # Terms-aware text preservation.
        expected_texts = [normalize_text_key(apply_terms_to_text(t, term_rules)) for t in (inp.get("texts") or [])]
        out_texts = [normalize_text_key(t) for t in (info.get("texts") or [])]
        exp_set, out_set = set(expected_texts), set(out_texts)
        missing_texts = sorted(exp_set - out_set)
        extra_texts = sorted(out_set - exp_set)
        det["texts"] = {"expected": len(exp_set), "output": len(out_set), "missing": missing_texts, "extra": extra_texts}
        if missing_texts:
            preserve_errors.append(f"{name}: scientific text lost/altered: {missing_texts}")
        if extra_texts:
            preserve_warnings.append(f"{name}: unexpected extra text: {extra_texts}")
        # Raster image preservation.
        in_imgs = _count_image_tags(Path(inp["path"])) if inp.get("path") and Path(inp["path"]).exists() else 0
        out_imgs = _count_image_tags(Path(f["path"]))
        det["images"] = [in_imgs, out_imgs]
        if out_imgs < in_imgs:
            preserve_errors.append(f"{name}: raster <image> elements dropped {in_imgs} -> {out_imgs}")
        preserve_details.append(det)
    if preserve_errors:
        cl.add("content_preservation", "Scientific content, layout & image preservation", "fail", {"errors": preserve_errors, "details": preserve_details}, message="; ".join(preserve_errors))
    elif preserve_warnings:
        cl.add("content_preservation", "Scientific content, layout & image preservation", "warn", {"warnings": preserve_warnings, "details": preserve_details}, message="; ".join(preserve_warnings))
    else:
        cl.add("content_preservation", "Scientific content, layout & image preservation", "pass", f"{len(preserve_details)} input figures: orientation, viewBox, stage count, terms-aware text and images preserved")

    # --- 5. Asset reuse checks ----------------------------------------------
    asset_errors: List[str] = []
    asset_warnings: List[str] = []
    asset_metrics: Dict[str, Any] = {"placements": [], "expected": {}, "actual": {}}
    mapping = None
    for mp in plan.get("asset_mappings", []):
        d = load_json_if_exists(Path(mp))
        if isinstance(d, dict) and d.get("schema_version"):
            mapping = d
            break
    if mapping is None:
        mapping = load_json_if_exists(output_dir / "asset_stage_mapping.json")
    actual_counts: Dict[Tuple[str, str, str], int] = {}
    geom_by_fig: Dict[str, Dict[str, Any]] = {}
    for f in figs:
        p = Path(f["path"])
        if not p.exists():
            continue
        geom = _stage_asset_geometry(p)
        geom_by_fig[f["figure"]] = geom
        if geom.get("error"):
            asset_warnings.append(f"{f['figure']}: geometry parse issue {geom['error']}")
            continue
        for pl in geom.get("placements") or []:
            key = (f["figure"], pl.get("stage_id") or pl.get("stage") or "", pl["asset"])
            actual_counts[key] = actual_counts.get(key, 0) + 1
            entry = {k: v for k, v in pl.items() if k != "bbox"}
            entry["figure"] = f["figure"]
            entry["bbox"] = [round(v, 2) for v in pl["bbox"]] if pl.get("bbox") else None
            asset_metrics["placements"].append(entry)
            # Placement inside stage box & non-overlapping with text.
            if pl.get("bbox") and pl.get("stage"):
                stage = next((s for s in geom["stages"] if s["name"] == pl["stage"]), None)
                if stage and stage.get("bbox"):
                    sb = stage["bbox"]
                    ab = pl["bbox"]
                    if not (ab[0] >= sb[0] - 2 and ab[1] >= sb[1] - 2 and ab[0] + ab[2] <= sb[0] + sb[2] + 2 and ab[1] + ab[3] <= sb[1] + sb[3] + 2):
                        asset_errors.append(f"{f['figure']}/{pl['stage']}: asset '{pl['asset']}' bbox {tuple(round(v,1) for v in ab)} exceeds stage box {tuple(round(v,1) for v in sb)}")
                    for tb in geom["stage_text_boxes"].get(pl["stage"], []):
                        ov = bbox_overlap(ab, tb, pad=1.0)
                        if ov > 0.5:
                            asset_errors.append(f"{f['figure']}/{pl['stage']}: asset '{pl['asset']}' overlaps text bbox (area {ov:.1f})")
                            break
                # Asset must be inside the designated stage group.
                if not pl.get("stage"):
                    asset_errors.append(f"{f['figure']}: asset '{pl['asset']}' is not contained in a stage group")
            # Symbol / data URI integrity.
            if pl["tag"] == "use":
                sym = pl.get("symbol", "")
                root, _, _ = parse_svg_tree(p)
                ids = {e.attrib.get("id") for e in iter_elements(root) if e.attrib.get("id")} if root is not None else set()
                if not sym or sym not in ids:
                    asset_errors.append(f"{f['figure']}: asset <use> symbol '{sym}' missing from <defs>")
            elif pl["tag"] == "image":
                root, _, _ = parse_svg_tree(p)
                found_img = False
                if root is not None:
                    for e in iter_elements(root):
                        if str(e.tag).split("}")[-1].lower() == "image" and e.attrib.get("data-reused-asset") == pl["asset"]:
                            href = e.attrib.get("href") or e.attrib.get("{http://www.w3.org/1999/xlink}href", "")
                            found_img = href.startswith("data:image/")
                            if not found_img:
                                asset_warnings.append(f"{f['figure']}: raster asset '{pl['asset']}' is not self-contained (href not a data URI)")
                            break
                if not found_img:
                    asset_errors.append(f"{f['figure']}: raster asset '{pl['asset']}' image element not found/embedded")

    # Expected counts from assets_map.
    expected_counts: Dict[Tuple[str, str, str], int] = {}
    missing_asset_names: set = set()
    for u in (mapping.get("unresolved") if isinstance(mapping, dict) else None) or []:
        if isinstance(u, dict):
            for m in u.get("missing_assets") or []:
                missing_asset_names.add(Path(str(m)).name.lower())
    series_ids = {f.get("name"): list(f.get("stage_ids") or []) for f in inspection.get("series_figures") or []}
    bindings = collect_asset_bindings(assets_map) if assets_map is not None else []
    if bindings:
        def norm(x: str) -> str:
            return re.sub(r"[^a-z0-9]+", " ", (x or "").lower()).strip()

        for entry in bindings:
            stage_w = entry.get("stage", "")
            for fig_name, sids in series_ids.items():
                fig_e = entry.get("figure")
                if fig_e is not None and norm(fig_e) not in (norm(fig_name), norm(Path(fig_name).stem), "*"):
                    continue
                matched = []
                for sid in sids:
                    if norm(sid) == norm(stage_w) or (set(norm(stage_w).split()) - {"stage", "step", "node"} and set(norm(stage_w).split()) - {"stage", "step", "node"} <= set(norm(sid).split())):
                        matched.append(sid)
                if not matched:
                    continue
                for asset in entry.get("assets") or []:
                    aname = Path(str(asset)).name
                    if aname.lower() in missing_asset_names:
                        # Asset file does not exist in the input: honest warning, not a placement error.
                        continue
                    for sid in matched:
                        key = (fig_name, sid, aname)
                        expected_counts[key] = expected_counts.get(key, 0) + max(1, int(entry.get("count", 1)))
    if missing_asset_names:
        asset_warnings.append(f"assets_map references missing asset file(s): {sorted(missing_asset_names)} (recorded in asset_stage_mapping.unresolved; not placed)")
    # Plus prior mapping expectations (multi-turn prior figures).
    if isinstance(mapping, dict):
        for aname, ainfo in (mapping.get("assets") or {}).items():
            if not isinstance(ainfo, dict):
                continue
            afile = Path(str(ainfo.get("file") or aname)).name
            for use in ainfo.get("used_in") or []:
                if not isinstance(use, dict) or not use.get("figure"):
                    continue
                # Prior figures are not in series_ids: require at least the mapped count.
                if use["figure"] not in series_ids:
                    cnt = int(use.get("count", 1) or 1)
                    key = (str(use["figure"]), str(use.get("stage", "")), afile)
                    expected_counts[key] = max(expected_counts.get(key, 0), cnt)
    unresolved = mapping.get("unresolved") if isinstance(mapping, dict) else None
    if unresolved:
        asset_warnings.append(f"{len(unresolved)} unresolved asset binding(s): {unresolved[:3]}")
    missing_assets: List[str] = []
    for key, exp in expected_counts.items():
        act = actual_counts.get(key, 0)
        if act < exp:
            missing_assets.append(f"{key[0]}/{key[1]} :: {key[2]} expected {exp}, placed {act}")
    if missing_assets:
        asset_errors.append("Missing asset placements: " + "; ".join(missing_assets))
    if assets_map is not None and not actual_counts and not missing_asset_names:
        asset_errors.append("assets_map.json was provided, but zero assets were placed in unified figures")
    # Mapping file references assets not placed at all.
    if isinstance(mapping, dict):
        for aname, ainfo in (mapping.get("assets") or {}).items():
            if isinstance(ainfo, dict):
                afile = Path(str(ainfo.get("file") or aname)).name
                if not any(k[2] == afile for k in actual_counts):
                    asset_warnings.append(f"mapping lists asset '{afile}' but it was not found in any output figure")
    asset_metrics["expected"] = {f"{k[0]}|{k[1]}|{k[2]}": v for k, v in expected_counts.items()}
    asset_metrics["actual"] = {f"{k[0]}|{k[1]}|{k[2]}": v for k, v in actual_counts.items()}
    asset_metrics["unresolved"] = unresolved or []
    if asset_errors:
        cl.add("asset_usage", "Asset reuse & placement", "fail", {"errors": asset_errors, "metrics": asset_metrics}, message="; ".join(asset_errors))
    elif asset_warnings:
        cl.add("asset_usage", "Asset reuse & placement", "warn", {"warnings": asset_warnings, "metrics": asset_metrics}, message="; ".join(asset_warnings))
    else:
        cl.add("asset_usage", "Asset reuse & placement", "pass", f"{sum(actual_counts.values())} asset placement(s), all resolved to symbol/data-URI, collision-free, inside designated stage groups")

    # --- 6. Reusable configuration checks -----------------------------------
    cfg_errors: List[str] = []
    cfg_warnings: List[str] = []
    style_path = next((p for p in plan.get("style_configs", []) if Path(p).exists()), None)
    style_data = load_json_if_exists(Path(style_path)) if style_path else None
    if not isinstance(style_data, dict):
        cfg_errors.append("reusable_style_config.json missing or invalid")
    else:
        for k in ("font_family", "palette", "stroke_width", "title_font_size", "label_font_size"):
            if k not in style_data:
                cfg_errors.append(f"style config missing key '{k}'")
        pdata = style_data.get("palette") if isinstance(style_data.get("palette"), dict) else {}
        for slot in ("primary", "secondary", "accent", "fill_light", "background", "text", "stroke"):
            if not normalize_color(pdata.get(slot)):
                cfg_errors.append(f"style config palette.{slot} invalid/missing")
        if not style_data.get("_meta"):
            cfg_warnings.append("style config has no _meta metadata block")
        if style_data.get("font_family") != canonical_font:
            cfg_errors.append("style config font_family differs from harmonisation font")
    map_path = next((p for p in plan.get("asset_mappings", []) if Path(p).exists()), None)
    map_data = load_json_if_exists(Path(map_path)) if map_path else None
    if not isinstance(map_data, dict):
        cfg_errors.append("asset_stage_mapping.json missing or invalid")
    else:
        for k in ("schema_version", "assets", "figure_bindings"):
            if k not in map_data:
                cfg_warnings.append(f"asset mapping missing key '{k}'")
    if cfg_errors:
        cl.add("reusable_configs", "Reusable style & asset configs", "fail", cfg_errors, message="; ".join(cfg_errors))
    elif cfg_warnings:
        cl.add("reusable_configs", "Reusable style & asset configs", "warn", cfg_warnings, message="; ".join(cfg_warnings))
    else:
        cl.add("reusable_configs", "Reusable style & asset configs", "pass", "style config + asset-stage mapping present, canonical and reusable")

    # --- 7. PNG preview checks + visual metrics -----------------------------
    png_errors: List[str] = []
    png_warnings: List[str] = []
    visual_metrics: Dict[str, Any] = {"figures": {}, "cross_figure": {}, "asset_crops": []}
    pngs_checked = 0
    for f in figs:
        png = f.get("png_path")
        if png is None:
            png = _figure_png_from_result(result, f["figure"], output_dir)
        if png is None:
            png = Path(f["path"]).with_suffix(".png")
        if not png.exists():
            if require_png:
                png_errors.append(f"{f['figure']}: PNG preview missing ({png})")
            else:
                png_warnings.append(f"{f['figure']}: no PNG preview rendered")
            continue
        pngs_checked += 1
        m = _png_metrics(png, pal, allowed)
        info = f.get("info") or {}
        vb = info.get("viewBox")
        if not m.get("png_signature"):
            png_errors.append(f"{f['figure']}: {png.name} is not a valid PNG")
            continue
        m["figure"] = f["figure"]
        if m.get("pil_available"):
            if m.get("width", 0) < 200 or m.get("height", 0) < 60:
                png_errors.append(f"{f['figure']}: PNG too small ({m.get('width')}x{m.get('height')})")
            if m.get("non_bg_fraction", 0) < 0.002 or m.get("distinct_colors", 0) < 3:
                png_errors.append(f"{f['figure']}: PNG preview appears blank (non_bg={m.get('non_bg_fraction')}, colors={m.get('distinct_colors')})")
            if vb and vb[2] and vb[3]:
                exp_ar = vb[2] / vb[3]
                act_ar = m["width"] / m["height"] if m.get("height") else 0
                m["aspect_ratio_expected"] = round(exp_ar, 4)
                m["aspect_ratio_actual"] = round(act_ar, 4)
                if abs(act_ar - exp_ar) / exp_ar > 0.04:
                    png_errors.append(f"{f['figure']}: PNG aspect ratio {act_ar:.3f} != viewBox ratio {exp_ar:.3f}")
                m["scale_px_per_unit"] = round(m["width"] / vb[2], 3)
            if m.get("palette_match_ratio", 1.0) < 0.55:
                png_warnings.append(f"{f['figure']}: low visual palette match {m.get('palette_match_ratio')}")
        visual_metrics["figures"][f["figure"]] = m

        # Asset crop visual check (icons rendered inside stage boxes).
        geom = geom_by_fig.get(f["figure"]) or {}
        if vb and geom.get("placements") and m.get("pil_available"):
            for pl in geom["placements"]:
                if not pl.get("bbox"):
                    continue
                cm = _asset_crop_metrics(png, pl["bbox"], vb, pal)
                if cm.get("checked"):
                    cm.update({"figure": f["figure"], "asset": pl["asset"], "stage": pl.get("stage", ""), "kind": pl.get("kind", "svg")})
                    visual_metrics["asset_crops"].append(cm)
                    if cm.get("is_blank"):
                        asset_errors.append(f"{f['figure']}/{pl.get('stage')}: rendered asset crop for '{pl['asset']}' appears blank")
                    elif pl.get("kind") != "raster" and not cm.get("has_icon_colors"):
                        png_warnings.append(f"{f['figure']}/{pl.get('stage')}: asset '{pl['asset']}' crop lacks expected palette icon colours")

    # Cross-figure visual consistency.
    measures = [m for m in visual_metrics["figures"].values() if m.get("pil_available") and "non_bg_fraction" in m]
    if len(measures) >= 2:
        pm = [m.get("palette_match_ratio", 0) for m in measures]
        ink = [m.get("ink_fraction", 0) for m in measures]
        scales = [m.get("scale_px_per_unit", 0) for m in measures if m.get("scale_px_per_unit")]
        mean_ink = sum(ink) / len(ink)
        std_ink = math.sqrt(sum((x - mean_ink) ** 2 for x in ink) / len(ink))
        cvs = (std_ink / mean_ink) if mean_ink > 0 else 0.0
        scale_ratio = (max(scales) / min(scales)) if scales and min(scales) > 0 else 1.0
        visual_metrics["cross_figure"] = {
            "palette_match_min": round(min(pm), 4),
            "palette_match_mean": round(sum(pm) / len(pm), 4),
            "ink_density_cv": round(cvs, 4),
            "render_scale_ratio": round(scale_ratio, 4),
            "figures_measured": len(measures),
        }
        if min(pm) < 0.55:
            cl.add("visual_palette", "Visual palette consistency (PNG pixels)", "warn", {"min_palette_match": min(pm), "per_figure": {k: v.get("palette_match_ratio") for k, v in visual_metrics["figures"].items()}})
        else:
            cl.add("visual_palette", "Visual palette consistency (PNG pixels)", "pass", {"min_palette_match": min(pm), "mean": round(sum(pm) / len(pm), 4)})
        if cvs > 0.65:
            cl.add("visual_density", "Visual ink-density consistency", "warn", {"ink_density_cv": cvs, "per_figure_ink": {k: v.get("ink_fraction") for k, v in visual_metrics["figures"].items()}})
        else:
            cl.add("visual_density", "Visual ink-density consistency", "pass", {"ink_density_cv": cvs})
        if scale_ratio > 1.6:
            cl.add("visual_scale", "PNG render scale consistency", "warn", {"render_scale_ratio": scale_ratio})
        else:
            cl.add("visual_scale", "PNG render scale consistency", "pass", {"render_scale_ratio": scale_ratio, "px_per_unit": scales})
    elif len(measures) == 1:
        m = measures[0]
        cl.add("visual_palette", "Visual palette consistency (PNG pixels)", "pass" if m.get("palette_match_ratio", 0) >= 0.55 else "warn", {"palette_match": m.get("palette_match_ratio")})

    if png_errors:
        cl.add("png_previews", "Real PNG previews generated", "fail", png_errors, message="; ".join(png_errors))
    elif pngs_checked == 0:
        cl.add("png_previews", "Real PNG previews generated", "warn" if not require_png else "fail", "no PNG previews found")
    elif png_warnings:
        cl.add("png_previews", "Real PNG previews generated", "warn", {"checked": pngs_checked, "warnings": png_warnings})
    else:
        cl.add("png_previews", "Real PNG previews generated", "pass", f"{pngs_checked} real PNG previews: valid signature, non-blank, aspect-ratio matched")

    # --- 8. Optional generated-image branch checks --------------------------
    gen_dirs = [Path("/app/work/gen"), output_dir / "gen", (output_dir.parent / "work" / "gen")]
    if work_dir:
        gen_dirs.insert(0, Path(work_dir) / "gen")
    gen_files: List[Path] = []
    for gd in gen_dirs:
        if gd.exists() and gd.is_dir():
            gen_files.extend(sorted(gd.glob("*.png")))
    if gen_files:
        gen_metrics = []
        for gp in gen_files:
            m = _png_metrics(gp, pal, allowed)
            m["file"] = gp.name
            gen_metrics.append(m)
        blank_gen = [g["file"] for g in gen_metrics if g.get("pil_available") and g.get("non_bg_fraction", 0) < 0.002]
        low_pal = [g["file"] for g in gen_metrics if g.get("palette_match_ratio", 1.0) < 0.45]
        visual_metrics["generated_images"] = gen_metrics
        # Supplementary model outputs never block the deterministic deliverable:
        # blank/low-palette generated candidates are reported as warnings only.
        if blank_gen:
            cl.add("generated_images", "Image-generation outputs (supplementary, non-blocking)", "warn", {"blank_candidates_ignored": blank_gen, "files": [g["file"] for g in gen_metrics], "note": "supplementary image-generation outputs are not used as primary deliverables when blank"})
        elif low_pal:
            cl.add("generated_images", "Image-generation outputs (supplementary, non-blocking)", "warn", {"low_palette_match": low_pal, "files": [g["file"] for g in gen_metrics]})
        else:
            cl.add("generated_images", "Image-generation outputs (supplementary, non-blocking)", "pass", {"files": [g["file"] for g in gen_metrics], "count": len(gen_metrics)})

    # --- 9. QA report presence (when validating) ----------------------------
    qa_report = None
    for qp in plan.get("qa_reports", []):
        d = load_json_if_exists(Path(qp))
        if isinstance(d, dict) and d.get("checks"):
            qa_report = d
            break

    passed = len(cl.errors) == 0
    return {
        "passed": passed,
        "errors": cl.errors,
        "warnings": cl.warnings,
        "checks": cl.checks,
        "figures": [
            {
                "figure": f["figure"],
                "path": str(f["path"]),
                "png_path": str(f["png_path"]) if f.get("png_path") else "",
                "source": f.get("source", "input"),
                "fonts": (f.get("info") or {}).get("fonts", []),
                "colors": (f.get("info") or {}).get("colors", []),
                "stroke_widths": (f.get("info") or {}).get("stroke_widths", []),
                "stage_count": (f.get("info") or {}).get("stage_or_node_count"),
                "text_count": (f.get("info") or {}).get("text_count"),
                "orientation": (f.get("info") or {}).get("orientation"),
            }
            for f in figs
        ],
        "visual_metrics": visual_metrics,
        "asset_metrics": asset_metrics,
        "qa_report": qa_report,
    }


def score_checks(checks: Sequence[Dict[str, Any]]) -> int:
    score = 100
    for c in checks:
        st = c.get("status")
        if st == "fail":
            score -= 12
        elif st == "warn":
            score -= 3
    return max(0, min(100, score))
