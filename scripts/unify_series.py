#!/usr/bin/env python3
"""Step 2 — unify a series of scientific SVG figures and embed reusable assets.

Handles:
  * style harmonisation across presentation attributes, inline `style="..."` and
    `<style>` CSS stylesheets (CSS is inlined onto elements then removed);
  * palette mapping with contrast protection for text on light/dark backgrounds;
  * typography hierarchy (title / label / small, preserving sub/superscript sizes);
  * stroke width, corner radius and arrow marker unification;
  * standalone SVG/raster asset reuse via deduplicated `<symbol>`+`<use>` (SVG) or
    self-contained `<image>` data URIs (raster), placed collision-free inside the
    designated stage boxes;
  * boundary-safe terminology normalisation from terms.csv;
  * reusable style config + asset-stage mapping with incremental reuse and
    multi-turn merge of previously unified figures;
  * real PNG previews for every figure via multi-backend rendering;
  * output_contract-compliant result.json (finalised further by QA/validate).

Usage:
  python3 unify_series.py --case-json /input/case.json --input-root /input \
      --output-dir /app/output --work-dir /app/work \
      [--reuse-config PATH] [--reuse-mapping PATH] [--render-png|--no-render-png]
"""

import sys

sys.dont_write_bytecode = True

import argparse
import base64
import copy
import json
import math
import os
import re
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

import svg_raster  # noqa: E402
from contract_engine import (  # noqa: E402
    build_manifest,
    build_output_plan,
    build_report_md,
    fill_result_contract,
    normalize_contract,
    validate_result_contract,
)
from inspect_series import build_result_context, run_inspection  # noqa: E402
from series_common import (  # noqa: E402
    DEFAULT_PALETTE,
    DEFAULT_STYLE,
    KNOWN_IMAGE_EXTS,
    SVG_NS,
    XLINK_NS,
    SvgStyleContext,
    _find_stage_elements,
    _path_points,
    _term_pattern,
    allowed_palette_colors,
    apply_terms_to_text,
    bbox_overlap,
    color_distance,
    color_hsv,
    color_luminance,
    discover_inputs,
    element_bbox,
    ensure_stdout_utf8,
    estimate_text_bbox,
    extract_term_rules,
    hex_to_rgb,
    is_generated_dir,
    iter_elements,
    load_json_if_exists,
    load_terms_csv,
    normalize_color,
    normalize_style_spec,
    normalize_text_key,
    parse_color,
    parse_float,
    parse_points,
    parse_svg_tree,
    parse_transform,
    parse_viewbox,
    probe_environment,
    read_text_safe,
    sanitize_for_json,
    style_palette,
    utc_now_iso,
    write_json,
)

ET.register_namespace("", SVG_NS)
ET.register_namespace("xlink", XLINK_NS)

GENERIC_TOKENS = {"stage", "step", "node", "asset", "icon", "object", "obj", "svg", "file", "series", "figure", "panel"}
TITLE_TOKENS = ("title", "heading", "header", "headline", "fig_title", "chart_title")
SMALL_TOKENS = ("small", "caption", "note", "footnote", "legend", "axis", "tick", "annotation", "unit", "sub")
ACCENT_TOKENS = ("accent", "highlight", "warn", "alert", "emphasis", "hot", "key", "star", "liquid", "beam", "laser", "signal", "active")
SECONDARY_TOKENS = ("secondary", "alt", "aux", "support")
PRIMARY_TOKENS = ("primary", "main", "body", "base", "core", "housing", "case")
BACKGROUND_TOKENS = ("bg", "background", "backdrop", "canvas", "paper")
DIAL_TOKENS = ("dial", "screen", "window", "lens", "display", "gauge", "well", "glass", "panel", "label")
CAP_TOKENS = ("cap", "lid", "cover", "side", "handle", "rack", "secondary")


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------


def tokenize(text: str) -> List[str]:
    """Tokenise Latin/digit runs and contiguous CJK runs (CJK is kept as whole runs)."""
    return [t for t in re.findall(r"[a-z0-9]+|[\u3400-\u4dbf\u4e00-\u9fff]+", (text or "").lower()) if t]


def has_token(tokens: Sequence[str], key_tokens: Sequence[str]) -> bool:
    ts = set(tokens)
    return any(k in ts for k in key_tokens)


def has_substring(text: str, words: Sequence[str]) -> bool:
    low = (text or "").lower()
    return any(w in low for w in words)


def image_dimensions(path: Path) -> Optional[Tuple[int, int]]:
    try:
        data = path.read_bytes()[:65536]
    except OSError:
        return None
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        w = int.from_bytes(data[16:20], "big")
        h = int.from_bytes(data[20:24], "big")
        return (w, h) if w > 0 and h > 0 else None
    if data[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                h = int.from_bytes(data[i + 5 : i + 7], "big")
                w = int.from_bytes(data[i + 7 : i + 9], "big")
                return (w, h) if w > 0 and h > 0 else None
            seg = int.from_bytes(data[i + 2 : i + 4], "big")
            i += 2 + seg
    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        w = int.from_bytes(data[6:8], "little")
        h = int.from_bytes(data[8:10], "little")
        return (w, h) if w > 0 and h > 0 else None
    try:
        from PIL import Image

        with Image.open(path) as im:
            return im.size
    except Exception:
        return None


def mime_for(path: Path) -> str:
    ext = path.suffix.lower()
    return {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp"}.get(ext, "application/octet-stream")


def data_uri_for_file(path: Path) -> Optional[str]:
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    return f"data:{mime_for(path)};base64,{base64.b64encode(raw).decode('ascii')}"


def inline_style_map(elem: ET.Element) -> Dict[str, str]:
    """Return only the element's actual inline `style="..."` declarations."""
    sm: Dict[str, str] = {}
    raw = elem.attrib.get("style")
    if raw:
        for part in raw.split(";"):
            if ":" in part:
                k, v = part.split(":", 1)
                k = k.strip().lower()
                if k:
                    sm[k] = v.strip()
    return sm


def set_prop(elem: ET.Element, style_map: Dict[str, str], prop: str, value: str) -> None:
    """Set a presentation property; keep attributes and inline style consistent.

    If the property already lives in the inline style map, update it there AND
    mirror it into the presentation attribute so attribute-based readers never
    observe a stale value. Otherwise write the presentation attribute directly.
    """
    elem.attrib[prop] = value
    if prop in style_map:
        style_map[prop] = value


def remove_prop(elem: ET.Element, style_map: Dict[str, str], prop: str) -> None:
    elem.attrib.pop(prop, None)
    style_map.pop(prop, None)


def finalize_inline_style(elem: ET.Element, style_map: Dict[str, str]) -> None:
    if style_map:
        elem.attrib["style"] = "; ".join(f"{k}: {v}" for k, v in style_map.items())
    elif "style" in elem.attrib:
        elem.attrib.pop("style", None)


# ---------------------------------------------------------------------------
# Colour mapping
# ---------------------------------------------------------------------------


class PaletteMapper:
    def __init__(self, style_cfg: Dict[str, Any]):
        self.style = style_cfg
        self.pal = style_palette(style_cfg)
        self.allowed = set(allowed_palette_colors(style_cfg))
        self.text = self.pal["text"]
        self.bg = self.pal["background"]

    def _slot_of(self, color: str) -> Optional[str]:
        for slot in ("primary", "secondary", "accent", "neutral", "fill_light", "background", "text", "stroke"):
            if self.pal.get(slot) == color:
                return slot
        return None

    def _nearest_slot(self, color: str, slots: Sequence[str]) -> str:
        best_slot, best_d = slots[0], 1e9
        for slot in slots:
            d = color_distance(color, self.pal[slot])
            if d < best_d:
                best_slot, best_d = slot, d
        return best_slot

    def _is_neutral_light(self, color: str) -> bool:
        h, s, v = color_hsv(color)
        return v > 0.78 and s < 0.38

    def _is_dark(self, color: str) -> bool:
        return color_luminance(color) < 0.32

    def _is_saturated(self, color: str) -> bool:
        h, s, v = color_hsv(color)
        return s >= 0.3 and 0.12 < v < 0.98

    def _hue_slot(self, color: str) -> str:
        """Map a saturated colour to the closest palette accent slot."""
        # Prefer colour distance, then hue proximity.
        slots = ["primary", "secondary", "accent"]
        exact = self._slot_of(color)
        if exact in slots:
            return exact
        best, best_d = "primary", 1e9
        h, s, v = color_hsv(color)
        for slot in slots:
            ph, ps, pv = color_hsv(self.pal[slot])
            d = color_distance(color, self.pal[slot])
            hd = min(abs(h - ph), 360 - abs(h - ph)) / 180.0 * 120.0
            score = d * 0.65 + hd
            if score < best_d:
                best, best_d = slot, score
        return best

    def figure_fill(
        self,
        orig: Optional[str],
        role_text: str,
        *,
        is_background: bool = False,
        is_stage_box: bool = False,
        in_stage: bool = False,
        has_area: bool = True,
    ) -> str:
        if is_background:
            return self.bg
        if is_stage_box:
            return self.pal["fill_light"]
        c = parse_color(orig)
        if c is not None and c["kind"] == "none":
            return "none"
        if c is not None and c["kind"] == "url":
            return c["raw"]
        hexc = c["hex"] if c is not None and c["kind"] == "hex" else None
        exact_slot = self._slot_of(hexc) if hexc else None
        tokens = tokenize(role_text)
        if has_substring(role_text, ACCENT_TOKENS):
            return self.pal["accent"]
        if has_substring(role_text, SECONDARY_TOKENS):
            return self.pal["secondary"] if (hexc is None or not self._is_neutral_light(hexc)) else self.pal["fill_light"]
        if has_substring(role_text, PRIMARY_TOKENS):
            if hexc is not None and self._is_neutral_light(hexc):
                return self.pal["fill_light"]
            return self.pal["primary"]
        # Already harmonised colours stay as-is (idempotency).
        if exact_slot in ("primary", "secondary", "accent", "neutral", "fill_light", "background"):
            return self.pal[exact_slot]
        if hexc is None:
            return self.pal["fill_light"] if (in_stage or has_area) else self.pal["fill_light"]
        if self._is_dark(hexc):
            if exact_slot == "text":
                return self.pal["neutral"]
            return self.pal["neutral"]
        if self._is_neutral_light(hexc):
            return self.pal["fill_light"]
        if self._is_saturated(hexc):
            return self.pal[self._hue_slot(hexc)]
        return self.pal["fill_light"]

    def figure_stroke(self, orig: Optional[str], role_text: str, *, kind: str = "shape", is_stage_box: bool = False, in_asset: bool = False) -> str:
        c = parse_color(orig)
        if c is None:
            return "none"
        if c["kind"] in ("none", "url"):
            return c.get("raw") or "none"
        hexc = c["hex"] if c["kind"] == "hex" else None
        if hexc is None:
            return c["raw"]
        exact_slot = self._slot_of(hexc)
        if exact_slot in ("primary", "secondary", "accent", "neutral", "text", "stroke"):
            # Respect a harmonised palette colour, but keep connector semantics.
            if kind == "connector" and exact_slot in ("primary", "accent"):
                return self.pal["stroke"]
            return self.pal[exact_slot]
        if has_substring(role_text, ACCENT_TOKENS) or has_substring(role_text, ("beam", "laser", "highlight")):
            return self.pal["accent"]
        if has_substring(role_text, SECONDARY_TOKENS):
            return self.pal["secondary"]
        if kind == "connector":
            return self.pal["stroke"]
        return self.pal["primary"]

    def figure_text_fill(self, orig: Optional[str], role_text: str) -> str:
        c = parse_color(orig)
        if c is not None and c["kind"] == "hex":
            hexc = c["hex"]
            if hexc == self.text:
                return self.text
            if hexc in (self.pal["accent"],):
                return self.pal["accent"]
            h, s, v = color_hsv(hexc)
            if s >= 0.42 and 0.25 < v < 0.95 and has_substring(role_text, ACCENT_TOKENS + ("highlight",)):
                return self.pal["accent"]
        return self.text

    def asset_fill(
        self,
        orig: Optional[str],
        role_text: str,
        color_plan: Dict[str, str],
    ) -> str:
        c = parse_color(orig)
        if c is not None and c["kind"] == "none":
            return "none"
        if c is not None and c["kind"] == "url":
            return c["raw"]
        hexc = c["hex"] if c is not None and c["kind"] == "hex" else None
        exact_slot = self._slot_of(hexc) if hexc else None
        tokens = tokenize(role_text)
        if hexc is None:
            return color_plan.get("__default__", self.pal["secondary"])
        if exact_slot in ("primary", "secondary", "accent", "background", "fill_light", "neutral", "stroke", "text"):
            if exact_slot == "text":
                return self.pal["stroke"]
            return self.pal[exact_slot]
        if has_substring(role_text, DIAL_TOKENS):
            return self.pal["background"] if self._is_neutral_light(hexc) or color_luminance(hexc) > 0.6 else self.pal["fill_light"]
        if has_substring(role_text, ACCENT_TOKENS):
            return self.pal["accent"]
        if hexc in color_plan:
            return color_plan[hexc]
        # Compute on the fly for colours not pre-planned.
        if self._is_neutral_light(hexc):
            return self.pal["background"] if color_luminance(hexc) > 0.93 else self.pal["fill_light"]
        if self._is_dark(hexc):
            return self.pal["neutral"]
        return self.pal["secondary"]

    def asset_stroke(self, orig: Optional[str], role_text: str, color_plan: Dict[str, str]) -> str:
        c = parse_color(orig)
        if c is None:
            return "none"
        if c["kind"] in ("none", "url"):
            return c.get("raw") or "none"
        hexc = c["hex"] if c["kind"] == "hex" else None
        if hexc is None:
            return c["raw"]
        exact_slot = self._slot_of(hexc)
        if exact_slot in ("primary", "secondary", "accent", "neutral", "stroke", "text"):
            return self.pal[exact_slot] if exact_slot != "text" else self.pal["stroke"]
        if has_substring(role_text, ACCENT_TOKENS):
            return self.pal["accent"]
        if has_substring(role_text, SECONDARY_TOKENS):
            return self.pal["secondary"]
        return self.pal["primary"]


# ---------------------------------------------------------------------------
# Asset artifact loading (SVG -> <symbol>, raster -> data URI)
# ---------------------------------------------------------------------------


def _inline_css_into_tree(root: ET.Element) -> None:
    ctx = SvgStyleContext(root)
    props = (
        "fill",
        "stroke",
        "stroke-width",
        "stroke-linecap",
        "stroke-linejoin",
        "stroke-dasharray",
        "fill-opacity",
        "stroke-opacity",
        "opacity",
        "font-family",
        "font-size",
        "font-weight",
        "font-style",
        "text-anchor",
        "letter-spacing",
    )
    for elem in iter_elements(root):
        tag = str(elem.tag).split("}")[-1].lower()
        if tag in ("style", "script", "metadata", "title", "desc"):
            continue
        eff = ctx.effective(elem)
        own = ctx.own_style(elem)
        for prop in props:
            if prop == "opacity":
                if prop in own:
                    elem.attrib[prop] = own[prop]
                continue
            if prop in eff:
                elem.attrib[prop] = eff[prop]
    for parent in list(iter_elements(root)):
        for child in list(parent):
            if isinstance(child.tag, str) and str(child.tag).split("}")[-1].lower() in ("style", "script"):
                parent.remove(child)


def _prefix_asset_ids(root: ET.Element, prefix: str) -> None:
    id_map: Dict[str, str] = {}
    for elem in iter_elements(root):
        eid = elem.attrib.get("id")
        if eid:
            id_map[eid] = prefix + re.sub(r"[^A-Za-z0-9_\-]", "_", eid)
    if not id_map:
        return
    for elem in iter_elements(root):
        if "id" in elem.attrib and elem.attrib["id"] in id_map:
            elem.attrib["id"] = id_map[elem.attrib["id"]]
        for attr_k, attr_v in list(elem.attrib.items()):
            if attr_k == "id":
                continue
            if "#" in attr_v:
                new_v = attr_v
                for old_id, new_id in id_map.items():
                    new_v = new_v.replace(f"#{old_id}", f"#{new_id}")
                elem.attrib[attr_k] = new_v


def _plan_asset_colors(root: ET.Element, mapper: PaletteMapper) -> Dict[str, str]:
    """Build a deterministic colour plan for an asset's fills."""
    from collections import Counter

    fill_counts: Counter = Counter()
    stroke_counts: Counter = Counter()
    role_by_color: Dict[str, List[str]] = {}
    for elem in iter_elements(root):
        tag = str(elem.tag).split("}")[-1].lower()
        if tag in ("defs", "symbol", "marker", "style"):
            continue
        role_text = " ".join([elem.attrib.get("id", ""), elem.attrib.get("class", ""), elem.attrib.get("data-role", "")]).lower()
        eff = _elem_attr(elem, "fill")
        c = parse_color(eff)
        if c and c["kind"] == "hex":
            fill_counts[c["hex"]] += 1
            role_by_color.setdefault(c["hex"], []).append(role_text)
        se = _elem_attr(elem, "stroke")
        sc = parse_color(se)
        if sc and sc["kind"] == "hex":
            stroke_counts[sc["hex"]] += 1
            role_by_color.setdefault(sc["hex"], []).append(role_text)

    plan: Dict[str, str] = {}
    used_slots: Set[str] = set()
    # 1) explicit role-based assignments first.
    for color, roles in role_by_color.items():
        joined = " ".join(roles)
        if has_substring(joined, ACCENT_TOKENS):
            plan[color] = mapper.pal["accent"]
            used_slots.add("accent")
        elif has_substring(joined, DIAL_TOKENS):
            plan[color] = mapper.pal["background"]
            used_slots.add("background")
        elif has_substring(joined, PRIMARY_TOKENS):
            plan[color] = mapper.pal["secondary"]
            used_slots.add("secondary")
        elif has_substring(joined, CAP_TOKENS):
            plan[color] = mapper.pal["primary"]
            used_slots.add("primary")
    # 2) remaining colours by frequency and tone.
    remaining = [c for c in fill_counts if c not in plan]
    remaining.sort(key=lambda c: (-fill_counts[c], c))
    sat_order = ["secondary", "primary", "accent"]
    for color in remaining:
        if mapper._is_neutral_light(color):
            plan[color] = mapper.pal["background"] if color_luminance(color) > 0.93 else mapper.pal["fill_light"]
            continue
        if mapper._is_dark(color) and color_luminance(color) < 0.16:
            plan[color] = mapper.pal["stroke"]
            continue
        if mapper._is_saturated(color):
            chosen = None
            for slot in sat_order:
                if slot not in used_slots:
                    chosen = slot
                    break
            if chosen is None:
                chosen = mapper._hue_slot(color)
            plan[color] = mapper.pal[chosen]
            used_slots.add(chosen)
        else:
            plan[color] = mapper.pal["neutral"]
    plan["__default__"] = mapper.pal["secondary"]
    return plan


def _elem_attr(elem: ET.Element, prop: str) -> Optional[str]:
    inline = elem.attrib.get("style")
    if inline:
        for part in inline.split(";"):
            if ":" in part:
                k, v = part.split(":", 1)
                if k.strip().lower() == prop:
                    return v.strip()
    return elem.attrib.get(prop)


def recolor_raster_bytes(raw: bytes, mapper: PaletteMapper) -> Tuple[bytes, Dict[str, Any]]:
    """Conservatively harmonise flat-colour raster assets to the series palette.

    Only applied when the image has <= 64 distinct colours (icon-like assets). Photos
    and complex illustrations are left untouched and reported honestly.
    """
    try:
        import io

        from PIL import Image
    except Exception:
        return raw, {"recolored": False, "reason": "PIL unavailable"}
    try:
        im = Image.open(io.BytesIO(raw))
        im.load()
        if getattr(im, "is_animated", False):
            return raw, {"recolored": False, "reason": "animated image"}
        rgba = im.convert("RGBA")
        colors = rgba.getcolors(maxcolors=128)
        if colors is None or len(colors) > 64:
            return raw, {"recolored": False, "reason": f"too many colours ({len(colors) if colors else '>128'})"}
        saturated: List[Tuple[int, Tuple[int, int, int], str]] = []
        for cnt, (r, g, b, a) in sorted(colors, key=lambda x: -x[0]):
            if a < 16:
                continue
            hx = "#%02X%02X%02X" % (r, g, b)
            h, s, v = color_hsv(hx)
            if s >= 0.25 and 0.12 < v < 0.98:
                saturated.append((cnt, (r, g, b), hx))
        if not saturated:
            return raw, {"recolored": False, "reason": "no saturated flat colours"}
        mapping: Dict[Tuple[int, int, int], Optional[Tuple[int, int, int]]] = {}
        slots = ["secondary", "primary", "accent"]
        for i, (cnt, rgb, hx) in enumerate(saturated):
            mapping[rgb] = hex_to_rgb(mapper.pal[slots[min(i, len(slots) - 1)]])
        for cnt, (r, g, b, a) in colors:
            rgb = (r, g, b)
            if rgb in mapping or a < 16:
                continue
            hx = "#%02X%02X%02X" % rgb
            h, s, v = color_hsv(hx)
            if s < 0.2 and v >= 0.9:
                mapping[rgb] = hex_to_rgb(mapper.pal["background"])
            elif v < 0.35:
                mapping[rgb] = hex_to_rgb(mapper.pal["stroke"])
            elif s < 0.25 and 0.35 <= v < 0.9:
                mapping[rgb] = hex_to_rgb(mapper.pal["neutral"])
            elif v > 0.78:
                mapping[rgb] = hex_to_rgb(mapper.pal["fill_light"])
        # Map pixels: exact matches, plus nearest mapped colour for anti-aliased edges.
        mapped_items = [(src, tgt) for src, tgt in mapping.items() if tgt is not None]
        out_pixels = []
        for r, g, b, a in rgba.getdata():
            nm = mapping.get((r, g, b))
            if nm is None and a > 16 and mapped_items:
                best = None
                best_d = 1e9
                for src, tgt in mapped_items:
                    d = math.dist((r, g, b), src)
                    if d < best_d:
                        best_d, best = d, tgt
                if best is not None and best_d <= 38.0:
                    nm = best
            out_pixels.append((nm[0], nm[1], nm[2], a) if nm is not None else (r, g, b, a))
        new_im = Image.new("RGBA", rgba.size)
        new_im.putdata(out_pixels)
        buf = io.BytesIO()
        new_im.save(buf, format="PNG")
        return buf.getvalue(), {
            "recolored": True,
            "colors_mapped": len(mapped_items),
            "palette_assigned": {"#%02X%02X%02X" % src: "#%02X%02X%02X" % tgt for src, tgt in mapped_items[:8] if tgt},
        }
    except Exception as exc:  # noqa: BLE001
        return raw, {"recolored": False, "reason": f"{type(exc).__name__}: {exc}"}


def load_asset_artifact(asset_path: Path, symbol_id: str, style_cfg: Dict[str, Any], mapper: PaletteMapper) -> Optional[Dict[str, Any]]:
    asset_path = Path(asset_path)
    suffix = asset_path.suffix.lower()
    if suffix in KNOWN_IMAGE_EXTS:
        try:
            raw = asset_path.read_bytes()
        except OSError:
            return None
        if not raw:
            return None
        recolored_raw, recolor_info = recolor_raster_bytes(raw, mapper)
        mime = mime_for(asset_path)
        if recolored_raw is not raw and recolor_info.get("recolored"):
            uri = f"data:{mime};base64,{base64.b64encode(recolored_raw).decode('ascii')}"
        else:
            uri = data_uri_for_file(asset_path)
            if not uri:
                return None
        dims = image_dimensions(asset_path) or (64, 64)
        return {
            "kind": "raster",
            "file": asset_path.name,
            "symbol_id": symbol_id,
            "data_uri": uri,
            "viewBox": [0.0, 0.0, float(dims[0]), float(dims[1])],
            "width": dims[0],
            "height": dims[1],
            "defs": [],
            "recolored": bool(recolor_info.get("recolored")),
            "recolor_info": recolor_info,
        }
    root, tree, err = parse_svg_tree(asset_path)
    if root is None:
        return None
    vb = parse_viewbox(root) or [0.0, 0.0, 64.0, 64.0]
    _inline_css_into_tree(root)
    plan = _plan_asset_colors(root, mapper)
    # Snapshot effective attrs before mutation.
    snapshot: Dict[int, Dict[str, str]] = {}
    for elem in iter_elements(root):
        eff: Dict[str, str] = {}
        for prop in ("fill", "stroke", "stroke-width", "font-family", "font-size", "font-weight", "text-anchor", "opacity", "fill-opacity", "stroke-opacity"):
            val = _elem_attr(elem, prop)
            if val is not None:
                eff[prop] = val
        snapshot[id(elem)] = eff

    def role_text_for(elem: ET.Element) -> str:
        parts = [elem.attrib.get("id", ""), elem.attrib.get("class", ""), elem.attrib.get("data-role", "")]
        return " ".join(parts).lower()

    for elem in iter_elements(root):
        tag = str(elem.tag).split("}")[-1].lower()
        if tag in ("style", "script", "metadata", "title", "desc"):
            continue
        sm: Dict[str, str] = {}
        if elem.attrib.get("style"):
            for part in elem.attrib["style"].split(";"):
                if ":" in part:
                    k, v = part.split(":", 1)
                    if k.strip():
                        sm[k.strip().lower()] = v.strip()
        eff = snapshot.get(id(elem), {})
        role_text = role_text_for(elem)
        if tag in ("text", "tspan"):
            set_prop(elem, sm, "font-family", str(style_cfg["font_family"]))
            fs = parse_float(eff.get("font-size"), float(style_cfg["small_font_size"]))
            if tag == "text":
                new_fs = float(style_cfg["small_font_size"]) if fs <= float(style_cfg["label_font_size"]) + 1 else float(style_cfg["label_font_size"])
            else:
                new_fs = min(float(style_cfg["label_font_size"]), max(6.0, fs))
            set_prop(elem, sm, "font-size", str(int(new_fs) if abs(new_fs - round(new_fs)) < 1e-6 else round(new_fs, 2)))
            fill_orig = eff.get("fill")
            if fill_orig and has_substring(role_text, ACCENT_TOKENS):
                set_prop(elem, sm, "fill", mapper.pal["accent"])
            else:
                set_prop(elem, sm, "fill", mapper.text)
            set_prop(elem, sm, "font-weight", "400" if tag == "text" else str(elem.attrib.get("font-weight", "400")))
            finalize_inline_style(elem, sm)
            continue
        fill_orig = eff.get("fill")
        stroke_orig = eff.get("stroke")
        if tag in ("rect", "circle", "ellipse", "polygon", "path", "polyline", "line"):
            if fill_orig is not None:
                set_prop(elem, sm, "fill", mapper.asset_fill(fill_orig, role_text, plan))
            elif tag in ("rect", "circle", "ellipse", "polygon", "path"):
                set_prop(elem, sm, "fill", mapper.asset_fill(None, role_text, plan))
            if stroke_orig is not None:
                if parse_color(stroke_orig) and parse_color(stroke_orig)["kind"] == "none":
                    set_prop(elem, sm, "stroke", "none")
                else:
                    set_prop(elem, sm, "stroke", mapper.asset_stroke(stroke_orig, role_text, plan))
                    set_prop(elem, sm, "stroke-width", _fmt_num(float(style_cfg["stroke_width"])))
                    set_prop(elem, sm, "stroke-linecap", "round")
                    set_prop(elem, sm, "stroke-linejoin", "round")
            elif tag == "line":
                set_prop(elem, sm, "stroke", mapper.pal["primary"])
                set_prop(elem, sm, "stroke-width", _fmt_num(float(style_cfg["stroke_width"])))
                set_prop(elem, sm, "stroke-linecap", "round")
                set_prop(elem, sm, "stroke-linejoin", "round")
            if tag == "rect" and elem.attrib.get("id", "").lower() not in ("bg", "background"):
                w = parse_float(elem.attrib.get("width", "0"), 0.0)
                h = parse_float(elem.attrib.get("height", "0"), 0.0)
                r = min(float(style_cfg["corner_radius"]), w / 2.0 if w else style_cfg["corner_radius"], h / 2.0 if h else style_cfg["corner_radius"])
                if r > 0 and w > 4 and h > 4:
                    set_prop(elem, sm, "rx", _fmt_num(r))
                    set_prop(elem, sm, "ry", _fmt_num(r))
        elif tag in ("g", "svg"):
            if fill_orig is not None:
                set_prop(elem, sm, "fill", mapper.asset_fill(fill_orig, role_text, plan))
            if stroke_orig is not None:
                set_prop(elem, sm, "stroke", mapper.asset_stroke(stroke_orig, role_text, plan))
        finalize_inline_style(elem, sm)

    # Prefix ids to avoid collisions across multiple embedded assets.
    _prefix_asset_ids(root, f"{symbol_id}__")
    # Remove width/height on root only; children copied into symbol.
    root.attrib.pop("width", None)
    root.attrib.pop("height", None)
    root.attrib.pop("style", None)
    root.attrib.pop("class", None)
    sym = ET.Element(f"{{{SVG_NS}}}symbol", {"id": symbol_id, "viewBox": " ".join(str(round(v, 3)) for v in vb), "preserveAspectRatio": "xMidYMid meet", "data-asset-file": asset_path.name, "data-asset-kind": "svg"})
    defs_children: List[ET.Element] = []
    # Copy `<defs>` children directly to the root defs; remaining children into the symbol.
    for child in list(root):
        if not isinstance(child.tag, str):
            continue
        ctag = str(child.tag).split("}")[-1].lower()
        if ctag == "defs":
            for d in list(child):
                if isinstance(d.tag, str):
                    defs_children.append(copy.deepcopy(d))
        elif ctag in ("style", "script", "metadata", "title", "desc"):
            continue
        else:
            sym.append(copy.deepcopy(child))
    return {
        "kind": "svg",
        "file": asset_path.name,
        "symbol_id": symbol_id,
        "symbol": sym,
        "defs": defs_children,
        "viewBox": [round(v, 3) for v in vb],
        "width": None,
        "height": None,
        "color_plan": plan,
    }


# ---------------------------------------------------------------------------
# Asset requirement resolution
# ---------------------------------------------------------------------------


def _stage_keys(stage: Dict[str, Any]) -> List[str]:
    keys: List[str] = []
    for k in (stage.get("id"), stage.get("data_stage"), stage.get("label")):
        if k:
            keys.append(str(k))
    return keys


def _norm_key(s: str) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", " ", (s or "").lower()).strip()


def _stage_matches(stage: Dict[str, Any], wanted: str) -> bool:
    """Match an assets_map/reuse key to a stage.

    Rules (ordered):
      1. exact normalised equality with stage id / data-stage / label;
      2. token-subset match against id / data-stage using *meaningful* tokens
         (length >= 2 and not pure digits) — e.g. "tube" -> stage_tube;
      3. token-subset match against label text only when the wanted key is not an
         id-like key (`stage_*`, `step_*`, `node_*`, `process_*`) and all wanted
         tokens are meaningful — avoids "stage_c" leaking into a label like "T <= 80 C";
      4. CJK containment fallback (>= 2 CJK characters), e.g. "孵育" -> "孵育 30 min".
    """
    w = _norm_key(wanted)
    if not w:
        return False
    id_keys = [_norm_key(stage.get("id", "")), _norm_key(stage.get("data_stage", ""))]
    label_keys = [_norm_key(stage.get("label", ""))]
    id_keys = [k for k in id_keys if k]
    label_keys = [k for k in label_keys if k]
    all_keys = id_keys + label_keys
    for k in all_keys:
        nk = k
        if nk == w or nk.replace(" ", "_") == w.replace(" ", "_"):
            return True

    def meaningful(tokens: Iterable[str]) -> Set[str]:
        return {t for t in tokens if len(t) >= 2 and not t.isdigit()}

    w_tokens = meaningful(set(tokenize(wanted)) - GENERIC_TOKENS)
    if w_tokens:
        # id / data-stage token subset (always allowed for meaningful tokens)
        for k in id_keys:
            k_tokens = set(tokenize(k)) - GENERIC_TOKENS
            if w_tokens <= k_tokens:
                return True
        # label token subset: never for id-like keys; only when all wanted tokens are meaningful
        is_id_like = bool(re.match(r"^(stage|step|node|process|panel)[_-]", wanted.strip().lower()))
        raw_wanted = set(tokenize(wanted)) - GENERIC_TOKENS
        if not is_id_like and raw_wanted and raw_wanted <= w_tokens:
            for k in label_keys:
                k_tokens = set(tokenize(k)) - GENERIC_TOKENS
                if w_tokens <= k_tokens:
                    return True
    # CJK containment fallback (label / id text).
    cjk_wanted = re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff]+", w)
    if cjk_wanted and sum(len(x) for x in cjk_wanted) >= 2:
        for k in all_keys:
            for frag in cjk_wanted:
                if len(frag) >= 2 and (frag in k or (len(k) >= 2 and k in frag)):
                    return True
    return False


def collect_asset_bindings(assets_map: Any) -> List[Dict[str, Any]]:
    """Normalise diverse assets_map shapes into [{figure, stage, assets, count, source}]."""
    entries: List[Dict[str, Any]] = []
    if assets_map is None:
        return entries
    reserved = {"figures", "series", "figure_map", "by_figure", "stages", "objects", "mappings", "stage_mapping", "objects_map", "assets", "asset_map"}

    def looks_media_name(s: Any) -> bool:
        if not isinstance(s, str):
            return False
        txt = s.strip().lower()
        if not txt:
            return False
        head = txt.rsplit(" ", 1)[0] if (" " in txt and re.search(r"\s[x×*]\s*\d+$", txt)) else txt
        return head.endswith((".svg", ".png", ".jpg", ".jpeg", ".webp"))

    def has_asset_key(item: Any) -> bool:
        if not isinstance(item, dict):
            return False
        if any(isinstance(item.get(k), str) for k in ("asset", "file", "svg", "path", "name")):
            return True
        return looks_media_name(item.get("id"))

    def asset_list(v: Any) -> List[str]:
        out: List[str] = []
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, list):
            for item in v:
                if isinstance(item, str):
                    out.append(item)
                elif isinstance(item, dict):
                    picked = None
                    for k in ("asset", "file", "svg", "path", "name"):
                        if isinstance(item.get(k), str):
                            picked = item[k]
                            break
                    if picked is None and looks_media_name(item.get("id")):
                        picked = item["id"]
                    if picked is not None:
                        out.append(picked)
        return out

    def qty_of(d: Any, default: int = 1) -> int:
        """Read a multiplicity written under any common key ('quantity', 'qty', 'copies', 'x3', ...)."""
        if not isinstance(d, dict):
            return default
        for k in ("count", "quantity", "qty", "occurrences", "copies", "num", "number", "repeat", "times", "multiplicity", "amount", "total"):
            if d.get(k) is None:
                continue
            v = d.get(k)
            if isinstance(v, str):
                sv = v.strip()
                try:
                    num = float(sv)
                except ValueError:
                    # Negative strings like "-2" must not be read as +2; skip a leading minus.
                    m = re.search(r"(?<![\d.\-])(\d+(?:\.\d+)?)", sv)
                    num = float(m.group(1)) if m else float(default)
                return max(1, int(round(num)))
            return max(1, int(round(parse_float(v, float(default)))))
        return default

    def split_multiplicity(name: str) -> Tuple[str, int]:
        """'sample_tube.svg x3' / 'sample_tube.svg×2' -> ('sample_tube.svg', 3)."""
        m = re.match(r"^\s*(.+?\.(?:svg|png|jpg|jpeg|webp))\s*(?:[x×*]\s*(\d+))?\s*$", str(name), re.I)
        if m:
            return m.group(1), max(1, int(m.group(2) or 1))
        return str(name), 1

    def walk_stage_map(obj: Any, figure: Optional[str]) -> None:
        if isinstance(obj, list):
            for item in obj:
                if not isinstance(item, dict):
                    continue
                stage = item.get("stage") or item.get("object") or item.get("key") or item.get("name") or item.get("id")
                assets = asset_list(item.get("asset") or item.get("file") or item.get("svg") or item.get("assets") or item.get("files"))
                if stage and assets:
                    entries.append({"figure": figure, "stage": str(stage), "assets": assets, "count": qty_of(item), "source": "assets_map"})
            return
        if not isinstance(obj, dict):
            return
        for k, v in obj.items():
            ks = str(k)
            if isinstance(v, str):
                _aname, _mult = split_multiplicity(v)
                if _aname.lower().endswith((".svg", ".png", ".jpg", ".jpeg", ".webp")):
                    entries.append({"figure": figure, "stage": ks, "assets": [_aname], "count": _mult, "source": "assets_map"})
            elif isinstance(v, list):
                # A list of stage descriptors (each with stage/object/key, or a non-file id) is
                # walked as a stage map.
                if v and all(isinstance(it, dict) for it in v) and any(
                    any(kk in it for kk in ("stage", "object", "key")) or ("id" in it and not looks_media_name(it.get("id")))
                    for it in v
                ):
                    walk_stage_map(v, figure)
                # A list of per-asset dicts (each may carry its own count) takes priority over
                # flattening everything into a single asset list.
                elif v and all(isinstance(it, dict) for it in v) and any(
                    any(kk in it for kk in ("asset", "file", "svg", "path", "name", "assets", "files")) or looks_media_name(it.get("id"))
                    for it in v
                ):
                    for item in v:
                        assets_i = asset_list([item])
                        if assets_i:
                            entries.append({"figure": figure, "stage": ks, "assets": assets_i, "count": qty_of(item), "source": "assets_map"})
                else:
                    raw_assets = asset_list(v)
                    if raw_assets:
                        # Plain lists encode per-asset multiplicity: repeated names and inline
                        # suffixes ("tube.svg x2") both add up per asset.
                        per_asset: Dict[str, int] = {}
                        order: List[str] = []
                        for a in raw_assets:
                            aname, amult = split_multiplicity(a)
                            aname = aname.strip()
                            if not aname:
                                continue
                            if aname not in per_asset:
                                per_asset[aname] = 0
                                order.append(aname)
                            per_asset[aname] += max(1, amult)
                        for aname in order:
                            entries.append({"figure": figure, "stage": ks, "assets": [aname], "count": per_asset[aname], "source": "assets_map"})
            elif isinstance(v, dict):
                _sub_assets = v.get("assets") if isinstance(v.get("assets"), list) else (v.get("files") if isinstance(v.get("files"), list) else None)
                if _sub_assets and all(isinstance(it, dict) for it in _sub_assets) and any(
                    has_asset_key(it) or any(kk in it for kk in ("assets", "files")) for it in _sub_assets
                ):
                    for item in _sub_assets:
                        assets_i = asset_list([item])
                        if assets_i:
                            entries.append({"figure": figure, "stage": ks, "assets": assets_i, "count": qty_of(item, qty_of(v)), "source": "assets_map"})
                else:
                    direct = asset_list(v.get("asset") or v.get("file") or v.get("svg") or v.get("assets") or v.get("files"))
                    if direct:
                        entries.append({"figure": figure, "stage": ks, "assets": direct, "count": qty_of(v), "source": "assets_map"})
                    else:
                        walk_stage_map(v, figure)

    if not isinstance(assets_map, dict):
        return entries
    # Per-figure sections.
    for fk in ("figures", "series", "figure_map", "by_figure"):
        sec = assets_map.get(fk)
        if isinstance(sec, dict):
            for fig_key, sub in sec.items():
                if isinstance(sub, (dict, list)):
                    walk_stage_map(sub, str(fig_key))
                elif isinstance(sub, str) and sub.lower().endswith((".svg", ".png")):
                    entries.append({"figure": str(fig_key), "stage": "*", "assets": [sub], "count": 1, "source": "assets_map"})
    for k, v in assets_map.items():
        if k in reserved:
            continue
        if isinstance(v, (dict, list)) and k.lower() not in ("description", "notes", "version", "schema_version"):
            # Could be a figure-specific section or a flat stage map entry.
            if isinstance(v, dict) and (v.get("figures") or v.get("stages")):
                if v.get("figures"):
                    walk_stage_map(v.get("figures"), str(k))
                if v.get("stages"):
                    walk_stage_map(v.get("stages"), str(k))
            else:
                walk_stage_map({k: v}, None)
    # Global stage/object maps.
    for sec_key in ("stages", "objects", "mappings", "stage_mapping", "objects_map"):
        if sec_key in assets_map:
            walk_stage_map(assets_map[sec_key], None)
    # Asset-centric section: {"assets": {"sample_tube": {"file": "sample_tube.svg", "stages": [...]}}}
    assets_sec = assets_map.get("assets")
    if isinstance(assets_sec, dict):
        for akey, spec in assets_sec.items():
            if isinstance(spec, dict):
                files = asset_list(spec.get("file") or spec.get("svg") or spec.get("path") or akey)
                if not files and str(akey).lower().endswith((".svg", ".png")):
                    files = [str(akey)]
                stages = spec.get("stages") or spec.get("stage") or spec.get("objects")
                if isinstance(stages, str):
                    stages = [stages]
                if files and isinstance(stages, list):
                    for st in stages:
                        entries.append({"figure": spec.get("figure") or spec.get("figure_name"), "stage": str(st), "assets": files, "count": qty_of(spec), "source": "assets_map"})
                elif files and isinstance(stages, dict):
                    for st in stages.keys():
                        entries.append({"figure": spec.get("figure"), "stage": str(st), "assets": files, "count": qty_of(spec), "source": "assets_map"})
            elif isinstance(spec, list):
                files = asset_list(akey if str(akey).lower().endswith((".svg", ".png")) else None)
                if files:
                    for st in spec:
                        if isinstance(st, str):
                            entries.append({"figure": None, "stage": st, "assets": files, "count": 1, "source": "assets_map"})
    return entries


def extract_prior_bindings(mapping_data: Optional[Dict[str, Any]]) -> Tuple[Dict[str, List[str]], Dict[str, Dict[str, List[str]]]]:
    """Return (global stage->assets, per-figure stage->assets) from a prior mapping."""
    stage_global: Dict[str, List[str]] = {}
    per_fig: Dict[str, Dict[str, List[str]]] = {}
    if not isinstance(mapping_data, dict):
        return stage_global, per_fig

    def add_global(stage: str, assets: List[str]) -> None:
        key = _norm_key(stage)
        if not key:
            return
        cur = stage_global.setdefault(key, [])
        for a in assets:
            if a not in cur:
                cur.append(a)

    fb = mapping_data.get("figure_bindings")
    if isinstance(fb, dict):
        for fig, binds in fb.items():
            if not isinstance(binds, dict):
                continue
            fk = _norm_key(fig)
            for stage, spec in binds.items():
                if isinstance(spec, dict):
                    assets = []
                    for k in ("asset", "file", "assets", "files"):
                        if isinstance(spec.get(k), str):
                            assets.append(spec[k])
                        elif isinstance(spec.get(k), list):
                            assets.extend([x for x in spec[k] if isinstance(x, str)])
                elif isinstance(spec, str):
                    assets = [spec]
                else:
                    assets = []
                if assets:
                    add_global(stage, assets)
                    per_fig.setdefault(fk, {}).setdefault(_norm_key(stage), []).extend([a for a in assets if a not in per_fig.get(fk, {}).get(_norm_key(stage), [])])
    sm = mapping_data.get("stage_mapping")
    if isinstance(sm, dict):
        for fig, binds in sm.items():
            if not isinstance(binds, dict):
                continue
            fk = _norm_key(fig)
            for stage, val in binds.items():
                assets: List[str] = []
                if isinstance(val, str):
                    assets = [val]
                elif isinstance(val, list):
                    assets = [x for x in val if isinstance(x, str)]
                elif isinstance(val, dict):
                    for k in ("asset", "file", "assets", "files"):
                        if isinstance(val.get(k), str):
                            assets.append(val[k])
                        elif isinstance(val.get(k), list):
                            assets.extend([x for x in val[k] if isinstance(x, str)])
                if assets:
                    add_global(stage, assets)
                    per_fig.setdefault(fk, {}).setdefault(_norm_key(stage), []).extend([a for a in assets if a not in per_fig.get(fk, {}).get(_norm_key(stage), [])])
    assets_sec = mapping_data.get("assets")
    if isinstance(assets_sec, dict):
        for aname, ainfo in assets_sec.items():
            if not isinstance(ainfo, dict):
                continue
            file = ainfo.get("file") if isinstance(ainfo.get("file"), str) else aname
            for use in ainfo.get("used_in") or []:
                if isinstance(use, dict) and use.get("stage"):
                    add_global(str(use["stage"]), [file])
                    if use.get("figure"):
                        per_fig.setdefault(_norm_key(str(use["figure"])), {}).setdefault(_norm_key(str(use["stage"])), []).append(file)
    return stage_global, per_fig


def prior_assets_from_spec(spec: Any) -> List[str]:
    """Extract asset file names from a prior figure_bindings/stage_mapping entry."""
    out: List[str] = []
    if isinstance(spec, str):
        return [spec]
    if isinstance(spec, list):
        for x in spec:
            if isinstance(x, str):
                out.append(x)
            elif isinstance(x, dict):
                a = x.get("asset") or x.get("file")
                if isinstance(a, str):
                    out.append(a)
        return out
    if isinstance(spec, dict):
        for key in ("assets", "files"):
            v = spec.get(key)
            if isinstance(v, str):
                out.append(v)
            elif isinstance(v, list):
                for x in v:
                    if isinstance(x, str):
                        out.append(x)
                    elif isinstance(x, dict):
                        a = x.get("asset") or x.get("file")
                        if isinstance(a, str):
                            out.append(a)
        if not out:
            for key in ("asset", "file"):
                if isinstance(spec.get(key), str):
                    out.append(spec[key])
    # Deduplicate while preserving order, keep base names.
    res: List[str] = []
    for a in out:
        nm = Path(a).name
        if nm and nm not in res:
            res.append(nm)
    return res


def normalize_mapping_entry(stage_key: str, spec: Any, source: str = "prior_output") -> Tuple[Dict[str, Any], Any]:
    """Normalise one prior figure_bindings/stage_mapping entry to the v3 schema.

    Returns (figure_bindings_entry, stage_mapping_value). Multi-asset stages keep
    every asset in `assets`, `placements` and the stage_mapping list.
    """
    assets: List[Dict[str, Any]] = []
    if isinstance(spec, dict) and isinstance(spec.get("assets"), list) and spec["assets"]:
        for sub in spec["assets"]:
            if isinstance(sub, dict):
                af = Path(str(sub.get("asset") or sub.get("file") or "")).name
                if not af:
                    continue
                assets.append(
                    {
                        "asset": af,
                        "symbol_id": sub.get("symbol_id") or ("asset_" + re.sub(r"[^A-Za-z0-9_\-]", "_", Path(af).stem)),
                        "kind": sub.get("kind", "svg" if af.lower().endswith(".svg") else "raster"),
                        "occurrences": int(sub.get("occurrences", 1) or 1),
                        "placements": list(sub.get("placements") or []),
                    }
                )
        if not assets:
            for af in prior_assets_from_spec(spec):
                assets.append(
                    {
                        "asset": af,
                        "symbol_id": spec.get("symbol_id") or ("asset_" + re.sub(r"[^A-Za-z0-9_\-]", "_", Path(af).stem)),
                        "kind": "svg" if af.lower().endswith(".svg") else "raster",
                        "occurrences": int(spec.get("occurrences", 1) or 1),
                        "placements": list(spec.get("placements") or []),
                    }
                )
    else:
        for af in prior_assets_from_spec(spec):
            kind = "svg" if af.lower().endswith(".svg") else "raster"
            assets.append(
                {
                    "asset": af,
                    "symbol_id": (spec.get("symbol_id") if isinstance(spec, dict) else None) or ("asset_" + re.sub(r"[^A-Za-z0-9_\-]", "_", Path(af).stem)),
                    "kind": kind,
                    "occurrences": int(spec.get("occurrences", 1) or 1) if isinstance(spec, dict) else 1,
                    "placements": list(spec.get("placements") or []) if isinstance(spec, dict) else [],
                }
            )
    asset_names = [a["asset"] for a in assets]
    entry = {
        "asset": asset_names[0] if asset_names else "",
        "symbol_id": assets[0]["symbol_id"] if assets else "",
        "kind": assets[0]["kind"] if assets else "svg",
        "occurrences": sum(a["occurrences"] for a in assets),
        "assets": assets,
        "placements": [dict(pl, asset=a["asset"]) for a in assets for pl in a["placements"]],
        "source": source,
    }
    if not asset_names:
        stage_val: Any = ""
    elif len(asset_names) == 1:
        stage_val = asset_names[0]
    else:
        stage_val = asset_names
    return entry, stage_val


def build_asset_index(
    discovered: Dict[str, Any],
    input_root: Path,
    assets_map: Any,
    referenced_assets: Sequence[str],
    raster_inputs: Sequence[Dict[str, str]],
    cache_dir: Optional[Path] = None,
) -> Dict[str, Path]:
    index: Dict[str, Path] = {}
    for p in discovered.get("asset_svgs") or []:
        index.setdefault(p.name.lower(), p)
        index.setdefault(p.stem.lower(), p)
    for r in raster_inputs or []:
        p = Path(r["path"])
        if r.get("kind") == "asset":
            index.setdefault(p.name.lower(), p)
            index.setdefault(p.stem.lower(), p)
    # Cross-turn cache: assets persisted in <work>/asset_cache by earlier turns.
    if cache_dir is not None and Path(cache_dir).is_dir():
        try:
            for cp in sorted(Path(cache_dir).iterdir()):
                if cp.is_file() and cp.suffix.lower() in (".svg", ".png", ".jpg", ".jpeg", ".webp"):
                    index.setdefault(cp.name.lower(), cp)
                    index.setdefault(cp.stem.lower(), cp)
        except OSError:
            pass
    for name in referenced_assets or []:
        low = Path(name).name.lower()
        stem = Path(name).stem.lower()
        if low in index or stem in index:
            continue
        targets = {low, Path(name).name}
        found = None
        bases = [input_root, input_root / "inputs" / "series", input_root / "series", input_root / "assets", input_root / "inputs" / "assets"]
        if cache_dir is not None:
            bases.append(Path(cache_dir))
        for base in bases:
            cand = base / Path(name).name
            if cand.exists():
                found = cand
                break
        if found is None and input_root.exists():
            try:
                for p in input_root.rglob(Path(name).name):
                    if p.is_file() and p.name.lower() in targets:
                        try:
                            rel_parts = [x.lower() for x in p.relative_to(input_root).parts[:-1]]
                        except ValueError:
                            rel_parts = []
                        if any(is_generated_dir(seg) for seg in rel_parts):
                            continue
                        found = p
                        break
            except OSError:
                found = None
        if found:
            index.setdefault(low, found)
            index.setdefault(stem, found)
    return index


def resolve_asset_requirements(
    figure_name: str,
    stage_infos: List[Dict[str, Any]],
    entries: List[Dict[str, Any]],
    asset_index: Dict[str, Path],
    prior_stage_bindings: Dict[str, List[str]],
    prior_figure_bindings: Dict[str, Dict[str, List[str]]],
    allow_inference: bool = True,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Return (requirements, unresolved) for one figure.

    Each requirement: {stage_info, assets: [Path,...], asset_names: [str,...], count, source, stage_key}.
    """
    fk = _norm_key(figure_name)
    stem = Path(figure_name).stem.lower()
    requirements: List[Dict[str, Any]] = []
    unresolved: List[Dict[str, Any]] = []
    matched_stage_keys: Set[str] = set()

    def resolve_asset(name: str) -> Optional[Path]:
        low = Path(name).name.lower()
        st = Path(name).stem.lower()
        p = asset_index.get(low) or asset_index.get(st)
        if p is None and Path(name).is_absolute() and Path(name).exists():
            p = Path(name)
        return p

    # 1) explicit assets_map entries applicable to this figure.
    for entry in entries:
        fig = entry.get("figure")
        if fig is not None:
            fn = _norm_key(fig)
            if fn not in (fk, _norm_key(stem), _norm_key(Path(fig).stem)) and fn != "*":
                continue
        stage_wanted = entry.get("stage", "")
        assets: List[Path] = []
        missing: List[str] = []
        for a in entry.get("assets") or []:
            p = resolve_asset(a)
            if p is not None:
                assets.append(p)
            else:
                missing.append(a)
        if missing:
            unresolved.append({"figure": figure_name, "stage": stage_wanted, "missing_assets": missing, "source": entry.get("source")})
        if not assets:
            continue
        if stage_wanted in ("*", ""):
            targets = stage_infos
        else:
            targets = [s for s in stage_infos if _stage_matches(s, stage_wanted)]
        if not targets:
            # Global map entry for a stage that this figure simply does not have is not an error.
            if fig is not None:
                unresolved.append({"figure": figure_name, "stage": stage_wanted, "missing_assets": [], "reason": "stage not found in figure", "source": entry.get("source")})
            continue
        for st in targets:
            matched_stage_keys.add(_norm_key(stage_wanted))
            matched_stage_keys.add(_norm_key(st.get("id", "")))
            requirements.append(
                {
                    "stage_info": st,
                    "stage_key": stage_wanted,
                    "assets": list(assets),
                    "asset_names": [p.name for p in assets],
                    "count": max(1, int(entry.get("count", 1))),
                    "source": entry.get("source", "assets_map"),
                }
            )

    # 2) prior mapping fallback for stages not covered.
    covered_pairs = {(id(r["stage_info"]), p.name.lower()) for r in requirements for p in r["assets"]}
    covered_stages = {id(r["stage_info"]) for r in requirements}
    for st in stage_infos:
        if id(st) in covered_stages:
            continue
        # Match prior bindings using the same strict stage matcher (exact id/label,
        # meaningful token subset, CJK containment).
        prior_assets: List[str] = []
        for pfig, pbinds in prior_figure_bindings.items():
            if pfig not in (fk, _norm_key(stem)):
                continue
            for pstage, plist in pbinds.items():
                if _stage_matches(st, pstage) or _norm_key(pstage) in {_norm_key(k) for k in _stage_keys(st)}:
                    for a in plist:
                        if a not in prior_assets:
                            prior_assets.append(a)
        if not prior_assets:
            for pstage, plist in prior_stage_bindings.items():
                if _stage_matches(st, pstage) or _norm_key(pstage) in {_norm_key(k) for k in _stage_keys(st)}:
                    for a in plist:
                        if a not in prior_assets:
                            prior_assets.append(a)
        resolved = [resolve_asset(a) for a in prior_assets]
        resolved_paths = [p for p in resolved if p is not None]
        if resolved_paths:
            requirements.append(
                {
                    "stage_info": st,
                    "stage_key": st.get("id") or st.get("data_stage") or st.get("label"),
                    "assets": resolved_paths,
                    "asset_names": [p.name for p in resolved_paths],
                    "count": 1,
                    "source": "reuse_mapping",
                }
            )
            covered_stages.add(id(st))

    # 3) inference when no explicit bindings exist at all: match asset stems to stage ids.
    if allow_inference and not requirements and not entries:
        candidate_assets = [p for p in asset_index.values() if p.name.lower().endswith((".svg", ".png", ".jpg", ".jpeg", ".webp"))]
        # Deduplicate by path.
        seen_paths = set()
        uniq_assets: List[Path] = []
        for p in candidate_assets:
            rp = str(p.resolve())
            if rp not in seen_paths:
                seen_paths.add(rp)
                uniq_assets.append(p)
        for st in stage_infos:
            stage_tokens = set()
            for k in _stage_keys(st):
                stage_tokens |= set(tokenize(k)) - GENERIC_TOKENS
            if not stage_tokens:
                continue
            best: Optional[Path] = None
            best_score = 0
            for ap in uniq_assets:
                a_tokens = set(tokenize(ap.stem)) - GENERIC_TOKENS
                inter = stage_tokens & a_tokens
                if inter and len(inter) > best_score:
                    best, best_score = ap, len(inter)
            if best is not None:
                requirements.append(
                    {
                        "stage_info": st,
                        "stage_key": st.get("id") or st.get("data_stage") or st.get("label"),
                        "assets": [best],
                        "asset_names": [best.name],
                        "count": 1,
                        "source": "inferred",
                    }
                )
    return requirements, unresolved


# ---------------------------------------------------------------------------
# Icon layout inside stage boxes
# ---------------------------------------------------------------------------


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def layout_icons_in_box(
    box: Tuple[float, float, float, float],
    text_boxes: List[Tuple[float, float, float, float]],
    n_icons: int,
    max_size: float = 44.0,
    min_size: float = 14.0,
) -> List[Tuple[float, float, float, float]]:
    """Place `n_icons` square icons inside `box` without overlapping text boxes."""
    bx, by, bw, bh = box
    if bw <= 0 or bh <= 0 or n_icons <= 0:
        return []
    m = _clamp(min(bw, bh) * 0.08, 3.0, 10.0)
    gap = max(3.0, m * 0.6)
    inner = (bx + m, by + m, max(0.0, bw - 2 * m), max(0.0, bh - 2 * m))

    def intersects(cand: Tuple[float, float, float, float], others: List[Tuple[float, float, float, float]], pad: float) -> bool:
        for o in others:
            if bbox_overlap(cand, o, pad=pad) > 0.5:
                return True
        return False

    def inside(cand: Tuple[float, float, float, float]) -> bool:
        return (
            cand[0] >= bx + m * 0.5 - 0.6
            and cand[1] >= by + m * 0.5 - 0.6
            and cand[0] + cand[2] <= bx + bw - m * 0.5 + 0.6
            and cand[1] + cand[3] <= by + bh - m * 0.5 + 0.6
        )

    if text_boxes:
        t_top = min(t[1] for t in text_boxes)
        t_bot = max(t[1] + t[3] for t in text_boxes)
        t_left = min(t[0] for t in text_boxes)
        t_right = max(t[0] + t[2] for t in text_boxes)
    else:
        t_top = inner[1] + inner[3] + gap
        t_bot = inner[1] - gap
        t_left = inner[0] + inner[2] + gap
        t_right = inner[0] - gap

    regions: List[Tuple[str, Tuple[float, float, float, float]]] = []
    top_h = (t_top - gap) - inner[1] if text_boxes else inner[3]
    regions.append(("top", (inner[0], inner[1], inner[2], top_h)))
    if text_boxes:
        bottom_y = t_bot + gap
        regions.append(("bottom", (inner[0], bottom_y, inner[2], (inner[1] + inner[3]) - bottom_y)))
        left_w = (t_left - gap) - inner[0]
        regions.append(("left", (inner[0], inner[1], left_w, inner[3])))
        right_x = t_right + gap
        regions.append(("right", (right_x, inner[1], (inner[0] + inner[2]) - right_x, inner[3])))
    regions.append(("center", inner))

    occupied: List[Tuple[float, float, float, float]] = list(text_boxes)

    def place_in_region(region: Tuple[float, float, float, float], k: int) -> Optional[List[Tuple[float, float, float, float]]]:
        rx, ry, rw, rh = region
        if rw < min_size or rh < min_size:
            return None
        if rw >= rh:
            per = (rw - gap * (k - 1)) / k
            size = _clamp(min(rh, per, max_size), min_size, max_size)
            total_w = k * size + (k - 1) * gap
            if total_w > rw + 0.01:
                return None
            start_x = rx + (rw - total_w) / 2.0
            y = ry + (rh - size) / 2.0
            boxes = [(start_x + i * (size + gap), y, size, size) for i in range(k)]
        else:
            per = (rh - gap * (k - 1)) / k
            size = _clamp(min(rw, per, max_size), min_size, max_size)
            total_h = k * size + (k - 1) * gap
            if total_h > rh + 0.01:
                return None
            start_y = ry + (rh - total_h) / 2.0
            x = rx + (rw - size) / 2.0
            boxes = [(x, start_y + i * (size + gap), size, size) for i in range(k)]
        for b in boxes:
            if not inside(b) or intersects(b, occupied, pad=2.0):
                return None
        return boxes

    # Evaluate every feasible region and keep the one giving the largest icons
    # (tie-break: top > bottom > left > right > center).
    feasible: List[Tuple[float, int, List[Tuple[float, float, float, float]]]] = []
    for rank, (region_name, region) in enumerate(regions):
        boxes = place_in_region(region, n_icons)
        if boxes:
            size = min(b[2] for b in boxes)
            feasible.append((size, -rank, boxes))
    if feasible:
        feasible.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return feasible[0][2]

    # Fallback: try smaller sizes in the top band, then top-left corner.
    for shrink in (0.75, 0.55, 0.4):
        top_region = regions[0][1]
        rx, ry, rw, rh = top_region
        size = _clamp(min(rh, rw / max(1, n_icons), max_size) * shrink, 8.0, max_size)
        if size < 8:
            continue
        total_w = n_icons * size + (n_icons - 1) * gap
        if total_w <= rw + 0.01 and size <= rh + 0.01:
            start_x = rx + (rw - total_w) / 2.0
            y = ry
            boxes = [(start_x + i * (size + gap), y, size, size) for i in range(n_icons)]
            if all(inside(b) and not intersects(b, occupied, pad=1.0) for b in boxes):
                return boxes
    # Last resort: top-left corner, allow tight fit near border.
    size = _clamp(min(inner[2] * 0.25, inner[3] * 0.28, 14.0), 8.0, 14.0)
    gap2 = max(2.0, size * 0.15)
    boxes = []
    for i in range(n_icons):
        x = inner[0] + i * (size + gap2)
        y = inner[1]
        boxes.append((x, y, size, size))
    return boxes


# ---------------------------------------------------------------------------
# Figure harmonisation
# ---------------------------------------------------------------------------


def _role_text(elem: ET.Element, ctx: SvgStyleContext, stop_at: Optional[ET.Element] = None) -> str:
    parts = [elem.attrib.get("id", ""), elem.attrib.get("class", ""), elem.attrib.get("data-role", "")]
    cur = ctx.parent_map.get(elem)
    depth = 0
    while cur is not None and cur is not stop_at and depth < 4:
        parts.extend([cur.attrib.get("id", ""), cur.attrib.get("class", ""), cur.attrib.get("data-role", "")])
        cur = ctx.parent_map.get(cur)
        depth += 1
    return " ".join(parts).lower()


def classify_text_roles(root: ET.Element, ctx: SvgStyleContext, view_box: Optional[List[float]]) -> Dict[int, str]:
    entries: List[Dict[str, Any]] = []
    for elem in iter_elements(root):
        if str(elem.tag).split("}")[-1].lower() != "text":
            continue
        eff = ctx.effective(elem)
        fs = parse_float(eff.get("font-size"), 12.0) or 12.0
        role_text = _role_text(elem, ctx)
        bb = estimate_text_bbox(elem, ctx)
        entries.append({"elem": elem, "fs": fs, "role_text": role_text, "bb": bb})
    if not entries:
        return {}
    sizes = [e["fs"] for e in entries]
    max_s = max(sizes)
    min_s = min(sizes)
    distinct = sorted({round(s, 2) for s in sizes})
    vb_h = view_box[3] if view_box else 600.0
    vb_y = view_box[1] if view_box else 0.0
    top_limit = vb_y + vb_h * 0.3
    roles: Dict[int, str] = {}
    for e in entries:
        rt = e["role_text"]
        fs = e["fs"]
        if has_substring(rt, TITLE_TOKENS):
            role = "title"
        elif has_substring(rt, SMALL_TOKENS):
            role = "small"
        elif len(distinct) >= 2 and abs(fs - max_s) < 0.05 and max_s > min_s * 1.08 and e["bb"][1] <= top_limit:
            role = "title"
        elif len(distinct) >= 3 and abs(fs - min_s) < 0.05:
            role = "small"
        else:
            role = "label"
        roles[id(e["elem"])] = role
    return roles


def detect_stage_boxes(root: ET.Element, ctx: SvgStyleContext) -> List[Dict[str, Any]]:
    stages: List[Dict[str, Any]] = []
    for se in _find_stage_elements(root, ctx):
        tag = str(se.tag).split("}")[-1].lower()
        bbox = element_bbox(se, ctx, include_children=True)
        main_rect = None
        best_area = -1.0
        text_elems: List[ET.Element] = []
        for sub in iter_elements(se):
            if sub is se:
                continue
            st = str(sub.tag).split("}")[-1].lower()
            if st == "rect":
                rw = parse_float(sub.attrib.get("width", "0"), 0.0)
                rh = parse_float(sub.attrib.get("height", "0"), 0.0)
                if rw * rh > best_area:
                    best_area = rw * rh
                    main_rect = sub
            elif st == "text":
                text_elems.append(sub)
        if main_rect is not None:
            rb = element_bbox(main_rect, ctx, include_children=False)
            if rb and (bbox is None or rb[2] * rb[3] > (bbox[2] * bbox[3]) * 0.3):
                # Stage box is usually the main rounded rect.
                bbox = rb
        if tag not in ("g", "rect", "circle", "ellipse", "polygon", "path"):
            continue
        sname = se.attrib.get("data-stage") or se.attrib.get("id") or f"stage_{len(stages) + 1}"
        label = ""
        if text_elems:
            # Prefer a short label that is not the title.
            for te in text_elems:
                t = normalize_text_key("".join(te.itertext()))
                if t:
                    label = t
                    break
        stages.append(
            {
                "elem": se,
                "id": se.attrib.get("id", ""),
                "data_stage": se.attrib.get("data-stage", ""),
                "name": sname,
                "label": label,
                "bbox": bbox,
                "main_rect": main_rect,
                "text_elems": text_elems,
                "tag": tag,
            }
        )
    return stages


def ensure_defs_and_marker(root: ET.Element, style_cfg: Dict[str, Any]) -> ET.Element:
    defs = None
    for child in list(root):
        if isinstance(child.tag, str) and str(child.tag).split("}")[-1].lower() == "defs":
            defs = child
            break
    if defs is None:
        defs = ET.Element(f"{{{SVG_NS}}}defs")
        root.insert(0, defs)
    pal = style_palette(style_cfg)
    marker_id = "unified_arrow"
    existing = None
    for child in list(defs):
        if isinstance(child.tag, str) and child.attrib.get("id") == marker_id:
            existing = child
            break
    arrow_size = style_cfg.get("arrow_size", 8.0)
    if existing is None:
        marker = ET.SubElement(
            defs,
            f"{{{SVG_NS}}}marker",
            {
                "id": marker_id,
                "viewBox": "0 0 10 10",
                "refX": "9",
                "refY": "5",
                "markerWidth": _fmt_num(float(arrow_size)),
                "markerHeight": _fmt_num(float(arrow_size)),
                "markerUnits": "userSpaceOnUse",
                "orient": "auto-start-reverse",
                "data-role": "unified-arrow",
            },
        )
        ET.SubElement(marker, f"{{{SVG_NS}}}path", {"d": "M 0 1 L 10 5 L 0 9 z", "fill": pal["stroke"], "stroke": "none"})
    else:
        # Ensure canonical marker attributes & colour (idempotent).
        existing.attrib.update({"viewBox": "0 0 10 10", "refX": "9", "refY": "5", "markerWidth": _fmt_num(float(arrow_size)), "markerHeight": _fmt_num(float(arrow_size)), "markerUnits": "userSpaceOnUse", "orient": "auto-start-reverse"})
        paths = [c for c in list(existing) if isinstance(c.tag, str)]
        if not paths:
            ET.SubElement(existing, f"{{{SVG_NS}}}path", {"d": "M 0 1 L 10 5 L 0 9 z", "fill": pal["stroke"], "stroke": "none"})
        for p in paths:
            p.attrib["fill"] = pal["stroke"]
            p.attrib["stroke"] = "none"
    return defs


def harmonize_figure(
    root: ET.Element,
    style_cfg: Dict[str, Any],
    term_rules: Sequence[Tuple[str, str]],
    figure_name: str,
) -> Dict[str, Any]:
    """Deep-harmonise one figure tree in place. Returns an operation record."""
    pal = style_palette(style_cfg)
    mapper = PaletteMapper(style_cfg)
    ctx = SvgStyleContext(root)
    # Snapshot effective styles before mutation.
    eff_map: Dict[int, Dict[str, str]] = {}
    own_map: Dict[int, Dict[str, str]] = {}
    inline_map: Dict[int, Dict[str, str]] = {}
    for elem in iter_elements(root):
        eff_map[id(elem)] = dict(ctx.effective(elem))
        own_map[id(elem)] = dict(ctx.own_style(elem))
        inline_map[id(elem)] = inline_style_map(elem)

    # Materialise CSS-provided / inherited non-harmonised properties that would be
    # lost when <style> blocks are removed (text-anchor, opacity, dash patterns, ...).
    preserve_props = (
        "text-anchor",
        "dominant-baseline",
        "opacity",
        "fill-opacity",
        "stroke-opacity",
        "font-style",
        "letter-spacing",
        "stroke-dasharray",
        "text-decoration",
        "display",
        "visibility",
    )
    for elem in iter_elements(root):
        tag0 = str(elem.tag).split("}")[-1].lower()
        if tag0 in ("style", "script", "metadata", "title", "desc"):
            continue
        eff0 = eff_map.get(id(elem), {})
        inl0 = inline_map.get(id(elem), {})
        for prop in preserve_props:
            if prop in eff0 and prop not in elem.attrib and prop not in inl0:
                elem.attrib[prop] = eff0[prop]

    view_box = parse_viewbox(root)
    if view_box is None:
        w = parse_float(root.attrib.get("width"), 800.0) or 800.0
        h = parse_float(root.attrib.get("height"), 600.0) or 600.0
        view_box = [0.0, 0.0, w, h]
        root.attrib["viewBox"] = " ".join(str(round(v, 3)) for v in view_box)
    if "width" not in root.attrib:
        root.attrib["width"] = str(round(view_box[2], 3)).rstrip("0").rstrip(".")
    if "height" not in root.attrib:
        root.attrib["height"] = str(round(view_box[3], 3)).rstrip("0").rstrip(".")

    text_roles = classify_text_roles(root, ctx, view_box)
    stage_infos = detect_stage_boxes(root, ctx)
    stage_main_rects = {id(s["main_rect"]) for s in stage_infos if s.get("main_rect") is not None}
    stage_member_ids: Set[int] = set()
    for s in stage_infos:
        for e in iter_elements(s["elem"]):
            stage_member_ids.add(id(e))

    # Background element detection.
    bg_elem: Optional[ET.Element] = None
    for elem in iter_elements(root):
        if str(elem.tag).split("}")[-1].lower() != "rect":
            continue
        eid = (elem.attrib.get("id") or "").lower()
        cls = (elem.attrib.get("class") or "").lower().split()
        role = (elem.attrib.get("data-role") or "").lower()
        x, y = parse_float(elem.attrib.get("x", "0")), parse_float(elem.attrib.get("y", "0"))
        w, h = parse_float(elem.attrib.get("width", "0")), parse_float(elem.attrib.get("height", "0"))
        full = abs(x - view_box[0]) <= 2 and abs(y - view_box[1]) <= 2 and w >= view_box[2] * 0.9 and h >= view_box[3] * 0.9
        if eid in ("bg", "background") or role in ("background", "bg") or "bg" in cls or "background" in cls:
            bg_elem = elem
            break
        if full and bg_elem is None:
            bg_elem = elem
    bg_added = False
    if bg_elem is None:
        bg_elem = ET.Element(
            f"{{{SVG_NS}}}rect",
            {
                "id": "bg",
                "data-role": "background",
                "x": str(round(view_box[0], 3)).rstrip("0").rstrip("."),
                "y": str(round(view_box[1], 3)).rstrip("0").rstrip("."),
                "width": str(round(view_box[2], 3)).rstrip("0").rstrip("."),
                "height": str(round(view_box[3], 3)).rstrip("0").rstrip("."),
                "fill": pal["background"],
                "stroke": "none",
            },
        )
        root.insert(0, bg_elem)
        bg_added = True

    rec: Dict[str, Any] = {
        "figure": figure_name,
        "background_added": bg_added,
        "markers_unified": 0,
        "css_blocks_removed": 0,
        "css_rules_inlined": len(ctx.rules),
        "terms_applied": [],
        "colors_mapped": {},
        "text_roles": {},
        "shifts": [],
        "warnings": [],
    }

    terms_applied: List[Dict[str, str]] = []

    def map_terms_text(elem: ET.Element, text_value: str) -> str:
        if not text_value or not term_rules:
            return text_value
        if not text_value.strip():
            return text_value
        before = text_value
        after = apply_terms_to_text(text_value, term_rules, terms_applied, context=f"{figure_name}:{elem.attrib.get('id', '')}")
        if after != before:
            rec["terms_applied"].append({"figure": figure_name, "id": elem.attrib.get("id", ""), "before": before, "after": after})
        return after

    def harmonize_text_subtree(text_elem: ET.Element) -> None:
        role = text_roles.get(id(text_elem), "label")
        eff = eff_map.get(id(text_elem), {})
        orig_fs = parse_float(eff.get("font-size"), float(style_cfg["label_font_size"])) or float(style_cfg["label_font_size"])
        if role == "title":
            new_fs = float(style_cfg["title_font_size"])
            weight = str(style_cfg.get("title_font_weight", "700"))
        elif role == "small":
            new_fs = float(style_cfg["small_font_size"])
            weight = "400"
        else:
            new_fs = float(style_cfg["label_font_size"])
            weight = "400"
        rec["text_roles"][text_elem.attrib.get("id", "") or normalize_text_key("".join(text_elem.itertext()))[:32]] = role

        def apply_text(elem: ET.Element, use_role: bool, parent_ratio: float = 1.0, is_root: bool = False) -> None:
            sm = dict(inline_map.get(id(elem), {}))
            set_prop(elem, sm, "font-family", str(style_cfg["font_family"]))
            if is_root:
                set_prop(elem, sm, "font-size", _fmt_num(new_fs))
                set_prop(elem, sm, "font-weight", weight)
                set_prop(elem, sm, "fill", mapper.figure_text_fill(eff.get("fill"), _role_text(elem, ctx)))
            else:
                orig_child_fs = parse_float(eff.get("font-size"), orig_fs) or orig_fs
                ratio = orig_child_fs / orig_fs if orig_fs else 1.0
                set_prop(elem, sm, "font-size", _fmt_num(max(6.0, round(new_fs * ratio, 2))))
                # Preserve highlight colour on tspans; otherwise inherit parent text colour.
                child_fill = eff_map.get(id(elem), {}).get("fill")
                if child_fill is not None:
                    cf = parse_color(child_fill)
                    if cf and cf["kind"] == "hex":
                        h, s, v = color_hsv(cf["hex"])
                        if s >= 0.42 and 0.25 < v < 0.95 and cf["hex"] != pal["text"]:
                            set_prop(elem, sm, "fill", pal["accent"])
                set_prop(elem, sm, "font-weight", weight)
            if elem.text is not None and elem.text.strip():
                elem.text = map_terms_text(elem, elem.text)
            for child in list(elem):
                if not isinstance(child.tag, str):
                    continue
                ctag = str(child.tag).split("}")[-1].lower()
                if ctag in ("tspan", "textpath", "a"):
                    apply_text(child, False, parent_ratio, False)
                    # Apply terms to the tail text of the child (rare).
                if child.tail and child.tail.strip():
                    child.tail = map_terms_text(child, child.tail)
            finalize_inline_style(elem, sm)

        apply_text(text_elem, True, 1.0, True)

    # Elements inside <style> are not styled; inside <symbol> skip (handled separately).
    symbol_ancestor: Set[int] = set()
    for sym in iter_elements(root):
        if str(sym.tag).split("}")[-1].lower() == "symbol":
            for sub in iter_elements(sym):
                symbol_ancestor.add(id(sub))

    handled_text: Set[int] = set()
    # First pass: text subtrees.
    for elem in list(iter_elements(root)):
        if id(elem) in symbol_ancestor:
            continue
        tag = str(elem.tag).split("}")[-1].lower()
        if tag == "style":
            continue
        if tag == "text" and id(elem) not in handled_text:
            harmonize_text_subtree(elem)
            for sub in iter_elements(elem):
                if str(sub.tag).split("}")[-1].lower() in ("text", "tspan"):
                    handled_text.add(id(sub))

    # Second pass: shapes / groups / defs content.
    def in_defs(elem: ET.Element) -> bool:
        cur = ctx.parent_map.get(elem)
        while cur is not None:
            if str(cur.tag).split("}")[-1].lower() in ("defs", "clippath", "mask", "pattern"):
                return True
            cur = ctx.parent_map.get(cur)
        return False

    for elem in list(iter_elements(root)):
        if id(elem) in symbol_ancestor:
            continue
        tag = str(elem.tag).split("}")[-1].lower()
        if tag in ("style", "script", "metadata", "title", "desc"):
            continue
        eff = eff_map.get(id(elem), {})
        own = own_map.get(id(elem), {})
        sm = dict(inline_map.get(id(elem), {}))
        role_text = _role_text(elem, ctx)
        if tag == "text":
            continue
        if tag in ("tspan", "textpath"):
            if id(elem) not in handled_text:
                # Standalone tspan outside a handled text (rare): minimal styling.
                set_prop(elem, sm, "font-family", str(style_cfg["font_family"]))
                finalize_inline_style(elem, sm)
            continue
        if tag == "marker":
            for sub in iter_elements(elem):
                if sub is elem:
                    continue
                st = str(sub.tag).split("}")[-1].lower()
                if st in ("path", "polygon", "polyline", "circle", "rect", "line"):
                    sub.attrib["fill"] = pal["stroke"]
                    sub.attrib["stroke"] = "none"
            continue
        if tag == "stop":
            orig = eff.get("stop-color")
            c = parse_color(orig)
            target = pal["fill_light"]
            if c and c["kind"] == "hex":
                if color_luminance(c["hex"]) < 0.45 or color_hsv(c["hex"])[1] > 0.35:
                    target = pal["primary"]
                else:
                    target = pal["fill_light"]
            elem.attrib["stop-color"] = target
            continue
        if tag == "lineargradient" or tag == "radialgradient":
            continue
        if in_defs(elem) and tag not in ("path", "rect", "circle", "ellipse", "polygon", "polyline", "line"):
            continue
        if tag == "g" or tag == "svg":
            if "fill" in own:
                fo = parse_color(own["fill"])
                if fo and fo["kind"] == "hex":
                    set_prop(elem, sm, "fill", mapper.figure_fill(own["fill"], role_text, in_stage=id(elem) in stage_member_ids))
            if "stroke" in own:
                so = parse_color(own["stroke"])
                if so and so["kind"] == "hex":
                    set_prop(elem, sm, "stroke", mapper.figure_stroke(own["stroke"], role_text, kind="shape", in_asset=False))
            if "font-family" in own:
                set_prop(elem, sm, "font-family", str(style_cfg["font_family"]))
            finalize_inline_style(elem, sm)
            continue
        if tag == "image":
            href = elem.attrib.get("href") or elem.attrib.get(f"{{{XLINK_NS}}}href", "")
            if href and not href.startswith("data:") and not href.startswith(("http://", "https://")):
                # Embed external raster references so the output SVG is self-contained.
                cand = None
                for base in (Path(figure_name).parent, root.attrib.get("data-input-dir", ""), Path(".")):
                    if not base:
                        continue
                    cp = (Path(base) / href) if not Path(href).is_absolute() else Path(href)
                    if cp.exists():
                        cand = cp
                        break
                if cand is None:
                    cp = Path(href)
                    if cp.exists():
                        cand = cp
                if cand is not None:
                    uri = data_uri_for_file(cand)
                    if uri:
                        elem.attrib["href"] = uri
                        elem.attrib.pop(f"{{{XLINK_NS}}}href", None)
            continue
        if tag in ("rect", "circle", "ellipse", "polygon", "polyline", "path", "line"):
            is_bg = elem is bg_elem or id(elem) == id(bg_elem)
            is_stage_box = id(elem) in stage_main_rects
            in_stage = id(elem) in stage_member_ids
            orig_fill = eff.get("fill") if eff.get("fill") is not None else own.get("fill")
            orig_stroke = eff.get("stroke") if eff.get("stroke") is not None else own.get("stroke")
            if is_bg:
                if not elem.attrib.get("id"):
                    elem.attrib["id"] = "bg"
                elem.attrib.setdefault("data-role", "background")
                set_prop(elem, sm, "fill", pal["background"])
                set_prop(elem, sm, "stroke", "none")
                remove_prop(elem, sm, "stroke-width")
                for mk_attr in ("marker-start", "marker-mid", "marker-end"):
                    remove_prop(elem, sm, mk_attr)
            else:
                # Fill mapping.
                if tag in ("line", "polyline"):
                    pass
                elif orig_fill is not None and parse_color(orig_fill) and parse_color(orig_fill)["kind"] == "none":
                    set_prop(elem, sm, "fill", "none")
                elif orig_fill is None and tag in ("line", "polyline"):
                    pass
                else:
                    set_prop(elem, sm, "fill", mapper.figure_fill(orig_fill, role_text, is_stage_box=is_stage_box, in_stage=in_stage))
                # Stroke mapping.
                if tag in ("line", "polyline", "path") and has_substring(role_text, ("arrow", "connector", "flow", "link", "edge")):
                    kind = "connector"
                elif tag in ("path", "line", "polyline") and not in_stage and not (parse_color(orig_fill) and parse_color(orig_fill)["kind"] not in ("none",)):
                    kind = "connector"
                else:
                    kind = "shape"
                if is_stage_box:
                    set_prop(elem, sm, "stroke", pal["primary"])
                    set_prop(elem, sm, "stroke-width", _fmt_num(style_cfg["stroke_width"]))
                    set_prop(elem, sm, "stroke-linecap", "round")
                    set_prop(elem, sm, "stroke-linejoin", "round")
                    w = parse_float(elem.attrib.get("width", "0"), 0.0)
                    h = parse_float(elem.attrib.get("height", "0"), 0.0)
                    if tag == "rect" and w > 0 and h > 0:
                        r = min(float(style_cfg["corner_radius"]), w / 2.0, h / 2.0)
                        set_prop(elem, sm, "rx", _fmt_num(r))
                        set_prop(elem, sm, "ry", _fmt_num(r))
                else:
                    if orig_stroke is not None and parse_color(orig_stroke) and parse_color(orig_stroke)["kind"] == "none":
                        set_prop(elem, sm, "stroke", "none")
                    elif orig_stroke is not None:
                        set_prop(elem, sm, "stroke", mapper.figure_stroke(orig_stroke, role_text, kind=kind, in_asset=False))
                        set_prop(elem, sm, "stroke-width", _fmt_num(style_cfg["stroke_width"]))
                        set_prop(elem, sm, "stroke-linecap", "round")
                        set_prop(elem, sm, "stroke-linejoin", "round")
                    elif tag == "line":
                        set_prop(elem, sm, "stroke", mapper.figure_stroke("#1E293B", role_text, kind=kind))
                        set_prop(elem, sm, "stroke-width", _fmt_num(style_cfg["stroke_width"]))
                        set_prop(elem, sm, "stroke-linecap", "round")
                        set_prop(elem, sm, "stroke-linejoin", "round")
                # Drop meaningless stroke-width when the element has no stroke.
                cur_stroke = sm.get("stroke", elem.attrib.get("stroke"))
                if cur_stroke is None or (parse_color(cur_stroke) and parse_color(cur_stroke)["kind"] == "none"):
                    remove_prop(elem, sm, "stroke-width")
                # Corner radius on non-stage rectangles.
                if tag == "rect" and not is_stage_box and not is_bg:
                    w = parse_float(elem.attrib.get("width", "0"), 0.0)
                    h = parse_float(elem.attrib.get("height", "0"), 0.0)
                    if w > 4 and h > 4:
                        orig_rx = parse_float(eff.get("rx", elem.attrib.get("rx", "0")), 0.0)
                        r = min(float(style_cfg["corner_radius"]), w / 2.0, h / 2.0) if orig_rx > 0 or in_stage else 0.0
                        if r > 0:
                            set_prop(elem, sm, "rx", _fmt_num(r))
                            set_prop(elem, sm, "ry", _fmt_num(r))
                        else:
                            elem.attrib.pop("rx", None)
                            elem.attrib.pop("ry", None)
            # Arrow marker normalisation.
            for mk_attr in ("marker-start", "marker-mid", "marker-end"):
                if eff.get(mk_attr) or mk_attr in elem.attrib or mk_attr in own or mk_attr in sm:
                    set_prop(elem, sm, mk_attr, "url(#unified_arrow)")
                    rec["markers_unified"] += 1
            finalize_inline_style(elem, sm)
            continue
        if tag in ("foreignobject", "switch"):
            continue
        finalize_inline_style(elem, sm)

    # Remove <style> blocks (already inlined onto elements).
    for parent in list(iter_elements(root)):
        for child in list(parent):
            if isinstance(child.tag, str) and str(child.tag).split("}")[-1].lower() == "style":
                parent.remove(child)
                rec["css_blocks_removed"] += 1
            elif isinstance(child.tag, str) and str(child.tag).split("}")[-1].lower() == "script":
                parent.remove(child)

    # Ensure unified arrow marker exists when any marker is referenced, or always for consistency.
    has_markers = any("marker-" in k for elem in iter_elements(root) for k in elem.attrib.keys())
    if has_markers or any(s.attrib.get("marker-end") for s in iter_elements(root)):
        ensure_defs_and_marker(root, style_cfg)
    elif not any(str(c.tag).split("}")[-1].lower() == "defs" for c in list(root) if isinstance(c.tag, str)):
        ensure_defs_and_marker(root, style_cfg)

    root.attrib.pop("data-input-dir", None)
    rec["terms_applied"] = [{k: v for k, v in t.items() if k in ("source", "target", "before", "after", "id")} for t in terms_applied]
    rec["_stage_infos"] = stage_infos
    return rec


def _fmt_num(v: float) -> str:
    if abs(v - round(v)) < 1e-6:
        return str(int(round(v)))
    return f"{v:.4f}".rstrip("0").rstrip(".")


# ---------------------------------------------------------------------------
# Asset placement
# ---------------------------------------------------------------------------


def _find_text_elem_y(elem: ET.Element) -> Tuple[str, Optional[float]]:
    """Return ('y'|'dy', value) for shifting a text element."""
    if "y" in elem.attrib:
        return "y", parse_float(elem.attrib.get("y"), 0.0)
    return "y", None


def shift_text_elements(text_elems: Sequence[ET.Element], dy: float) -> None:
    for te in text_elems:
        if "y" in te.attrib:
            te.attrib["y"] = _fmt_num(parse_float(te.attrib["y"], 0.0) + dy)
        else:
            for child in te:
                if isinstance(child.tag, str) and "y" in child.attrib:
                    child.attrib["y"] = _fmt_num(parse_float(child.attrib["y"], 0.0) + dy)
                    break
            else:
                te.attrib["y"] = _fmt_num(dy)


def place_assets_for_figure(
    root: ET.Element,
    figure_name: str,
    requirements: List[Dict[str, Any]],
    artifacts: Dict[str, Dict[str, Any]],
    style_cfg: Dict[str, Any],
    defs: ET.Element,
) -> List[Dict[str, Any]]:
    """Insert <use>/<image> assets into stage boxes collision-free."""
    pal = style_palette(style_cfg)
    ctx = SvgStyleContext(root)
    stage_infos = detect_stage_boxes(root, ctx)
    stage_by_id = {id(s["elem"]): s for s in stage_infos}
    placed: List[Dict[str, Any]] = []
    embedded_symbols: Set[str] = set()
    for req in requirements:
        stage = req["stage_info"]
        stage_elem = stage["elem"]
        box = stage.get("bbox")
        if box is None or box[2] <= 0 or box[3] <= 0:
            box = (parse_float(stage_elem.attrib.get("x", "0")), parse_float(stage_elem.attrib.get("y", "0")), parse_float(stage_elem.attrib.get("width", "120")), parse_float(stage_elem.attrib.get("height", "80")))
        text_elems = stage.get("text_elems") or []
        text_boxes = []
        for te in text_elems:
            try:
                text_boxes.append(estimate_text_bbox(te, ctx))
            except Exception:
                continue
        # Build asset occurrence list.
        occurrences: List[Path] = []
        for a in req["assets"]:
            occurrences.extend([a] * max(1, int(req.get("count", 1))))
        n = len(occurrences)
        slots = layout_icons_in_box(box, text_boxes, n)
        # Collision avoidance fallback: shift text down if icon would overlap.
        collisions = 0
        if len(slots) == n and text_boxes:
            for i, slot in enumerate(slots):
                for tb in text_boxes:
                    if bbox_overlap(slot, tb, pad=1.5) > 0.5:
                        collisions += 1
            if collisions:
                # Shift texts down so they clear the top-most icon row.
                max_icon_bottom = max(s[1] + s[3] for s in slots)
                min_text_top = min(t[1] for t in text_boxes)
                delta = (max_icon_bottom + 4.0) - min_text_top
                max_text_bottom = max(t[1] + t[3] for t in text_boxes)
                if delta > 0 and max_text_bottom + delta <= box[1] + box[3] - 2:
                    shift_text_elements(text_elems, delta)
                    ctx2 = SvgStyleContext(root)
                    text_boxes = [estimate_text_bbox(te, ctx2) for te in text_elems]
                    new_slots = layout_icons_in_box(box, text_boxes, n)
                    if len(new_slots) == n:
                        slots = new_slots
                        collisions = 0
                        for slot in slots:
                            for tb in text_boxes:
                                if bbox_overlap(slot, tb, pad=1.5) > 0.5:
                                    collisions += 1
        if len(slots) != n:
            # Fallback: tile small icons at top-left.
            slots = []
            s = _clamp(min(box[2], box[3]) * 0.18, 8.0, 20.0)
            for i in range(n):
                slots.append((box[0] + 4 + i * (s + 2), box[1] + 4, s, s))
        # Determine container for insertion.
        tag = str(stage_elem.tag).split("}")[-1].lower()
        if tag == "g":
            container = stage_elem
            local_offset = (0.0, 0.0)
        else:
            parent = ctx.parent_map.get(stage_elem)
            container = parent if parent is not None else root
            local_offset = (0.0, 0.0)
        # Insertion index: after main rect (if direct child), else after first child.
        insert_idx = len(list(container))
        main_rect = stage.get("main_rect")
        if main_rect is not None and main_rect in list(container):
            insert_idx = list(container).index(main_rect) + 1
        elif len(list(container)) > 0:
            insert_idx = min(1, len(list(container)))
        for i, (slot, asset_path) in enumerate(zip(slots, occurrences)):
            artifact = artifacts.get(asset_path.name.lower())
            if artifact is None:
                continue
            x, y, w, h = slot
            if artifact["kind"] == "svg":
                sym_id = artifact["symbol_id"]
                if sym_id not in embedded_symbols:
                    if not any(isinstance(c.tag, str) and c.attrib.get("id") == sym_id for c in list(defs)):
                        defs.append(copy.deepcopy(artifact["symbol"]))
                    for d in artifact.get("defs") or []:
                        did = d.attrib.get("id", "")
                        if did and not any(isinstance(c.tag, str) and c.attrib.get("id") == did for c in list(defs)):
                            defs.append(copy.deepcopy(d))
                    embedded_symbols.add(sym_id)
                use_el = ET.Element(
                    f"{{{SVG_NS}}}use",
                    {
                        "href": f"#{sym_id}",
                        f"{{{XLINK_NS}}}href": f"#{sym_id}",
                        "x": _fmt_num(x),
                        "y": _fmt_num(y),
                        "width": _fmt_num(w),
                        "height": _fmt_num(h),
                        "preserveAspectRatio": "xMidYMid meet",
                        "data-reused-asset": artifact["file"],
                        "data-asset-symbol": sym_id,
                    },
                )
                container.insert(min(insert_idx, len(list(container))), use_el)
                insert_idx += 1
                placed.append(
                    {
                        "figure": figure_name,
                        "stage": stage.get("name") or stage.get("id"),
                        "stage_id": stage.get("id", ""),
                        "asset": artifact["file"],
                        "symbol_id": sym_id,
                        "kind": "svg",
                        "x": round(x, 2),
                        "y": round(y, 2),
                        "width": round(w, 2),
                        "height": round(h, 2),
                        "box": [round(v, 2) for v in box],
                        "text_bboxes": [[round(v, 2) for v in tb] for tb in text_boxes],
                        "collisions": collisions,
                        "source": req.get("source", ""),
                    }
                )
            else:
                img_el = ET.Element(
                    f"{{{SVG_NS}}}image",
                    {
                        "href": artifact["data_uri"],
                        "x": _fmt_num(x),
                        "y": _fmt_num(y),
                        "width": _fmt_num(w),
                        "height": _fmt_num(h),
                        "preserveAspectRatio": "xMidYMid meet",
                        "data-reused-asset": artifact["file"],
                        "data-asset-kind": "raster",
                    },
                )
                # If the original asset was SVG, xlink:href is not needed for data URIs.
                container.insert(min(insert_idx, len(list(container))), img_el)
                insert_idx += 1
                placed.append(
                    {
                        "figure": figure_name,
                        "stage": stage.get("name") or stage.get("id"),
                        "stage_id": stage.get("id", ""),
                        "asset": artifact["file"],
                        "symbol_id": "",
                        "kind": "raster",
                        "x": round(x, 2),
                        "y": round(y, 2),
                        "width": round(w, 2),
                        "height": round(h, 2),
                        "box": [round(v, 2) for v in box],
                        "text_bboxes": [[round(v, 2) for v in tb] for tb in text_boxes],
                        "collisions": collisions,
                        "source": req.get("source", ""),
                    }
                )
    return placed


# ---------------------------------------------------------------------------
# XML serialisation with text-safe indentation
# ---------------------------------------------------------------------------

TEXT_SENSITIVE_TAGS = {"text", "tspan", "textpath", "title", "desc", "style", "script"}


def indent_svg_tree(elem: ET.Element, level: int = 0, space: str = "  ") -> None:
    """Indent structural elements without injecting whitespace into text/tspan content."""
    tag = str(elem.tag).split("}")[-1].lower() if isinstance(elem.tag, str) else ""
    children = [c for c in list(elem) if isinstance(c.tag, str)]
    if not children:
        return
    if tag in TEXT_SENSITIVE_TAGS:
        for child in children:
            indent_svg_tree(child, level + 1, space)
        return
    if elem.text is None or not elem.text.strip():
        elem.text = "\n" + space * (level + 1)
    for i, child in enumerate(children):
        indent_svg_tree(child, level + 1, space)
        if child.tail is None or not child.tail.strip():
            child.tail = "\n" + space * (level + 1 if i < len(children) - 1 else level)
    # Remove indentation before the closing tag.
    if children and (children[-1].tail is None or children[-1].tail.strip() == ""):
        children[-1].tail = "\n" + space * level


def serialize_svg(root: ET.Element) -> str:
    # Custom indent only: ET.indent would inject whitespace between <tspan> children
    # of <text> elements and corrupt mixed text content (e.g. "Affinity"+"Capture").
    indent_svg_tree(root, 0)
    text = ET.tostring(root, encoding="unicode")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + text + "\n"


# ---------------------------------------------------------------------------
# Overview SVG builder
# ---------------------------------------------------------------------------


def build_overview_svg(
    items: Sequence[Tuple[Path, str]],
    out_path: Path,
    style_cfg: Dict[str, Any],
) -> bool:
    pal = style_palette(style_cfg)
    imgs: List[Tuple[Path, str, int, int, str]] = []
    for p, label in items:
        p = Path(p)
        if not p.exists():
            continue
        dims = image_dimensions(p) or (800, 400)
        uri = data_uri_for_file(p)
        if uri:
            imgs.append((p, label, dims[0], dims[1], uri))
    if not imgs:
        return False
    max_w = 1600
    pad = 24
    label_h = 30
    gap = 18
    title_h = 44
    inner_w = max_w - 2 * pad
    panels = []
    total_h = pad + title_h
    for p, label, w, h, uri in imgs:
        ph = int(round(h * inner_w / w)) if w else 400
        panels.append((label, uri, inner_w, ph))
        total_h += label_h + ph + gap
    total_h += pad
    root = ET.Element(f"{{{SVG_NS}}}svg", {"viewBox": f"0 0 {max_w} {total_h}", "width": str(max_w), "height": str(total_h), "data-role": "series-overview"})
    ET.SubElement(root, f"{{{SVG_NS}}}rect", {"x": "0", "y": "0", "width": str(max_w), "height": str(total_h), "fill": pal["background"]})
    ET.SubElement(root, f"{{{SVG_NS}}}text", {"x": str(pad), "y": str(pad + 24), "font-family": str(style_cfg["font_family"]), "font-size": str(style_cfg["title_font_size"]), "font-weight": str(style_cfg.get("title_font_weight", "700")), "fill": pal["text"]}).text = "Unified figure series overview"
    y = pad + title_h
    for label, uri, w, h in panels:
        ET.SubElement(root, f"{{{SVG_NS}}}text", {"x": str(pad), "y": str(y + 18), "font-family": str(style_cfg["font_family"]), "font-size": str(style_cfg["label_font_size"]), "fill": pal["text"]}).text = label
        y += label_h
        ET.SubElement(root, f"{{{SVG_NS}}}image", {"href": uri, "x": str(pad), "y": str(y), "width": str(w), "height": str(h), "preserveAspectRatio": "xMidYMid meet"})
        y += h + gap
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(serialize_svg(root), encoding="utf-8")
    return True


# ---------------------------------------------------------------------------
# Main unification driver
# ---------------------------------------------------------------------------


def load_or_run_inspection(
    case_json: Path,
    input_root: Optional[Path],
    task_md: Optional[Path],
    work_dir: Path,
    inspection_path: Optional[Path],
    reuse_config: Optional[Path],
    reuse_mapping: Optional[Path],
) -> Dict[str, Any]:
    if inspection_path and inspection_path.exists():
        report = load_json_if_exists(inspection_path)
        if isinstance(report, dict) and report.get("series_figures") is not None and report.get("case_id"):
            # Make sure files still exist for keys we need; add helper fields if missing.
            if "normalized_contract" not in report:
                raw = report.get("output_contract")
                report["normalized_contract"] = normalize_contract(
                    raw,
                    case_data=report.get("case_data") or {},
                    task_text="",
                    series_names=[f.get("name", "") for f in report.get("series_figures") or []],
                    output_dir=None,
                )
            return report
    return run_inspection(
        case_json,
        task_md_path=task_md,
        input_root=input_root,
        output_dir=None,
        reuse_config=reuse_config,
        reuse_mapping=reuse_mapping,
        bootstrap=False,
        out_path=None,
        profile_out=None,
    )


def unify_case(
    case_json: Path,
    input_root: Optional[Path] = None,
    task_md: Optional[Path] = None,
    output_dir: Optional[Path] = None,
    work_dir: Optional[Path] = None,
    inspection_path: Optional[Path] = None,
    reuse_config: Optional[Path] = None,
    reuse_mapping: Optional[Path] = None,
    render_png: bool = True,
    merge_existing: bool = True,
) -> Dict[str, Any]:
    case_json = Path(case_json)
    case_data_raw = load_json_if_exists(case_json) or {}
    case_id_hint = str(case_data_raw.get("case_id") or case_json.parent.name)
    output_dir = Path(output_dir) if output_dir else Path("/app/output")
    work_dir = Path(work_dir) if work_dir else Path("/app/work")
    output_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    if input_root is None:
        input_root = case_json.parent
    input_root = Path(input_root)

    # Auto-detect reuse config/mapping from a previous run in the same output dir/work dir.
    existing_result = load_json_if_exists(output_dir / "result.json")
    same_case_prior = not existing_result or str(existing_result.get("case_id", "")) in ("", case_id_hint)
    auto_reuse_config: Optional[Path] = reuse_config
    auto_reuse_mapping: Optional[Path] = reuse_mapping
    if same_case_prior:
        for cand in (output_dir / "reusable_style_config.json", work_dir / "reusable_style_config.json"):
            if auto_reuse_config is None and cand.exists():
                cd = load_json_if_exists(cand)
                meta_c = cd.get("_meta") if isinstance(cd, dict) and isinstance(cd.get("_meta"), dict) else {}
                # Never treat the Step-1 bootstrap fallback config as a confirmed prior config.
                if isinstance(cd, dict) and not meta_c.get("bootstrap_fallback") and str(meta_c.get("source", "")) != "bootstrap_fallback":
                    auto_reuse_config = cand
        for cand in (output_dir / "asset_stage_mapping.json", work_dir / "asset_stage_mapping.json"):
            if auto_reuse_mapping is None and cand.exists():
                md = load_json_if_exists(cand)
                # Never treat the Step-1 bootstrap fallback mapping as a prior mapping.
                if isinstance(md, dict) and not md.get("bootstrap_fallback"):
                    auto_reuse_mapping = cand

    report = load_or_run_inspection(case_json, input_root, task_md, work_dir, inspection_path, auto_reuse_config, auto_reuse_mapping)
    # If a prior config was auto-detected and the case has no style file, re-normalise with reuse precedence.
    discovered = discover_inputs(
        case_json,
        input_root=input_root,
        task_md_path=task_md,
        reuse_config_hint=auto_reuse_config,
        reuse_mapping_hint=auto_reuse_mapping,
    )
    case_data = discovered["case_data"]
    case_id = str(report.get("case_id") or case_data.get("case_id") or case_id_hint)
    task_text = discovered["task_text"]
    series_names = [f.get("name") for f in report.get("series_figures") or []]
    raw_style = None
    if discovered["style_path"]:
        sp = Path(discovered["style_path"])
        raw_style = load_json_if_exists(sp) if sp.suffix.lower() == ".json" else None
        if raw_style is None and sp.suffix.lower() in (".yaml", ".yml"):
            from series_common import load_yaml_file

            raw_style = load_yaml_file(sp)
    reuse_data = discovered.get("reuse_config_data")
    if not isinstance(reuse_data, dict) and auto_reuse_config and Path(auto_reuse_config).exists():
        reuse_data = load_json_if_exists(Path(auto_reuse_config))
    reuse_mapping_data = discovered.get("reuse_mapping_data")
    if not isinstance(reuse_mapping_data, dict) and auto_reuse_mapping and Path(auto_reuse_mapping).exists():
        reuse_mapping_data = load_json_if_exists(Path(auto_reuse_mapping))
    # Do not auto-apply reuse when a fresh style.json exists and no explicit reuse was requested.
    reuse_explicit = reuse_config is not None
    # Multi-turn: a confirmed prior config (auto-detected in output/work and never a
    # Step-1 bootstrap fallback) takes precedence even when the new turn re-supplies
    # a style.json — confirmed rules persist until the user explicitly starts fresh.
    reuse_is_auto = (not reuse_explicit) and isinstance(reuse_data, dict) and (auto_reuse_config is not None or not discovered["style_path"])
    reuse_used = isinstance(reuse_data, dict) and (reuse_explicit or reuse_is_auto or report.get("reuse_config_path") is not None)
    if not reuse_used:
        reuse_data = None
    # Style origins handled during inspection (inline case.json style block, reference-image
    # palette sampling, figure-inferred palette) are re-applied here when no style file/reuse exists.
    if not isinstance(raw_style, dict) and not isinstance(reuse_data, dict):
        for _sk in ("style", "style_spec", "styleSpec", "design_tokens", "designTokens", "theme", "tokens", "visual_style", "style_rules"):
            _sv = case_data.get(_sk)
            if isinstance(_sv, dict) and _sv:
                raw_style = _sv
                break
        if not isinstance(raw_style, dict) and isinstance(report.get("style_spec"), dict):
            _rep_src = str(report.get("style_source") or "")
            if _rep_src in ("inferred", "reference_image", "case_inline_style", "defaults"):
                raw_style = report["style_spec"]
    source = "reuse_config" if reuse_used else (Path(discovered["style_path"]).name if discovered["style_path"] else report.get("style_source", "defaults"))
    style_cfg = normalize_style_spec(
        raw_style if isinstance(raw_style, dict) else None,
        reuse_data if isinstance(reuse_data, dict) else None,
        case_id=case_id,
        source=source,
        raw_style_path=str(discovered["style_path"]) if discovered["style_path"] else "",
    )
    pal = style_palette(style_cfg)

    # Contract (re-normalise with fresh inputs).
    extra_contracts = []
    for p in discovered.get("contract_paths") or []:
        d = load_json_if_exists(Path(p))
        if d is not None:
            extra_contracts.append(d)
    raw_contract = case_data.get("output_contract")
    if raw_contract is None:
        for key in ("contract", "output_spec", "deliverables", "expected_outputs", "required_outputs"):
            if case_data.get(key) is not None:
                raw_contract = case_data[key]
                break
    if raw_contract is None and extra_contracts:
        raw_contract = extra_contracts.pop(0)
    normalized_contract = normalize_contract(
        raw_contract,
        case_data=case_data,
        task_text=task_text,
        series_names=series_names,
        extra_contracts=extra_contracts,
        output_dir=output_dir,
    )
    report["normalized_contract"] = normalized_contract
    report["output_contract"] = raw_contract if raw_contract is not None else {}
    report["style_spec"] = style_cfg
    report["style_source"] = style_cfg.get("_meta", {}).get("source", source)
    report["reuse_config_path"] = str(auto_reuse_config) if auto_reuse_config and reuse_used else None
    report["reuse_mapping_path"] = str(auto_reuse_mapping) if auto_reuse_mapping else None
    report["assets_map"] = discovered.get("assets_map")
    report["assets_map_path"] = str(discovered["assets_map_path"]) if discovered["assets_map_path"] else None
    report["referenced_assets"] = discovered.get("referenced_assets", [])
    report["terms"] = [{"source": s, "target": t} for s, t in extract_term_rules(load_terms_csv(discovered["terms_path"]) if discovered["terms_path"] else [])]

    plan = build_output_plan(report, output_dir, require_png=render_png or (normalized_contract.get("require_png", False)))
    if not render_png:
        plan["require_png"] = False
    unmatched_contract_paths = list(plan.get("unmatched_contract_figures") or []) + list(plan.get("unmatched_contract_previews") or [])

    terms_rows = load_terms_csv(discovered["terms_path"]) if discovered["terms_path"] else []
    term_rules = extract_term_rules(terms_rows)
    if isinstance(case_data.get("terms"), dict):
        for k, v in case_data["terms"].items():
            if isinstance(v, str) and k and v:
                term_rules.append((str(k), v))
    term_rules = sorted(list(dict.fromkeys(term_rules)), key=lambda x: len(x[0]), reverse=True)

    # Reuse mapping prior bindings.
    prior_stage_bindings, prior_figure_bindings = extract_prior_bindings(reuse_mapping_data)
    assets_map = discovered.get("assets_map")
    bindings = collect_asset_bindings(assets_map)
    # Cross-turn asset cache: keep a copy of every input asset so a later turn that
    # does not resend the asset files can still resolve them from <work>/asset_cache.
    asset_cache_dir = work_dir / "asset_cache"
    try:
        asset_cache_dir.mkdir(parents=True, exist_ok=True)
        cache_sources: List[Path] = []
        for ap in list(discovered.get("asset_svgs") or []):
            try:
                cache_sources.append(Path(ap))
            except Exception:
                pass
        for r in report.get("raster_inputs") or []:
            if isinstance(r, dict) and r.get("kind") == "asset":
                cache_sources.append(Path(r.get("path", "")))
        for ap_p in cache_sources:
            try:
                if ap_p.is_file():
                    dst = asset_cache_dir / ap_p.name
                    if not dst.exists():
                        shutil.copyfile(ap_p, dst)
            except OSError:
                pass
    except OSError:
        pass
    asset_index = build_asset_index(discovered, input_root, assets_map, discovered.get("referenced_assets") or [], report.get("raster_inputs") or [], cache_dir=asset_cache_dir)
    # If an incremental turn has no assets_map but a prior mapping, build bindings from prior stage map.
    if not bindings and prior_stage_bindings:
        for stage_key, alist in prior_stage_bindings.items():
            for a in alist:
                if Path(a).name.lower() in asset_index or Path(a).stem.lower() in asset_index:
                    bindings.append({"figure": None, "stage": stage_key, "assets": [a], "count": 1, "source": "reuse_mapping"})

    # Build asset artifacts lazily (one per asset file referenced by requirements).
    artifacts: Dict[str, Dict[str, Any]] = {}
    artifact_errors: List[str] = []
    def get_artifact(path: Path) -> Optional[Dict[str, Any]]:
        key = path.name.lower()
        if key in artifacts:
            return artifacts[key]
        stem = path.stem
        sym_id = "asset_" + re.sub(r"[^A-Za-z0-9_\-]", "_", stem)
        art = load_asset_artifact(path, sym_id, style_cfg, PaletteMapper(style_cfg))
        if art is None:
            artifact_errors.append(f"failed to load asset {path.name}")
            return None
        artifacts[key] = art
        return art

    figure_inputs = {f["name"]: f for f in report.get("series_figures") or []}
    unified_records: List[Dict[str, Any]] = []
    figure_details: List[Dict[str, Any]] = []
    assets_used: Dict[str, Dict[str, Any]] = {}
    mapping_figure_bindings: Dict[str, Dict[str, Any]] = {}
    mapping_stage_mapping: Dict[str, Dict[str, str]] = {}
    unresolved_all: List[Dict[str, Any]] = []
    all_stage_infos: List[Tuple[str, List[Dict[str, Any]]]] = []
    all_warnings: List[str] = []
    all_terms: List[Dict[str, Any]] = []
    if unmatched_contract_paths:
        all_warnings.append(
            f"output_contract declares {len(unmatched_contract_paths)} figure/preview path(s) with no matching input figure: {unmatched_contract_paths}; they are not fabricated and will be reported as missing by validation."
        )
    prior_asset_usage: Dict[str, List[Dict[str, Any]]] = {}
    prior_assets_meta: Dict[str, Dict[str, Any]] = {}
    if isinstance(reuse_mapping_data, dict):
        for aname, ainfo in (reuse_mapping_data.get("assets") or {}).items():
            if isinstance(ainfo, dict):
                prior_assets_meta[str(aname)] = ainfo
                for use in ainfo.get("used_in") or []:
                    if isinstance(use, dict) and use.get("figure"):
                        prior_asset_usage.setdefault(str(use["figure"]), []).append(
                            {
                                "asset": ainfo.get("file", aname),
                                "stage": use.get("stage", ""),
                                "symbol_id": ainfo.get("symbol_id", ""),
                                "count": int(use.get("count", 1) or 1),
                            }
                        )

    tools_used: Set[str] = set()

    for fig_plan in plan.get("figures", []):
        sname = fig_plan["input_name"]
        info = figure_inputs.get(sname, {})
        src_path = Path(info.get("path")) if info.get("path") else None
        if src_path is None or not src_path.exists():
            all_warnings.append(f"Input figure not found for {sname}; skipped.")
            continue
        root, tree, err = parse_svg_tree(src_path)
        if root is None:
            all_warnings.append(f"Failed to parse {sname}: {err}; copied raw input as fallback.")
            out_svg = Path(fig_plan["svg_path"])
            out_svg.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src_path, out_svg)
            continue
        root.attrib["data-input-dir"] = str(src_path.parent)
        rec = harmonize_figure(root, style_cfg, term_rules, sname)
        stage_infos = rec.pop("_stage_infos", [])
        all_stage_infos.append((sname, stage_infos))
        all_terms.extend(rec.get("terms_applied", []))

        # Resolve and place assets.
        requirements, unresolved = resolve_asset_requirements(
            sname,
            stage_infos,
            bindings,
            asset_index,
            prior_stage_bindings,
            prior_figure_bindings,
            allow_inference=not bindings,
        )
        unresolved_all.extend(unresolved)
        # Load artifacts and filter failed.
        valid_reqs: List[Dict[str, Any]] = []
        for req in requirements:
            ok_assets = []
            for ap in req["assets"]:
                art = get_artifact(ap)
                if art is not None:
                    ok_assets.append(ap)
            if ok_assets:
                req2 = dict(req)
                req2["assets"] = ok_assets
                valid_reqs.append(req2)
        defs = ensure_defs_and_marker(root, style_cfg)
        placed = place_assets_for_figure(root, sname, valid_reqs, artifacts, style_cfg, defs) if valid_reqs else []

        # Record mapping & assets used.
        fbind: Dict[str, Any] = {}
        fstage: Dict[str, List[str]] = {}
        for p in placed:
            stage_key = p.get("stage_id") or p.get("stage") or ""
            asset_file = p["asset"]
            sym_id = p.get("symbol_id") or ""
            entry = fbind.setdefault(stage_key, {"asset": asset_file, "symbol_id": sym_id, "occurrences": 0, "kind": p.get("kind", "svg"), "assets": [], "placements": []})
            sub = next((a for a in entry["assets"] if a["asset"] == asset_file), None)
            if sub is None:
                sub = {"asset": asset_file, "symbol_id": sym_id, "kind": p.get("kind", "svg"), "occurrences": 0, "placements": []}
                entry["assets"].append(sub)
            entry["occurrences"] += 1
            sub["occurrences"] += 1
            placement = {"x": p["x"], "y": p["y"], "width": p["width"], "height": p["height"], "collisions": p.get("collisions", 0)}
            entry["placements"].append(dict(placement, asset=asset_file))
            sub["placements"].append(placement)
            fstage.setdefault(stage_key, [])
            if asset_file not in fstage[stage_key]:
                fstage[stage_key].append(asset_file)
            akey = Path(asset_file).stem
            art_meta = artifacts.get(asset_file.lower()) or {}
            au = assets_used.setdefault(
                akey,
                {
                    "file": asset_file,
                    "symbol_id": sym_id,
                    "kind": p.get("kind", "svg"),
                    "viewBox": art_meta.get("viewBox"),
                    "recolored": bool(art_meta.get("recolored", False)),
                    "used_in": [],
                },
            )
            use_stage = stage_key or p.get("stage")
            if not any(u.get("figure") == sname and u.get("stage") == use_stage for u in au["used_in"]):
                au["used_in"].append({"figure": sname, "stage": use_stage, "count": 1})
            else:
                for u in au["used_in"]:
                    if u.get("figure") == sname and u.get("stage") == use_stage:
                        u["count"] = u.get("count", 1) + 1
        if fbind:
            mapping_figure_bindings[sname] = fbind
        if fstage:
            mapping_stage_mapping[sname] = {k: (v[0] if len(v) == 1 else v) for k, v in fstage.items()}

        # Serialise and write SVG.
        out_svg = Path(fig_plan["svg_path"])
        out_svg.parent.mkdir(parents=True, exist_ok=True)
        out_svg.write_text(serialize_svg(root), encoding="utf-8")

        # Render PNG.
        png_path = Path(fig_plan["png_path"])
        png_ok = False
        png_backend = ""
        if png_path.exists():
            png_path.unlink()
        if render_png or fig_plan.get("contract_png"):
            ok, backend, meta = svg_raster.render_svg_to_png(out_svg, png_path, background=pal["background"])
            png_ok = ok
            png_backend = backend
            if ok:
                tools_used.add(backend)
            else:
                all_warnings.append(f"PNG preview rendering failed for {sname}: {meta}")
        if not png_ok:
            png_path = None

        # Post-inspection of the unified figure for evidence.
        from series_common import inspect_svg_detailed

        out_info = inspect_svg_detailed(out_svg)
        detail = {
            "figure": sname,
            "input": str(src_path),
            "output_svg": str(out_svg),
            "output_svg_rel": fig_plan["rel_svg"],
            "output_png": str(png_path) if png_path else "",
            "output_png_rel": str(png_path.relative_to(output_dir)).replace("\\", "/") if png_path else "",
            "viewBox": out_info.get("viewBox"),
            "orientation": out_info.get("orientation"),
            "input_orientation": info.get("orientation"),
            "stage_count": out_info.get("stage_or_node_count"),
            "input_stage_count": info.get("stage_or_node_count"),
            "text_count": out_info.get("text_count"),
            "input_text_count": info.get("text_count"),
            "texts": out_info.get("texts", []),
            "fonts": out_info.get("fonts", []),
            "colors": out_info.get("colors", []),
            "fills": out_info.get("fills", []),
            "strokes": out_info.get("strokes", []),
            "stroke_widths": out_info.get("stroke_widths", []),
            "background": out_info.get("background"),
            "assets_placed": placed,
            "terms_applied": rec.get("terms_applied", []),
            "css_blocks_removed": rec.get("css_blocks_removed", 0),
            "css_rules_inlined": rec.get("css_rules_inlined", 0),
            "markers_unified": rec.get("markers_unified", 0),
            "background_added": rec.get("background_added", False),
            "png_backend": png_backend,
            "source": "input",
        }
        figure_details.append(detail)
        unified_records.append(
            {
                "input": str(src_path),
                "output_svg": str(out_svg),
                "output_png": str(png_path) if png_path else "",
                "terms_applied": rec.get("terms_applied", []),
                "assets_placed": placed,
                "warnings": rec.get("warnings", []),
            }
        )

    # ------------------------------------------------------------------
    # Multi-turn merge: keep previously unified figures in the same output dir.
    # ------------------------------------------------------------------
    # Diagnostic: global assets_map stage keys that matched no stage in any figure.
    if bindings:
        already_unresolved = {(str(u.get("stage", "")), str(u.get("figure", ""))) for u in unresolved_all}
        for entry in bindings:
            if entry.get("figure") is not None:
                continue
            stage_key = str(entry.get("stage", ""))
            if stage_key in ("*", ""):
                continue
            matched_any = False
            for _, sis in all_stage_infos:
                if any(_stage_matches(st, stage_key) for st in sis):
                    matched_any = True
                    break
            if not matched_any and (stage_key, "*") not in already_unresolved:
                unresolved_all.append(
                    {
                        "figure": "*",
                        "stage": stage_key,
                        "reason": "stage key matched no stage in any figure",
                        "missing_assets": [],
                        "source": entry.get("source", "assets_map"),
                    }
                )

    prior_figures: List[Dict[str, Any]] = []
    current_svg_paths = {str(Path(f["svg_path"]).resolve()) for f in plan.get("figures", [])}
    if merge_existing and same_case_prior:
        candidate_dirs: Set[Path] = {Path(f["svg_path"]).parent for f in plan.get("figures", [])}
        for cf in normalized_contract.get("files") or []:
            if cf.get("kind") == "svg" and cf.get("role") != "overview":
                candidate_dirs.add((output_dir / cf["path"]).parent)
        candidate_dirs.add(output_dir / "series")
        candidates: List[Path] = []
        if isinstance(existing_result, dict):
            for p in existing_result.get("unified_figures") or []:
                pp = Path(p) if Path(p).is_absolute() else output_dir / p
                if pp.exists() and pp.suffix.lower() == ".svg":
                    candidates.append(pp)
        for d in sorted(candidate_dirs):
            if d.exists() and d.is_dir():
                for pp in sorted(d.glob("*.svg")):
                    candidates.append(pp)
        seen_prior: Set[str] = set()
        for pp in candidates:
            try:
                rp = str(pp.resolve())
            except OSError:
                continue
            if rp in current_svg_paths or rp in seen_prior:
                continue
            if not str(pp).startswith(str(output_dir.resolve())):
                continue
            stem_low = pp.stem.lower()
            if any(k in stem_low for k in ("overview", "contact", "combined", "sheet", "all")):
                continue
            seen_prior.add(rp)
            from series_common import inspect_svg_detailed

            pinfo = inspect_svg_detailed(pp)
            png_path = pp.with_suffix(".png")
            png_ok = False
            if not png_path.exists() and render_png:
                ok, backend, meta = svg_raster.render_svg_to_png(pp, png_path, background=pal["background"])
                if ok:
                    tools_used.add(backend)
            if png_path.exists():
                png_ok = True
            # Prior assets from reuse mapping / use elements.
            placed_prior: List[Dict[str, Any]] = []
            pfb = prior_figure_bindings.get(_norm_key(pp.name), {})
            for st_key, alist in pfb.items():
                for a in alist:
                    placed_prior.append({"figure": pp.name, "stage": st_key, "asset": Path(a).name, "kind": "svg" if str(a).lower().endswith(".svg") else "raster", "source": "prior_output"})
            for u in iter_elements(parse_svg_tree(pp)[0]) if parse_svg_tree(pp)[0] is not None else []:
                if str(u.tag).split("}")[-1].lower() == "use":
                    af = u.attrib.get("data-reused-asset", "")
                    if af and not any(p["asset"] == af for p in placed_prior):
                        placed_prior.append({"figure": pp.name, "stage": "", "asset": af, "kind": "svg", "source": "prior_output"})
            prior_figures.append(
                {
                    "figure": pp.name,
                    "input": "",
                    "output_svg": str(pp),
                    "output_svg_rel": str(pp.relative_to(output_dir)).replace("\\", "/"),
                    "output_png": str(png_path) if png_ok else "",
                    "output_png_rel": str(png_path.relative_to(output_dir)).replace("\\", "/") if png_ok else "",
                    "viewBox": pinfo.get("viewBox"),
                    "orientation": pinfo.get("orientation"),
                    "stage_count": pinfo.get("stage_or_node_count"),
                    "input_stage_count": pinfo.get("stage_or_node_count"),
                    "text_count": pinfo.get("text_count"),
                    "input_text_count": pinfo.get("text_count"),
                    "texts": pinfo.get("texts", []),
                    "fonts": pinfo.get("fonts", []),
                    "colors": pinfo.get("colors", []),
                    "fills": pinfo.get("fills", []),
                    "strokes": pinfo.get("strokes", []),
                    "stroke_widths": pinfo.get("stroke_widths", []),
                    "background": pinfo.get("background"),
                    "assets_placed": placed_prior,
                    "terms_applied": [],
                    "source": "prior_output",
                    "png_backend": "existing" if png_path.exists() else "",
                }
            )
            # Carry prior mapping info into assets_used.
            for u in prior_asset_usage.get(pp.name, []):
                akey = Path(str(u.get("asset", ""))).stem
                if akey:
                    au = assets_used.setdefault(
                        akey,
                        {
                            "file": Path(str(u["asset"])).name,
                            "symbol_id": u.get("symbol_id", ""),
                            "kind": "svg" if str(u["asset"]).lower().endswith(".svg") else "raster",
                            "viewBox": None,
                            "recolored": False,
                            "used_in": [],
                        },
                    )
                    if not any(x.get("figure") == pp.name and x.get("stage") == u.get("stage") for x in au["used_in"]):
                        au["used_in"].append({"figure": pp.name, "stage": u.get("stage"), "count": int(u.get("count", 1) or 1)})
            # Copy prior figure bindings to mapping (preserve original stage keys & multi-asset entries).
            raw_fb: Dict[str, Any] = {}
            raw_sm: Dict[str, Any] = {}
            if isinstance(reuse_mapping_data, dict):
                fb_all = reuse_mapping_data.get("figure_bindings")
                if isinstance(fb_all, dict) and isinstance(fb_all.get(pp.name), dict):
                    raw_fb = fb_all[pp.name]
                sm_all = reuse_mapping_data.get("stage_mapping")
                if isinstance(sm_all, dict) and isinstance(sm_all.get(pp.name), dict):
                    raw_sm = sm_all[pp.name]
            fk = _norm_key(pp.name)
            if not raw_fb and fk in prior_figure_bindings:
                raw_fb = {stage: alist for stage, alist in prior_figure_bindings[fk].items()}
            if not raw_sm and fk in prior_figure_bindings:
                raw_sm = {stage: (alist[0] if len(alist) == 1 else list(alist)) for stage, alist in prior_figure_bindings[fk].items()}
            for stage_key, spec in raw_fb.items():
                entry, stage_val = normalize_mapping_entry(str(stage_key), spec, source="prior_output")
                if entry["asset"]:
                    mapping_figure_bindings.setdefault(pp.name, {})[str(stage_key)] = entry
                    mapping_stage_mapping.setdefault(pp.name, {})[str(stage_key)] = stage_val
            for stage_key, val in raw_sm.items():
                if str(stage_key) not in mapping_stage_mapping.get(pp.name, {}):
                    mapping_stage_mapping.setdefault(pp.name, {})[str(stage_key)] = val
    if prior_figures:
        figure_details.extend(prior_figures)
        for pf in prior_figures:
            unified_records.append({"input": "", "output_svg": pf["output_svg"], "output_png": pf["output_png"], "terms_applied": [], "assets_placed": pf["assets_placed"], "warnings": [], "source": "prior_output"})
        # Multi-turn series: keep series figures in natural alphabetical order.
        figure_details.sort(key=lambda fd: str(fd.get("figure", "")).lower())
        unified_records.sort(key=lambda r: str(r.get("output_svg", "")).lower())

    # ------------------------------------------------------------------
    # Contact sheet + overview SVG/PNG
    # ------------------------------------------------------------------
    contact_sheet_path: Optional[Path] = None
    contact_candidates: List[Path] = []
    for p in plan.get("overview_pngs") or []:
        contact_candidates.append(Path(p))
    if not contact_candidates:
        contact_candidates.append(output_dir / "qa" / "contact_sheet.png")
    if figure_details and render_png:
        items = []
        for fd in figure_details:
            if fd.get("output_png") and Path(fd["output_png"]).exists():
                label = f"{fd['figure']}  ·  {fd.get('orientation', '')}  ·  stages {fd.get('stage_count', '?')}  ·  texts {fd.get('text_count', '?')}"
                items.append((Path(fd["output_png"]), label))
        if items:
            for cp in contact_candidates:
                ok, meta = svg_raster.compose_contact_sheet(items, cp, title=f"Series overview — {case_id}")
                if ok:
                    contact_sheet_path = cp
                    if cp not in (plan.get("overview_pngs") or []):
                        # Also keep canonical qa/contact_sheet.png even when contract places overview elsewhere.
                        canon = output_dir / "qa" / "contact_sheet.png"
                        if canon != cp:
                            svg_raster.compose_contact_sheet(items, canon, title=f"Series overview — {case_id}")
                    break
    # overview SVG(s) (embed rendered previews)
    overview_svgs: List[str] = []
    for es in plan.get("extra_svgs") or []:
        items = [(Path(fd["output_png"]), fd["figure"]) for fd in figure_details if fd.get("output_png") and Path(fd["output_png"]).exists()]
        if items and build_overview_svg(items, Path(es["path"]), style_cfg):
            overview_svgs.append(str(es["path"]))
        else:
            all_warnings.append(f"Could not build overview SVG {es['path']} (no rendered previews).")

    # ------------------------------------------------------------------
    # Configs, mapping, prompts placeholder, result.json
    # ------------------------------------------------------------------
    for sp in plan.get("style_configs", []):
        write_json(Path(sp), style_cfg)
    mapping_payload = {
        "schema_version": "series-asset-mapping/v2",
        "case_id": case_id,
        "assets": assets_used,
        "figure_bindings": mapping_figure_bindings,
        "stage_mapping": mapping_stage_mapping,
        "unresolved": unresolved_all,
        "reuse_mapping_used": bool(reuse_mapping_data),
        "bootstrap_fallback": False,
        "source_assets_map": sanitize_for_json(assets_map) if assets_map is not None else None,
        "generated_at": utc_now_iso(),
    }
    for mp in plan.get("asset_mappings", []):
        write_json(Path(mp), mapping_payload)
    write_json(work_dir / "asset_stage_mapping.json", mapping_payload)
    write_json(work_dir / "reusable_style_config.json", style_cfg)
    write_json(
        work_dir / "unify_operation_log.json",
        {
            "case_id": case_id,
            "input_root": str(input_root),
            "output_dir": str(output_dir),
            "reuse_config_used": reuse_used,
            "reuse_mapping_used": bool(reuse_mapping_data),
            "prior_figures_merged": [p["figure"] for p in prior_figures],
            "figures": figure_details,
            "unresolved_assets": unresolved_all,
            "artifact_errors": artifact_errors,
            "warnings": all_warnings,
            "generated_at": utc_now_iso(),
        },
    )

    # Summaries for result filling.
    warnings_final = sorted(set([w for w in all_warnings + artifact_errors if w]))
    if unresolved_all:
        warnings_final.append(f"{len(unresolved_all)} asset binding(s) were unresolved; see asset_stage_mapping.json")
    limitations: List[str] = []
    if not render_png:
        limitations.append("PNG preview rendering was disabled for this run; only editable SVGs were written.")
    if not figure_details:
        limitations.append("No figures were processed.")
    if reuse_mapping_data and not assets_map and prior_stage_bindings:
        limitations.append("No assets_map.json was present in this turn; stage bindings for the current figures were inherited from the prior asset_stage_mapping.json.")
    task_req = report.get("task_requirements") if isinstance(report.get("task_requirements"), dict) else {}
    if task_req.get("imagegen_requested_unavailable") is True:
        limitations.append("Task text mentions an image-generation model, but no image-generation tool/model endpoint was detected in the runtime environment; the delivered figures are deterministic editable SVG + real PNG previews, and a model-ready prompt bundle is provided at prompts/prompts.json (no model was called).")

    unified_abs = [fd["output_svg"] for fd in figure_details if fd.get("output_svg")]
    png_abs = [fd["output_png"] for fd in figure_details if fd.get("output_png")]
    extra_outputs = [str(p.relative_to(output_dir)).replace("\\", "/") for p in (plan.get("overview_pngs") or []) if Path(p).exists()]
    for es in overview_svgs:
        try:
            extra_outputs.append(str(Path(es).relative_to(output_dir)).replace("\\", "/"))
        except ValueError:
            pass
    output_files_rel = None

    validation_summary = {
        "passed": None,
        "errors": [],
        "warnings": ["validation has not been executed yet; run validate_outputs.py or run_pipeline.py"],
        "checks": {},
    }
    qa_summary = {"passed": None, "score": None, "checks": [], "visual_metrics": {}}
    ctx = build_result_context(
        report,
        output_dir,
        style_cfg,
        plan,
        unified_abs,
        png_abs,
        figure_details,
        assets_used,
        all_terms,
        warnings_final,
        limitations,
        validation_summary=validation_summary,
        qa_summary=qa_summary,
        profile=report.get("_profile") or {},
        prompts_summary={},
        contact_sheet_path=str(contact_sheet_path) if contact_sheet_path else None,
        generation_method="deterministic_svg_style_unification+png_preview" if render_png else "deterministic_svg_style_unification",
        tools_used=sorted(tools_used),
        output_files_rel=output_files_rel,
        extra_outputs=extra_outputs,
        reuse_config_used=reuse_used,
    )
    base_result: Dict[str, Any] = {
        "case_id": case_id,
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
        "terms_applied": all_terms,
        "terms_normalized_count": len(all_terms),
        "style_summary": {
            "palette": pal,
            "typography": {
                "font_family": style_cfg.get("font_family"),
                "title_font_size": style_cfg.get("title_font_size"),
                "label_font_size": style_cfg.get("label_font_size"),
                "small_font_size": style_cfg.get("small_font_size"),
                "title_font_weight": style_cfg.get("title_font_weight"),
            },
            "stroke_width": style_cfg.get("stroke_width"),
            "corner_radius": style_cfg.get("corner_radius"),
            "arrow_size": style_cfg.get("arrow_size"),
            "allowed_colors": allowed_palette_colors(style_cfg),
        },
        "contact_sheet": str(contact_sheet_path) if contact_sheet_path else "",
        "output_files": [str(p.relative_to(output_dir)).replace("\\", "/") for p in sorted(output_dir.rglob("*")) if p.is_file()],
        "warnings": warnings_final,
        "limitations": limitations,
        "generation_method": ctx["generation_method"],
        "tools_used": sorted(tools_used),
        "recommended_branch": report.get("recommended_branch") or "deterministic_svg_png",
        "reuse_config_used": reuse_used,
        "reuse_mapping_used": bool(reuse_mapping_data),
        "validation_passed": None,
        "validation_report": ctx["validation_paths"][0] if ctx["validation_paths"] else "",
        "validation_report_path": ctx["validation_paths"][0] if ctx["validation_paths"] else "",
        "qa_report": ctx["qa_paths"][0] if ctx["qa_paths"] else "",
        "qa_report_path": ctx["qa_paths"][0] if ctx["qa_paths"] else "",
        "report_path": ctx["report_paths"][0] if ctx["report_paths"] else "",
        "generated_at": utc_now_iso(),
    }
    result = fill_result_contract(base_result, normalized_contract, ctx)
    result["bootstrap_fallback"] = False
    for rp in plan.get("results", []) or [output_dir / "result.json"]:
        write_json(Path(rp), result)

    # Summary report (report.md) — also refreshed at finalize with QA/validation evidence.
    report_md = build_report_md(ctx)
    for r in plan.get("reports", []):
        rp = Path(r["path"])
        rp.parent.mkdir(parents=True, exist_ok=True)
        if rp.suffix.lower() == ".json":
            write_json(rp, {"case_id": case_id, "status": "completed", "unified_figures": unified_abs, "png_previews": png_abs, "validation": validation_summary, "qa": qa_summary, "limitations": limitations, "generated_at": utc_now_iso()})
        else:
            rp.write_text(report_md, encoding="utf-8")

    # Output manifest (refreshed at finalize; written now so QA/validate see it).
    manifest = build_manifest(output_dir, {"case_id": case_id})
    for mp in plan.get("manifests", []) or [output_dir / "manifest.json"]:
        write_json(Path(mp), manifest)

    return {
        "case_id": case_id,
        "output_dir": str(output_dir),
        "work_dir": str(work_dir),
        "unified_figures": unified_abs,
        "png_previews": png_abs,
        "figure_details": figure_details,
        "prior_figures_merged": [p["figure"] for p in prior_figures],
        "assets_used": assets_used,
        "unresolved_assets": unresolved_all,
        "terms_applied": all_terms,
        "warnings": warnings_final,
        "limitations": limitations,
        "tools_used": sorted(tools_used),
        "reuse_config_used": reuse_used,
        "reuse_mapping_used": bool(reuse_mapping_data),
        "contract_files": len(normalized_contract.get("files") or []),
        "result_paths": [str(p) for p in (plan.get("results") or [output_dir / "result.json"])],
        "contact_sheet": str(contact_sheet_path) if contact_sheet_path else "",
        "style_cfg": style_cfg,
        "report": report,
        "plan": plan,
    }


def main() -> None:
    ensure_stdout_utf8()
    parser = argparse.ArgumentParser(description="Unify scientific figure series styles, assets and outputs.")
    parser.add_argument("--case-json", required=True)
    parser.add_argument("--task-md", default="")
    parser.add_argument("--input-root", default="")
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--inspection", default="")
    parser.add_argument("--reuse-config", default="")
    parser.add_argument("--reuse-mapping", default="")
    parser.add_argument("--render-png", dest="render_png", action="store_true", default=True)
    parser.add_argument("--no-render-png", dest="render_png", action="store_false")
    parser.add_argument("--no-merge-existing", action="store_true")
    args = parser.parse_args()

    case_json = Path(args.case_json)
    if not case_json.exists():
        print(f"ERROR: case.json not found: {case_json}", file=sys.stderr)
        sys.exit(1)
    try:
        summary = unify_case(
            case_json,
            input_root=Path(args.input_root) if args.input_root else None,
            task_md=Path(args.task_md) if args.task_md else None,
            output_dir=Path(args.output_dir),
            work_dir=Path(args.work_dir),
            inspection_path=Path(args.inspection) if args.inspection else None,
            reuse_config=Path(args.reuse_config) if args.reuse_config else None,
            reuse_mapping=Path(args.reuse_mapping) if args.reuse_mapping else None,
            render_png=args.render_png,
            merge_existing=not args.no_merge_existing,
        )
    except Exception as exc:  # noqa: BLE001
        import traceback

        traceback.print_exc()
        print(f"ERROR: unification failed: {exc}", file=sys.stderr)
        sys.exit(1)

    out = {k: v for k, v in summary.items() if k not in ("style_cfg", "report", "plan")}
    out["figure_count"] = len(summary.get("figure_details") or [])
    print(json.dumps(sanitize_for_json(out), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
