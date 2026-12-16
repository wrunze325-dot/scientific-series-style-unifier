#!/usr/bin/env python3
"""Shared helpers for the v3 scientific figure series style-unification skill.

Stdlib-first. Optional PyYAML / PIL / PyMuPDF are probed lazily.
This module never prints or stores secret values.
"""

import sys

sys.dont_write_bytecode = True

import csv
import hashlib
import json
import math
import os
import re
import shutil
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"
XML_NS = "http://www.w3.org/XML/1998/namespace"

KNOWN_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff")
KNOWN_SVG_EXTS = (".svg",)
TEXT_EXTS = (".md", ".txt", ".json", ".yaml", ".yml", ".toml", ".csv", ".tsv", ".tex", ".py", ".sh", ".js", ".html", ".css", ".svg", ".xml")

DEFAULT_PALETTE: Dict[str, str] = {
    "primary": "#1D4ED8",
    "secondary": "#3B82F6",
    "accent": "#D97706",
    "neutral": "#334155",
    "fill_light": "#EFF6FF",
    "background": "#FFFFFF",
    "text": "#0F172A",
    "stroke": "#1E293B",
}

PALETTE_SLOTS = ("primary", "secondary", "accent", "neutral", "fill_light", "background", "text", "stroke")

DEFAULT_STYLE: Dict[str, Any] = {
    "font_family": "DejaVu Sans, Arial, Helvetica, sans-serif",
    "title_font_size": 16,
    "label_font_size": 12,
    "small_font_size": 10,
    "palette": dict(DEFAULT_PALETTE),
    "stroke_width": 2.0,
    "corner_radius": 8.0,
    "arrow_size": 8.0,
    "title_font_weight": "700",
}

NAMED_COLORS: Dict[str, str] = {
    "white": "#FFFFFF",
    "black": "#000000",
    "red": "#FF0000",
    "green": "#008000",
    "lime": "#00FF00",
    "blue": "#0000FF",
    "yellow": "#FFFF00",
    "cyan": "#00FFFF",
    "aqua": "#00FFFF",
    "magenta": "#FF00FF",
    "fuchsia": "#FF00FF",
    "gray": "#808080",
    "grey": "#808080",
    "silver": "#C0C0C0",
    "maroon": "#800000",
    "olive": "#808000",
    "purple": "#800080",
    "teal": "#008080",
    "navy": "#000080",
    "orange": "#FFA500",
    "pink": "#FFC0CB",
    "brown": "#A52A2A",
    "gold": "#FFD700",
    "indigo": "#4B0082",
    "violet": "#EE82EE",
    "coral": "#FF7F50",
    "tomato": "#FF6347",
    "crimson": "#DC143C",
    "darkblue": "#00008B",
    "darkgreen": "#006400",
    "darkred": "#8B0000",
    "darkgray": "#A9A9A9",
    "darkgrey": "#A9A9A9",
    "lightgray": "#D3D3D3",
    "lightgrey": "#D3D3D3",
    "lightblue": "#ADD8E6",
    "lightgreen": "#90EE90",
    "steelblue": "#4682B4",
    "royalblue": "#4169E1",
    "dodgerblue": "#1E90FF",
    "skyblue": "#87CEEB",
    "slategray": "#708090",
    "slategrey": "#708090",
    "whitesmoke": "#F5F5F5",
    "ivory": "#FFFFF0",
    "beige": "#F5F5DC",
    "mintcream": "#F5FFFA",
    "lavender": "#E6E6FA",
    "aliceblue": "#F0F8FF",
    "ghostwhite": "#F8F8FF",
    "snow": "#FFFAFA",
    "seashell": "#FFF5EE",
    "linen": "#FAF0E6",
    "wheat": "#F5DEB3",
    "khaki": "#F0E68C",
    "salmon": "#FA8072",
    "sienna": "#A0522D",
    "chocolate": "#D2691E",
    "peru": "#CD853F",
    "tan": "#D2B48C",
    "orchid": "#DA70D6",
    "plum": "#DDA0DD",
    "turquoise": "#40E0D0",
    "aquamarine": "#7FFFD4",
    "forestgreen": "#228B22",
    "seagreen": "#2E8B57",
    "mediumblue": "#0000CD",
    "midnightblue": "#191970",
    "firebrick": "#B22222",
    "indianred": "#CD5C5C",
    "goldenrod": "#DAA520",
    "darkorange": "#FF8C00",
}

ROLE_KEYWORDS = {
    "background": ("bg", "background", "backdrop", "canvas", "paper"),
    "title": ("title", "heading", "header", "caption_title", "fig_title", "chart_title"),
    "small": ("small", "caption", "note", "footnote", "sub", "legend", "axis", "tick", "annotation"),
    "accent": ("accent", "highlight", "warn", "alert", "emphasis", "hot", "key", "star"),
    "secondary": ("secondary", "sub", "muted", "alt", "aux", "support"),
    "primary": ("primary", "main", "body", "base", "core"),
    "neutral": ("neutral", "gray", "grey", "border", "line"),
    "fill": ("fill", "panel", "card", "box", "node", "stage", "surface"),
    "arrow": ("arrow", "connector", "flow", "link", "edge"),
}


# ---------------------------------------------------------------------------
# Generic IO / JSON helpers
# ---------------------------------------------------------------------------


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_text_safe(path: Path, encoding: str = "utf-8") -> str:
    """Read text robustly, tolerating UTF-8 BOM and UTF-16 files (e.g. PowerShell redirects)."""
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    for enc in (encoding, "utf-8-sig", "utf-16"):
        try:
            text = raw.decode(enc)
            if text.startswith("\ufeff"):
                text = text[1:]
            return text
        except (UnicodeDecodeError, UnicodeError):
            continue
    return raw.decode("utf-8", errors="replace")


def load_json_if_exists(path: Optional[Path]) -> Optional[Any]:
    if path is None:
        return None
    try:
        if path.exists() and path.is_file():
            return json.loads(read_text_safe(path))
    except (OSError, ValueError):
        return None
    return None


def load_json_text(text: str) -> Optional[Any]:
    try:
        return json.loads(text)
    except Exception:
        # Tolerate trailing commas and // comments in hand-written contracts.
        cleaned = re.sub(r"//[^\n]*", "", text)
        cleaned = re.sub(r"/\*.*?\*/", "", cleaned, flags=re.S)
        cleaned = re.sub(r",(\s*[}\]])", r"\1", cleaned)
        try:
            return json.loads(cleaned)
        except Exception:
            return None


def sanitize_for_json(value: Any, depth: int = 0) -> Any:
    """Make a value strictly JSON-serialisable (no NaN/Infinity, no Path)."""
    if depth > 12:
        return str(value)
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return 0.0
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): sanitize_for_json(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [sanitize_for_json(v, depth + 1) for v in value]
    if hasattr(value, "item"):
        try:
            return sanitize_for_json(value.item(), depth + 1)
        except Exception:
            pass
    return str(value)


def write_json(path: Path, payload: Any, indent: int = 2) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    clean = sanitize_for_json(payload)
    text = json.dumps(clean, indent=indent, ensure_ascii=False, allow_nan=False)
    path.write_text(text + "\n", encoding="utf-8")
    return path


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    try:
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
    except OSError:
        return ""
    return h.hexdigest()


def parse_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        if isinstance(value, (int, float)):
            v = float(value)
            return default if math.isnan(v) or math.isinf(v) else v
        m = re.search(r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", str(value))
        if not m:
            return default
        v = float(m.group(0))
        return default if math.isnan(v) or math.isinf(v) else v
    except Exception:
        return default


def parse_number_string(value: Any) -> str:
    """Normalise a numeric-ish string such as '2px' / '2.0' to a compact canonical form."""
    v = parse_float(value, 0.0)
    if abs(v - round(v)) < 1e-9:
        return str(int(round(v)))
    return f"{v:.4f}".rstrip("0").rstrip(".")


def safe_slug(name: str, max_len: int = 64) -> str:
    slug = re.sub(r"[^A-Za-z0-9_\-]+", "_", str(name)).strip("_")
    return (slug or "item")[:max_len]


# ---------------------------------------------------------------------------
# Minimal YAML parsing (for environment/resources.yaml when PyYAML is absent)
# ---------------------------------------------------------------------------


def _yaml_scalar(raw: str) -> Any:
    s = raw.strip()
    if not s:
        return ""
    if s in ("null", "Null", "NULL", "~"):
        return None
    if s in ("true", "True", "TRUE", "yes", "on"):
        return True
    if s in ("false", "False", "FALSE", "no", "off"):
        return False
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        try:
            if s.startswith('"'):
                return json.loads(s)
        except Exception:
            pass
        return s[1:-1]
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        return [_yaml_scalar(part) for part in _split_top_level(inner, ",")]
    if s.startswith("{") and s.endswith("}"):
        inner = s[1:-1].strip()
        out: Dict[str, Any] = {}
        if inner:
            for part in _split_top_level(inner, ","):
                if ":" in part:
                    k, v = part.split(":", 1)
                    out[_yaml_scalar(k)] = _yaml_scalar(v)  # type: ignore[index]
        return out
    try:
        if re.fullmatch(r"-?\d+", s):
            return int(s)
        if re.fullmatch(r"-?\d+\.\d+", s):
            return float(s)
    except ValueError:
        pass
    return s


def _split_top_level(text: str, sep: str) -> List[str]:
    parts: List[str] = []
    buf: List[str] = []
    depth = 0
    quote: Optional[str] = None
    for ch in text:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            continue
        if ch in "[{(":
            depth += 1
        elif ch in "]})":
            depth -= 1
        if ch == sep and depth <= 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf).strip())
    return parts


def parse_yaml_minimal(text: str) -> Any:
    """Small indentation-based YAML subset parser; enough for resources.yaml probing."""
    lines: List[Tuple[int, str]] = []
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        stripped = raw.strip()
        if stripped in ("---", "..."):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        lines.append((indent, stripped))
    if not lines:
        return {}

    def parse_block(idx: int, base_indent: int) -> Tuple[Any, int]:
        # Determine list vs mapping from the first line.
        if idx >= len(lines):
            return {}, idx
        is_list = lines[idx][1].startswith("- ") or lines[idx][1] == "-"
        container: Any = [] if is_list else {}
        while idx < len(lines):
            indent, content = lines[idx]
            if indent < base_indent:
                break
            if indent > base_indent:
                # Should have been consumed by nested parse; skip defensively.
                idx += 1
                continue
            if is_list:
                if not (content.startswith("- ") or content == "-"):
                    break
                rest = content[2:].strip() if content.startswith("- ") else ""
                if not rest:
                    idx += 1
                    if idx < len(lines) and lines[idx][0] > indent:
                        val, idx = parse_block(idx, lines[idx][0])
                        container.append(val)
                    else:
                        container.append(None)
                    continue
                if ":" in rest and not rest.startswith(("'", '"', "[", "{")):
                    item: Dict[str, Any] = {}
                    k, v = rest.split(":", 1)
                    key = str(_yaml_scalar(k))
                    v = v.strip()
                    if v:
                        item[key] = _yaml_scalar(v)
                        idx += 1
                    else:
                        idx += 1
                        if idx < len(lines) and lines[idx][0] > indent:
                            val, idx = parse_block(idx, lines[idx][0])
                            item[key] = val
                    while idx < len(lines) and lines[idx][0] > indent:
                        sub_indent, sub_content = lines[idx]
                        if sub_content.startswith("- "):
                            break
                        if ":" in sub_content:
                            sk, sv = sub_content.split(":", 1)
                            skey = str(_yaml_scalar(sk))
                            sv = sv.strip()
                            if sv:
                                item[skey] = _yaml_scalar(sv)
                                idx += 1
                            else:
                                idx += 1
                                if idx < len(lines) and lines[idx][0] > sub_indent:
                                    val, idx = parse_block(idx, lines[idx][0])
                                    item[skey] = val
                                else:
                                    item[skey] = None
                        else:
                            idx += 1
                    container.append(item)
                else:
                    container.append(_yaml_scalar(rest))
                    idx += 1
            else:
                if ":" not in content:
                    idx += 1
                    continue
                k, v = content.split(":", 1)
                key = str(_yaml_scalar(k))
                v = v.strip()
                if v:
                    container[key] = _yaml_scalar(v)
                    idx += 1
                else:
                    idx += 1
                    if idx < len(lines) and lines[idx][0] > indent:
                        val, idx = parse_block(idx, lines[idx][0])
                        container[key] = val
                    else:
                        container[key] = None
        return container, idx

    try:
        parsed, _ = parse_block(0, lines[0][0])
        return parsed
    except Exception:
        return {}


def load_yaml_file(path: Path) -> Any:
    text = read_text_safe(path)
    if not text.strip():
        return {}
    try:
        import yaml  # type: ignore

        try:
            return yaml.safe_load(text)
        except Exception:
            return parse_yaml_minimal(text)
    except Exception:
        return parse_yaml_minimal(text)


# ---------------------------------------------------------------------------
# Colour helpers
# ---------------------------------------------------------------------------


def _clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, v))


def hex_to_rgb(color: str) -> Optional[Tuple[int, int, int]]:
    m = re.fullmatch(r"#([0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})", color.strip())
    if not m:
        return None
    h = m.group(1)
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    if len(h) == 8:
        h = h[:6]
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def rgb_to_hex(rgb: Tuple[float, float, float]) -> str:
    r, g, b = (int(round(_clamp(x, 0, 255))) for x in rgb)
    return f"#{r:02X}{g:02X}{b:02X}"


def parse_color(value: Any) -> Optional[Dict[str, Any]]:
    """Return {'kind':'hex'|'none'|'url'|'current'|'other', 'hex':..., 'raw':...}."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    low = raw.lower()
    if low in ("none", "transparent"):
        return {"kind": "none", "hex": None, "raw": raw}
    if low.startswith("url("):
        return {"kind": "url", "hex": None, "raw": raw}
    if low in ("currentcolor", "inherit", "initial", "unset"):
        return {"kind": "current", "hex": None, "raw": raw}
    if raw.startswith("#"):
        rgb = hex_to_rgb(raw)
        if rgb:
            return {"kind": "hex", "hex": rgb_to_hex(rgb), "raw": raw}
    m = re.match(r"rgba?\(([^)]+)\)", low)
    if m:
        parts = [p.strip() for p in re.split(r"[,\s/]+", m.group(1)) if p.strip()]
        try:
            vals: List[float] = []
            for p in parts[:3]:
                if p.endswith("%"):
                    vals.append(float(p[:-1]) * 2.55)
                else:
                    vals.append(float(p))
            if len(vals) == 3:
                return {"kind": "hex", "hex": rgb_to_hex(tuple(vals)), "raw": raw}
        except ValueError:
            pass
    if low in NAMED_COLORS:
        return {"kind": "hex", "hex": NAMED_COLORS[low], "raw": raw}
    return {"kind": "other", "hex": None, "raw": raw}


def normalize_color(value: Any) -> Optional[str]:
    c = parse_color(value)
    if c and c["kind"] == "hex":
        return c["hex"]
    return None


def color_luminance(color: str) -> float:
    rgb = hex_to_rgb(color)
    if not rgb:
        return 1.0
    r, g, b = (x / 255.0 for x in rgb)
    r, g, b = ((c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4) for c in (r, g, b))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def color_hsv(color: str) -> Tuple[float, float, float]:
    rgb = hex_to_rgb(color)
    if not rgb:
        return 0.0, 0.0, 1.0
    r, g, b = (x / 255.0 for x in rgb)
    mx, mn = max(r, g, b), min(r, g, b)
    diff = mx - mn
    if diff < 1e-9:
        h = 0.0
    elif mx == r:
        h = (60 * ((g - b) / diff) + 360) % 360
    elif mx == g:
        h = (60 * ((b - r) / diff) + 120) % 360
    else:
        h = (60 * ((r - g) / diff) + 240) % 360
    s = 0.0 if mx < 1e-9 else diff / mx
    return h, s, mx


def color_distance(c1: str, c2: str) -> float:
    a = hex_to_rgb(c1)
    b = hex_to_rgb(c2)
    if not a or not b:
        return 999.0
    return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b)))


def contrast_ratio(c1: str, c2: str) -> float:
    l1, l2 = color_luminance(c1), color_luminance(c2)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def ensure_text_contrast(palette: Dict[str, str]) -> Tuple[str, Dict[str, Any]]:
    """Return (text_color, info). Protects readability on dark backgrounds."""
    text = normalize_color(palette.get("text")) or DEFAULT_PALETTE["text"]
    bg = normalize_color(palette.get("background")) or DEFAULT_PALETTE["background"]
    info: Dict[str, Any] = {"requested_text": text, "background": bg}
    ratio = contrast_ratio(text, bg)
    info["initial_contrast"] = round(ratio, 2)
    if ratio >= 4.5:
        info["adjusted"] = False
        info["text"] = text
        return text, info
    # Candidate fallbacks that keep the series palette identity.
    candidates: List[Tuple[str, str]] = []
    if color_luminance(bg) < 0.42:
        candidates = [("#FFFFFF", "white"), (normalize_color(palette.get("fill_light")) or "#EFF6FF", "fill_light")]
    else:
        for key in ("stroke", "neutral", "primary"):
            c = normalize_color(palette.get(key))
            if c:
                candidates.append((c, key))
        candidates.append(("#111827", "near_black"))
    for cand, source in candidates:
        if cand and contrast_ratio(cand, bg) > ratio:
            info["adjusted"] = True
            info["text"] = cand
            info["fallback_source"] = source
            info["final_contrast"] = round(contrast_ratio(cand, bg), 2)
            return cand, info
    info["adjusted"] = False
    info["text"] = text
    return text, info


# ---------------------------------------------------------------------------
# XML / SVG low-level helpers
# ---------------------------------------------------------------------------


def strip_ns(tag: Any) -> str:
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def parse_svg_tree(path: Path) -> Tuple[Optional[ET.Element], Optional[ET.ElementTree], Optional[str]]:
    """Parse an SVG file preserving comments. Returns (root, tree, error)."""
    try:
        text = read_text_safe(path)
        # Strip a UTF-8 BOM if present.
        if text.startswith("\ufeff"):
            text = text[1:]
        parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
        root = ET.fromstring(text, parser=parser)
        tree = ET.ElementTree(root)
        return root, tree, None
    except Exception as exc:  # noqa: BLE001
        try:
            tree = ET.parse(str(path))
            return tree.getroot(), tree, None
        except Exception as exc2:  # noqa: BLE001
            return None, None, f"{exc2}"


def is_comment(elem: ET.Element) -> bool:
    return not isinstance(elem.tag, str)


def elem_children(elem: ET.Element) -> List[ET.Element]:
    return [c for c in list(elem) if isinstance(c.tag, str)]


def iter_elements(root: ET.Element) -> Iterable[ET.Element]:
    for elem in root.iter():
        if isinstance(elem.tag, str):
            yield elem


def parse_style_attr(style_str: Optional[str]) -> Dict[str, str]:
    result: Dict[str, str] = {}
    if not style_str:
        return result
    pieces = _split_top_level(style_str, ";")
    for part in pieces:
        if ":" in part:
            k, v = part.split(":", 1)
            k = k.strip().lower()
            v = v.strip()
            if k:
                result[k] = v
    return result


def format_style_attr(style_map: Dict[str, str]) -> str:
    return "; ".join(f"{k}: {v}" for k, v in style_map.items())


def parse_viewbox(svg_root: ET.Element) -> Optional[List[float]]:
    vb = svg_root.attrib.get("viewBox")
    if vb:
        parts = re.split(r"[\s,]+", vb.strip())
        if len(parts) == 4:
            try:
                return [float(x) for x in parts]
            except ValueError:
                pass
    w = svg_root.attrib.get("width", "")
    h = svg_root.attrib.get("height", "")
    if w and h:
        wf = parse_float(w, 0.0)
        hf = parse_float(h, 0.0)
        if wf > 0 and hf > 0:
            return [0.0, 0.0, wf, hf]
    return None


def get_attr_or_style(elem: ET.Element, name: str) -> Optional[str]:
    style_map = parse_style_attr(elem.attrib.get("style"))
    if name in style_map:
        return style_map[name]
    return elem.attrib.get(name)


def parse_transform(transform: Optional[str]) -> Tuple[float, float, float, float, float, float]:
    """Parse an SVG transform list into an affine matrix (a,b,c,d,e,f)."""
    m = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    if not transform:
        return m

    def mul(m1: Tuple[float, ...], m2: Tuple[float, ...]) -> Tuple[float, float, float, float, float, float]:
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

    for name, args_str in re.findall(r"([a-zA-Z]+)\s*\(([^)]*)\)", transform):
        nums = [parse_float(x) for x in re.split(r"[\s,]+", args_str.strip()) if x.strip()]
        low = name.lower()
        if low == "translate" and nums:
            tx = nums[0]
            ty = nums[1] if len(nums) > 1 else 0.0
            m = mul(m, (1, 0, 0, 1, tx, ty))
        elif low == "scale" and nums:
            sx = nums[0]
            sy = nums[1] if len(nums) > 1 else sx
            m = mul(m, (sx, 0, 0, sy, 0, 0))
        elif low == "matrix" and len(nums) >= 6:
            m = mul(m, tuple(nums[:6]))  # type: ignore[arg-type]
        elif low == "rotate" and nums:
            ang = math.radians(nums[0])
            ca, sa = math.cos(ang), math.sin(ang)
            cx = nums[1] if len(nums) > 2 else 0.0
            cy = nums[2] if len(nums) > 2 else 0.0
            if cx or cy:
                m = mul(m, (1, 0, 0, 1, cx, cy))
            m = mul(m, (ca, sa, -sa, ca, 0, 0))
            if cx or cy:
                m = mul(m, (1, 0, 0, 1, -cx, -cy))
        elif low == "skewx" and nums:
            m = mul(m, (1, 0, math.tan(math.radians(nums[0])), 1, 0, 0))
        elif low == "skewy" and nums:
            m = mul(m, (1, math.tan(math.radians(nums[0])), 0, 1, 0, 0))
    return m


def apply_matrix(m: Tuple[float, float, float, float, float, float], x: float, y: float) -> Tuple[float, float]:
    a, b, c, d, e, f = m
    return a * x + c * y + e, b * x + d * y + f


def matrix_scale(m: Tuple[float, float, float, float, float, float]) -> Tuple[float, float]:
    a, b, c, d, _, _ = m
    sx = math.hypot(a, b)
    sy = math.hypot(c, d)
    return sx or 1.0, sy or 1.0


def parse_points(points: str) -> List[Tuple[float, float]]:
    nums = [parse_float(x) for x in re.split(r"[\s,]+", (points or "").strip()) if x.strip()]
    return [(nums[i], nums[i + 1]) for i in range(0, len(nums) - 1, 2)]


def _path_points(d: str) -> List[Tuple[float, float]]:
    """Coarse list of points along an SVG path (for bbox estimation)."""
    pts: List[Tuple[float, float]] = []
    if not d:
        return pts
    tokens = re.findall(r"[MmLlHhVvCcSsQqTtAaZz]|-?\d*\.?\d+(?:[eE][+-]?\d+)?", d)
    i = 0
    cx = cy = 0.0
    sx = sy = 0.0
    cmd = ""
    nums: List[float] = []

    def flush() -> None:
        nonlocal cx, cy, sx, sy, cmd, nums
        if not cmd:
            nums = []
            return
        rel = cmd.islower()
        c = cmd.upper()
        k = 0
        if c == "M":
            while k + 1 < len(nums):
                nx, ny = nums[k], nums[k + 1]
                if rel:
                    nx, ny = cx + nx, cy + ny
                cx, cy = nx, ny
                pts.append((cx, cy))
                if k == 0:
                    sx, sy = cx, cy
                    cmd = "l" if rel else "L"
                k += 2
        elif c == "L":
            while k + 1 < len(nums):
                nx, ny = nums[k], nums[k + 1]
                if rel:
                    nx, ny = cx + nx, cy + ny
                cx, cy = nx, ny
                pts.append((cx, cy))
                k += 2
        elif c == "H":
            for v in nums:
                cx = cx + v if rel else v
                pts.append((cx, cy))
        elif c == "V":
            for v in nums:
                cy = cy + v if rel else v
                pts.append((cx, cy))
        elif c in ("C", "S", "Q", "T"):
            step = 6 if c == "C" else (4 if c in ("S", "Q") else 2)
            while k + step - 1 < len(nums):
                chunk = nums[k : k + step]
                if rel:
                    chunk = [chunk[j] + (cx if j % 2 == 0 else cy) for j in range(len(chunk))]
                pts.extend((chunk[j], chunk[j + 1]) for j in range(0, len(chunk) - 1, 2))
                cx, cy = chunk[-2], chunk[-1]
                pts.append((cx, cy))
                k += step
        elif c == "A":
            while k + 6 < len(nums):
                nx, ny = nums[k + 5], nums[k + 6]
                if rel:
                    nx, ny = cx + nx, cy + ny
                cx, cy = nx, ny
                pts.append((cx, cy))
                k += 7
        elif c == "Z":
            cx, cy = sx, sy
            pts.append((cx, cy))
        nums = []
        cmd = ""

    for tok in tokens:
        if re.fullmatch(r"[A-Za-z]", tok):
            if tok.upper() == "Z":
                # close previous path then handle Z
                flush()
                cx, cy = sx, sy
                pts.append((cx, cy))
                cmd = ""
                continue
            flush()
            cmd = tok
            nums = []
        else:
            nums.append(parse_float(tok))
    flush()
    return pts


LINEAR_TAGS = ("line", "polyline", "path", "rect", "circle", "ellipse", "polygon", "text", "image", "use")
SHAPE_TAGS = ("rect", "circle", "ellipse", "polygon", "polyline", "path", "line", "text", "image", "use")


# ---------------------------------------------------------------------------
# SVG style context (CSS <style> + inline + presentation attributes + inheritance)
# ---------------------------------------------------------------------------

INHERITED_PROPS = (
    "font-family",
    "font-size",
    "font-weight",
    "font-style",
    "text-anchor",
    "fill",
    "stroke",
    "stroke-width",
    "stroke-linecap",
    "stroke-linejoin",
    "stroke-dasharray",
    "fill-opacity",
    "stroke-opacity",
    "letter-spacing",
    "visibility",
)
PRESENTATION_PROPS = (
    "fill",
    "stroke",
    "stroke-width",
    "stroke-linecap",
    "stroke-linejoin",
    "stroke-dasharray",
    "stroke-opacity",
    "fill-opacity",
    "opacity",
    "font-family",
    "font-size",
    "font-weight",
    "font-style",
    "text-anchor",
    "dominant-baseline",
    "letter-spacing",
    "color",
    "rx",
    "ry",
    "marker-start",
    "marker-mid",
    "marker-end",
    "display",
    "visibility",
    "stop-color",
    "flood-color",
)


def _strip_at_rules(css: str) -> str:
    """Remove @import/@charset/@font-face/@keyframes and flatten @media/@supports blocks."""
    out: List[str] = []
    i = 0
    n = len(css)
    while i < n:
        if css[i] == "@":
            # Find end of at-rule: either ';' or a balanced block.
            j = i
            while j < n and css[j] not in ";{":
                j += 1
            if j >= n:
                break
            if css[j] == ";":
                i = j + 1
                continue
            # Balanced block
            depth = 0
            k = j
            while k < n:
                if css[k] == "{":
                    depth += 1
                elif css[k] == "}":
                    depth -= 1
                    if depth == 0:
                        break
                k += 1
            header = css[i:j].strip().lower()
            inner = css[j + 1 : k]
            if header.startswith("@media") or header.startswith("@supports") or header.startswith("@layer"):
                out.append(_strip_at_rules(inner))
            i = k + 1
            continue
        out.append(css[i])
        i += 1
    return "".join(out)


def parse_css_text(css: str) -> Dict[str, Any]:
    """Parse a CSS stylesheet into rules + custom properties."""
    css = re.sub(r"/\*.*?\*/", "", css or "", flags=re.S)
    css = _strip_at_rules(css)
    rules: List[Dict[str, Any]] = []
    variables: Dict[str, str] = {}
    idx = 0
    n = len(css)
    order = 0
    while idx < n:
        brace = css.find("{", idx)
        if brace < 0:
            break
        selector_text = css[idx:brace].strip()
        depth = 0
        k = brace
        while k < n:
            if css[k] == "{":
                depth += 1
            elif css[k] == "}":
                depth -= 1
                if depth == 0:
                    break
            k += 1
        body = css[brace + 1 : k]
        idx = k + 1
        if not selector_text or not body.strip():
            continue
        decls: Dict[str, str] = {}
        for part in _split_top_level(body, ";"):
            if ":" not in part:
                continue
            pk, pv = part.split(":", 1)
            pk = pk.strip().lower()
            pv = pv.strip()
            if pk.startswith("--"):
                variables[pk] = pv
            if pk:
                decls[pk] = pv
        if not decls:
            continue
        for sel in _split_top_level(selector_text, ","):
            sel = sel.strip()
            if not sel:
                continue
            rules.append(
                {
                    "selector": sel,
                    "declarations": decls,
                    "specificity": selector_specificity(sel),
                    "order": order,
                }
            )
            order += 1
    # Resolve var() references in declarations.
    if variables:
        for rule in rules:
            rule["declarations"] = {k: resolve_css_vars(v, variables) for k, v in rule["declarations"].items()}
    return {"rules": rules, "variables": variables}


def resolve_css_vars(value: str, variables: Dict[str, str], depth: int = 0) -> str:
    if depth > 6 or "var(" not in value:
        return value

    def repl(m: re.Match) -> str:
        inner = m.group(1)
        parts = _split_top_level(inner, ",")
        name = parts[0].strip()
        fallback = parts[1].strip() if len(parts) > 1 else ""
        return resolve_css_vars(variables.get(name, fallback), variables, depth + 1)

    return re.sub(r"var\(([^()]*(?:\([^()]*\)[^()]*)*)\)", repl, value)


def _parse_compound(compound: str) -> Dict[str, Any]:
    info: Dict[str, Any] = {"tag": None, "ids": [], "classes": [], "attrs": [], "pseudos": [], "universal": False}
    c = compound.strip()
    if not c:
        return info
    m = re.match(r"^([A-Za-z][\w-]*|\*)", c)
    if m:
        tok = m.group(1)
        if tok == "*":
            info["universal"] = True
        else:
            info["tag"] = tok.lower()
        c = c[m.end() :]
    for tok in re.finditer(r"([#.][\w-]+|\[[^\]]+\]|::?[\w-]+(?:\([^)]*\))?)", c):
        t = tok.group(1)
        if t.startswith("#"):
            info["ids"].append(t[1:])
        elif t.startswith("."):
            info["classes"].append(t[1:])
        elif t.startswith("["):
            inner = t[1:-1].strip()
            if "=" in inner:
                ak, av = inner.split("=", 1)
                info["attrs"].append((ak.strip(), av.strip().strip("'\"")))
            else:
                info["attrs"].append((inner, None))
        elif t.startswith(":"):
            info["pseudos"].append(t)
    return info


def selector_specificity(selector: str) -> Tuple[int, int, int]:
    ids = classes = tags = 0
    for comp in _selector_parts(selector):
        info = _parse_compound(comp[1])
        ids += len(info["ids"])
        classes += len(info["classes"]) + len(info["attrs"]) + len([p for p in info["pseudos"] if p != ":root"])
        if info["tag"]:
            tags += 1
    return ids, classes, tags


def _selector_parts(selector: str) -> List[Tuple[str, str]]:
    sel = re.sub(r"\s*([>+~])\s*", r" \1 ", selector.strip())
    parts = sel.split()
    seq: List[Tuple[str, str]] = []
    comb = " "
    for p in parts:
        if p in (">", "+", "~"):
            comb = p
        else:
            seq.append((comb, p))
            comb = " "
    return seq


def _compound_matches(elem: ET.Element, info: Dict[str, Any]) -> bool:
    tag = strip_ns(elem.tag).lower()
    if info["tag"] and info["tag"] != tag:
        return False
    eid = elem.attrib.get("id", "")
    for wanted in info["ids"]:
        if eid != wanted:
            return False
    classes = set((elem.attrib.get("class") or "").split())
    for wanted in info["classes"]:
        if wanted not in classes:
            return False
    for ak, av in info["attrs"]:
        if ak not in elem.attrib:
            return False
        if av is not None and elem.attrib.get(ak) != av:
            return False
    for pseudo in info["pseudos"]:
        if pseudo == ":root":
            if strip_ns(elem.tag) != "svg":
                return False
        # Other structural pseudo-classes are ignored for robustness.
    return True


class SvgStyleContext:
    """Computes effective styles for SVG elements from CSS, attributes and inheritance."""

    def __init__(self, root: ET.Element):
        self.root = root
        self.rules: List[Dict[str, Any]] = []
        self.variables: Dict[str, str] = {}
        self.parent_map: Dict[ET.Element, Optional[ET.Element]] = {root: None}
        self._build_parent_map(root)
        for elem in iter_elements(root):
            if strip_ns(elem.tag).lower() == "style":
                css = "".join(elem.itertext())
                parsed = parse_css_text(css)
                self.rules.extend(parsed["rules"])
                self.variables.update(parsed["variables"])
        for i, r in enumerate(self.rules):
            r["order"] = i
        self.rules.sort(key=lambda r: (r["specificity"], r["order"]))
        self._own_cache: Dict[int, Dict[str, str]] = {}
        self._eff_cache: Dict[int, Dict[str, str]] = {}

    def _build_parent_map(self, elem: ET.Element, parent: Optional[ET.Element] = None) -> None:
        self.parent_map[elem] = parent
        for child in list(elem):
            if isinstance(child.tag, str):
                self._build_parent_map(child, elem)

    def ancestors(self, elem: ET.Element) -> List[ET.Element]:
        chain: List[ET.Element] = []
        cur = self.parent_map.get(elem)
        while cur is not None:
            chain.append(cur)
            cur = self.parent_map.get(cur)
        chain.reverse()
        return chain

    def _rule_matches(self, elem: ET.Element, selector: str) -> bool:
        seq = _selector_parts(selector)
        if not seq:
            return False
        if not _compound_matches(elem, _parse_compound(seq[-1][1])):
            return False
        if len(seq) == 1:
            return True
        anc = self.ancestors(elem)
        idx = len(anc) - 1
        for pos in range(len(seq) - 2, -1, -1):
            comb = seq[pos + 1][0]
            info = _parse_compound(seq[pos][1])
            if comb == ">":
                if idx < 0 or not _compound_matches(anc[idx], info):
                    return False
                idx -= 1
            elif comb in ("+", "~"):
                # Sibling combinators: not resolved (conservative no-match).
                return False
            else:
                found = False
                while idx >= 0:
                    if _compound_matches(anc[idx], info):
                        found = True
                        idx -= 1
                        break
                    idx -= 1
                if not found:
                    return False
        return True

    def own_style(self, elem: ET.Element) -> Dict[str, str]:
        key = id(elem)
        cached = self._own_cache.get(key)
        if cached is not None:
            return cached
        own: Dict[str, str] = {}
        for prop in PRESENTATION_PROPS:
            if prop in elem.attrib:
                own[prop] = elem.attrib[prop]
        for rule in self.rules:
            if self._rule_matches(elem, rule["selector"]):
                for k, v in rule["declarations"].items():
                    if k.startswith("--"):
                        continue
                    own[k] = resolve_css_vars(v, self.variables)
        inline = parse_style_attr(elem.attrib.get("style"))
        for k, v in inline.items():
            if not k.startswith("--"):
                own[k] = resolve_css_vars(v, self.variables)
        self._own_cache[key] = own
        return own

    def effective(self, elem: ET.Element) -> Dict[str, str]:
        key = id(elem)
        cached = self._eff_cache.get(key)
        if cached is not None:
            return cached
        own = self.own_style(elem)
        eff: Dict[str, str] = {}
        parent = self.parent_map.get(elem)
        inherited: Dict[str, str] = {}
        if parent is not None:
            parent_eff = self.effective(parent)
            for prop in INHERITED_PROPS:
                if prop in parent_eff:
                    inherited[prop] = parent_eff[prop]
        for prop in INHERITED_PROPS:
            if prop in own:
                eff[prop] = own[prop]
            elif prop in inherited:
                eff[prop] = inherited[prop]
        for k, v in own.items():
            if k not in eff and k not in INHERITED_PROPS:
                eff[k] = v
        self._eff_cache[key] = eff
        return eff


# ---------------------------------------------------------------------------
# Geometry / bbox estimation
# ---------------------------------------------------------------------------


def element_bbox(elem: ET.Element, ctx: Optional[SvgStyleContext] = None, include_children: bool = True) -> Optional[Tuple[float, float, float, float]]:
    """Estimate element bbox in local user space, applying its own transform.

    Returns (x, y, w, h) or None.
    """
    tag = strip_ns(elem.tag)

    def local_bbox(e: ET.Element) -> Optional[Tuple[float, float, float, float]]:
        t = strip_ns(e.tag)
        a = e.attrib
        if t == "rect":
            x, y = parse_float(a.get("x", "0")), parse_float(a.get("y", "0"))
            w, h = parse_float(a.get("width", "0")), parse_float(a.get("height", "0"))
            return (x, y, w, h)
        if t == "circle":
            cx, cy, r = parse_float(a.get("cx", "0")), parse_float(a.get("cy", "0")), parse_float(a.get("r", "0"))
            return (cx - r, cy - r, 2 * r, 2 * r)
        if t == "ellipse":
            cx, cy = parse_float(a.get("cx", "0")), parse_float(a.get("cy", "0"))
            rx, ry = parse_float(a.get("rx", "0")), parse_float(a.get("ry", "0"))
            return (cx - rx, cy - ry, 2 * rx, 2 * ry)
        if t == "line":
            x1, y1 = parse_float(a.get("x1", "0")), parse_float(a.get("y1", "0"))
            x2, y2 = parse_float(a.get("x2", "0")), parse_float(a.get("y2", "0"))
            return (min(x1, x2), min(y1, y2), abs(x2 - x1), abs(y2 - y1))
        if t in ("polygon", "polyline"):
            pts = parse_points(a.get("points", ""))
            if not pts:
                return None
            xs, ys = [p[0] for p in pts], [p[1] for p in pts]
            return (min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys))
        if t == "path":
            pts = _path_points(a.get("d", ""))
            if not pts:
                return None
            xs, ys = [p[0] for p in pts], [p[1] for p in pts]
            return (min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys))
        if t == "use":
            x, y = parse_float(a.get("x", "0")), parse_float(a.get("y", "0"))
            w = parse_float(a.get("width", "0"))
            h = parse_float(a.get("height", "0"))
            return (x, y, w, h)
        if t == "image":
            x, y = parse_float(a.get("x", "0")), parse_float(a.get("y", "0"))
            w, h = parse_float(a.get("width", "0")), parse_float(a.get("height", "0"))
            return (x, y, w, h)
        if t == "text":
            return estimate_text_bbox(e, ctx)
        if t == "svg":
            vb = parse_viewbox(e)
            if vb:
                return (vb[0], vb[1], vb[2], vb[3])
            return None
        if include_children:
            boxes = []
            for child in list(e):
                if not isinstance(child.tag, str):
                    continue
                cb = element_bbox(child, ctx, include_children=True)
                if cb:
                    boxes.append(cb)
            if boxes:
                x0 = min(b[0] for b in boxes)
                y0 = min(b[1] for b in boxes)
                x1 = max(b[0] + b[2] for b in boxes)
                y1 = max(b[1] + b[3] for b in boxes)
                return (x0, y0, x1 - x0, y1 - y0)
        return None

    bb = local_bbox(elem)
    if bb is None:
        return None
    m = parse_transform(elem.attrib.get("transform"))
    if m != (1.0, 0.0, 0.0, 1.0, 0.0, 0.0):
        corners = [
            apply_matrix(m, bb[0], bb[1]),
            apply_matrix(m, bb[0] + bb[2], bb[1]),
            apply_matrix(m, bb[0], bb[1] + bb[3]),
            apply_matrix(m, bb[0] + bb[2], bb[1] + bb[3]),
        ]
        xs = [c[0] for c in corners]
        ys = [c[1] for c in corners]
        return (min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys))
    return bb


def estimate_text_bbox(elem: ET.Element, ctx: Optional[SvgStyleContext] = None) -> Tuple[float, float, float, float]:
    text = re.sub(r"\s+", " ", "".join(elem.itertext())).strip()
    x = parse_float(elem.attrib.get("x", "0"), 0.0)
    y = parse_float(elem.attrib.get("y", "0"), 0.0)
    if "x" not in elem.attrib:
        for child in elem:
            if isinstance(child.tag, str) and child.tag.endswith("tspan") and "x" in child.attrib:
                x = parse_float(child.attrib.get("x"), 0.0)
                break
    if "y" not in elem.attrib:
        for child in elem:
            if isinstance(child.tag, str) and child.tag.endswith("tspan") and "y" in child.attrib:
                y = parse_float(child.attrib.get("y"), 0.0)
                break
    fs = 12.0
    anchor = elem.attrib.get("text-anchor", "start")
    if ctx is not None:
        eff = ctx.effective(elem)
        fs = parse_float(eff.get("font-size"), 12.0) or 12.0
        anchor = eff.get("text-anchor", anchor)
    else:
        fs = parse_float(elem.attrib.get("font-size", "12"), 12.0) or 12.0
    width = 0.0
    for ch in text:
        code = ord(ch)
        if code > 0x2E80 or ch in "，。；：！？（）【】《》、":
            width += fs * 1.0
        elif ch == " ":
            width += fs * 0.28
        elif ch in "il.,'|!:;`":
            width += fs * 0.3
        elif ch in "mwMW@%#":
            width += fs * 0.86
        elif ch.isupper() or ch.isdigit():
            width += fs * 0.62
        else:
            width += fs * 0.52
    width = max(width, fs * 0.5)
    if anchor == "middle":
        left = x - width / 2.0
    elif anchor == "end":
        left = x - width
    else:
        left = x
    top = y - fs * 0.82
    height = fs * 1.14
    return (left, top, width, height)


def bbox_overlap(a: Tuple[float, float, float, float], b: Tuple[float, float, float, float], pad: float = 0.0) -> float:
    """Return overlap area of two (x,y,w,h) boxes inflated by pad."""
    ax0, ay0, ax1, ay1 = a[0] - pad, a[1] - pad, a[0] + a[2] + pad, a[1] + a[3] + pad
    bx0, by0, bx1, by1 = b[0] - pad, b[1] - pad, b[0] + b[2] + pad, b[1] + b[3] + pad
    w = min(ax1, bx1) - max(ax0, bx0)
    h = min(ay1, by1) - max(ay0, by0)
    if w <= 0 or h <= 0:
        return 0.0
    return w * h


def bbox_inside(inner: Tuple[float, float, float, float], outer: Tuple[float, float, float, float], tol: float = 0.5) -> bool:
    return (
        inner[0] >= outer[0] - tol
        and inner[1] >= outer[1] - tol
        and inner[0] + inner[2] <= outer[0] + outer[2] + tol
        and inner[1] + inner[3] <= outer[1] + outer[3] + tol
    )


# ---------------------------------------------------------------------------
# Style normalisation
# ---------------------------------------------------------------------------


def _to_number(value: Any, default: float) -> float:
    if value is None:
        return default
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        v = float(value)
        return default if math.isnan(v) or math.isinf(v) else v
    m = re.search(r"-?\d+(?:\.\d+)?", str(value))
    if not m:
        return default
    return float(m.group(0))


def _hex_luminance(hex_color: str) -> float:
    """Rough perceptual luminance (0..1) of a #RRGGBB colour."""
    c = normalize_color(hex_color)
    if not c or len(c) != 7:
        return 0.5
    try:
        r = int(c[1:3], 16) / 255.0
        g = int(c[3:5], 16) / 255.0
        b = int(c[5:7], 16) / 255.0
    except ValueError:
        return 0.5
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _as_color(value: Any, fallback: str) -> str:
    c = normalize_color(value)
    return c if c else fallback


def normalize_style_spec(
    raw: Optional[Dict[str, Any]],
    reuse: Optional[Dict[str, Any]] = None,
    case_id: str = "",
    source: str = "defaults",
    raw_style_path: str = "",
) -> Dict[str, Any]:
    """Normalise diverse style schemas to the canonical config.

    Precedence: reuse config (confirmed rules) > raw style spec > built-in defaults.
    """
    base: Dict[str, Any] = json.loads(json.dumps(DEFAULT_STYLE))
    raw = raw if isinstance(raw, dict) else {}
    reuse = reuse if isinstance(reuse, dict) else {}

    def apply_source(src: Dict[str, Any], is_reuse: bool) -> None:
        if not src:
            return
        # Unwrap nested "style"/"tokens" if present.
        nested = None
        for _nk in ("style", "tokens", "theme", "design_tokens", "designTokens", "style_spec", "styleSpec"):
            if isinstance(src.get(_nk), dict):
                nested = src[_nk]
                break
        if nested:
            apply_source(nested, is_reuse)

        typo = src.get("typography") if isinstance(src.get("typography"), dict) else {}
        palette = src.get("palette") if isinstance(src.get("palette"), dict) else {}
        colors = src.get("colors") if isinstance(src.get("colors"), dict) else {}
        color_obj = src.get("color") if isinstance(src.get("color"), dict) else {}
        stroke_obj = src.get("stroke") if isinstance(src.get("stroke"), dict) else {}
        font_obj = src.get("fonts") if isinstance(src.get("fonts"), dict) else {}

        # List-form palettes (e.g. "palette": ["#1D4ED8", ...] or "colors": [...]) are mapped
        # heuristically onto roles; explicit dict/alias keys below always take precedence.
        _pal_seq = src.get("palette") if isinstance(src.get("palette"), list) else (src.get("colors") if isinstance(src.get("colors"), list) else None)
        if _pal_seq:
            _hexes = [_as_color(x, "") for x in _pal_seq if isinstance(x, str)]
            _hexes = [h for h in _hexes if h]
            if _hexes:
                _used_idx = set()

                def _pick(pred) -> str:
                    for _i, _h in enumerate(_hexes):
                        if _i not in _used_idx and pred(_h):
                            _used_idx.add(_i)
                            return _h
                    return ""

                _bg = _pick(lambda h: _hex_luminance(h) >= 0.86)
                _txt = _pick(lambda h: _hex_luminance(h) <= 0.28)
                _strk = _pick(lambda h: _hex_luminance(h) <= 0.38 and color_hsv(h)[1] < 0.40) or _txt
                _fill = _pick(lambda h: 0.70 <= _hex_luminance(h) < 0.96)
                _rest = [h for _i, h in enumerate(_hexes) if _i not in _used_idx]
                _assigned = {"background": _bg, "text": _txt, "stroke": _strk, "fill_light": _fill}
                for _slot, _h in zip(["primary", "secondary", "accent", "neutral"], _rest):
                    _assigned[_slot] = _h
                for _slot, _h in _assigned.items():
                    if _h:
                        base["palette"][_slot] = _h

        font_family = (
            src.get("font_family")
            or src.get("font")
            or src.get("fontFamily")
            or src.get("font-family")
            or (", ".join(str(x) for x in src.get("fontFamilies")) if isinstance(src.get("fontFamilies"), list) else src.get("fontFamilies"))
            or typo.get("font_family")
            or typo.get("family")
            or typo.get("fontFamily")
            or typo.get("font")
            or font_obj.get("family")
            or font_obj.get("font_family")
        )
        if isinstance(font_family, str) and font_family.strip():
            base["font_family"] = re.sub(r"\s+", " ", font_family.strip())

        for key, aliases in (
            ("title_font_size", ("title_font_size", "title_size", "heading_size", "h1_size", "titleFontSize")),
            ("label_font_size", ("label_font_size", "font_size", "body_size", "label_size", "text_size", "labelFontSize")),
            ("small_font_size", ("small_font_size", "caption_size", "small_size", "note_size", "sub_size")),
        ):
            val = None
            for a in aliases:
                if src.get(a) is not None:
                    val = src.get(a)
                    break
                if typo.get(a) is not None:
                    val = typo.get(a)
                    break
            if val is not None:
                base[key] = _to_number(val, float(base[key]))

        slot_aliases = {
            "primary": ("primary", "primary_color", "primaryColor", "main", "brand"),
            "secondary": ("secondary", "secondary_color", "secondaryColor", "support"),
            "accent": ("accent", "accent_color", "accentColor", "highlight", "warning", "warn"),
            "neutral": ("neutral", "neutral_color", "neutralColor", "muted", "gray", "grey"),
            "fill_light": ("fill_light", "fillLight", "node_fill", "nodeFill", "surface", "light_fill", "panel"),
            "background": ("background", "background_color", "backgroundColor", "bg", "canvas"),
            "text": ("text", "text_color", "textColor", "ink", "foreground", "fg"),
            "stroke": ("stroke", "stroke_color", "strokeColor", "border", "outline"),
        }
        for slot, aliases in slot_aliases.items():
            found = None
            for a in aliases:
                for container in (src, palette, colors, color_obj):
                    if isinstance(container.get(a), str) and container.get(a).strip():
                        found = container.get(a)
                        break
                if found:
                    break
            if found:
                base["palette"][slot] = _as_color(found, base["palette"][slot])

        sw = None
        for container in (src, stroke_obj):
            for a in ("stroke_width", "strokeWidth", "width", "line_width", "lineWidth", "sw"):
                if container.get(a) is not None:
                    sw = container.get(a)
                    break
            if sw is not None:
                break
        if sw is not None:
            base["stroke_width"] = _to_number(sw, float(base["stroke_width"]))

        cr = None
        for a in ("corner_radius", "cornerRadius", "rx", "radius", "border_radius", "roundness"):
            if src.get(a) is not None:
                cr = src.get(a)
                break
        if cr is not None:
            base["corner_radius"] = _to_number(cr, float(base["corner_radius"]))

        ar = src.get("arrow_size") or src.get("arrowSize") or (src.get("arrow") if isinstance(src.get("arrow"), dict) else {}).get("size")
        if ar is not None:
            base["arrow_size"] = _to_number(ar, float(base["arrow_size"]))

        tw = src.get("title_font_weight") or src.get("titleFontWeight") or typo.get("title_weight") or typo.get("titleWeight")
        if tw is not None:
            s = str(tw).strip().lower()
            base["title_font_weight"] = {"bold": "700", "bolder": "700", "normal": "400", "regular": "400", "semibold": "600"}.get(s, str(tw))

    # raw first (wins over defaults), then reuse (wins over raw).
    apply_source(raw, False)
    apply_source(reuse, True)

    # Sanity fix-ups.
    pal = base["palette"]
    for slot in PALETTE_SLOTS:
        pal[slot] = _as_color(pal.get(slot), DEFAULT_PALETTE[slot])
    base["title_font_size"] = max(6.0, _to_number(base.get("title_font_size"), 16.0))
    base["label_font_size"] = max(6.0, _to_number(base.get("label_font_size"), 12.0))
    base["small_font_size"] = max(5.0, _to_number(base.get("small_font_size"), 10.0))
    if base["small_font_size"] > base["label_font_size"]:
        base["small_font_size"] = max(5.0, base["label_font_size"] - 2.0)
    base["stroke_width"] = max(0.25, _to_number(base.get("stroke_width"), 2.0))
    base["corner_radius"] = max(0.0, _to_number(base.get("corner_radius"), 8.0))
    base["arrow_size"] = max(4.0, min(24.0, _to_number(base.get("arrow_size"), 8.0)))

    # Ensure a safe text colour on the configured background.
    text_color, contrast_info = ensure_text_contrast(pal)
    if text_color != pal["text"]:
        base["palette"]["text"] = text_color

    reuse_used = bool(reuse)
    base["_meta"] = {
        "schema_version": "series-style/v2",
        "case_id": case_id,
        "source": "reuse_config" if reuse_used else source,
        "reuse_config_used": reuse_used,
        "raw_style_path": raw_style_path,
        "text_contrast": contrast_info,
        "tokens": {
            "colors": dict(pal),
            "typography": {
                "font_family": base["font_family"],
                "title_size": base["title_font_size"],
                "label_size": base["label_font_size"],
                "small_size": base["small_font_size"],
                "title_weight": base.get("title_font_weight", "700"),
            },
            "strokes": {
                "stroke_width": base["stroke_width"],
                "corner_radius": base["corner_radius"],
                "arrow_size": base["arrow_size"],
            },
        },
    }
    return base


def style_palette(style_cfg: Dict[str, Any]) -> Dict[str, str]:
    pal = dict(DEFAULT_PALETTE)
    if isinstance(style_cfg.get("palette"), dict):
        for slot in PALETTE_SLOTS:
            c = normalize_color(style_cfg["palette"].get(slot))
            if c:
                pal[slot] = c
    return pal


def allowed_palette_colors(style_cfg: Dict[str, Any]) -> List[str]:
    """Palette colours that are allowed to appear in harmonised SVG attributes."""
    pal = style_palette(style_cfg)
    allowed = [pal[s] for s in PALETTE_SLOTS]
    # Derived contrast / emphasis tones that may legitimately appear.
    for extra in ("#FFFFFF", "#000000"):
        if extra not in allowed:
            allowed.append(extra)
    return allowed


# ---------------------------------------------------------------------------
# Terms CSV
# ---------------------------------------------------------------------------


def load_terms_csv(path: Optional[Path]) -> List[Dict[str, str]]:
    if path is None or not path.exists():
        return []
    rows: List[Dict[str, str]] = []
    text = read_text_safe(path)
    if not text.strip():
        return []
    try:
        sample = text[:2048]
        delim = ","
        if "\t" in sample and sample.count("\t") > sample.count(","):
            delim = "\t"
        elif ";" in sample and sample.count(";") > sample.count(","):
            delim = ";"
        reader = csv.DictReader(text.splitlines(), delimiter=delim)
        fieldnames = reader.fieldnames or []
        for row in reader:
            if row is None:
                continue
            clean = {str(k).strip(): (v.strip() if isinstance(v, str) else "") for k, v in row.items() if k}
            if any(clean.values()):
                rows.append(clean)
        return rows
    except Exception:
        rows = []
        for line in text.splitlines():
            if not line.strip():
                continue
            parts = re.split(r"[,\t]", line)
            if len(parts) >= 2:
                rows.append({"source": parts[0].strip(), "target": parts[1].strip()})
        return rows


def extract_term_rules(rows: List[Dict[str, str]]) -> List[Tuple[str, str]]:
    if not rows:
        return []
    orig_keys = list(rows[0].keys())
    keys = [k.lower() for k in orig_keys]
    src_candidates = ["source", "raw", "alias", "old", "from", "term", "variant", "before", "original", "incorrect", "synonym"]
    dst_candidates = ["target", "canonical", "standard", "normalized", "new", "to", "preferred", "after", "correct", "normalised", "replacement"]
    src_col = next((orig_keys[keys.index(c)] for c in src_candidates if c in keys), None)
    dst_col = next((orig_keys[keys.index(c)] for c in dst_candidates if c in keys), None)
    if not src_col or not dst_col:
        if len(orig_keys) >= 2:
            src_col, dst_col = orig_keys[0], orig_keys[1]
        else:
            return []
    pairs: List[Tuple[str, str]] = []
    seen = set()
    for r in rows:
        s = (r.get(src_col) or "").strip()
        t = (r.get(dst_col) or "").strip()
        if s and t and s != t and (s, t) not in seen:
            seen.add((s, t))
            pairs.append((s, t))
    pairs.sort(key=lambda x: len(x[0]), reverse=True)
    return pairs


def _term_pattern(src: str) -> re.Pattern:
    escaped = re.escape(src)
    # Space-insensitive matching for multi-word scientific labels (e.g. "OD 600").
    if " " in src:
        escaped = escaped.replace(r"\ ", r"[\s\u00a0]+")
    # Boundary guards for alphanumeric ends; CJK terms rely on literal matching.
    first = src[0]
    last = src[-1]
    left = r"(?<![A-Za-z0-9_])" if re.match(r"[A-Za-z0-9_]", first) else ""
    right = r"(?![A-Za-z0-9_])" if re.match(r"[A-Za-z0-9_]", last) else ""
    return re.compile(left + escaped + right)


def apply_terms_to_text(text: str, rules: Sequence[Tuple[str, str]], log: Optional[List[Dict[str, str]]] = None, context: str = "") -> str:
    updated = text
    for src, dst in rules:
        if not src or src not in re.sub(r"[\s\u00a0]+", " ", updated):
            # Still try raw containment for CJK / symbol terms.
            if src not in updated:
                continue
        pattern = _term_pattern(src)
        new_text, count = pattern.subn(dst, updated)
        if count == 0 and src in updated and not re.match(r"[A-Za-z0-9_]", src[0]):
            new_text = updated.replace(src, dst)
            count = updated.count(src)
        if count > 0 and new_text != updated:
            if log is not None:
                log.append({"source": src, "target": dst, "before": updated, "after": new_text, "count": count, "context": context})
            updated = new_text
    return updated


def normalize_text_key(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def extract_case_id(case_data: Optional[Dict[str, Any]], task_text: str, fallback: str = "") -> Tuple[str, str]:
    """Resolve case_id from case.json, inline task text, or task.md; returns (id, source)."""
    case_data = case_data or {}
    for key in ("case_id", "id", "caseId", "case"):
        val = case_data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip(), f"case.json.{key}"
    candidates: List[str] = []
    if isinstance(case_data.get("task"), str):
        candidates.append(case_data["task"])
    if isinstance(case_data.get("description"), str):
        candidates.append(case_data["description"])
    if task_text:
        candidates.append(task_text)
    pattern = re.compile(r"(?:case[_ ]?id|案例编号|案例\s*ID|题目编号)\s*[:：=]\s*[`'\"]?([A-Za-z0-9][A-Za-z0-9._\-]{1,63})", re.I)
    for text in candidates:
        m = pattern.search(text or "")
        if m:
            return m.group(1).rstrip(".,;"), "task_text"
    return fallback, "fallback_dir_name"


# ---------------------------------------------------------------------------
# Environment probing
# ---------------------------------------------------------------------------

SECRET_KEY_PATTERN = re.compile(r"(api[_-]?key|token|secret|password|passwd|credential|auth[_-]?key|access[_-]?key|private[_-]?key|bearer)", re.I)
IMAGE_RESOURCE_PATTERN = re.compile(
    r"(image[_-]?gen|imagegen|text[_-]?to[_-]?image|img2img|image[_-]?to[_-]?image|diffusion|stable[_-]?diffusion|flux|dall[_-]?e|seedream|nano[_-]?banana|imagen|gemini|gpt[_-]?image|midjourney|comfy|inpaint|restyle|redraw|生图|绘图模型|图像生成|文生图|图生图)",
    re.I,
)
IMAGE_PARAM_PATTERN = re.compile(r"(model|model_id|model_name|image_model|gen_model|tool|provider|endpoint|base_url|api_base)", re.I)
SECRET_VALUE_PATTERN = re.compile(r"(\b(?:sk|asp|hht|ghp|gho|xox[baprs])[-_][A-Za-z0-9_\-]{12,}\b|\b[A-Fa-f0-9]{32,}\b|Bearer\s+[A-Za-z0-9._\-]{16,})")


def redact_string(value: str) -> str:
    if not isinstance(value, str):
        return value
    return SECRET_VALUE_PATTERN.sub("<redacted>", value)


def _looks_secret_key(key: str) -> bool:
    return bool(SECRET_KEY_PATTERN.search(str(key)))


def _walk_resources(obj: Any, path: str, collected: List[Dict[str, Any]], depth: int = 0) -> None:
    if depth > 10:
        return
    if isinstance(obj, dict):
        keys = [str(k) for k in obj.keys()]
        # Looks like a resource entry?
        name = obj.get("name") or obj.get("id") or obj.get("model") or obj.get("tool") or obj.get("type")
        blob = " ".join([path] + [str(k) for k in keys] + [str(v) for v in obj.values() if isinstance(v, (str, int, float, bool))])
        if isinstance(name, str) and name and IMAGE_RESOURCE_PATTERN.search(blob):
            entry: Dict[str, Any] = {"name": name, "path": path}
            for k in ("type", "kind", "provider", "model", "model_id", "tool", "command", "cli", "endpoint", "api_base", "base_url"):
                if isinstance(obj.get(k), (str, int, float)) and str(obj.get(k)).strip():
                    entry[k] = redact_string(str(obj.get(k))) if _looks_secret_key(k) else str(obj.get(k))
            collected.append(entry)
        for k, v in obj.items():
            _walk_resources(v, f"{path}.{k}" if path else str(k), collected, depth + 1)
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            _walk_resources(item, f"{path}[{i}]", collected, depth + 1)


def _sanitize_resources_tree(obj: Any, depth: int = 0) -> Any:
    if depth > 10:
        return "<...>"
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if _looks_secret_key(ks):
                out[ks] = "<redacted>"
            else:
                out[ks] = _sanitize_resources_tree(v, depth + 1)
        return out
    if isinstance(obj, list):
        return [_sanitize_resources_tree(v, depth + 1) for v in obj[:50]]
    if isinstance(obj, str):
        return redact_string(obj)
    return obj


def _collect_env_names(obj: Any, out: Set[str], depth: int = 0) -> None:
    """Collect environment-variable NAMES referenced in a resources manifest (never values)."""
    if depth > 10:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = str(k).strip()
            if key.lower() in ("env", "envs", "env_var", "env_vars", "environment", "env_names") and not isinstance(v, (dict, list)):
                name = str(v).strip()
                if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                    out.add(name)
            elif key.lower() in ("env", "envs", "env_var", "env_vars", "environment", "env_names") and isinstance(v, dict):
                for env_key, env_val in v.items():
                    name = str(env_key).strip()
                    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                        out.add(name)
                    elif isinstance(env_val, (dict, list)):
                        _collect_env_names(env_val, out, depth + 1)
            elif key.lower() in ("env", "envs", "env_var", "env_vars", "environment", "env_names") and isinstance(v, list):
                for item in v:
                    if isinstance(item, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", item.strip()):
                        out.add(item.strip())
                    elif isinstance(item, dict):
                        for ik in item.keys():
                            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(ik).strip()):
                                out.add(str(ik).strip())
            else:
                _collect_env_names(v, out, depth + 1)
    elif isinstance(obj, list):
        for item in obj[:100]:
            _collect_env_names(item, out, depth + 1)


def find_resources_yaml(input_root: Optional[Path], case_data: Optional[Dict[str, Any]] = None, cwd: Optional[Path] = None) -> List[Path]:
    candidates: List[Path] = []
    case_data = case_data or {}
    for key in ("resources", "resources_yaml", "resources_file", "environment", "env_file", "resource_manifest"):
        val = case_data.get(key)
        if isinstance(val, str) and val.lower().endswith((".yaml", ".yml")):
            candidates.append(Path(val))
        elif isinstance(val, dict):
            for sub in ("resources", "resources_yaml", "path", "file"):
                if isinstance(val.get(sub), str) and val[sub].lower().endswith((".yaml", ".yml")):
                    candidates.append(Path(val[sub]))
    roots: List[Path] = []
    if input_root:
        roots.append(input_root)
    if cwd:
        roots.append(cwd)
    roots.extend([Path("/input"), Path("/app"), Path("/workspace"), Path("/environment"), Path("/app/work")])
    rels = [
        "environment/resources.yaml",
        "environment/resources.yml",
        "resources.yaml",
        "resources.yml",
        "env/resources.yaml",
        "config/resources.yaml",
    ]
    for r in roots:
        for rel in rels:
            candidates.append(r / rel)
    resolved: List[Path] = []
    seen = set()
    for c in candidates:
        try:
            p = c if c.is_absolute() else (Path.cwd() / c)
            rp = p.resolve()
            if rp.exists() and rp.is_file() and str(rp) not in seen:
                seen.add(str(rp))
                resolved.append(rp)
        except OSError:
            continue
    # Bounded recursive search under input_root and /app.
    for base in [input_root, Path("/app")]:
        if not base or not base.exists():
            continue
        try:
            for depth_root, dirs, files in os.walk(base):
                rel_depth = len(Path(depth_root).relative_to(base).parts)
                if rel_depth > 4:
                    dirs[:] = []
                    continue
                dirs[:] = [d for d in dirs if d not in ("__pycache__", ".git", "node_modules", "site-packages") and not is_generated_dir(d)]
                for fn in files:
                    low = fn.lower()
                    if ("resource" in low or "environment" in low) and low.endswith((".yaml", ".yml")):
                        rp = Path(depth_root) / fn
                        try:
                            rp = rp.resolve()
                        except OSError:
                            continue
                        if str(rp) not in seen:
                            seen.add(str(rp))
                            resolved.append(rp)
        except OSError:
            pass
    return resolved


def probe_environment(input_root: Optional[Path], case_data: Optional[Dict[str, Any]], task_text: str = "", cwd: Optional[Path] = None) -> Dict[str, Any]:
    env: Dict[str, Any] = {}
    yaml_paths = find_resources_yaml(input_root, case_data, cwd)
    resources_summary: List[Dict[str, Any]] = []
    image_entries: List[Dict[str, Any]] = []
    raw_parsed: Dict[str, Any] = {}
    manifest_env_names: Set[str] = set()
    for yp in yaml_paths[:4]:
        parsed = load_yaml_file(yp)
        if parsed is None:
            continue
        raw_parsed[str(yp)] = _sanitize_resources_tree(parsed)
        _collect_env_names(parsed, manifest_env_names)
        collected: List[Dict[str, Any]] = []
        _walk_resources(parsed, "", collected)
        resources_summary.append({"path": str(yp), "top_keys": list(parsed.keys()) if isinstance(parsed, dict) else type(parsed).__name__, "entries": collected[:20]})
        image_entries.extend(collected)

    # Environment variable NAMES only (never values).
    env_names = sorted(os.environ.keys())
    image_env_names = [
        n
        for n in env_names
        if re.search(r"(IMAGE|IMG|DIFFUS|T2I|SEEDREAM|NANO_BANANA|IMAGEN|DALL|COMFY|GEMINI_IMAGE|OPENAI_IMAGE|ARK_IMAGE|VISUAL)", n, re.I)
    ]
    # Include env-var names referenced by environment/resources.yaml (names only).
    for n in sorted(manifest_env_names):
        if n not in image_env_names:
            image_env_names.append(n)
    model_env_names = [n for n in env_names if re.search(r"(MODEL|API_KEY|API_BASE|ENDPOINT|BASE_URL|TOKEN)", n, re.I)]
    # Only expose the names; do not echo values.
    secret_env_names = [n for n in env_names if _looks_secret_key(n)]

    cli_tools = []
    for tool in ("openai", "curl", "rsvg-convert", "inkscape", "resvg", "magick", "gs", "chromium", "google-chrome", "node", "python3", "fc-list"):
        exe = shutil.which(tool)
        if exe:
            cli_tools.append({"name": tool, "path": exe})

    py_modules = []
    for mod in ("openai", "google.generativeai", "google.genai", "dashscope", "zhipuai", "volcenginesdkarkruntime", "requests", "httpx", "PIL", "fitz", "pymupdf", "cairosvg", "matplotlib", "yaml", "reportlab", "svglib", "numpy"):
        try:
            import importlib.util

            if importlib.util.find_spec(mod) is not None:
                py_modules.append(mod)
        except Exception:
            pass

    renderers = probe_renderers()
    fonts = probe_fonts(case_data, env)

    image_available = bool(image_entries) or bool(image_env_names)
    task_wants_image = bool(re.search(r"(生图模型|生图|调用.{0,6}模型|image[ -]?generation|generative model|image model|restyle|重绘|风格迁移)", task_text or "", re.I))
    task_wants_png = bool(re.search(r"(PNG|png|raster preview|预览图|位图预览)", task_text or ""))
    raster_inputs = []
    if input_root and input_root.exists():
        raster_inputs = [str(p) for p in raster_candidates(input_root)]
    has_raster_refs = any(re.search(r"(ref|reference|style|target|example|sample)", Path(p).stem, re.I) for p in raster_inputs)
    # A mere mention of an image-generation model in task.md must NOT flip the
    # recommended branch when the runtime exposes no such tool/model. Only raster
    # reference inputs or a detected image-generation resource justify hybrid mode.
    if has_raster_refs or image_available:
        branch = "hybrid_imagegen"
    else:
        branch = "deterministic_svg_png"

    env.update(
        {
            "resources_yaml_paths": [str(p) for p in yaml_paths],
            "resources_summary": resources_summary,
            "resources_parsed": raw_parsed,
            "image_generation": {
                "available": image_available,
                "resources": image_entries[:20],
                "env_var_names": sorted(set(image_env_names + model_env_names)),
                "secret_env_var_names": secret_env_names,
                "cli_tools": [t["name"] for t in cli_tools],
                "python_modules": py_modules,
            },
            "renderers": renderers,
            "fonts": fonts,
            "task_requirements": {
                "wants_image_generation": task_wants_image,
                "image_generation_available": image_available,
                "imagegen_requested_unavailable": bool(task_wants_image and not image_available),
                "wants_png_preview": task_wants_png,
                "raster_inputs": raster_inputs[:20],
                "has_raster_refs": has_raster_refs,
            },
            "recommended_branch": branch,
        }
    )
    return env


def probe_renderers() -> Dict[str, Any]:
    def has_mod(name: str) -> bool:
        try:
            import importlib.util

            return importlib.util.find_spec(name) is not None
        except Exception:
            return False

    info: Dict[str, Any] = {
        "pymupdf": bool(has_mod("pymupdf") or has_mod("fitz")),
        "cairosvg": has_mod("cairosvg"),
        "pillow": has_mod("PIL"),
        "matplotlib": has_mod("matplotlib"),
        "reportlab": has_mod("reportlab"),
        "rsvg_convert": bool(shutil.which("rsvg-convert")),
        "inkscape": bool(shutil.which("inkscape")),
        "resvg": bool(shutil.which("resvg")),
        "ghostscript": bool(shutil.which("gs")),
        "magick": bool(shutil.which("magick")),
        "chromium": bool(shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome") or shutil.which("chrome") or shutil.which("msedge")),
    }
    info["any"] = any(bool(v) for k, v in info.items() if k != "any")
    return info


def probe_fonts(case_data: Optional[Dict[str, Any]] = None, env: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    requested: List[str] = []
    style_path = None
    if isinstance(case_data, dict):
        style_path = case_data.get("style_path") or case_data.get("style")
    # Requested fonts are added by inspect_series once style + SVG inputs are known.
    font_dirs = [d for d in ("/usr/share/fonts", "/usr/local/share/fonts", "/app/fonts", "C:/Windows/Fonts") if Path(d).exists()]
    dejavu_fallback = None
    try:
        import matplotlib

        cand = Path(matplotlib.get_data_path()) / "fonts" / "ttf" / "DejaVuSans.ttf"
        if cand.exists():
            dejavu_fallback = str(cand)
    except Exception:
        pass
    if not dejavu_fallback:
        for d in font_dirs:
            for p in Path(d).rglob("DejaVuSans.ttf"):
                dejavu_fallback = str(p)
                break
            if dejavu_fallback:
                break
    return {"requested": requested, "system_font_dirs": font_dirs, "dejavu_fallback": dejavu_fallback}


def raster_candidates(base: Path) -> List[Path]:
    out: List[Path] = []
    if not base or not base.exists():
        return out
    try:
        for p in sorted(base.rglob("*")):
            if not p.is_file():
                continue
            if p.suffix.lower() in KNOWN_IMAGE_EXTS:
                rel_parts = [x.lower() for x in p.relative_to(base).parts[:-1]]
                if any(is_generated_dir(seg) for seg in rel_parts):
                    continue
                out.append(p)
    except OSError:
        pass
    return out


# ---------------------------------------------------------------------------
# Input discovery
# ---------------------------------------------------------------------------

EXCLUDED_DIR_NAMES = {"__pycache__", ".git", "node_modules", ".venv", "venv", "out", "output", "outputs", "work", "qa", "gen", "tmp"}


def is_generated_dir(name: str) -> bool:
    """True for output/work/verify/cache directory names (including out_v3, work_v2, ...)."""
    low = str(name or "").strip().lower()
    if low in EXCLUDED_DIR_NAMES:
        return True
    return bool(re.match(r"^(out|output|outputs|work|verify|qa|gen|tmp|results?|logs?)([_\-\.].*)?$", low))
GENERATED_FILE_NAMES = {
    "result.json",
    "inspection_report.json",
    "case_profile.json",
    "reusable_style_config.json",
    "asset_stage_mapping.json",
    "validation_report.json",
    "qa_report.json",
    "prompts.json",
    "manifest.json",
    "normalized_contract.json",
    "unify_operation_log.json",
    "style_config.json",
    "asset_mapping.json",
}


def _resolve_path(rel: str, input_root: Path, case_parent: Path) -> Optional[Path]:
    p = Path(rel)
    if p.is_absolute():
        return p if p.exists() else None
    for base in (input_root, case_parent, Path.cwd()):
        cand = base / rel
        if cand.exists():
            return cand
    return None


def _asset_names_from_map(assets_map: Any) -> List[str]:
    names: List[str] = []

    def walk(obj: Any) -> None:
        if isinstance(obj, str):
            low = obj.strip().lower()
            if low.endswith((".svg", ".png", ".jpg", ".jpeg", ".webp")):
                nm = Path(obj.strip()).name.lower()
                if nm not in names:
                    names.append(nm)
        elif isinstance(obj, dict):
            for v in obj.values():
                walk(v)
        elif isinstance(obj, list):
            for v in obj:
                walk(v)

    walk(assets_map)
    return names


def discover_inputs(
    case_json_path: Path,
    input_root: Optional[Path] = None,
    task_md_path: Optional[Path] = None,
    reuse_config_hint: Optional[Path] = None,
    reuse_mapping_hint: Optional[Path] = None,
) -> Dict[str, Any]:
    case_json_path = Path(case_json_path)
    if input_root is None:
        input_root = case_json_path.parent
    input_root = Path(input_root)
    case_parent = case_json_path.parent
    case_data = load_json_if_exists(case_json_path) or {}
    if not isinstance(case_data, dict):
        case_data = {}

    def resolve_hint(hint: Optional[Path]) -> Optional[Path]:
        if not hint:
            return None
        p = Path(hint)
        if p.is_dir():
            for nm in ("reusable_style_config.json", "asset_stage_mapping.json"):
                cand = p / nm
                if cand.exists():
                    return cand
            return None
        return p if p.exists() else None

    reuse_config_path: Optional[Path] = resolve_hint(reuse_config_hint)
    reuse_mapping_path: Optional[Path] = resolve_hint(reuse_mapping_hint)
    # A directory hint may point to either config; resolve both from the directory.
    if reuse_config_hint and Path(reuse_config_hint).is_dir():
        d = Path(reuse_config_hint)
        if (d / "reusable_style_config.json").exists():
            reuse_config_path = d / "reusable_style_config.json"
        if (d / "asset_stage_mapping.json").exists():
            reuse_mapping_path = d / "asset_stage_mapping.json"
    if reuse_mapping_hint and Path(reuse_mapping_hint).is_dir():
        d = Path(reuse_mapping_hint)
        if (d / "asset_stage_mapping.json").exists():
            reuse_mapping_path = d / "asset_stage_mapping.json"

    task_text = ""
    task_path = task_md_path
    if task_path is None:
        for cand in (input_root / "task.md", case_parent / "task.md", input_root / "TASK.md"):
            if cand.exists():
                task_path = cand
                break
    if task_path is not None and Path(task_path).exists():
        task_text = read_text_safe(Path(task_path))

    raw_entries: List[Tuple[str, str]] = []
    for key in ("files", "inputs", "input_files", "series", "figures", "assets", "reference_images", "references", "deliverables"):
        val = case_data.get(key)
        if isinstance(val, list):
            for item in val:
                if isinstance(item, str):
                    raw_entries.append((key, item))
                elif isinstance(item, dict):
                    for pk in ("path", "file", "input", "name"):
                        if isinstance(item.get(pk), str):
                            raw_entries.append((key, item[pk]))
                            break
        elif isinstance(val, dict):
            for k, v in val.items():
                if isinstance(v, str) and ("/" in v or "." in v):
                    raw_entries.append((key, v))
                elif isinstance(v, str) and "." in k:
                    raw_entries.append((key, k))

    for key in ("style", "style_file", "style_path", "assets_map", "assets_map_file", "asset_map", "terms", "terms_csv", "terms_file", "contract", "output_contract_path", "reusable_style_config", "asset_stage_mapping"):
        val = case_data.get(key)
        if isinstance(val, str) and ("/" in val or "." in val):
            raw_entries.append((key, val))

    resolved: List[Tuple[str, Path]] = []
    seen_paths = set()
    for key, rel in raw_entries:
        p = _resolve_path(rel, input_root, case_parent)
        if p is not None and str(p.resolve()) not in seen_paths:
            seen_paths.add(str(p.resolve()))
            resolved.append((key, p))

    # If case.json gave no file list at all, scan the input root.
    if not resolved:
        scan_roots = [input_root]
        if case_parent != input_root:
            scan_roots.append(case_parent)
        for base in scan_roots:
            if not base.exists():
                continue
            try:
                for p in sorted(base.rglob("*")):
                    if not p.is_file():
                        continue
                    rel_parts = [x.lower() for x in p.relative_to(base).parts[:-1]]
                    if any(is_generated_dir(seg) for seg in rel_parts):
                        continue
                    if p.name.lower() in GENERATED_FILE_NAMES:
                        continue
                    if p.suffix.lower() in (".svg", ".json", ".csv", ".tsv", ".yaml", ".yml", ".md", ".txt") or p.suffix.lower() in KNOWN_IMAGE_EXTS:
                        if p.resolve() != case_json_path.resolve() and str(p.resolve()) not in seen_paths:
                            seen_paths.add(str(p.resolve()))
                            resolved.append(("scan", p))
            except OSError:
                pass

    style_path: Optional[Path] = None
    assets_map_path: Optional[Path] = None
    terms_path: Optional[Path] = None
    contract_paths: List[Path] = []
    svg_files: List[Tuple[str, Path]] = []
    raster_files: List[Tuple[str, Path]] = []
    warnings: List[str] = []

    for key, p in resolved:
        low = p.name.lower()
        suffix = p.suffix.lower()
        key_low = key.lower()
        if suffix in (".yaml", ".yml"):
            if "style" in low or "theme" in low:
                if style_path is None:
                    style_path = p
            elif "contract" in low:
                contract_paths.append(p)
            continue
        if suffix == ".svg":
            svg_files.append((key_low, p))
            continue
        if suffix in KNOWN_IMAGE_EXTS:
            if key_low in ("reference_images", "references") or "ref" in low or "style" in low:
                raster_files.append(("reference", p))
            elif re.match(r"^(series|fig|figure|panel|chart|diagram|workflow)[_-]", p.stem.lower()) or key_low in ("series", "figures"):
                raster_files.append(("figure", p))
            else:
                raster_files.append(("image", p))
            continue
        if suffix in (".json",):
            if low == "case.json":
                continue
            if "reusable" in low and "style" in low:
                reuse_config_path = p if reuse_config_path is None else reuse_config_path
                continue
            if "asset" in low and ("mapping" in low or "stage" in low):
                reuse_mapping_path = p if reuse_mapping_path is None else reuse_mapping_path
                continue
            if low in ("style.json", "design_tokens.json", "theme.json", "palette.json", "style_spec.json"):
                style_path = style_path or p
                continue
            if "style" in low and low.endswith((".json",)) and ("config" in low or "spec" in low or "theme" in low):
                if style_path is None or "reusable" not in low:
                    style_path = style_path or p
                continue
            if "asset" in low and ("map" in low or "mapping" in low or "manifest" in low):
                assets_map_path = assets_map_path or p
                continue
            if "contract" in low or "expected_output" in low or "deliverable" in low:
                contract_paths.append(p)
                continue
            if "terms" in low or "glossary" in low:
                terms_path = p
                continue
            data = load_json_if_exists(p)
            if isinstance(data, dict) and style_path is None and any(k in data for k in ("palette", "colors", "font_family", "typography", "stroke_width")):
                style_path = p
                continue
            if isinstance(data, dict) and assets_map_path is None and ("stages" in data or "objects" in data or "assets" in data or any(isinstance(v, str) and v.lower().endswith(".svg") for v in data.values())):
                assets_map_path = p
                continue
            continue
        if suffix in (".csv", ".tsv"):
            if "term" in low or "glossary" in low or "synonym" in low or "naming" in low:
                terms_path = p
            elif terms_path is None and key_low in ("terms", "terms_csv"):
                terms_path = p
            continue

    assets_map = load_json_if_exists(assets_map_path) if assets_map_path else None
    if assets_map is None and isinstance(case_data.get("assets_map"), dict):
        assets_map = case_data["assets_map"]
    referenced_assets = set(_asset_names_from_map(assets_map)) if assets_map else set()
    # Reuse mapping from a previous turn also tells us which SVGs are assets.
    reuse_mapping_data = load_json_if_exists(reuse_mapping_path) if reuse_mapping_path else None
    if isinstance(reuse_mapping_data, dict) and isinstance(reuse_mapping_data.get("assets"), dict):
        for aname, ainfo in reuse_mapping_data["assets"].items():
            f = aname
            if isinstance(ainfo, dict) and isinstance(ainfo.get("file"), str):
                f = ainfo["file"]
            if str(f).lower().endswith((".svg", ".png", ".jpg", ".jpeg", ".webp")):
                referenced_assets.add(Path(str(f)).name.lower())
    asset_stems = {Path(n).stem.lower() for n in referenced_assets}

    series_svgs: List[Path] = []
    asset_svgs: List[Path] = []
    series_pattern = re.compile(r"^(series|fig|figure|panel|chart|diagram|workflow|illustration|schematic)[_-]?", re.I)

    def has_stage_markers(path: Path) -> bool:
        """True when an SVG looks like a multi-stage figure rather than a single icon."""
        try:
            txt = read_text_safe(path)
        except Exception:
            return False
        if re.search(r"\bdata-stage\s*=", txt):
            return True
        if re.search(r"""id\s*=\s*["'](?:stage|step|node)[_-]?[A-Za-z0-9]""", txt):
            return True
        return False

    # First pass: unambiguous assets (referenced by map/reuse, or in an asset dir).
    ambiguous: List[Tuple[str, Path]] = []
    for key, p in svg_files:
        low = p.name.lower()
        stem = p.stem.lower()
        rel_parts = [x.lower() for x in p.parts]
        in_asset_dir = any(seg in ("assets", "asset", "icons", "icons_svg", "symbols") for seg in rel_parts[:-1])
        if low in referenced_assets or stem in asset_stems:
            asset_svgs.append(p)
        elif in_asset_dir or (key == "assets"):
            asset_svgs.append(p)
        else:
            ambiguous.append((key, p))

    # Second pass: decide figure vs spare asset.
    #  * series-pattern names are figures;
    #  * when an assets_map exists, other SVGs (even in inputs/series/) are spare
    #    assets unless they clearly look like multi-stage figures;
    #  * when no assets_map exists, non-series SVGs next to explicit series figures
    #    are assets (incremental turn); otherwise they are figures.
    explicit_series_present = any(series_pattern.match(p.stem) for _, p in ambiguous)
    for key, p in ambiguous:
        stem = p.stem.lower()
        rel_parts = [x.lower() for x in p.parts]
        in_series_dir = any(seg in ("series", "figures", "figure", "panels", "charts") for seg in rel_parts[:-1])
        if series_pattern.match(p.stem):
            series_svgs.append(p)
        elif assets_map is not None:
            # Unreferenced SVG in a folder with an assets_map: spare asset unless it
            # is clearly a multi-stage figure (and there are no series_* figures).
            if has_stage_markers(p) and not explicit_series_present:
                series_svgs.append(p)
            else:
                asset_svgs.append(p)
        elif explicit_series_present and not in_asset_dir:
            # Incremental turn without assets_map: standalone non-series SVGs are assets.
            asset_svgs.append(p)
        else:
            series_svgs.append(p)

    if not series_svgs and asset_svgs:
        # If nothing looks like a series, treat the assets-map-unreferenced ones as series.
        series_svgs = [p for p in asset_svgs if p.name.lower() not in referenced_assets]
        asset_svgs = [p for p in asset_svgs if p.name.lower() in referenced_assets]
    if not series_svgs:
        warnings.append("No series SVG figures were discovered in the input.")

    # Raster inputs: references + assets referenced by assets_map.
    raster_inputs: List[Dict[str, str]] = []
    for kind, p in raster_files:
        raster_inputs.append({"path": str(p), "kind": kind if kind in ("reference", "figure") else "image"})
    for n in referenced_assets:
        if Path(n).suffix.lower() in KNOWN_IMAGE_EXTS:
            for base in (input_root, case_parent, input_root / "inputs" / "series", input_root / "series", input_root / "assets"):
                cand = base / n
                if cand.exists():
                    raster_inputs.append({"path": str(cand), "kind": "asset"})
                    break
    # Auto-detect reference images in the input tree.
    if input_root.exists():
        for p in raster_candidates(input_root):
            if any(Path(r["path"]).resolve() == p.resolve() for r in raster_inputs):
                continue
            kind = "reference" if re.search(r"(ref|reference|style|target|example|sample)", p.stem, re.I) else "image"
            raster_inputs.append({"path": str(p), "kind": kind})
    # Raster files referenced by assets_map are reusable assets, not references.
    for r in raster_inputs:
        if Path(r["path"]).name.lower() in referenced_assets:
            r["kind"] = "asset"

    # Optional assets_map embedded in style file? no.
    return {
        "case_data": case_data,
        "task_text": task_text,
        "task_path": str(task_path) if task_path else None,
        "input_root": str(input_root),
        "style_path": style_path,
        "assets_map_path": assets_map_path,
        "assets_map": assets_map,
        "terms_path": terms_path,
        "contract_paths": contract_paths,
        "reuse_config_path": reuse_config_path,
        "reuse_mapping_path": reuse_mapping_path,
        "reuse_config_data": load_json_if_exists(reuse_config_path) if reuse_config_path else None,
        "reuse_mapping_data": reuse_mapping_data,
        "referenced_assets": sorted(referenced_assets),
        "series_svgs": sorted(series_svgs, key=lambda p: p.name.lower()),
        "asset_svgs": sorted(asset_svgs, key=lambda p: p.name.lower()),
        "raster_inputs": raster_inputs,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Deep SVG inspection
# ---------------------------------------------------------------------------


def _role_tokens(elem: ET.Element, ctx: Optional[SvgStyleContext] = None) -> str:
    parts = [elem.attrib.get("id", ""), elem.attrib.get("class", ""), elem.attrib.get("data-role", ""), elem.attrib.get("data-stage", ""), elem.attrib.get("data-asset", "")]
    if ctx is not None:
        for anc in ctx.ancestors(elem)[-3:]:
            parts.extend([anc.attrib.get("id", ""), anc.attrib.get("class", ""), anc.attrib.get("data-role", "")])
    return " ".join(parts).lower()


def estimate_orientation(root: ET.Element, stage_boxes: Optional[List[Tuple[str, Optional[Tuple[float, float, float, float]]]]] = None, ctx: Optional[SvgStyleContext] = None) -> str:
    xs: List[float] = []
    ys: List[float] = []
    if stage_boxes:
        for _, bb in stage_boxes:
            if bb and bb[2] > 0 and bb[3] > 0:
                xs.append(bb[0] + bb[2] / 2.0)
                ys.append(bb[1] + bb[3] / 2.0)
    if len(xs) < 2:
        xs, ys = [], []
        for elem in iter_elements(root):
            tag = strip_ns(elem.tag)
            if tag in ("rect", "circle", "ellipse", "use", "image", "polygon"):
                eid = (elem.attrib.get("id") or "").lower()
                role = (elem.attrib.get("data-role") or "").lower()
                if eid in ("bg", "background") or role == "background":
                    continue
                bb = element_bbox(elem, ctx, include_children=False)
                if bb and (bb[2] > 0 or bb[3] > 0):
                    xs.append(bb[0] + bb[2] / 2.0)
                    ys.append(bb[1] + bb[3] / 2.0)
    if len(xs) >= 2:
        dx = max(xs) - min(xs)
        dy = max(ys) - min(ys)
        return "horizontal" if dx >= dy * 0.85 else "vertical"
    vb = parse_viewbox(root)
    if vb and vb[2] >= vb[3]:
        return "horizontal"
    return "vertical"


def _find_stage_elements(root: ET.Element, ctx: SvgStyleContext) -> List[ET.Element]:
    candidates: List[ET.Element] = []
    for elem in iter_elements(root):
        tag = strip_ns(elem.tag).lower()
        if tag in ("defs", "symbol", "marker", "style", "clippath", "mask", "pattern", "lineargradient", "radialgradient", "filter"):
            continue
        if tag not in ("g", "rect", "circle", "ellipse", "polygon", "path"):
            continue
        eid = elem.attrib.get("id", "")
        dstage = elem.attrib.get("data-stage", "")
        classes = (elem.attrib.get("class") or "").lower()
        is_stage = bool(dstage) or bool(re.search(r"(^|[_\-\s])(stage|step|node|process)([_\-\s]|\d|$)", eid.lower())) or ("stage" in classes) or ("node" in classes and tag == "g")
        if is_stage:
            candidates.append(elem)
    # Keep only topmost candidates (drop descendants of another candidate).
    chosen: List[ET.Element] = []
    chosen_ids = set()
    for elem in candidates:
        anc = ctx.ancestors(elem)
        if any(id(a) in chosen_ids for a in anc):
            continue
        chosen.append(elem)
        chosen_ids.add(id(elem))
    if chosen:
        return chosen
    # Fallback: top-level semantic groups, excluding background/defs.
    groups = []
    for child in list(root):
        if not isinstance(child.tag, str):
            continue
        if strip_ns(child.tag).lower() != "g":
            continue
        eid = (child.attrib.get("id") or "").lower()
        cls = (child.attrib.get("class") or "").lower()
        role = (child.attrib.get("data-role") or "").lower()
        if eid in ("bg", "background", "defs") or role == "background" or "background" in cls:
            continue
        if "title" in eid or "legend" in eid or "caption" in eid:
            continue
        groups.append(child)
    return groups


def _text_items(root: ET.Element, ctx: SvgStyleContext, stage_map: Optional[Dict[ET.Element, str]] = None) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    for elem in iter_elements(root):
        if strip_ns(elem.tag).lower() != "text":
            continue
        full = text_content_of(elem)
        if not full:
            continue
        eff = ctx.effective(elem)
        bb = estimate_text_bbox(elem, ctx)
        stage_id = ""
        if stage_map:
            cur: Optional[ET.Element] = elem
            while cur is not None:
                if cur in stage_map:
                    stage_id = stage_map[cur]
                    break
                cur = ctx.parent_map.get(cur)
        items.append(
            {
                "text": full,
                "id": elem.attrib.get("id", ""),
                "role": elem.attrib.get("data-role", "") or elem.attrib.get("class", ""),
                "x": parse_float(elem.attrib.get("x", "0")),
                "y": parse_float(elem.attrib.get("y", "0")),
                "font_size": parse_float(eff.get("font-size"), 12.0),
                "font_family": eff.get("font-family", ""),
                "fill": eff.get("fill", ""),
                "anchor": eff.get("text-anchor", "start"),
                "bbox_est": [round(v, 2) for v in bb],
                "stage": stage_id,
            }
        )
    return items


def text_content_of(elem: ET.Element) -> str:
    """Human-readable full text of a <text> element.

    Adjacent <tspan> runs are joined with a single space (then whitespace-collapsed)
    so stacked tspans such as <tspan>Affinity</tspan><tspan>Capture</tspan> read as
    "Affinity Capture" instead of "AffinityCapture". Text inside a single run is
    preserved verbatim apart from whitespace collapsing.
    """
    parts: List[str] = []
    if elem.text and elem.text.strip():
        parts.append(elem.text)
    for child in list(elem):
        if not isinstance(child.tag, str):
            continue
        ctag = strip_ns(child.tag).lower()
        if ctag in ("tspan", "textpath", "a"):
            t = "".join(child.itertext())
            if t.strip():
                parts.append(t)
        if child.tail and child.tail.strip():
            parts.append(child.tail)
    if not parts:
        raw = "".join(elem.itertext())
        if raw.strip():
            parts.append(raw)
    return normalize_text_key(" ".join(parts))


def inspect_svg_detailed(svg_path: Path) -> Dict[str, Any]:
    """Deep inspection of one SVG figure: geometry, styles (CSS+inline+attrs), texts, stages."""
    svg_path = Path(svg_path)
    root, tree, err = parse_svg_tree(svg_path)
    if root is None:
        return {
            "path": str(svg_path),
            "name": svg_path.name,
            "parse_error": err,
            "viewBox": None,
            "orientation": "horizontal",
            "stage_or_node_count": 0,
            "stage_ids": [],
            "ids": [],
            "shape_count": 0,
            "text_count": 0,
            "texts": [],
            "text_details": [],
            "fonts": [],
            "colors": [],
            "fills": [],
            "strokes": [],
            "stroke_widths": [],
            "markers": [],
            "asset_refs": [],
            "raster_refs": [],
            "background": None,
            "has_style_block": False,
            "css_rules_count": 0,
            "warnings": [f"Failed to parse {svg_path.name}: {err}"],
        }
    ctx = SvgStyleContext(root)
    vb = parse_viewbox(root)
    width = parse_float(root.attrib.get("width"), vb[2] if vb else 0.0)
    height = parse_float(root.attrib.get("height"), vb[3] if vb else 0.0)

    stage_elems = _find_stage_elements(root, ctx)
    stage_map: Dict[ET.Element, str] = {}
    stage_ids: List[str] = []
    stage_boxes: List[Tuple[str, Optional[Tuple[float, float, float, float]]]] = []
    for idx, se in enumerate(stage_elems):
        sname = se.attrib.get("data-stage") or se.attrib.get("id") or f"stage_{idx + 1}"
        stage_map[se] = sname
        if sname not in stage_ids:
            stage_ids.append(sname)
        bb = element_bbox(se, ctx, include_children=True)
        stage_boxes.append((sname, bb))

    texts: List[str] = []
    seen_texts = set()
    shapes = 0
    fonts: List[str] = []
    fills: List[str] = []
    strokes: List[str] = []
    stroke_widths: List[str] = []
    markers: List[str] = []
    asset_refs: List[str] = []
    raster_refs: List[str] = []
    ids: List[str] = []
    background: Optional[str] = None
    has_style_block = False
    css_rules_count = 0

    def add_unique(lst: List[str], val: str) -> None:
        if val and val not in lst:
            lst.append(val)

    for elem in iter_elements(root):
        tag = strip_ns(elem.tag).lower()
        eid = elem.attrib.get("id", "")
        if eid:
            ids.append(eid)
        if tag == "style":
            has_style_block = True
            css_rules_count += len(parse_css_text("".join(elem.itertext()))["rules"])
            continue
        if tag in ("defs", "symbol", "marker"):
            continue
        if tag in ("rect", "circle", "ellipse", "polygon", "polyline", "path", "line"):
            shapes += 1
        if tag == "text":
            full = text_content_of(elem)
            if full and full not in seen_texts:
                seen_texts.add(full)
                texts.append(full)
        if tag == "use":
            href = elem.attrib.get("href") or elem.attrib.get(f"{{{XLINK_NS}}}href", "")
            add_unique(asset_refs, href)
        if tag == "image":
            href = elem.attrib.get("href") or elem.attrib.get(f"{{{XLINK_NS}}}href", "")
            add_unique(raster_refs, href[:80] + ("..." if len(href) > 80 else ""))
        eff = ctx.effective(elem)
        ff = eff.get("font-family", "")
        if ff and tag in ("text", "tspan"):
            add_unique(fonts, ff.strip())
        for prop in ("fill", "stroke"):
            raw = eff.get(prop)
            c = parse_color(raw)
            if c and c["kind"] == "hex":
                add_unique(fills if prop == "fill" else strokes, c["hex"])
            elif c and c["kind"] == "other":
                add_unique(fills if prop == "fill" else strokes, c["raw"])
        sw = eff.get("stroke-width")
        eff_stroke = eff.get("stroke")
        stroke_c = parse_color(eff_stroke)
        if sw is not None and stroke_c is not None and stroke_c.get("kind") == "hex":
            add_unique(stroke_widths, parse_number_string(sw))
        for mk in ("marker-end", "marker-start", "marker-mid"):
            mv = eff.get(mk)
            if mv:
                add_unique(markers, mv)
        # Background detection.
        if tag == "rect":
            x, y = parse_float(elem.attrib.get("x", "0")), parse_float(elem.attrib.get("y", "0"))
            w, h = parse_float(elem.attrib.get("width", "0")), parse_float(elem.attrib.get("height", "0"))
            full_canvas = vb is not None and w >= vb[2] * 0.9 and h >= vb[3] * 0.9
            is_bg = ("bg" == eid.lower() or "background" == eid.lower() or "background" in (elem.attrib.get("data-role") or "").lower() or "bg" in (elem.attrib.get("class") or "").lower().split())
            if (is_bg or (full_canvas and x <= 2 and y <= 2)) and background is None:
                fc = parse_color(eff.get("fill"))
                if fc and fc["kind"] == "hex":
                    background = fc["hex"]

    # Fallback background from first rect if still unknown.
    if background is None:
        for elem in iter_elements(root):
            if strip_ns(elem.tag).lower() == "rect":
                bb = element_bbox(elem, ctx, include_children=False)
                if bb and vb and bb[2] >= vb[2] * 0.9 and bb[3] >= vb[3] * 0.9:
                    fc = parse_color(ctx.effective(elem).get("fill"))
                    if fc and fc["kind"] == "hex":
                        background = fc["hex"]
                        break

    if not stage_ids:
        # Fallback node count: top-level groups or shapes.
        top_groups = [c for c in list(root) if isinstance(c.tag, str) and strip_ns(c.tag).lower() == "g" and (c.attrib.get("id") or "").lower() not in ("bg", "background", "defs")]
        if top_groups:
            for g in top_groups:
                sname = g.attrib.get("data-stage") or g.attrib.get("id") or f"group_{len(stage_ids) + 1}"
                stage_ids.append(sname)
                stage_map[g] = sname
                stage_boxes.append((sname, element_bbox(g, ctx, include_children=True)))
        else:
            stage_count = shapes
            for i in range(stage_count):
                stage_ids.append(f"shape_{i + 1}")
    else:
        stage_count = len(stage_ids)

    # If only one stage candidate and it is the whole root-level wrapper, relax? keep as is.
    orientation = estimate_orientation(root, stage_boxes, ctx)
    text_details = _text_items(root, ctx, stage_map)

    return {
        "path": str(svg_path),
        "name": svg_path.name,
        "viewBox": [round(v, 3) for v in vb] if vb else None,
        "width": round(width, 3) if width else None,
        "height": round(height, 3) if height else None,
        "aspect_ratio": round(vb[2] / vb[3], 4) if vb and vb[3] else None,
        "orientation": orientation,
        "stage_or_node_count": len(stage_ids),
        "stage_ids": stage_ids,
        "stages": [{"id": sid, "bbox": [round(v, 2) for v in bb] if bb else None} for sid, bb in stage_boxes],
        "ids": ids,
        "shape_count": shapes,
        "text_count": len(texts),
        "texts": texts,
        "text_details": text_details,
        "fonts": sorted(fonts),
        "colors": sorted(set(fills + strokes)),
        "fills": sorted(fills),
        "strokes": sorted(strokes),
        "stroke_widths": sorted(stroke_widths),
        "markers": markers,
        "asset_refs": asset_refs,
        "raster_refs": raster_refs,
        "background": background,
        "has_style_block": has_style_block,
        "css_rules_count": css_rules_count,
        "warnings": [],
    }


# ---------------------------------------------------------------------------
# Misc helpers
# ---------------------------------------------------------------------------


def stable_rel(path: Path, base: Path) -> str:
    try:
        return str(Path(path).resolve().relative_to(base.resolve()))
    except Exception:
        return str(path)


def first_existing(paths: Sequence[Optional[str]]) -> Optional[str]:
    for p in paths:
        if p and Path(p).exists():
            return str(p)
    return None


def ensure_stdout_utf8() -> None:
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        if hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
