#!/usr/bin/env python3
"""Deterministic SVG -> PNG rendering with multiple backends and a PIL fallback.

Backend order: PyMuPDF (pymupdf/fitz) -> CairoSVG -> rsvg-convert -> Inkscape ->
resvg -> ImageMagick -> built-in PIL rasterizer.

Before rendering, CSS stylesheets are inlined onto elements and SVG markers are
expanded into explicit arrowhead paths in a *render-only* copy of the tree, so
renderers that do not understand CSS or <marker> still produce accurate previews.
The editable SVG delivered to the user is never altered by this module.
"""

import sys

sys.dont_write_bytecode = True

import base64
import copy
import math
import os
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from series_common import (
    SVG_NS,
    XLINK_NS,
    SvgStyleContext,
    apply_matrix,
    element_bbox,
    iter_elements,
    parse_color,
    parse_float,
    parse_points,
    parse_svg_tree,
    parse_transform,
    parse_viewbox,
    strip_ns,
    _path_points,
)

ET.register_namespace("", SVG_NS)
ET.register_namespace("xlink", XLINK_NS)


# ---------------------------------------------------------------------------
# Render-tree preparation: inline CSS, expand markers
# ---------------------------------------------------------------------------

MARKER_ATTRS = ("marker-end", "marker-start", "marker-mid")
RENDER_STYLE_PROPS = (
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
    "dominant-baseline",
    "letter-spacing",
    "display",
    "visibility",
)


# ---------------------------------------------------------------------------
# <use>/<symbol> expansion for the render-only copy (MuPDF ignores use width/height)
# ---------------------------------------------------------------------------


def _mat_mul(m1: Tuple[float, ...], m2: Tuple[float, ...]) -> Tuple[float, float, float, float, float, float]:
    a1, b1, c1, d1, e1, f1 = m1
    a2, b2, c2, d2, e2, f2 = m2
    return (
        a1 * a2 + c1 * b2,
        b1 * a2 + d1 * b2,
        a1 * c2 + c1 * d2,
        b1 * c2 + d1 * d2,
        a1 * e2 + c1 * f2 + e1,
        b1 * e2 + d1 * f2 + f1,
    )


def _mat_fmt(m: Tuple[float, float, float, float, float, float]) -> str:
    return "matrix(" + " ".join(f"{v:.6g}" for v in m) + ")"


def _inside_defs(elem: ET.Element, parent_map: Dict[ET.Element, Optional[ET.Element]]) -> bool:
    cur = parent_map.get(elem)
    while cur is not None:
        tag = strip_ns(cur.tag).lower()
        if tag in ("defs", "symbol", "marker", "clippath", "mask", "pattern", "filter"):
            return True
        cur = parent_map.get(cur)
    return False


def _build_parent_map(root: ET.Element) -> Dict[ET.Element, Optional[ET.Element]]:
    pm: Dict[ET.Element, Optional[ET.Element]] = {root: None}
    stack = [root]
    while stack:
        cur = stack.pop()
        for child in list(cur):
            if isinstance(child.tag, str):
                pm[child] = cur
                stack.append(child)
    return pm


def _expand_uses_on_copy(root: ET.Element) -> int:
    """Replace `<use>` references with explicit transformed `<g>` copies in the render copy.

    MuPDF ignores `width`/`height` on `<use>` referencing a `<symbol>` (it draws at the
    symbol viewBox size), which would mis-size icons. Expanding to `<g transform="matrix(...)">`
    makes every renderer agree on placement and scaling.
    """
    expanded = 0
    for _pass in range(8):
        parent_map = _build_parent_map(root)
        id_map: Dict[str, ET.Element] = {e.attrib["id"]: e for e in iter_elements(root) if e.attrib.get("id")}
        uses = [e for e in iter_elements(root) if strip_ns(e.tag).lower() == "use" and not _inside_defs(e, parent_map)]
        if not uses:
            break
        for use in uses:
            parent = parent_map.get(use)
            if parent is None:
                continue
            href = use.attrib.get("href") or use.attrib.get(f"{{{XLINK_NS}}}href", "")
            ref = href[1:] if href.startswith("#") else ""
            target = id_map.get(ref)
            x = parse_float(use.attrib.get("x", "0"), 0.0)
            y = parse_float(use.attrib.get("y", "0"), 0.0)
            w = parse_float(use.attrib.get("width", "0"), 0.0)
            h = parse_float(use.attrib.get("height", "0"), 0.0)
            use_tm = parse_transform(use.attrib.get("transform"))
            g_attrs = {"data-render-use-expanded": ref or "missing"}
            for k in ("data-reused-asset", "data-asset-kind", "data-asset-symbol"):
                if k in use.attrib:
                    g_attrs[k] = use.attrib[k]
            g = ET.Element(f"{{{SVG_NS}}}g", g_attrs)
            if target is not None and target is not use:
                ttag = strip_ns(target.tag).lower()
                if ttag == "symbol":
                    vb = parse_viewbox(target) or [0.0, 0.0, 64.0, 64.0]
                    vw = vb[2] if vb[2] else 64.0
                    vh = vb[3] if vb[3] else 64.0
                    if w <= 0:
                        w = vw
                    if h <= 0:
                        h = vh
                    par = (target.attrib.get("preserveAspectRatio") or "xMidYMid meet").strip()
                    if par.lower().startswith("none"):
                        sx, sy = w / vw, h / vh
                        dx = dy = 0.0
                    else:
                        parts = par.split()
                        align = parts[0] if parts else "xMidYMid"
                        s = min(w / vw, h / vh)
                        sx = sy = s
                        if "xMin" in align:
                            dx = 0.0
                        elif "xMax" in align:
                            dx = w - vw * s
                        else:
                            dx = (w - vw * s) / 2.0
                        if "YMin" in align:
                            dy = 0.0
                        elif "YMax" in align:
                            dy = h - vh * s
                        else:
                            dy = (h - vh * s) / 2.0
                    m = _mat_mul(use_tm, (1.0, 0.0, 0.0, 1.0, x + dx, y + dy))
                    m = _mat_mul(m, (sx, 0.0, 0.0, sy, 0.0, 0.0))
                    m = _mat_mul(m, (1.0, 0.0, 0.0, 1.0, -vb[0], -vb[1]))
                    g.attrib["transform"] = _mat_fmt(m)
                    for child in list(target):
                        if isinstance(child.tag, str):
                            g.append(copy.deepcopy(child))
                else:
                    m = _mat_mul(use_tm, (1.0, 0.0, 0.0, 1.0, x, y))
                    g.attrib["transform"] = _mat_fmt(m)
                    g.append(copy.deepcopy(target))
            else:
                g.attrib["transform"] = _mat_fmt(use_tm)
            try:
                idx = list(parent).index(use)
            except ValueError:
                continue
            parent.remove(use)
            parent.insert(idx, g)
            expanded += 1
    return expanded


def _collect_markers(root: ET.Element) -> Dict[str, Dict[str, Any]]:
    markers: Dict[str, Dict[str, Any]] = {}
    for elem in iter_elements(root):
        if strip_ns(elem.tag).lower() != "marker":
            continue
        mid = elem.attrib.get("id", "")
        if not mid:
            continue
        vb = parse_viewbox(elem)
        if not vb:
            vb = [0.0, 0.0, 10.0, 10.0]
        fill = None
        stroke = None
        for sub in iter_elements(elem):
            t = strip_ns(sub.tag).lower()
            if t in ("path", "polygon", "polyline", "circle", "rect"):
                fc = parse_color(sub.attrib.get("fill"))
                sc = parse_color(sub.attrib.get("stroke"))
                if fc and fc["kind"] == "hex":
                    fill = fc["hex"]
                    break
                if sc and sc["kind"] == "hex":
                    stroke = sc["hex"]
        markers[mid] = {
            "id": mid,
            "viewBox": vb,
            "refX": parse_float(elem.attrib.get("refX"), vb[0] + vb[2] * 0.9),
            "refY": parse_float(elem.attrib.get("refY"), vb[1] + vb[3] * 0.5),
            "markerWidth": parse_float(elem.attrib.get("markerWidth"), 8.0),
            "markerHeight": parse_float(elem.attrib.get("markerHeight"), 8.0),
            "markerUnits": elem.attrib.get("markerUnits", "strokeWidth"),
            "fill": fill or stroke or "#1E293B",
        }
    return markers


def _marker_id_from_url(value: str) -> str:
    m = re.search(r"url\(\s*['\"]?#([^)'\"]+)['\"]?\s*\)", value or "")
    return m.group(1) if m else ""


def _arrow_triangle(tip: Tuple[float, float], direction: Tuple[float, float], size: float) -> List[Tuple[float, float]]:
    dx, dy = direction
    norm = math.hypot(dx, dy)
    if norm < 1e-9:
        return []
    ux, uy = dx / norm, dy / norm
    px, py = -uy, ux
    length = size
    half_w = size * 0.42
    bx, by = tip[0] - ux * length, tip[1] - uy * length
    return [tip, (bx + px * half_w, by + py * half_w), (bx - px * half_w, by - py * half_w)]


def _expand_markers_on_copy(root: ET.Element, parent_map: Dict[ET.Element, Optional[ET.Element]]) -> None:
    markers = _collect_markers(root)
    if not markers:
        # Drop marker refs anyway; without defs they render nothing.
        for elem in iter_elements(root):
            for attr in MARKER_ATTRS:
                if attr in elem.attrib:
                    del elem.attrib[attr]
        return
    additions: List[Tuple[ET.Element, ET.Element]] = []
    for elem in list(iter_elements(root)):
        tag = strip_ns(elem.tag).lower()
        if tag not in ("path", "line", "polyline"):
            continue
        attrs = {a: elem.attrib.get(a) for a in MARKER_ATTRS if elem.attrib.get(a)}
        if not attrs:
            continue
        if tag == "line":
            pts = [
                (parse_float(elem.attrib.get("x1", "0")), parse_float(elem.attrib.get("y1", "0"))),
                (parse_float(elem.attrib.get("x2", "0")), parse_float(elem.attrib.get("y2", "0"))),
            ]
        elif tag == "polyline":
            pts = parse_points(elem.attrib.get("points", ""))
        else:
            pts = _path_points(elem.attrib.get("d", ""))
        if len(pts) < 2:
            for a in MARKER_ATTRS:
                elem.attrib.pop(a, None)
            continue
        eff = SvgStyleContext(root).effective(elem) if False else {}
        stroke_color = parse_color(elem.attrib.get("stroke"))
        sw = parse_float(elem.attrib.get("stroke-width"), 2.0)
        parent = parent_map.get(elem)
        for attr, url in attrs.items():
            mid = _marker_id_from_url(url)
            mk = markers.get(mid)
            if not mk:
                continue
            units = str(mk.get("markerUnits", "strokeWidth"))
            size = mk["markerWidth"] * (sw if units != "userSpaceOnUse" else 1.0)
            size = max(4.0, min(40.0, size))
            color = mk.get("fill") or (stroke_color["hex"] if stroke_color and stroke_color["kind"] == "hex" else "#1E293B")
            if attr == "marker-end":
                tri = _arrow_triangle(pts[-1], (pts[-1][0] - pts[-2][0], pts[-1][1] - pts[-2][1]), size)
                if tri:
                    d = f"M {tri[0][0]:.2f} {tri[0][1]:.2f} L {tri[1][0]:.2f} {tri[1][1]:.2f} L {tri[2][0]:.2f} {tri[2][1]:.2f} Z"
                    ap = ET.Element(f"{{{SVG_NS}}}path", {"d": d, "fill": color, "stroke": "none", "data-render-marker": "end"})
                    additions.append((parent if parent is not None else root, ap))
            elif attr == "marker-start":
                tri = _arrow_triangle(pts[0], (pts[0][0] - pts[1][0], pts[0][1] - pts[1][1]), size)
                if tri:
                    d = f"M {tri[0][0]:.2f} {tri[0][1]:.2f} L {tri[1][0]:.2f} {tri[1][1]:.2f} L {tri[2][0]:.2f} {tri[2][1]:.2f} Z"
                    ap = ET.Element(f"{{{SVG_NS}}}path", {"d": d, "fill": color, "stroke": "none", "data-render-marker": "start"})
                    additions.append((parent if parent is not None else root, ap))
            elif attr == "marker-mid" and len(pts) > 2:
                for i in range(1, len(pts) - 1):
                    tri = _arrow_triangle(pts[i], (pts[i + 1][0] - pts[i - 1][0], pts[i + 1][1] - pts[i - 1][1]), size)
                    if tri:
                        d = f"M {tri[0][0]:.2f} {tri[0][1]:.2f} L {tri[1][0]:.2f} {tri[1][1]:.2f} L {tri[2][0]:.2f} {tri[2][1]:.2f} Z"
                        ap = ET.Element(f"{{{SVG_NS}}}path", {"d": d, "fill": color, "stroke": "none", "data-render-marker": "mid"})
                        additions.append((parent if parent is not None else root, ap))
        for a in MARKER_ATTRS:
            elem.attrib.pop(a, None)
    for parent, ap in additions:
        parent.append(ap)


def prepare_render_tree(source: Any) -> Tuple[ET.Element, Dict[str, Any]]:
    """Return a deep-copied tree with CSS inlined and markers expanded, safe to rasterise."""
    if isinstance(source, ET.Element):
        root = copy.deepcopy(source)
        meta: Dict[str, Any] = {}
    else:
        root, _, err = parse_svg_tree(Path(source))
        if root is None:
            raise RuntimeError(f"cannot parse SVG: {err}")
        meta = {"source": str(source)}
    # Build style context BEFORE removing <style>.
    ctx = SvgStyleContext(root)
    tags_to_style = {"rect", "circle", "ellipse", "line", "polyline", "polygon", "path", "text", "tspan", "use", "image", "g"}
    for elem in iter_elements(root):
        tag = strip_ns(elem.tag).lower()
        if tag in ("style", "script", "metadata", "title", "desc"):
            continue
        if tag not in tags_to_style and tag not in ("textpath", "tspan"):
            continue
        own = ctx.own_style(elem)
        eff = ctx.effective(elem)
        for prop in RENDER_STYLE_PROPS:
            if prop in ("opacity",):
                if prop in own:
                    elem.attrib[prop] = own[prop]
                continue
            if prop in ("rx", "ry", "display", "visibility"):
                if prop in own:
                    elem.attrib[prop] = own[prop]
                continue
            if prop in eff:
                elem.attrib[prop] = eff[prop]
        # rx/ry via CSS
        if tag == "rect":
            for prop in ("rx", "ry"):
                if prop in own:
                    elem.attrib[prop] = own[prop]
    # Remove style/script elements (already inlined).
    for parent in list(iter_elements(root)):
        for child in list(parent):
            if isinstance(child.tag, str) and strip_ns(child.tag).lower() in ("style", "script"):
                parent.remove(child)
    # Expand <use>/<symbol> into explicit transformed groups (MuPDF-safe scaling),
    # then build the parent map and expand arrow markers into explicit paths.
    expanded_uses = _expand_uses_on_copy(root)
    parent_map = _build_parent_map(root)
    _expand_markers_on_copy(root, parent_map)
    meta["inlined_css_rules"] = len(ctx.rules)
    meta["use_expanded"] = expanded_uses
    return root, meta


def tree_to_bytes(root: ET.Element) -> bytes:
    text = ET.tostring(root, encoding="unicode")
    if not text.lstrip().startswith("<?xml"):
        text = '<?xml version="1.0" encoding="UTF-8"?>\n' + text
    return text.encode("utf-8")


# ---------------------------------------------------------------------------
# Backend probes / individual renderers
# ---------------------------------------------------------------------------


def _load_pymupdf():
    for name in ("pymupdf", "fitz"):
        try:
            mod = __import__(name)
            if hasattr(mod, "open"):
                return mod
        except Exception:
            continue
    return None


def _png_looks_valid(path: Path, check_blank: bool = False) -> bool:
    try:
        if not path.exists() or path.stat().st_size < 200:
            return False
        with path.open("rb") as f:
            sig = f.read(8)
        if sig != b"\x89PNG\r\n\x1a\n":
            return False
        if check_blank:
            try:
                from PIL import Image

                im = Image.open(path).convert("RGB")
                w, h = im.size
                if w < 8 or h < 8:
                    return False
                small = im.resize((min(w, 96), min(h, 96)))
                colors = small.getcolors(maxcolors=20000) or []
                if not colors:
                    return False
                top = max(c[0] for c in colors)
                if top / float(small.size[0] * small.size[1]) > 0.9995:
                    return False
            except Exception:
                pass
        return True
    except OSError:
        return False


def _target_size_for(root: ET.Element, target_width: Optional[int], scale_factor: float, min_width: int = 800, max_width: int = 2400) -> Tuple[int, int]:
    vb = parse_viewbox(root) or [0.0, 0.0, 800.0, 600.0]
    w = vb[2] if vb[2] > 0 else 800.0
    h = vb[3] if vb[3] > 0 else 600.0
    if target_width:
        tw = int(target_width)
    else:
        tw = int(round(w * scale_factor))
    tw = max(min_width, min(max_width, tw))
    th = int(round(tw * h / w)) if w > 0 else int(round(tw * 0.75))
    th = max(16, th)
    return tw, th


def _render_pymupdf(xml_bytes: bytes, png_path: Path, root: ET.Element, target_width: Optional[int], scale_factor: float, min_width: int, max_width: int) -> Tuple[bool, str, Dict[str, Any]]:
    mod = _load_pymupdf()
    if mod is None:
        return False, "pymupdf", {"error": "pymupdf not installed"}
    try:
        doc = mod.open(stream=xml_bytes, filetype="svg")
        if doc.page_count < 1:
            return False, "pymupdf", {"error": "no pages"}
        page = doc[0]
        rect = page.rect
        tw, th = _target_size_for(root, target_width, scale_factor, min_width, max_width)
        scale = tw / rect.width if rect.width and rect.width > 0 else 2.0
        scale = max(0.25, min(8.0, scale))
        matrix = mod.Matrix(scale, scale)
        pix = page.get_pixmap(matrix=matrix, alpha=False)
        pix.save(str(png_path))
        try:
            doc.close()
        except Exception:
            pass
        if _png_looks_valid(png_path, check_blank=True):
            return True, "pymupdf", {"width": pix.width, "height": pix.height, "scale": round(scale, 3)}
        return False, "pymupdf", {"error": "rendered PNG invalid or blank"}
    except Exception as exc:  # noqa: BLE001
        return False, "pymupdf", {"error": f"{type(exc).__name__}: {exc}"}


def _render_cairosvg(xml_bytes: bytes, png_path: Path, root: ET.Element, target_width: Optional[int], scale_factor: float, min_width: int, max_width: int) -> Tuple[bool, str, Dict[str, Any]]:
    try:
        import cairosvg  # type: ignore

        tw, th = _target_size_for(root, target_width, scale_factor, min_width, max_width)
        cairosvg.svg2png(bytestring=xml_bytes, write_to=str(png_path), output_width=tw, output_height=th)
        if _png_looks_valid(png_path, check_blank=True):
            return True, "cairosvg", {"width": tw, "height": th}
        return False, "cairosvg", {"error": "rendered PNG invalid or blank"}
    except Exception as exc:  # noqa: BLE001
        return False, "cairosvg", {"error": f"{type(exc).__name__}: {exc}"}


def _render_cli(xml_bytes: bytes, png_path: Path, root: ET.Element, target_width: Optional[int], scale_factor: float, min_width: int, max_width: int, name: str) -> Tuple[bool, str, Dict[str, Any]]:
    exe = shutil.which(name)
    if not exe:
        return False, name, {"error": "not installed"}
    tw, th = _target_size_for(root, target_width, scale_factor, min_width, max_width)
    tmp_svg = None
    try:
        with tempfile.NamedTemporaryFile("wb", suffix=".svg", delete=False) as tf:
            tf.write(xml_bytes)
            tmp_svg = tf.name
        if name == "rsvg-convert":
            cmd = [exe, "-w", str(tw), "-o", str(png_path), tmp_svg]
        elif name == "inkscape":
            cmd = [exe, tmp_svg, "--export-type=png", f"--export-filename={png_path}", f"--export-width={tw}"]
        elif name == "resvg":
            cmd = [exe, "--width", str(tw), tmp_svg, str(png_path)]
        elif name == "magick":
            cmd = [exe, "-background", "none", "-density", str(max(72, int(96 * tw / max(1, parse_float(root.attrib.get("width"), 800))))) , tmp_svg, str(png_path)]
        else:
            return False, name, {"error": "unsupported tool"}
        subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        if _png_looks_valid(png_path, check_blank=True):
            return True, name, {"width": tw, "height": th}
        return False, name, {"error": "rendered PNG invalid or blank"}
    except Exception as exc:  # noqa: BLE001
        return False, name, {"error": f"{type(exc).__name__}: {exc}"}
    finally:
        if tmp_svg:
            try:
                os.unlink(tmp_svg)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Built-in PIL rasterizer fallback
# ---------------------------------------------------------------------------

_FONT_CACHE: Dict[Tuple[str, bool, str], Any] = {}


def _find_font_path(family: str, bold: bool = False, cjk: bool = False) -> Optional[str]:
    fam = (family or "").lower()
    candidates: List[str] = []
    if cjk or "cjk" in fam or "noto" in fam or "hei" in fam or "song" in fam:
        candidates += [
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
            "/usr/share/fonts/truetype/arphic/uming.ttc",
            "C:/Windows/Fonts/msyh.ttc",
            "C:/Windows/Fonts/msyhbd.ttc" if bold else "C:/Windows/Fonts/msyh.ttc",
            "C:/Windows/Fonts/simhei.ttf",
            "C:/Windows/Fonts/simsun.ttc",
        ]
    if "mono" in fam or "courier" in fam or "consol" in fam:
        candidates += [
            "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf" if bold else "",
            "C:/Windows/Fonts/consola.ttf",
            "C:/Windows/Fonts/cour.ttf",
        ]
    elif "serif" in fam and "sans" not in fam:
        candidates += [
            "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf" if bold else "",
            "C:/Windows/Fonts/times.ttf",
            "C:/Windows/Fonts/georgia.ttf",
        ]
    if "arial" in fam or "helvetica" in fam or "sans" in fam or not fam:
        candidates += [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "C:/Windows/Fonts/arial.ttf",
            "C:/Windows/Fonts/segoeui.ttf",
        ]
    candidates += [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "",
        "C:/Windows/Fonts/arial.ttf",
        "C:/Windows/Fonts/segoeui.ttf",
        "C:/Windows/Fonts/msyh.ttc",
    ]
    try:
        import matplotlib

        base = Path(matplotlib.get_data_path()) / "fonts" / "ttf"
        candidates.append(str(base / ("DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf")))
        candidates.append(str(base / "DejaVuSans.ttf"))
        if bold:
            candidates.append(str(base / "DejaVuSerif-Bold.ttf"))
    except Exception:
        pass
    for c in candidates:
        if c and Path(c).exists():
            return c
    return None


def _get_font(family: str, size: float, bold: bool, cjk: bool):
    from PIL import ImageFont

    key = (re.sub(r"[^a-z0-9]+", "", (family or "sans").lower())[:24] or "sans", bold, "cjk" if cjk else "latin")
    size_i = max(6, int(round(size)))
    cache_key = (key[0], key[1], f"{key[2]}:{size_i}")
    if cache_key in _FONT_CACHE:
        return _FONT_CACHE[cache_key]
    path = _find_font_path(family, bold=bold, cjk=cjk)
    font = None
    if path:
        try:
            font = ImageFont.truetype(path, size_i)
        except Exception:
            font = None
    if font is None:
        try:
            font = ImageFont.load_default()
        except Exception:
            font = None
    _FONT_CACHE[cache_key] = font
    return font


def _has_cjk(text: str) -> bool:
    return any(ord(ch) > 0x2E80 for ch in (text or ""))


def _color_rgba(value: Optional[str], opacity: float = 1.0) -> Optional[Tuple[int, int, int, int]]:
    c = parse_color(value)
    if not c or c["kind"] != "hex":
        return None
    rgb = c["hex"].lstrip("#")
    r, g, b = int(rgb[0:2], 16), int(rgb[2:4], 16), int(rgb[4:6], 16)
    a = int(max(0.0, min(1.0, opacity)) * 255)
    return (r, g, b, a)


class _PilCanvas:
    def __init__(self, width: int, height: int, bg: Tuple[int, int, int] = (255, 255, 255)):
        from PIL import Image

        self.w = width
        self.h = height
        self.img = Image.new("RGBA", (width, height), bg + (255,))
        self.draw = None

    def _draw_layer(self):
        from PIL import ImageDraw

        return Image.new("RGBA", (self.w, self.h), (0, 0, 0, 0)), ImageDraw.Draw(Image.new("RGBA", (1, 1)))

    def composite(self, layer) -> None:
        self.img = __import__("PIL.Image", fromlist=["Image"]).alpha_composite(self.img, layer)

    def draw_shape(self, fn, alpha: float) -> None:
        from PIL import Image, ImageDraw

        if alpha >= 0.999:
            fn(ImageDraw.Draw(self.img, "RGBA"))
        else:
            layer = Image.new("RGBA", (self.w, self.h), (0, 0, 0, 0))
            fn(ImageDraw.Draw(layer, "RGBA"))
            self.img = Image.alpha_composite(self.img, layer)


def _flatten_path(d: str) -> List[Tuple[List[Tuple[float, float]], bool]]:
    """Flatten an SVG path into subpaths of points (list of (points, closed))."""
    subpaths: List[Tuple[List[Tuple[float, float]], bool]] = []
    if not d:
        return subpaths
    tokens = re.findall(r"[MmLlHhVvCcSsQqTtAaZz]|-?\d*\.?\d+(?:[eE][+-]?\d+)?", d)
    i = 0
    cx = cy = 0.0
    sx = sy = 0.0
    cmd = ""
    nums: List[float] = []
    cur: List[Tuple[float, float]] = []
    closed = False

    def finish() -> None:
        nonlocal cur, closed, nums
        if cur:
            subpaths.append((cur, closed))
        cur = []
        closed = False
        nums = []

    def bezier(p0, p1, p2, p3, steps=14):
        out = []
        for k in range(1, steps + 1):
            t = k / steps
            mt = 1 - t
            x = mt**3 * p0[0] + 3 * mt * mt * t * p1[0] + 3 * mt * t * t * p2[0] + t**3 * p3[0]
            y = mt**3 * p0[1] + 3 * mt * mt * t * p1[1] + 3 * mt * t * t * p2[1] + t**3 * p3[1]
            out.append((x, y))
        return out

    def quad(p0, p1, p2, steps=12):
        out = []
        for k in range(1, steps + 1):
            t = k / steps
            mt = 1 - t
            x = mt * mt * p0[0] + 2 * mt * t * p1[0] + t * t * p2[0]
            y = mt * mt * p0[1] + 2 * mt * t * p1[1] + t * t * p2[1]
            out.append((x, y))
        return out

    def run() -> None:
        nonlocal cx, cy, sx, sy, cmd, nums, cur, closed
        if not cmd:
            nums = []
            return
        c = cmd
        rel = c.islower()
        u = c.upper()
        k = 0
        if u == "M":
            if not cur:
                pass
            else:
                finish()
            while k + 1 < len(nums):
                nx, ny = nums[k], nums[k + 1]
                if rel:
                    nx, ny = cx + nx, cy + ny
                cx, cy = nx, ny
                if k == 0:
                    sx, sy = cx, cy
                    cur = [(cx, cy)]
                    cmd = "l" if rel else "L"
                else:
                    cur.append((cx, cy))
                k += 2
        elif u == "L":
            if not cur:
                cur = [(cx, cy)]
            while k + 1 < len(nums):
                nx, ny = nums[k], nums[k + 1]
                if rel:
                    nx, ny = cx + nx, cy + ny
                cx, cy = nx, ny
                cur.append((cx, cy))
                k += 2
        elif u == "H":
            if not cur:
                cur = [(cx, cy)]
            for v in nums:
                cx = cx + v if rel else v
                cur.append((cx, cy))
        elif u == "V":
            if not cur:
                cur = [(cx, cy)]
            for v in nums:
                cy = cy + v if rel else v
                cur.append((cx, cy))
        elif u == "C":
            while k + 5 < len(nums):
                vals = nums[k : k + 6]
                pts = [(vals[0], vals[1]), (vals[2], vals[3]), (vals[4], vals[5])]
                if rel:
                    pts = [(p[0] + cx, p[1] + cy) for p in pts]
                cur.extend(bezier((cx, cy), pts[0], pts[1], pts[2]))
                cx, cy = pts[2]
                k += 6
        elif u == "S":
            while k + 3 < len(nums):
                vals = nums[k : k + 4]
                pts = [(vals[0], vals[1]), (vals[2], vals[3])]
                if rel:
                    pts = [(p[0] + cx, p[1] + cy) for p in pts]
                prev = cur[-2] if len(cur) >= 2 else (cx, cy)
                c1 = (2 * cx - prev[0], 2 * cy - prev[1])
                cur.extend(bezier((cx, cy), c1, pts[0], pts[1]))
                cx, cy = pts[1]
                k += 4
        elif u == "Q":
            while k + 3 < len(nums):
                vals = nums[k : k + 4]
                pts = [(vals[0], vals[1]), (vals[2], vals[3])]
                if rel:
                    pts = [(p[0] + cx, p[1] + cy) for p in pts]
                cur.extend(quad((cx, cy), pts[0], pts[1]))
                cx, cy = pts[1]
                k += 4
        elif u == "T":
            while k + 1 < len(nums):
                nx, ny = nums[k], nums[k + 1]
                if rel:
                    nx, ny = cx + nx, cy + ny
                prev = cur[-2] if len(cur) >= 2 else (cx, cy)
                c1 = (2 * cx - prev[0], 2 * cy - prev[1])
                cur.extend(quad((cx, cy), c1, (nx, ny)))
                cx, cy = nx, ny
                k += 2
        elif u == "A":
            while k + 6 < len(nums):
                nx, ny = nums[k + 5], nums[k + 6]
                if rel:
                    nx, ny = cx + nx, cy + ny
                if not cur:
                    cur = [(cx, cy)]
                cur.append((nx, ny))
                cx, cy = nx, ny
                k += 7
        elif u == "Z":
            closed = True
            if cur:
                cur.append((sx, sy))
                cx, cy = sx, sy
        nums = []
        if u == "Z":
            finish()
            cmd = ""

    for tok in tokens:
        if re.fullmatch(r"[A-Za-z]", tok):
            if tok.upper() == "Z":
                run()
                cmd = "Z"
                run()
                continue
            run()
            cmd = tok
            nums = []
        else:
            nums.append(parse_float(tok))
    run()
    finish()
    return subpaths


def _render_pil(root: ET.Element, png_path: Path, target_width: Optional[int], scale_factor: float, min_width: int, max_width: int, background: str = "#FFFFFF") -> Tuple[bool, str, Dict[str, Any]]:
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception as exc:  # noqa: BLE001
        return False, "pil", {"error": f"PIL not installed: {exc}"}

    vb = parse_viewbox(root) or [0.0, 0.0, 800.0, 600.0]
    tw, th = _target_size_for(root, target_width, scale_factor, min_width, max_width)
    # Supersample for smoother edges, then downsample.
    ss = 2
    rw, rh = tw * ss, th * ss
    scale_x = rw / vb[2] if vb[2] > 0 else 1.0
    scale_y = rh / vb[3] if vb[3] > 0 else 1.0
    base_m = (scale_x, 0.0, 0.0, scale_y, -vb[0] * scale_x, -vb[1] * scale_y)

    bg = _color_rgba(background) or (255, 255, 255, 255)
    canvas = _PilCanvas(rw, rh, (bg[0], bg[1], bg[2]))
    draw = ImageDraw.Draw(canvas.img, "RGBA")

    symbol_map: Dict[str, ET.Element] = {}
    id_map: Dict[str, ET.Element] = {}
    for elem in iter_elements(root):
        eid = elem.attrib.get("id")
        if eid:
            id_map[eid] = elem
            if strip_ns(elem.tag).lower() == "symbol":
                symbol_map[eid] = elem

    skip_tags = {"defs", "symbol", "marker", "style", "script", "title", "desc", "metadata", "clippath", "mask", "pattern", "lineargradient", "radialgradient", "filter"}

    def effective_render(elem: ET.Element) -> Dict[str, Any]:
        a = elem.attrib
        tag = strip_ns(elem.tag).lower()
        own_style = {}
        if a.get("style"):
            for part in a["style"].split(";"):
                if ":" in part:
                    k, v = part.split(":", 1)
                    own_style[k.strip().lower()] = v.strip()

        def get(prop: str, default: Optional[str] = None) -> Optional[str]:
            return own_style.get(prop, a.get(prop, default))

        fill = get("fill")
        stroke = get("stroke")
        if tag == "text" or tag == "tspan":
            if fill is None:
                fill = "#000000"
            if stroke is None:
                stroke = "none"
        elif fill is None and tag in ("rect", "circle", "ellipse", "polygon", "path"):
            fill = "#000000"
        if stroke is None:
            stroke = "none"
        opacity = parse_float(get("opacity"), 1.0)
        fill_op = parse_float(get("fill-opacity"), 1.0) * opacity
        stroke_op = parse_float(get("stroke-opacity"), 1.0) * opacity
        return {
            "fill": fill,
            "stroke": stroke,
            "stroke_width": parse_float(get("stroke-width"), 1.0) if stroke != "none" else 0.0,
            "fill_rgba": _color_rgba(fill, fill_op),
            "stroke_rgba": _color_rgba(stroke, stroke_op),
            "font_family": get("font-family", "") or "",
            "font_size": parse_float(get("font-size"), 12.0) or 12.0,
            "font_weight": str(get("font-weight", "") or ""),
            "text_anchor": get("text-anchor", "start") or "start",
            "linecap": get("stroke-linecap", "butt") or "butt",
            "linejoin": get("stroke-linejoin", "miter") or "miter",
            "opacity": opacity,
            "display": (get("display", "") or "").lower(),
            "visibility": (get("visibility", "") or "").lower(),
        }

    def to_px(m, x, y):
        return apply_matrix(m, x, y)

    def draw_polyline(pts, stroke_rgba, width, closed=False):
        if stroke_rgba and width > 0 and len(pts) >= 2:
            w = max(1, int(round(width)))
            if closed:
                pts = pts + [pts[0]]
            draw.line(pts, fill=stroke_rgba, width=w, joint="curve")
        if closed and pts:
            r = max(1, int(round(width / 2.0)))
            for p in (pts[0], pts[-1]):
                draw.ellipse([p[0] - r, p[1] - r, p[0] + r, p[1] + r], fill=stroke_rgba)

    def draw_text(elem, m, st, inherited_fill=None):
        family = st["font_family"]
        fs = st["font_size"]
        bold = any(k in st["font_weight"].lower() for k in ("bold", "700", "800", "900", "600"))
        fill_rgba = st["fill_rgba"] or inherited_fill or (0, 0, 0, 255)
        fs_px = max(6.0, fs * abs(scale_y))
        # Collect text runs: element text + tspan children.
        runs: List[Tuple[str, Optional[ET.Element]]] = []
        if elem.text and elem.text.strip():
            runs.append((elem.text, None))
        for child in elem:
            if not isinstance(child.tag, str):
                continue
            ctag = strip_ns(child.tag).lower()
            if ctag in ("tspan", "textpath", "a"):
                txt = "".join(child.itertext())
                if txt.strip():
                    runs.append((txt, child))
        if not runs:
            full = "".join(elem.itertext())
            if full.strip():
                runs.append((full, None))

        x0 = parse_float(elem.attrib.get("x", "0"))
        y0 = parse_float(elem.attrib.get("y", "0"))
        anchor = st["text_anchor"]
        cursor = x0
        for txt, run in runs:
            t_fill = fill_rgba
            t_anchor = anchor
            tx, ty = cursor, y0
            if run is not None:
                ra = run.attrib
                rstyle = {}
                if ra.get("style"):
                    for part in ra["style"].split(";"):
                        if ":" in part:
                            k, v = part.split(":", 1)
                            rstyle[k.strip().lower()] = v.strip()
                rf = rstyle.get("fill", ra.get("fill"))
                if rf:
                    t_fill = _color_rgba(rf, st["opacity"]) or t_fill
                t_anchor = rstyle.get("text-anchor", ra.get("text-anchor", anchor))
                if "x" in ra:
                    tx = parse_float(ra.get("x"), cursor)
                    cursor = tx
                if "y" in ra:
                    ty = parse_float(ra.get("y"), y0)
                if "dx" in ra and "x" not in ra:
                    tx += parse_float(ra.get("dx"), 0.0)
                if "dy" in ra:
                    ty += parse_float(ra.get("dy"), 0.0)
            cjk = _has_cjk(txt)
            font = _get_font(family, fs_px, bold, cjk)
            if font is None:
                continue
            try:
                tw_px = font.getlength(txt)
            except Exception:
                try:
                    tw_px = font.getsize(txt)[0]
                except Exception:
                    tw_px = len(txt) * fs_px * 0.55
            # The text anchor applies to the whole <text> element; for continuation runs use start.
            anc = anchor if run is None or "x" in run.attrib else "start"
            tx_px, ty_px = to_px(m, tx, ty)
            if anc == "middle":
                start_x = tx_px - tw_px / 2.0
            elif anc == "end":
                start_x = tx_px - tw_px
            else:
                start_x = tx_px
            top_y = ty_px - fs_px * 0.82
            draw.text((start_x, top_y), txt, font=font, fill=t_fill)
            cursor = tx + tw_px / max(1e-6, abs(scale_x))

    def render_element(elem: ET.Element, m, inherited_fill=None, depth: int = 0) -> None:
        if depth > 40 or not isinstance(elem.tag, str):
            return
        tag = strip_ns(elem.tag).lower()
        if tag in skip_tags:
            return
        local_m = parse_transform(elem.attrib.get("transform"))
        a, b, c, d, e, f = m
        a2, b2, c2, d2, e2, f2 = local_m
        mm = (
            a * a2 + c * b2,
            b * a2 + d * b2,
            a * c2 + c * d2,
            b * c2 + d * d2,
            a * e2 + c * f2 + e,
            b * e2 + d * f2 + f,
        )
        st = effective_render(elem)
        if st["display"] == "none" or st["visibility"] == "hidden":
            return
        sx_scale, sy_scale = math.hypot(mm[0], mm[1]) or 1.0, math.hypot(mm[2], mm[3]) or 1.0

        if tag in ("svg", "g", "a", "switch"):
            for child in elem:
                render_element(child, mm, inherited_fill, depth + 1)
            return
        if tag == "use":
            href = elem.attrib.get("href") or elem.attrib.get(f"{{{XLINK_NS}}}href", "")
            ref = href[1:] if href.startswith("#") else ""
            target = id_map.get(ref) or symbol_map.get(ref)
            if target is None:
                return
            ux, uy = parse_float(elem.attrib.get("x", "0")), parse_float(elem.attrib.get("y", "0"))
            uw = parse_float(elem.attrib.get("width", "0"))
            uh = parse_float(elem.attrib.get("height", "0"))
            ttag = strip_ns(target.tag).lower()
            um = parse_transform(elem.attrib.get("transform"))
            a1, b1, c1, d1, e1, f1 = mm
            # Compose use transform onto mm.
            a3 = a1 * um[0] + c1 * um[1]
            b3 = b1 * um[0] + d1 * um[1]
            c3 = a1 * um[2] + c1 * um[3]
            d3 = b1 * um[2] + d1 * um[3]
            e3 = a1 * um[4] + c1 * um[5] + e1
            f3 = b1 * um[4] + d1 * um[5] + f1
            um_m = (a3, b3, c3, d3, e3, f3)
            if ttag == "symbol":
                tvb = parse_viewbox(target) or [0, 0, 64, 64]
                if uw <= 0 or uh <= 0:
                    uw = tvb[2] * sx_scale
                    uh = tvb[3] * sy_scale
                # translate(ux,uy) scale(uw/tvbw, uh/tvbh) translate(-tvbx,-tvby)
                pm = (1, 0, 0, 1, ux, uy)
                sm = (uw / (tvb[2] or 1.0), 0, 0, uh / (tvb[3] or 1.0), 0, 0)
                tm = (1, 0, 0, 1, -tvb[0], -tvb[1])
                full = (um_m[0] * pm[0] + um_m[2] * pm[1], um_m[1] * pm[0] + um_m[3] * pm[1], um_m[0] * pm[2] + um_m[2] * pm[3], um_m[1] * pm[2] + um_m[3] * pm[3], um_m[0] * pm[4] + um_m[2] * pm[5] + um_m[4], um_m[1] * pm[4] + um_m[3] * pm[5] + um_m[5])
                # multiply full * sm * tm
                def mul3(m1, m2):
                    return (
                        m1[0] * m2[0] + m1[2] * m2[1],
                        m1[1] * m2[0] + m1[3] * m2[1],
                        m1[0] * m2[2] + m1[2] * m2[3],
                        m1[1] * m2[2] + m1[3] * m2[3],
                        m1[0] * m2[4] + m1[2] * m2[5] + m1[4],
                        m1[1] * m2[4] + m1[3] * m2[5] + m1[5],
                    )

                full = mul3(mul3(full, sm), tm)
                for child in target:
                    render_element(child, full, inherited_fill, depth + 1)
            else:
                for child in target:
                    render_element(child, um_m, inherited_fill, depth + 1)
            return
        if tag == "image":
            href = elem.attrib.get("href") or elem.attrib.get(f"{{{XLINK_NS}}}href", "")
            if not href:
                return
            try:
                import io

                if href.startswith("data:") and ";base64," in href:
                    raw = base64.b64decode(href.split(";base64,", 1)[1])
                    src_img = Image.open(io.BytesIO(raw)).convert("RGBA")
                else:
                    p = Path(href)
                    if not p.exists():
                        return
                    src_img = Image.open(p).convert("RGBA")
            except Exception:
                return
            x, y = parse_float(elem.attrib.get("x", "0")), parse_float(elem.attrib.get("y", "0"))
            w = parse_float(elem.attrib.get("width", "0")) or src_img.width
            h = parse_float(elem.attrib.get("height", "0")) or src_img.height
            p0 = to_px(mm, x, y)
            pw = max(1, int(round(abs(w * sx_scale))))
            ph = max(1, int(round(abs(h * sy_scale))))
            try:
                src_img = src_img.resize((pw, ph), Image.LANCZOS)
                canvas.img.alpha_composite(src_img, (int(round(p0[0])), int(round(p0[1]))))
            except Exception:
                pass
            return
        if tag in ("rect", "circle", "ellipse", "line", "polyline", "polygon", "path"):
            fill_rgba = st["fill_rgba"]
            stroke_rgba = st["stroke_rgba"]
            sw_px = max(1.0, st["stroke_width"] * (sx_scale + sy_scale) / 2.0)
            if tag == "rect":
                x, y = parse_float(elem.attrib.get("x", "0")), parse_float(elem.attrib.get("y", "0"))
                w, h = parse_float(elem.attrib.get("width", "0")), parse_float(elem.attrib.get("height", "0"))
                rx = parse_float(elem.attrib.get("rx", elem.attrib.get("ry", "0")), 0.0)
                ry = parse_float(elem.attrib.get("ry", elem.attrib.get("rx", "0")), 0.0)
                p0 = to_px(mm, x, y)
                p1 = to_px(mm, x + w, y + h)
                box = [min(p0[0], p1[0]), min(p0[1], p1[1]), max(p0[0], p1[0]), max(p0[1], p1[1])]
                rad = max(0.0, min(rx * abs(sx_scale), ry * abs(sy_scale), (box[2] - box[0]) / 2.0, (box[3] - box[1]) / 2.0))
                if fill_rgba:
                    if rad > 0.5:
                        draw.rounded_rectangle(box, radius=rad, fill=fill_rgba)
                    else:
                        draw.rectangle(box, fill=fill_rgba)
                if stroke_rgba and sw_px > 0:
                    if rad > 0.5:
                        draw.rounded_rectangle(box, radius=rad, outline=stroke_rgba, width=max(1, int(round(sw_px))))
                    else:
                        draw.rectangle(box, outline=stroke_rgba, width=max(1, int(round(sw_px))))
            elif tag in ("circle", "ellipse"):
                if tag == "circle":
                    cx, cy, rx, ry = parse_float(elem.attrib.get("cx", "0")), parse_float(elem.attrib.get("cy", "0")), parse_float(elem.attrib.get("r", "0")), parse_float(elem.attrib.get("r", "0"))
                else:
                    cx, cy = parse_float(elem.attrib.get("cx", "0")), parse_float(elem.attrib.get("cy", "0"))
                    rx, ry = parse_float(elem.attrib.get("rx", "0")), parse_float(elem.attrib.get("ry", "0"))
                p0 = to_px(mm, cx - rx, cy - ry)
                p1 = to_px(mm, cx + rx, cy + ry)
                box = [min(p0[0], p1[0]), min(p0[1], p1[1]), max(p0[0], p1[0]), max(p0[1], p1[1])]
                if fill_rgba:
                    draw.ellipse(box, fill=fill_rgba)
                if stroke_rgba and sw_px > 0:
                    draw.ellipse(box, outline=stroke_rgba, width=max(1, int(round(sw_px))))
            elif tag == "line":
                p0 = to_px(mm, parse_float(elem.attrib.get("x1", "0")), parse_float(elem.attrib.get("y1", "0")))
                p1 = to_px(mm, parse_float(elem.attrib.get("x2", "0")), parse_float(elem.attrib.get("y2", "0")))
                if stroke_rgba:
                    draw.line([p0, p1], fill=stroke_rgba, width=max(1, int(round(sw_px))))
            elif tag in ("polyline", "polygon"):
                pts = [to_px(mm, x, y) for x, y in parse_points(elem.attrib.get("points", ""))]
                if tag == "polygon" and fill_rgba and len(pts) >= 3:
                    draw.polygon(pts, fill=fill_rgba)
                if stroke_rgba and len(pts) >= 2:
                    draw.line(pts + ([pts[0]] if tag == "polygon" else []), fill=stroke_rgba, width=max(1, int(round(sw_px))), joint="curve")
            elif tag == "path":
                for pts, closed in _flatten_path(elem.attrib.get("d", "")):
                    tpts = [to_px(mm, x, y) for x, y in pts]
                    if fill_rgba and len(tpts) >= 3 and (closed or fill_rgba):
                        if closed or (tpts[0] == tpts[-1]):
                            draw.polygon(tpts, fill=fill_rgba)
                        elif len(tpts) >= 3:
                            draw.polygon(tpts, fill=fill_rgba)
                    if stroke_rgba and len(tpts) >= 2:
                        draw.line(tpts, fill=stroke_rgba, width=max(1, int(round(sw_px))), joint="curve")
            return
        if tag == "text":
            draw_text(elem, mm, st, inherited_fill)
            return
        if tag == "tspan":
            # Standalone tspan (rare): treat as text.
            draw_text(elem, mm, st, inherited_fill)
            return
        for child in elem:
            render_element(child, mm, inherited_fill, depth + 1)

    # Root may carry a transform/background; render children with base matrix.
    for child in list(root):
        render_element(child, base_m, None, 0)
    final = canvas.img.convert("RGB").resize((tw, th), Image.LANCZOS)
    png_path.parent.mkdir(parents=True, exist_ok=True)
    final.save(str(png_path), format="PNG", optimize=True)
    if _png_looks_valid(png_path, check_blank=True):
        return True, "pil", {"width": tw, "height": th}
    return False, "pil", {"error": "rendered PNG invalid or blank"}


# ---------------------------------------------------------------------------
# Public rendering API
# ---------------------------------------------------------------------------


BACKEND_ORDER = ("pymupdf", "cairosvg", "rsvg-convert", "inkscape", "resvg", "magick", "pil")


def render_svg_to_png(
    svg_source: Any,
    png_path: Path,
    target_width: Optional[int] = None,
    scale_factor: float = 2.0,
    min_width: int = 800,
    max_width: int = 2400,
    prefer: Optional[Sequence[str]] = None,
    background: str = "#FFFFFF",
) -> Tuple[bool, str, Dict[str, Any]]:
    """Render SVG (path or Element) to a real PNG preview.

    Returns (ok, backend, meta). Tries every backend until one produces a valid,
    non-blank PNG. CSS is inlined and markers expanded in a render-only copy.
    """
    png_path = Path(png_path)
    png_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        root, prep_meta = prepare_render_tree(svg_source)
    except Exception as exc:  # noqa: BLE001
        return False, "none", {"error": f"prepare failed: {exc}"}
    xml_bytes = tree_to_bytes(root)
    order = list(prefer) if prefer else []
    for b in BACKEND_ORDER:
        if b not in order:
            order.append(b)
    errors: Dict[str, Any] = {}
    for backend in order:
        if backend == "pymupdf":
            ok, used, meta = _render_pymupdf(xml_bytes, png_path, root, target_width, scale_factor, min_width, max_width)
        elif backend == "cairosvg":
            ok, used, meta = _render_cairosvg(xml_bytes, png_path, root, target_width, scale_factor, min_width, max_width)
        elif backend in ("rsvg-convert", "inkscape", "resvg", "magick"):
            ok, used, meta = _render_cli(xml_bytes, png_path, root, target_width, scale_factor, min_width, max_width, backend)
        elif backend == "pil":
            ok, used, meta = _render_pil(root, png_path, target_width, scale_factor, min_width, max_width, background=background)
        else:
            continue
        if ok:
            meta = dict(meta)
            meta.update(prep_meta)
            meta["backend"] = used
            return True, used, meta
        errors[used] = meta.get("error", "failed")
    return False, "none", {"errors": errors, "prep": prep_meta}


def render_many(
    svg_paths: Sequence[Path],
    png_paths: Sequence[Path],
    background: str = "#FFFFFF",
    prefer: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    for svg_p, png_p in zip(svg_paths, png_paths):
        ok, backend, meta = render_svg_to_png(svg_p, png_p, prefer=prefer, background=background)
        results.append({"svg": str(svg_p), "png": str(png_p), "ok": ok, "backend": backend, "meta": meta})
    return results


# ---------------------------------------------------------------------------
# Contact sheet
# ---------------------------------------------------------------------------


def compose_contact_sheet(
    items: Sequence[Tuple[Path, str]],
    out_path: Path,
    max_width: int = 1600,
    padding: int = 24,
    gap: int = 22,
    background: str = "#FFFFFF",
    title: str = "",
) -> Tuple[bool, Dict[str, Any]]:
    """Stack figure preview PNGs vertically with labels into one overview image."""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception as exc:  # noqa: BLE001
        return False, {"error": f"PIL unavailable: {exc}"}
    items = [(Path(p), label) for p, label in items if str(p) and Path(p).is_file()]
    if not items:
        return False, {"error": "no PNG previews to compose"}
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fonts_dir = None
    try:
        import matplotlib

        fonts_dir = Path(matplotlib.get_data_path()) / "fonts" / "ttf"
    except Exception:
        fonts_dir = None

    def font(size: int, bold: bool = False):
        cands = []
        if fonts_dir:
            cands.append(str(fonts_dir / ("DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf")))
        cands += ["C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf", "C:/Windows/Fonts/segoeui.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]
        for c in cands:
            if c and Path(c).exists():
                try:
                    return ImageFont.truetype(c, size)
                except Exception:
                    continue
        try:
            return ImageFont.load_default()
        except Exception:
            return None

    label_font = font(20, bold=True)
    title_font = font(26, bold=True)
    inner_w = max_width - 2 * padding
    panels: List[Tuple[Any, str]] = []
    for p, label in items:
        im = Image.open(p).convert("RGB")
        if im.width != inner_w:
            nh = max(1, int(round(im.height * inner_w / im.width)))
            im = im.resize((inner_w, nh), Image.LANCZOS)
        panels.append((im, label))

    title_h = 0
    if title:
        title_h = 52
    label_h = 32
    total_h = padding + title_h + sum(im.height + label_h + gap for im, _ in panels) + padding
    sheet = Image.new("RGB", (max_width, total_h), background)
    draw = ImageDraw.Draw(sheet)
    y = padding
    if title and title_font:
        draw.text((padding, y), title, font=title_font, fill=(15, 23, 42))
        y += title_h
    for im, label in panels:
        if label_font:
            draw.text((padding, y), label, font=label_font, fill=(30, 41, 59))
        y += label_h
        sheet.paste(im, (padding, y))
        y += im.height + gap
        draw.line([(padding, y - gap // 2), (max_width - padding, y - gap // 2)], fill=(226, 232, 240), width=1)
    sheet.save(str(out_path), format="PNG", optimize=True)
    return True, {"path": str(out_path), "width": max_width, "height": total_h, "panels": len(panels)}


# ---------------------------------------------------------------------------
# Optional lightweight CLI for debugging renderers
# ---------------------------------------------------------------------------


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Render an SVG to PNG with multi-backend fallback.")
    parser.add_argument("--svg", required=True)
    parser.add_argument("--png", required=True)
    parser.add_argument("--width", type=int, default=0)
    parser.add_argument("--prefer", default="")
    args = parser.parse_args()
    ok, backend, meta = render_svg_to_png(
        Path(args.svg),
        Path(args.png),
        target_width=args.width or None,
        prefer=[p.strip() for p in args.prefer.split(",") if p.strip()] or None,
    )
    import json

    print(json.dumps({"ok": ok, "backend": backend, "meta": meta}, ensure_ascii=False, indent=2))
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
