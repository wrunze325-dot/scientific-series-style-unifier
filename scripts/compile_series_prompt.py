#!/usr/bin/env python3
"""Compile model-ready prompts for a scientific figure series (v3).

Consumes the v3 inspection report (workspace/v3_interface_contract.md section 3.1)
plus optional reusable style config, asset-stage mapping, case profile and task.md,
and writes a deterministic prompt bundle (`series-prompt-bundle/v1`) with:

  * language lock (per-figure language detection, never translate)
  * protected terms (labels + scientific tokens + terms.csv canonical targets)
  * style tokens (palette, typography, stroke, corner radius, arrow style)
  * image-generation branch recommendation + how to invoke the runtime tool
  * a hard pre-generation prompt gate with evidence (exit 0 / exit 2)
  * per-figure prompt / negative prompt / restyle prompt / preservation checklist
  * series overview + contact sheet prompts
  * step-by-step runtime usage instructions

The script is fully self-contained (stdlib only), Python 3.8+ compatible and
deterministic: it embeds no timestamps and produces byte-identical output for
identical inputs. It never fabricates results: the prompt gate is computed from
the emitted bundle and can fail (exit code 2), and the image-generation branch
falls back honestly to the deterministic SVG -> PNG path when no image model is
available.

CLI (contract section 3.3):
  python3 compile_series_prompt.py --inspection /app/work/inspection_report.json
    [--style-config /app/output/reusable_style_config.json]
    [--assets-mapping /app/output/asset_stage_mapping.json]
    [--profile /app/work/case_profile.json] [--task-md /input/task.md]
    --out /app/work/prompts.json [--prompts-dir /app/work/prompts]
"""

import sys

sys.dont_write_bytecode = True

import argparse
import csv
import json
import re
import struct
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

BUNDLE_SCHEMA = "series-prompt-bundle/v1"
WORK_DIR = "/app/work"
GEN_DIR = WORK_DIR + "/gen"
MAX_ATTEMPTS = 3
TARGET_LONG_SIDE = 1600

DEFAULT_FONT_FAMILY = "DejaVu Sans, Arial, Helvetica, sans-serif"
DEFAULT_WEIGHT = "700"
DEFAULT_SIZES = {"title": 16, "label": 12, "small": 10}
DEFAULT_STROKE = 2.0
DEFAULT_RADIUS = 8.0
DEFAULT_ARROW_SIZE = 8.0

DEFAULT_PALETTE_ORDER = [
    ("primary", "#1D4ED8"),
    ("secondary", "#3B82F6"),
    ("accent", "#D97706"),
    ("neutral", "#334155"),
    ("fill_light", "#EFF6FF"),
    ("background", "#FFFFFF"),
    ("text", "#0F172A"),
    ("stroke", "#1E293B"),
]
DEFAULT_PALETTE = dict(DEFAULT_PALETTE_ORDER)

PALETTE_ROLE_USAGE = {
    "primary": "node/stage outlines and key accents",
    "fill_light": "light fills inside node/stage boxes and asset icons",
    "stroke": "connector lines and arrowheads",
    "text": "all label and title text",
    "background": "solid canvas background",
    "secondary": "secondary shapes and optional secondary connectors",
    "accent": "highlight icons and key callouts",
    "neutral": "supporting neutral shapes and secondary lines",
}

NAMED_COLORS = {
    "white": "#FFFFFF",
    "black": "#000000",
    "red": "#FF0000",
    "green": "#008000",
    "blue": "#0000FF",
    "gray": "#808080",
    "grey": "#808080",
    "orange": "#FFA500",
}

LANGUAGE_RULE = (
    "Keep every label in its original language verbatim; never translate because "
    "task.md is Chinese. Do not romanize, transliterate, re-case, abbreviate, or "
    "switch scripts: Chinese labels stay Chinese, English labels stay English, and "
    "mixed-language labels stay mixed exactly as written. Only terms.csv canonical "
    "spellings may change a label, and both the original and the canonical strings "
    "are protected."
)

LANG_NAMES = {
    "zh": "Chinese",
    "en": "English",
    "ja": "Japanese",
    "ko": "Korean",
    "und": "symbolic/numeric only",
}

# Words that legitimately appear as acronyms in generated prompts and are not
# scientific content of a figure.
DESIGN_ACRONYMS = {
    "SVG", "PNG", "PDF", "JPG", "JPEG", "CSV", "JSON", "YAML", "TXT", "MD",
    "QA", "MCP", "CLI", "SDK", "HTTP", "HTTPS", "API", "URL", "UI", "ID",
    "RGB", "HEX", "OK", "AI", "OCR", "EXIF", "DPI", "PPI",
}

# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------


def _fmt_num(value: Any) -> str:
    """Format a number without a trailing '.0' (16.0 -> '16', 2.5 -> '2.5')."""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if abs(value - round(value)) < 1e-9:
            return str(int(round(value)))
        return ("%.4f" % value).rstrip("0").rstrip(".")
    return str(value)


def _to_float(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            f = float(value)
        except (TypeError, ValueError):
            return None
        return f if f == f and abs(f) != float("inf") else None
    if isinstance(value, str):
        m = re.search(r"-?\d+(?:\.\d+)?", value)
        if m:
            try:
                return float(m.group(0))
            except ValueError:
                return None
    return None


def _to_int(value: Any) -> Optional[int]:
    f = _to_float(value)
    if f is None:
        return None
    return int(round(f))


def _safe_str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _json_load(path: Any) -> Tuple[Optional[Any], str]:
    """Load a JSON file; return (data, error). Never raises."""
    if not path:
        return None, "no path"
    p = Path(str(path))
    if not p.exists() or not p.is_file():
        return None, "file not found: %s" % p
    try:
        return json.loads(p.read_text(encoding="utf-8-sig")), ""
    except Exception as exc:  # noqa: BLE001 - tolerate malformed optional inputs
        return None, "unreadable JSON (%s): %s" % (p, exc)


def _dedupe_strings(items: Sequence[Any]) -> List[str]:
    seen = set()
    out = []
    for item in items:
        if not isinstance(item, str):
            continue
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


def _looks_secret(value: str) -> bool:
    """Conservative secret detector used only to redact resource metadata."""
    if not isinstance(value, str):
        return False
    if re.search(r"(?i)(api[_-]?key|secret|password|passwd|bearer|authorization|token)\s*[:=]", value):
        return True
    if re.search(r"\bsk-[A-Za-z0-9_\-]{8,}", value):
        return True
    return False


def _redact_value(value: Any) -> Any:
    """Keep resource metadata safe: drop secret-looking strings/values."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if re.search(r"(?i)(api[_-]?key|secret|password|passwd|token|credential)", str(k)):
                out[str(k)] = "[redacted]"
            else:
                out[str(k)] = _redact_value(v)
        return out
    if isinstance(value, list):
        return [_redact_value(v) for v in value]
    if isinstance(value, str):
        return "[redacted]" if _looks_secret(value) else value
    return value


# ---------------------------------------------------------------------------
# Style normalization (canonical section 4 + alternative v2/legacy schemas)
# ---------------------------------------------------------------------------


def _norm_hex(value: Any) -> Optional[str]:
    if isinstance(value, dict):
        for key in ("hex", "value", "color", "fill", "stroke"):
            if key in value:
                return _norm_hex(value.get(key))
        return None
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not s:
        return None
    if s.startswith("#"):
        body = s[1:]
        if re.fullmatch(r"[0-9a-fA-F]{3}", body):
            return "#" + "".join(ch * 2 for ch in body).upper()
        if re.fullmatch(r"[0-9a-fA-F]{6}", body):
            return "#" + body.upper()
        if re.fullmatch(r"[0-9a-fA-F]{8}", body):
            return "#" + body[:6].upper()
        return None
    low = s.lower()
    if low in NAMED_COLORS:
        return NAMED_COLORS[low]
    m = re.fullmatch(r"rgb\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*\)", low)
    if m:
        return "#%02X%02X%02X" % tuple(max(0, min(255, int(x))) for x in m.groups())
    return None


def _first_present(mapping: Dict[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _normalize_palette(raw_palette: Any) -> Dict[str, str]:
    """Normalize a palette dict/list to {role: '#RRGGBB'}."""
    out: Dict[str, str] = {}
    if raw_palette is None:
        return out
    if isinstance(raw_palette, str):
        h = _norm_hex(raw_palette)
        if h:
            out["primary"] = h
        return out
    if isinstance(raw_palette, list):
        roles = [r for r, _ in DEFAULT_PALETTE_ORDER]
        for idx, item in enumerate(raw_palette):
            h = _norm_hex(item)
            if not h:
                continue
            role = roles[idx] if idx < len(roles) else "color_%d" % (idx + 1)
            out[role] = h
        return out
    if isinstance(raw_palette, dict):
        aliases = {
            "bg": "background",
            "background_color": "background",
            "fg": "text",
            "foreground": "text",
            "text_color": "text",
            "line": "stroke",
            "stroke_color": "stroke",
            "border": "stroke",
            "fill": "fill_light",
            "light_fill": "fill_light",
            "fillLight": "fill_light",
            "main": "primary",
            "brand": "primary",
            "highlight": "accent",
            "warning": "accent",
        }
        for key, value in raw_palette.items():
            k = str(key).strip()
            role = aliases.get(k, aliases.get(k.lower(), k))
            h = _norm_hex(value)
            if h:
                out[role] = h
        return out
    return out


def normalize_style(raw: Any) -> Dict[str, Any]:
    """Extract style keys from a canonical, alternative, or legacy style object."""
    out: Dict[str, Any] = {}
    if not isinstance(raw, dict):
        return out

    typography = raw.get("typography") if isinstance(raw.get("typography"), dict) else {}
    font_sizes = raw.get("font_sizes") if isinstance(raw.get("font_sizes"), dict) else {}

    # Palette
    palette_raw = _first_present(raw, ("palette", "colors", "color_palette", "colour_palette"))
    palette = _normalize_palette(palette_raw)
    if not palette and isinstance(raw.get("theme"), dict):
        palette = _normalize_palette(raw.get("theme"))
    if palette:
        out["palette"] = palette

    # Typography
    font_family = _first_present(raw, ("font_family", "fontFamily", "font", "font_stack"))
    if font_family is None:
        font_family = _first_present(typography, ("font_family", "fontFamily", "family", "font", "font_stack"))
    if isinstance(font_family, list):
        font_family = ", ".join(str(x) for x in font_family if x)
    if isinstance(font_family, dict):
        font_family = font_family.get("family") or font_family.get("name")
    if isinstance(font_family, str) and font_family.strip():
        out["font_family"] = font_family.strip()

    title_size = _first_present(raw, ("title_font_size", "titleFontSize", "title_size", "h1_size"))
    if title_size is None:
        title_size = _first_present(typography, ("title_font_size", "title_size", "title", "heading_size", "h1_size"))
    if title_size is None:
        title_size = _first_present(font_sizes, ("title", "title_font_size", "heading"))
    if _to_float(title_size) is not None and _to_float(title_size) > 0:
        out["title_font_size"] = _to_float(title_size)

    label_size = _first_present(raw, ("label_font_size", "labelFontSize", "label_size", "body_font_size"))
    if label_size is None:
        label_size = _first_present(typography, ("label_font_size", "label_size", "label", "body_size", "body", "text_size"))
    if label_size is None:
        label_size = _first_present(font_sizes, ("label", "label_font_size", "body"))
    if _to_float(label_size) is not None and _to_float(label_size) > 0:
        out["label_font_size"] = _to_float(label_size)

    small_size = _first_present(raw, ("small_font_size", "smallFontSize", "small_size", "caption_font_size"))
    if small_size is None:
        small_size = _first_present(typography, ("small_font_size", "small_size", "small", "caption_size", "caption", "note_size"))
    if small_size is None:
        small_size = _first_present(font_sizes, ("small", "small_font_size", "caption"))
    if _to_float(small_size) is not None and _to_float(small_size) > 0:
        out["small_font_size"] = _to_float(small_size)

    weight = _first_present(raw, ("title_font_weight", "titleFontWeight", "font_weight", "title_weight"))
    if weight is None:
        weight = _first_present(typography, ("title_font_weight", "title_weight", "font_weight", "weight"))
    if weight is not None:
        out["title_font_weight"] = _fmt_num(weight) if isinstance(weight, (int, float)) else str(weight).strip()

    # Stroke width: flat, nested `stroke.width`, or numeric/string `stroke`
    stroke_raw = raw.get("stroke")
    stroke_width = _first_present(raw, ("stroke_width", "strokeWidth", "line_width", "lineWidth"))
    if stroke_width is None and isinstance(stroke_raw, dict):
        stroke_width = _first_present(stroke_raw, ("width", "stroke_width", "strokeWidth", "size"))
    if stroke_width is None and isinstance(stroke_raw, (int, float, str)):
        stroke_width = stroke_raw
    sw = _to_float(stroke_width)
    if sw is not None and sw > 0:
        out["stroke_width"] = sw

    # Corner radius: `corner_radius`, `rx`, `radius`, nested `stroke.radius`
    radius = _first_present(raw, ("corner_radius", "cornerRadius", "rx", "radius", "rounding"))
    if radius is None and isinstance(stroke_raw, dict):
        radius = _first_present(stroke_raw, ("radius", "corner_radius", "rx"))
    rv = _to_float(radius)
    if rv is not None and rv >= 0:
        out["corner_radius"] = rv

    arrow = _first_present(raw, ("arrow_size", "arrowSize", "marker_size", "markerSize", "arrowhead_size"))
    if arrow is None and isinstance(raw.get("markers"), dict):
        arrow = _first_present(raw["markers"], ("size", "arrow_size", "marker_size"))
    av = _to_float(arrow)
    if av is not None and av > 0:
        out["arrow_size"] = av

    return out


def _merge_style(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if key == "palette" and isinstance(value, dict):
            palette = dict(merged.get("palette") or {})
            palette.update(value)
            merged["palette"] = palette
        elif value is not None:
            merged[key] = value
    return merged


def build_style_tokens(style_config: Any, inspection: Dict[str, Any], warnings: List[str]) -> Tuple[Dict[str, Any], str]:
    """Merge defaults <- inspection style_spec <- canonical style config."""
    default_palette = dict(DEFAULT_PALETTE_ORDER)
    base: Dict[str, Any] = {
        "palette": default_palette,
        "font_family": DEFAULT_FONT_FAMILY,
        "title_font_size": DEFAULT_SIZES["title"],
        "label_font_size": DEFAULT_SIZES["label"],
        "small_font_size": DEFAULT_SIZES["small"],
        "title_font_weight": DEFAULT_WEIGHT,
        "stroke_width": DEFAULT_STROKE,
        "corner_radius": DEFAULT_RADIUS,
        "arrow_size": DEFAULT_ARROW_SIZE,
    }
    sources: List[str] = []
    insp_style = normalize_style(inspection.get("style_spec"))
    if insp_style:
        sources.append("inspection.style_spec")
        base = _merge_style(base, insp_style)
    if style_config is not None:
        cfg_style = normalize_style(style_config)
        if cfg_style:
            sources.append("style_config")
            base = _merge_style(base, cfg_style)
        else:
            warnings.append("--style-config was provided but contained no recognizable style keys; using inspection/default style tokens.")
    # Build ordered palette: canonical roles first, then extra roles in stable order.
    palette_in = base.get("palette") or {}
    palette: Dict[str, str] = {}
    for role, _default in DEFAULT_PALETTE_ORDER:
        palette[role] = palette_in.get(role, DEFAULT_PALETTE[role])
    for role in sorted(k for k in palette_in if k not in palette):
        palette[role] = palette_in[role]
    # Sanitize numeric fallbacks.
    for key, default in (
        ("title_font_size", DEFAULT_SIZES["title"]),
        ("label_font_size", DEFAULT_SIZES["label"]),
        ("small_font_size", DEFAULT_SIZES["small"]),
        ("stroke_width", DEFAULT_STROKE),
        ("corner_radius", DEFAULT_RADIUS),
        ("arrow_size", DEFAULT_ARROW_SIZE),
    ):
        if _to_float(base.get(key)) is None:
            base[key] = default
    if not isinstance(base.get("font_family"), str) or not base.get("font_family"):
        base["font_family"] = DEFAULT_FONT_FAMILY
    if not base.get("title_font_weight"):
        base["title_font_weight"] = DEFAULT_WEIGHT

    arrow_size = float(base["arrow_size"])
    arrow_style = (
        "filled triangular arrowhead (marker-end) matching the connector stroke color, "
        "size %s px, pointing in the same direction as the source connector" % _fmt_num(arrow_size)
    )
    palette_hexes = [palette[r] for r in palette]
    tokens: Dict[str, Any] = {
        "palette": palette,
        "palette_hexes": palette_hexes,
        "font_family": base["font_family"],
        "title_font_size": _to_float(base["title_font_size"]) if not float(base["title_font_size"]).is_integer() else int(float(base["title_font_size"])),
        "label_font_size": _to_float(base["label_font_size"]) if not float(base["label_font_size"]).is_integer() else int(float(base["label_font_size"])),
        "small_font_size": _to_float(base["small_font_size"]) if not float(base["small_font_size"]).is_integer() else int(float(base["small_font_size"])),
        "title_font_weight": str(base["title_font_weight"]),
        "stroke_width": float(base["stroke_width"]),
        "corner_radius": float(base["corner_radius"]),
        "arrow_size": arrow_size,
        "arrow_style": arrow_style,
        "background": palette["background"],
    }
    if not sources:
        sources.append("defaults(inspection.style_spec missing)")
    return tokens, " + ".join(sources)


def style_numeric_strings(tokens: Dict[str, Any]) -> List[str]:
    """Numeric values that may legitimately appear in prompts (whitelist source)."""
    values = []
    for key in (
        "title_font_size", "label_font_size", "small_font_size", "title_font_weight",
        "stroke_width", "corner_radius", "arrow_size",
    ):
        values.append(_fmt_num(tokens.get(key)))
    return values


def _style_prompt_lines(tokens: Dict[str, Any]) -> List[str]:
    pal = tokens["palette"]
    palette_line = "; ".join("%s %s" % (role, pal[role]) for role in pal)
    usage_parts = []
    for role, desc in PALETTE_ROLE_USAGE.items():
        if role in pal:
            usage_parts.append("%s %s" % (desc, pal[role]))
    usage_line = "; ".join(usage_parts) + "."
    weight = tokens["title_font_weight"]
    weight_text = ("weight %s" % weight) if re.search(r"\d", weight) else ("weight %s" % weight)
    return [
        "- Palette: %s." % palette_line,
        "- Palette roles: %s" % usage_line,
        '- Typography: font family "%s"; figure title %s px, %s; stage and label text %s px; small annotations %s px. Keep the same font family and type hierarchy as the rest of the series.'
        % (
            tokens["font_family"],
            _fmt_num(tokens["title_font_size"]),
            weight_text,
            _fmt_num(tokens["label_font_size"]),
            _fmt_num(tokens["small_font_size"]),
        ),
        "- Strokes & shapes: uniform stroke width %s px; rounded corner radius %s px; arrowheads: %s."
        % (_fmt_num(tokens["stroke_width"]), _fmt_num(tokens["corner_radius"]), tokens["arrow_style"]),
        "- Background: solid %s, clean light background; flat vector fills only (no gradients, textures, or shadows)."
        % tokens["background"],
    ]


# ---------------------------------------------------------------------------
# Language detection
# ---------------------------------------------------------------------------

CJK_IDEOGRAPH_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
KANA_RE = re.compile(r"[\u3040-\u30ff\u31f0-\u31ff]")
HANGUL_RE = re.compile(r"[\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]")
LATIN_RE = re.compile(r"[A-Za-z]")


def detect_languages(texts: Sequence[str]) -> List[str]:
    """Detect natural languages present in a list of label strings.

    Returns a stable list drawn from zh/ja/ko/en/und; [] when there is no text.
    Chinese + English -> ['zh', 'en'] (mixed is preserved, never translated).
    """
    joined = "\n".join(t for t in texts if isinstance(t, str))
    if not joined.strip():
        return []
    has_zh = bool(CJK_IDEOGRAPH_RE.search(joined))
    has_ja = bool(KANA_RE.search(joined))
    has_ko = bool(HANGUL_RE.search(joined))
    has_latin = bool(LATIN_RE.search(joined))
    langs: List[str] = []
    if has_zh:
        langs.append("zh")
    if has_ja:
        langs.append("ja")
    if has_ko:
        langs.append("ko")
    if has_latin:
        langs.append("en")
    if not langs:
        langs.append("und")
    return langs


def language_phrase(langs: Sequence[str]) -> str:
    if not langs:
        return "none (the figure has no text elements)"
    if list(langs) == ["und"]:
        return "symbolic/numeric only (no natural-language words)"
    names = [LANG_NAMES.get(code, code) for code in langs]
    codes = [code for code in langs if code in LANG_NAMES]
    if len(names) == 1:
        return "%s (%s)" % (names[0], codes[0])
    return " and ".join(names) + " (" + ", ".join(codes) + ")"


# ---------------------------------------------------------------------------
# Terms
# ---------------------------------------------------------------------------

TERM_SOURCE_KEYS = ("source", "raw", "alias", "term", "before", "from", "original", "variant", "nonstandard", "src")
TERM_TARGET_KEYS = ("target", "canonical", "standard", "normalized", "after", "to", "preferred", "canonical_term", "dst")


def _term_pair(item: Any) -> Tuple[str, str]:
    if isinstance(item, dict):
        src = ""
        tgt = ""
        for key in TERM_SOURCE_KEYS:
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                src = val.strip()
                break
        for key in TERM_TARGET_KEYS:
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                tgt = val.strip()
                break
        if not (src and tgt):
            values = [v.strip() for v in item.values() if isinstance(v, str) and v.strip()]
            if len(values) >= 2 and not src:
                src, tgt = values[0], values[1]
            elif len(values) == 1 and not src:
                src = tgt = values[0]
        return src, tgt
    if isinstance(item, (list, tuple)):
        vals = [v.strip() for v in item if isinstance(v, str) and v.strip()]
        if len(vals) >= 2:
            return vals[0], vals[1]
        if len(vals) == 1:
            return vals[0], vals[0]
        return "", ""
    if isinstance(item, str):
        for sep in ("->", "=>", "→", "|"):
            if sep in item:
                left, right = item.split(sep, 1)
                return left.strip(), right.strip()
        return "", ""
    return "", ""


def _read_terms_csv(path: str, warnings: List[str]) -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    p = Path(path)
    if not p.exists() or not p.is_file():
        return rows
    try:
        text = p.read_text(encoding="utf-8-sig")
        reader = csv.reader(text.splitlines())
        raw_rows = [r for r in reader if any(cell.strip() for cell in r)]
    except Exception as exc:  # noqa: BLE001
        warnings.append("could not parse terms.csv at %s: %s" % (path, exc))
        return rows
    if not raw_rows:
        return rows
    header = [c.strip().lower() for c in raw_rows[0]]
    src_idx = tgt_idx = None
    for idx, name in enumerate(header):
        if src_idx is None and name in TERM_SOURCE_KEYS:
            src_idx = idx
        if tgt_idx is None and name in TERM_TARGET_KEYS:
            tgt_idx = idx
    data_rows = raw_rows
    if src_idx is None or tgt_idx is None:
        # Headerless 2-column CSV (or header names we do not recognize): treat row 0 as data.
        src_idx, tgt_idx = 0, 1 if len(raw_rows[0]) > 1 else 0
    else:
        data_rows = raw_rows[1:]
    for row in data_rows:
        if not row:
            continue
        src = row[src_idx].strip() if src_idx < len(row) else ""
        tgt = row[tgt_idx].strip() if tgt_idx < len(row) else ""
        if src and tgt:
            rows.append({"source": src, "target": tgt})
    return rows


def read_terms(inspection: Dict[str, Any], warnings: List[str]) -> List[Dict[str, str]]:
    """Collect term pairs from inspection.terms, inspection.terms_path, or case_data."""
    pairs: List[Dict[str, str]] = []
    raw = inspection.get("terms")
    if isinstance(raw, list):
        for item in raw:
            src, tgt = _term_pair(item)
            if src and tgt:
                pairs.append({"source": src, "target": tgt})
    elif isinstance(raw, dict):
        for key, value in raw.items():
            if isinstance(key, str) and isinstance(value, str) and key.strip() and value.strip():
                pairs.append({"source": key.strip(), "target": value.strip()})
    if not pairs:
        terms_path = inspection.get("terms_path")
        if isinstance(terms_path, str) and terms_path:
            pairs = _read_terms_csv(terms_path, warnings)
        elif isinstance(inspection.get("case_data"), dict):
            cd = inspection["case_data"]
            cd_terms = cd.get("terms")
            if isinstance(cd_terms, list):
                for item in cd_terms:
                    src, tgt = _term_pair(item)
                    if src and tgt:
                        pairs.append({"source": src, "target": tgt})
    # Dedupe preserving order; drop exact no-op mappings.
    seen = set()
    out = []
    for pair in pairs:
        key = (pair["source"], pair["target"])
        if pair["source"] == pair["target"]:
            continue
        if key in seen:
            continue
        seen.add(key)
        out.append(pair)
    return out


def apply_terms(text: str, terms: Sequence[Dict[str, str]]) -> Tuple[str, List[Dict[str, str]]]:
    """Apply terms.csv mappings (longest source first, exact/case-sensitive)."""
    ordered = sorted(terms, key=lambda t: (-len(t["source"]), t["source"]))
    out = text
    applied: List[Dict[str, str]] = []
    for term in ordered:
        src = term.get("source", "")
        tgt = term.get("target", "")
        if src and src in out:
            out = out.replace(src, tgt)
            if {"source": src, "target": tgt} not in applied:
                applied.append({"source": src, "target": tgt})
    return out, applied


# ---------------------------------------------------------------------------
# Scientific token extraction & protected terms
# ---------------------------------------------------------------------------

SUBS = "₀₁₂₃₄₅₆₇₈₉"
SUPS = "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻"
SUBSUPS = SUBS + SUPS

UNIT_TOKENS = {
    "μm", "µm", "nm", "mm", "cm", "dm", "km", "mL", "ml", "μL", "µL", "uL", "nL", "L",
    "mg", "μg", "µg", "ug", "ng", "pg", "kg", "g",
    "mM", "μM", "µM", "uM", "nM", "pM", "M", "mol", "mmol", "μmol", "µmol", "nmol",
    "kDa", "Da", "bp", "kb", "Mb", "kbp", "nt", "aa",
    "rpm", "×g", "g-force", "h", "hr", "min", "s", "ms", "μs", "ns",
    "°C", "°F", "K", "V", "mV", "kV", "mA", "A", "μA", "µA", "W", "mW", "kW",
    "Hz", "kHz", "MHz", "GHz", "Pa", "kPa", "MPa", "bar", "psi",
    "m/z", "ppm", "ppb", "%", "w/v", "v/v", "wt%", "vol%",
    "cells/mL", "CFU/mL", "IU/mL", "U/mL", "mg/mL", "μg/mL", "µg/mL", "mg/L",
    "g/L", "ng/mL", "U/L", "U", "IU", "AU", "RFU", "RLU", "CFU",
    "kcal/mol", "kJ/mol", "fold",
}

# Unambiguous units that may appear detached from a number (e.g. "Glucose (mM)").
STANDALONE_UNITS = [
    "μm", "µm", "nm", "mm", "cm", "mL", "μL", "µL", "nL", "mg", "μg", "µg", "ng", "pg",
    "kg", "mM", "μM", "µM", "nM", "pM", "mmol", "μmol", "µmol", "nmol", "kDa", "kbp",
    "bp", "kb", "Mb", "rpm", "min", "hr", "ms", "mV", "kV", "mA", "μA", "µA", "mW",
    "kW", "Hz", "kHz", "MHz", "GHz", "Pa", "kPa", "MPa", "psi", "m/z", "ppm", "ppb",
    "w/v", "v/v", "wt%", "vol%", "cells/mL", "CFU/mL", "IU/mL", "U/mL", "mg/mL",
    "μg/mL", "µg/mL", "mg/L", "g/L", "ng/mL", "kcal/mol", "kJ/mol", "°C", "°F", "%",
    "RFU", "RLU", "AU", "CFU", "IU", "×g",
]

# Acronyms that are units rather than proper nouns.
ACRONYM_UNITS = {"AU", "RFU", "RLU", "CFU", "IU", "OD"}

COMPARISON_RE = re.compile(
    r"(?:[A-Za-zΑ-Ωα-ω][A-Za-z0-9Α-Ωα-ω\.]*\s*)?(?:≤|≥|<|>|±|≈)\s*-?\d+(?:\.\d+)?(?:\s*(?:%|°[CF]|[µμ]?[A-Za-z]+(?:/[A-Za-z]+)?))?"
    r"|-?\d+(?:\.\d+)?\s*(?:[A-Za-z]+\s*)?(?:≤|≥|<|>|±|≈|=)\s*-?\d+(?:\.\d+)?(?:\s*(?:%|°[CF]|[µμ]?[A-Za-z]+(?:/[A-Za-z]+)?))?"
)

QUANTITY_RE = re.compile(
    r"(?<![\w.])-?\d+(?:\.\d+)?(?:[" + SUPS + r"]+|\s*[×x]\s*10[" + SUPS + r"]+)?\s*(?P<unit>%|°[CF]|[µμ]?[A-Za-z]+(?:/[A-Za-z]+)?)(?![A-Za-z0-9_])"
)

FORMULA_SUB_RE = re.compile(
    r"[A-Z][A-Za-z0-9" + SUBSUPS + r"]*[" + SUBSUPS + r"][A-Za-z0-9" + SUBSUPS + r"]*"
)
FORMULA_ASCII_RE = re.compile(r"\b(?:[A-Z][a-z]?\d*){2,}\b")
FORMULA_BLOCK_RE = re.compile(
    r"^(?:(?:IL|CD|OD|Ig|HER|GLP|SGLT|PD|FGF|VEGF|EGFR|TGF|HIF|NF|AP|LDL|HDL|TNF|IFN)\d*|[A-Z]{3,}\d+|Ig[A-Za-z]*\d*)$"
)

OD_TERM_RE = re.compile(r"\bOD\s?\d+(?:\.\d+)?\b")
SPECIES_RE = re.compile(r"\b[A-Z]\.\s?[a-z]{2,}\b")
HYPHEN_PROPER_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9Α-Ωα-ω]*(?:-[A-Za-z0-9Α-Ωα-ω]+)+\b")
LOWER_CAPS_RE = re.compile(r"\b[a-z]{1,3}[A-Z]{2,}\d*\b")
ACRONYM_RE = re.compile(r"\b[A-Z]{2,6}\d*(?:[+-])?\b")
ALNUM_PROPER_RE = re.compile(r"\b[A-Za-z]{1,4}\d+[A-Za-z]?\b")
NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
STANDALONE_UNIT_RE = re.compile(
    r"(?<![A-Za-z0-9_/])(" + "|".join(sorted((re.escape(u) for u in STANDALONE_UNITS), key=len, reverse=True)) + r")(?![A-Za-z0-9_/])"
)
GREEK_RE = re.compile(r"[Α-Ωα-ω]")


def is_formula(token: str) -> bool:
    if re.search(r"[" + SUBSUPS + r"]", token) and re.search(r"[A-Za-z]", token):
        return True
    if not FORMULA_ASCII_RE.fullmatch(token):
        return False
    if FORMULA_BLOCK_RE.fullmatch(token):
        return False
    if re.search(r"\d", token) or re.search(r"[a-z]", token):
        # Exclude common all-caps acronyms (no lowercase/digit) and handled blocklist.
        return True
    return False


def is_hyphen_proper(token: str) -> bool:
    if "-" not in token:
        return False
    segments = [s for s in token.split("-") if s]
    if not segments:
        return False
    if any(ch.isdigit() for ch in token):
        return True
    if GREEK_RE.search(token):
        return True
    if any(len(seg) >= 2 and seg.isupper() for seg in segments):
        return True
    if len(segments[0]) == 1 and segments[0].isupper():
        return True
    return False


def _overlaps(span: Tuple[int, int], kept: Sequence[Tuple[int, int]]) -> bool:
    start, end = span
    for kstart, kend in kept:
        if start < kend and kstart < end:
            return True
    return False


def extract_tokens(text: str) -> List[Dict[str, Any]]:
    """Extract scientific tokens (units, formulas, comparisons, proper nouns, numbers).

    Returns a deterministic list of dicts {text, kind, start, end}. Only tokens
    that actually occur in `text` are returned; nothing is ever invented.
    """
    if not isinstance(text, str) or not text.strip():
        return []
    candidates: List[Dict[str, Any]] = []  # whole tokens: {text, kind, start, end, priority}
    components: List[Dict[str, Any]] = []  # unit/number components inside quantities/comparisons

    # 1. Comparisons / statistical thresholds (term).
    for m in COMPARISON_RE.finditer(text):
        raw = m.group(0).strip()
        if not re.search(r"\d", raw):
            continue
        start = m.start() + (len(m.group(0)) - len(m.group(0).lstrip()))
        end = start + len(raw)
        candidates.append({"text": raw, "kind": "term", "start": start, "end": end, "priority": 100})
        # Number components inside the comparison.
        for nm in NUMBER_RE.finditer(raw):
            components.append({"text": nm.group(0), "kind": "number", "start": start + nm.start(), "end": start + nm.end(), "priority": 40})

    # 2. Quantities: number + unit (term), plus unit + number components.
    for m in QUANTITY_RE.finditer(text):
        unit = m.group("unit")
        if unit not in UNIT_TOKENS:
            continue
        raw = m.group(0).strip()
        start = m.start() + (len(m.group(0)) - len(m.group(0).lstrip()))
        end = start + len(raw)
        candidates.append({"text": raw, "kind": "term", "start": start, "end": end, "priority": 95})
        unit_pos = m.start("unit")
        components.append({"text": unit, "kind": "unit", "start": unit_pos, "end": unit_pos + len(unit), "priority": 50})
        nm = NUMBER_RE.match(raw)
        if nm:
            components.append({"text": nm.group(0), "kind": "number", "start": start, "end": start + len(nm.group(0)), "priority": 40})

    # 3. Formulas (Unicode sub/superscripts first, then ASCII chemical formulas).
    for m in FORMULA_SUB_RE.finditer(text):
        tok = m.group(0)
        if is_formula(tok):
            candidates.append({"text": tok, "kind": "formula", "start": m.start(), "end": m.end(), "priority": 90})
    for m in FORMULA_ASCII_RE.finditer(text):
        tok = m.group(0)
        if is_formula(tok):
            candidates.append({"text": tok, "kind": "formula", "start": m.start(), "end": m.end(), "priority": 88})

    # 4. OD measurements (term).
    for m in OD_TERM_RE.finditer(text):
        candidates.append({"text": m.group(0), "kind": "term", "start": m.start(), "end": m.end(), "priority": 86})

    # 5. Species names, hyphenated codes, gene/protein names, acronyms.
    for m in SPECIES_RE.finditer(text):
        candidates.append({"text": m.group(0), "kind": "proper_noun", "start": m.start(), "end": m.end(), "priority": 80})
    for m in HYPHEN_PROPER_RE.finditer(text):
        tok = m.group(0)
        if is_hyphen_proper(tok):
            candidates.append({"text": tok, "kind": "proper_noun", "start": m.start(), "end": m.end(), "priority": 78})
    for m in LOWER_CAPS_RE.finditer(text):
        tok = m.group(0)
        if tok in UNIT_TOKENS:
            continue
        candidates.append({"text": tok, "kind": "proper_noun", "start": m.start(), "end": m.end(), "priority": 76})
    for m in ACRONYM_RE.finditer(text):
        tok = m.group(0)
        if tok in UNIT_TOKENS and tok not in ACRONYM_UNITS:
            continue
        if tok in ACRONYM_UNITS:
            kind = "unit" if tok != "OD" else "term"
            candidates.append({"text": tok, "kind": kind, "start": m.start(), "end": m.end(), "priority": 74})
            continue
        candidates.append({"text": tok, "kind": "proper_noun", "start": m.start(), "end": m.end(), "priority": 74})
    for m in ALNUM_PROPER_RE.finditer(text):
        tok = m.group(0)
        candidates.append({"text": tok, "kind": "proper_noun", "start": m.start(), "end": m.end(), "priority": 72})

    # Resolve overlaps among whole-token candidates: earlier start, then priority, then longer.
    ordered = sorted(candidates, key=lambda c: (c["start"], -c["priority"], -(c["end"] - c["start"])))
    kept: List[Dict[str, Any]] = []
    kept_spans: List[Tuple[int, int]] = []
    for cand in ordered:
        span = (cand["start"], cand["end"])
        if _overlaps(span, kept_spans):
            continue
        kept.append(cand)
        kept_spans.append(span)

    # Keep components (deduped); they may sit inside a kept comparison/quantity token.
    for comp in components:
        kept.append(comp)
        kept_spans.append((comp["start"], comp["end"]))

    # Detached units (only where not already covered by a kept token/component).
    for m in STANDALONE_UNIT_RE.finditer(text):
        tok = m.group(1)
        span = (m.start(), m.end())
        if _overlaps(span, kept_spans):
            continue
        kept.append({"text": tok, "kind": "unit", "start": m.start(), "end": m.end(), "priority": 60})
        kept_spans.append(span)

    # Standalone numbers not covered by any kept token/component.
    for m in NUMBER_RE.finditer(text):
        span = (m.start(), m.end())
        if _overlaps(span, kept_spans):
            continue
        kept.append({"text": m.group(0), "kind": "number", "start": m.start(), "end": m.end(), "priority": 40})
        kept_spans.append(span)

    # Deterministic order + dedupe by (text, kind).
    kept.sort(key=lambda c: (c["start"], c["end"], c["text"]))
    out: List[Dict[str, Any]] = []
    seen = set()
    for tok in kept:
        key = (tok["text"], tok["kind"])
        if key in seen:
            continue
        seen.add(key)
        out.append({"text": tok["text"], "kind": tok["kind"], "start": tok["start"], "end": tok["end"]})
    return out


def classify_whole_label(text: str) -> str:
    """Return the scientific kind if the whole label is a scientific expression."""
    trimmed = text.strip()
    if not trimmed:
        return "label"
    for tok in extract_tokens(trimmed):
        if tok["text"] == trimmed:
            return tok["kind"]
    return "label"


def build_protected_terms(
    fig_infos: Sequence[Dict[str, Any]], terms: Sequence[Dict[str, str]]
) -> List[Dict[str, str]]:
    """Build deduped protected terms: labels + scientific tokens + terms.csv targets."""
    order: List[str] = []
    store: Dict[str, Dict[str, Any]] = {}

    def add(text: str, kind: str, source: str) -> None:
        if not isinstance(text, str) or not text.strip():
            return
        if text not in store:
            order.append(text)
            store[text] = {"text": text, "kind": kind, "sources": []}
        entry = store[text]
        if source not in entry["sources"]:
            entry["sources"].append(source)
        if entry["kind"] == "label" and kind != "label":
            entry["kind"] = kind

    # Pass 1: every full label string, in figure order / source reading order.
    for fi in fig_infos:
        for text in fi["texts"]:
            add(text, classify_whole_label(text), "figure:" + fi["figure"])

    # Pass 2: scientific sub-tokens extracted from the labels.
    for fi in fig_infos:
        for text in fi["texts"]:
            for tok in extract_tokens(text):
                add(tok["text"], tok["kind"], "figure:" + fi["figure"])

    # Pass 3: terms.csv canonical targets (protected) and their scientific tokens.
    for term in terms:
        target = term.get("target", "")
        if not target:
            continue
        kind = classify_whole_label(target)
        if kind == "label":
            kind = "term"
        add(target, kind, "terms.csv")
        for tok in extract_tokens(target):
            add(tok["text"], tok["kind"], "terms.csv")

    result: List[Dict[str, str]] = []
    for text in order:
        entry = store[text]
        fig_srcs = [s for s in entry["sources"] if s.startswith("figure:")]
        other_srcs = [s for s in entry["sources"] if not s.startswith("figure:")]
        result.append({
            "text": entry["text"],
            "kind": entry["kind"],
            "source": "; ".join(fig_srcs + other_srcs),
        })
    return result


# ---------------------------------------------------------------------------
# Input normalization: raster inputs, figures, geometry, assets
# ---------------------------------------------------------------------------

RASTER_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".gif"}


def _is_raster_path(path: Any) -> bool:
    return isinstance(path, str) and Path(path).suffix.lower() in RASTER_EXTS


def _infer_raster_kind(path: str, asset_names: Sequence[str]) -> str:
    low = path.replace("\\", "/").lower()
    base = Path(low).name
    if "reference" in low or "/ref/" in low or base.startswith("style_ref") or "style_ref" in base or "reference" in base:
        return "reference"
    if base in asset_names or "/asset" in low or "asset" in base:
        return "asset"
    if "/gen/" in low or "generated" in base or "restyled" in base:
        return "generated"
    if "figure" in base or "/figures/" in low:
        return "figure"
    return "reference"


def normalize_raster_inputs(inspection: Dict[str, Any], asset_names: Sequence[str]) -> List[Dict[str, str]]:
    raw = inspection.get("raster_inputs")
    out: List[Dict[str, str]] = []
    seen = set()

    def add(path: Any, kind: Any = None) -> None:
        if isinstance(path, dict):
            kind = path.get("kind", kind)
            path = path.get("path") or path.get("file")
        if not isinstance(path, str) or not path.strip():
            return
        p = path.strip()
        if p in seen:
            return
        seen.add(p)
        k = _safe_str(kind) or _infer_raster_kind(p, asset_names)
        out.append({"path": p, "kind": k})

    if isinstance(raw, list):
        for item in raw:
            add(item)
    elif isinstance(raw, dict):
        for key, value in raw.items():
            if isinstance(value, list):
                for item in value:
                    add(item, key if key in ("reference", "asset", "figure", "generated") else None)
            else:
                add(value if not isinstance(value, str) or _is_raster_path(value) else key)
    # Fallback: embedded raster references on figures (e.g. base64 <image>).
    for fig in inspection.get("series_figures") or []:
        if not isinstance(fig, dict):
            continue
        for ref in fig.get("raster_refs") or []:
            if isinstance(ref, dict):
                p = ref.get("path") or ref.get("file")
                add(p, ref.get("kind") or "reference")
            elif isinstance(ref, str):
                add(ref, "reference")
    return out


def _png_size(path: str) -> Optional[Tuple[int, int]]:
    try:
        with open(path, "rb") as fh:
            head = fh.read(33)
        if len(head) >= 24 and head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
            w, h = struct.unpack(">II", head[16:24])
            if w > 0 and h > 0:
                return int(w), int(h)
    except Exception:  # noqa: BLE001
        pass
    return None


def _jpeg_size(path: str) -> Optional[Tuple[int, int]]:
    try:
        with open(path, "rb") as fh:
            data = fh.read()
        if data[:2] != b"\xff\xd8":
            return None
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                h, w = struct.unpack(">HH", data[i + 5:i + 9])
                if w > 0 and h > 0:
                    return int(w), int(h)
            if marker in (0xD8, 0xD9):
                i += 2
                continue
            seglen = struct.unpack(">H", data[i + 2:i + 4])[0]
            if seglen < 2:
                return None
            i += 2 + seglen
    except Exception:  # noqa: BLE001
        pass
    return None


def image_size(path: str) -> Optional[Tuple[int, int]]:
    p = Path(path)
    if not p.exists() or not p.is_file():
        return None
    low = p.suffix.lower()
    if low == ".png":
        return _png_size(str(p))
    if low in (".jpg", ".jpeg"):
        return _jpeg_size(str(p))
    return _png_size(str(p))


def figure_geometry(fig: Dict[str, Any], figure_kind: str) -> Dict[str, Any]:
    """Derive viewBox, reduced aspect ratio, target pixel size, orientation."""
    vb = fig.get("viewBox")
    vx = vy = 0.0
    vw: Optional[float] = None
    vh: Optional[float] = None
    if isinstance(vb, (list, tuple)) and len(vb) == 4:
        try:
            vx, vy, vw, vh = [float(x) for x in vb]
        except (TypeError, ValueError):
            vx = vy = 0.0
            vw = vh = None
    if vw is None or vh is None or vw <= 0 or vh <= 0:
        w = _to_float(fig.get("width"))
        h = _to_float(fig.get("height"))
        if w and h and w > 0 and h > 0:
            vx, vy, vw, vh = 0.0, 0.0, w, h
    raster_size: Optional[Tuple[int, int]] = None
    if (vw is None or vh is None or vw <= 0 or vh <= 0) and figure_kind == "raster":
        size = image_size(str(fig.get("path") or ""))
        if size:
            raster_size = size
            vw, vh = float(size[0]), float(size[1])
    ratio: Optional[Tuple[int, int]] = None
    target: Optional[List[int]] = None
    if vw and vh and vw > 0 and vh > 0:
        try:
            fw = Fraction(str(round(vw, 4)))
            fh = Fraction(str(round(vh, 4)))
            if fw > 0 and fh > 0:
                r = fw / fh
                rw, rh = int(r.numerator), int(r.denominator)
                if rw > 0 and rh > 0:
                    ratio = (rw, rh)
                    k = max(1, TARGET_LONG_SIDE // max(rw, rh))
                    target = [rw * k, rh * k]
        except (ValueError, ZeroDivisionError):
            ratio, target = None, None
    orientation = _safe_str(fig.get("orientation")).lower()
    if orientation not in ("horizontal", "vertical"):
        if ratio is not None:
            orientation = "horizontal" if ratio[0] >= ratio[1] else "vertical"
        elif vw and vh:
            orientation = "horizontal" if vw >= vh else "vertical"
        else:
            orientation = ""
    viewbox_list = None
    if figure_kind != "raster" and vw is not None and vh is not None:
        viewbox_list = [vx, vy, vw, vh]
    return {
        "viewbox": viewbox_list,
        "viewbox_str": " ".join(_fmt_num(x) for x in viewbox_list) if viewbox_list else None,
        "source_dims": (vw, vh) if (vw and vh) else None,
        "raster_dims": raster_size,
        "aspect_ratio": ("%d:%d" % ratio) if ratio else None,
        "ratio_tuple": ratio,
        "target_size_px": target,
        "orientation": orientation or None,
    }


def figure_node_count(fig: Dict[str, Any]) -> Optional[int]:
    for key in ("stage_or_node_count", "node_count", "stage_count", "nodeCount"):
        value = fig.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            n = int(round(value))
            if n > 0:
                return n
    sids = fig.get("stage_ids")
    if isinstance(sids, list) and sids:
        return len([s for s in sids if s])
    ids = fig.get("ids") or []
    if isinstance(ids, list):
        stage_like = [i for i in ids if isinstance(i, str) and "stage" in i.lower()]
        if stage_like:
            return len(stage_like)
    return None


def figure_stage_ids(fig: Dict[str, Any]) -> List[str]:
    sids = fig.get("stage_ids")
    if isinstance(sids, list):
        out = [str(s) for s in sids if isinstance(s, str) and s.strip()]
        if out:
            return out
    ids = fig.get("ids") or []
    out = [str(i) for i in ids if isinstance(i, str) and "stage" in i.lower()]
    return out


def figure_texts(fig: Dict[str, Any]) -> List[str]:
    raw = fig.get("texts")
    out: List[str] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, str) and item.strip():
                out.append(item)
    if not out:
        details = fig.get("text_details")
        if isinstance(details, list):
            for item in details:
                if isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"].strip():
                    out.append(item["text"])
    return _dedupe_strings(out)


def figure_text_ids(fig: Dict[str, Any]) -> Dict[str, str]:
    mapping: Dict[str, str] = {}
    details = fig.get("text_details")
    if isinstance(details, list):
        for item in details:
            if not isinstance(item, dict):
                continue
            text = item.get("text")
            eid = item.get("id")
            if isinstance(text, str) and isinstance(eid, str) and eid and text not in mapping:
                mapping[text] = eid
    return mapping


def figure_text_meta(fig: Dict[str, Any]) -> Dict[str, Dict[str, str]]:
    """Map text -> {id, stage, role} from text_details when available (v3 inspection)."""
    meta: Dict[str, Dict[str, str]] = {}
    details = fig.get("text_details")
    if isinstance(details, list):
        for item in details:
            if not isinstance(item, dict):
                continue
            text = item.get("text")
            if not isinstance(text, str) or not text or text in meta:
                continue
            entry: Dict[str, str] = {}
            for key in ("id", "stage", "role"):
                value = item.get(key)
                if isinstance(value, str) and value.strip():
                    entry[key] = value.strip()
            if entry:
                meta[text] = entry
    return meta


def synthetic_asset_symbol_id(asset: str) -> str:
    base = Path(str(asset).replace("\\", "/")).name
    stem = Path(base).stem
    safe = re.sub(r"[^A-Za-z0-9_]+", "_", stem.lower()).strip("_")
    return "asset_" + (safe or "asset")


def _mapping_asset_lookup(mapping_assets: Any) -> Dict[str, Dict[str, Any]]:
    """Index mapping `assets` dict by key, file name, and stem."""
    lookup: Dict[str, Dict[str, Any]] = {}
    if not isinstance(mapping_assets, dict):
        return lookup
    for key, info in mapping_assets.items():
        if not isinstance(info, dict):
            continue
        record = dict(info)
        record.setdefault("name", str(key))
        for k in (str(key),):
            lookup[k] = record
        f = record.get("file")
        if isinstance(f, str) and f:
            lookup[f] = record
            lookup[Path(f.replace("\\", "/")).name] = record
            lookup[Path(f.replace("\\", "/")).stem] = record
        stem = Path(str(key)).stem
        lookup.setdefault(stem, record)
    return lookup


def _canonical_asset(asset: Any, lookup: Dict[str, Dict[str, Any]], asset_figure_names: Sequence[str]) -> Tuple[str, Dict[str, Any]]:
    raw = str(asset).strip() if asset is not None else ""
    base = Path(raw.replace("\\", "/")).name if raw else ""
    info: Dict[str, Any] = {}
    if base in lookup:
        info = lookup[base]
    elif raw in lookup:
        info = lookup[raw]
    elif Path(base).stem in lookup:
        info = lookup[Path(base).stem]
    file_hint = info.get("file") if isinstance(info.get("file"), str) else ""
    if file_hint:
        base = Path(file_hint.replace("\\", "/")).name
    if not base:
        return "", {}
    if "." not in base:
        # Try to match a known asset figure name.
        for name in asset_figure_names:
            if Path(name).stem == base or name == base + ".svg":
                base = name
                break
    return base, info


ASSET_FILE_EXTS = (".svg", ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff")


def _looks_asset_filename(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower().endswith(ASSET_FILE_EXTS)


def _asset_list_from_value(value: Any) -> List[str]:
    out: List[str] = []
    if isinstance(value, str):
        if value.strip():
            out.append(value.strip())
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, str) and item.strip():
                out.append(item.strip())
            elif isinstance(item, dict):
                for key in ("asset", "file", "svg", "path", "name"):
                    val = item.get(key)
                    if isinstance(val, str) and val.strip():
                        out.append(val.strip())
                        break
    elif isinstance(value, dict):
        for key in ("asset", "file", "svg", "path", "name", "assets", "files"):
            if key in value:
                out.extend(_asset_list_from_value(value[key]))
                if out:
                    break
    return _dedupe_strings(out)


def _walk_stage_map(obj: Any) -> List[Tuple[str, str]]:
    """Walk a stage -> asset(s) mapping in the shapes used by assets_map.json."""
    pairs: List[Tuple[str, str]] = []

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                if isinstance(item, dict):
                    stage = item.get("stage") or item.get("stage_id") or item.get("object") or item.get("key") or item.get("name") or item.get("id")
                    assets = _asset_list_from_value(item.get("asset") or item.get("file") or item.get("svg") or item.get("assets") or item.get("files"))
                    if isinstance(stage, str) and stage and assets:
                        for asset in assets:
                            pairs.append((stage, asset))
            return
        if not isinstance(node, dict):
            return
        for key, value in node.items():
            stage = str(key)
            if isinstance(value, str):
                if _looks_asset_filename(value):
                    pairs.append((stage, value.strip()))
            elif isinstance(value, list):
                assets = _asset_list_from_value(value)
                if assets:
                    for asset in assets:
                        pairs.append((stage, asset))
                elif value and isinstance(value[0], dict):
                    for item in value:
                        if not isinstance(item, dict):
                            continue
                        for asset in _asset_list_from_value(item):
                            pairs.append((stage, asset))
            elif isinstance(value, dict):
                direct = _asset_list_from_value(value.get("asset") or value.get("file") or value.get("svg") or value.get("assets") or value.get("files"))
                if direct:
                    for asset in direct:
                        pairs.append((stage, asset))
                else:
                    walk(value)

    walk(obj)
    return pairs


def _extract_raw_assets_map_scoped(assets_map: Any) -> Tuple[List[Tuple[str, str]], Dict[str, List[Tuple[str, str]]]]:
    """Normalise a raw assets_map into (global (stage, asset) pairs, per-figure pairs).

    Supports the shapes accepted by unify_series.py: global stage maps, per-figure
    sections (`figures` / top-level figure keys), list-of-stage entries, multi-asset
    stages (`assets: [...]`) and asset-centric `assets` sections.
    """
    global_pairs: List[Tuple[str, str]] = []
    figure_pairs: Dict[str, List[Tuple[str, str]]] = {}
    reserved = {
        "figures", "series", "figure_map", "by_figure", "stages", "objects", "mappings",
        "stage_mapping", "objects_map", "assets", "asset_map", "bindings", "mapping",
        "descriptions", "notes", "schema_version", "case_id", "unresolved", "figure_bindings",
    }

    def add_figure_pairs(figure: str, node: Any) -> None:
        if not figure or node is None:
            return
        pairs = _walk_stage_map(node)
        if pairs:
            figure_pairs.setdefault(figure, []).extend(pairs)

    if isinstance(assets_map, list):
        global_pairs.extend(_walk_stage_map(assets_map))
    elif isinstance(assets_map, dict):
        for section_key in ("figures", "series", "figure_map", "by_figure"):
            section = assets_map.get(section_key)
            if isinstance(section, dict):
                for fig_key, sub in section.items():
                    add_figure_pairs(str(fig_key), sub)
        for section_key in ("stages", "objects", "mappings", "stage_mapping", "objects_map", "bindings", "mapping"):
            section = assets_map.get(section_key)
            if section is not None:
                global_pairs.extend(_walk_stage_map(section))
        assets_section = assets_map.get("assets")
        if isinstance(assets_section, list):
            global_pairs.extend(_walk_stage_map(assets_section))
        elif isinstance(assets_section, dict):
            for akey, spec in assets_section.items():
                if not isinstance(spec, dict):
                    continue
                files = _asset_list_from_value(spec.get("file") or spec.get("asset") or spec.get("svg") or spec.get("path"))
                if not files and _looks_asset_filename(akey):
                    files = [str(akey)]
                stages = spec.get("stages") or spec.get("stage") or spec.get("objects") or spec.get("used_in")
                spec_figure = spec.get("figure") or spec.get("figure_name")
                if isinstance(stages, str):
                    stages = [stages]
                if isinstance(stages, dict):
                    stages = list(stages.keys())
                if isinstance(stages, list):
                    for st in stages:
                        st_name = ""
                        count = 1
                        if isinstance(st, dict):
                            st_name = str(st.get("stage") or st.get("stage_id") or "")
                            count = int(_to_int(st.get("count", 1)) or 1)
                        elif isinstance(st, str):
                            st_name = st
                        if not st_name:
                            continue
                        for f in files:
                            for _ in range(max(1, count)):
                                if spec_figure:
                                    add_figure_pairs(str(spec_figure), {st_name: f})
                                else:
                                    global_pairs.append((st_name, f))
        for key, value in assets_map.items():
            if key in reserved:
                continue
            ks = str(key)
            if isinstance(value, str):
                if _looks_asset_filename(value):
                    global_pairs.append((ks, value.strip()))
            elif isinstance(value, dict):
                if "figures" in value or "stages" in value or "objects" in value:
                    if isinstance(value.get("figures"), dict):
                        for fig_key, sub in value["figures"].items():
                            add_figure_pairs(str(fig_key), sub)
                    if isinstance(value.get("stages"), (dict, list)):
                        add_figure_pairs(ks, value.get("stages"))
                    continue
                direct = _asset_list_from_value(value.get("asset") or value.get("file") or value.get("svg") or value.get("assets") or value.get("files"))
                if direct:
                    for asset in direct:
                        global_pairs.append((ks, asset))
                else:
                    add_figure_pairs(ks, value)
            elif isinstance(value, list):
                pairs = _walk_stage_map(value)
                if pairs:
                    if _looks_asset_filename(ks) or ks.lower().endswith((".svg", ".png")):
                        add_figure_pairs(ks, value)
                    else:
                        global_pairs.extend(pairs)
    seen = set()
    g_out: List[Tuple[str, str]] = []
    for stage, asset in global_pairs:
        if stage and asset and (stage, asset) not in seen:
            seen.add((stage, asset))
            g_out.append((stage, asset))
    fig_out: Dict[str, List[Tuple[str, str]]] = {}
    for figure, pairs in figure_pairs.items():
        seen_f = set()
        lst: List[Tuple[str, str]] = []
        for stage, asset in pairs:
            if stage and asset and (stage, asset) not in seen_f:
                seen_f.add((stage, asset))
                lst.append((stage, asset))
        if lst:
            fig_out[figure] = lst
    return g_out, fig_out


def _collect_asset_names_from_map(assets_map: Any) -> List[str]:
    """Recursively collect every asset-like filename mentioned in assets_map."""
    names: List[str] = []

    def walk(obj: Any) -> None:
        if isinstance(obj, str):
            if _looks_asset_filename(obj):
                nm = Path(obj.replace("\\", "/")).name
                if nm and nm not in names:
                    names.append(nm)
        elif isinstance(obj, dict):
            for value in obj.values():
                walk(value)
        elif isinstance(obj, list):
            for item in obj:
                walk(item)

    walk(assets_map)
    return names


def resolve_assets(
    fig_infos: Sequence[Dict[str, Any]],
    inspection: Dict[str, Any],
    mapping: Any,
    asset_figures: Sequence[Dict[str, Any]],
    warnings: List[str],
) -> Tuple[Dict[str, List[Dict[str, Any]]], List[str], List[str], List[Dict[str, str]], List[Dict[str, str]], str]:
    """Resolve per-figure asset bindings for the CURRENT figures only.

    Multi-turn safety: prior figures and spare assets present in the input dir or
    in a reused mapping are never required for the figures being prompted.

    Resolution order per figure:
      1. `--assets-mapping` figure_bindings (authoritative when present)
      2. `--assets-mapping` assets[*].used_in filtered to this figure (captures
         multi-asset stages that a single stage key in figure_bindings may miss)
      3. `--assets-mapping` stage_mapping[name]
      4. raw assets_map per-figure mapping for this figure
      5. raw assets_map stage -> asset pairs whose stage applies to this figure
      6. inherited stage -> asset rules from a prior mapping (incremental figure)
      7. figure asset_refs fallback

    Returns (result, required_assets, spare_assets, mapping_required,
             unresolved_mapping, assets_source).
    """
    fig_name_set = {fi["figure"] for fi in fig_infos}
    mapping_assets = mapping.get("assets") if isinstance(mapping, dict) else None
    lookup = _mapping_asset_lookup(mapping_assets)
    raw_fig_bindings = mapping.get("figure_bindings") if isinstance(mapping, dict) else None
    is_v3_bindings = isinstance(raw_fig_bindings, dict)
    if not is_v3_bindings and isinstance(mapping, dict):
        raw_fig_bindings = mapping.get("resolved_bindings") if isinstance(mapping.get("resolved_bindings"), dict) else None
    fig_bindings = raw_fig_bindings if isinstance(raw_fig_bindings, dict) else {}
    stage_mapping = mapping.get("stage_mapping") if isinstance(mapping, dict) else None
    if not isinstance(stage_mapping, dict):
        stage_mapping = {}
    raw_assets_map = inspection.get("assets_map")
    raw_pairs, raw_figure_pairs = _extract_raw_assets_map_scoped(raw_assets_map)
    raw_per_figure: Dict[str, List[Tuple[str, str]]] = {f: pairs for f, pairs in raw_figure_pairs.items() if f in fig_name_set}
    asset_figure_names = [str(a.get("name")) for a in asset_figures if isinstance(a, dict) and a.get("name")]
    asset_fig_index: Dict[str, Dict[str, Any]] = {}
    for a in asset_figures:
        if isinstance(a, dict) and isinstance(a.get("name"), str):
            asset_fig_index[a["name"]] = a
            asset_fig_index.setdefault(Path(a["name"]).stem, a)

    # Used-in pairs from mapping.assets[*].used_in (all figures; filtered later).
    used_in_pairs: List[Tuple[str, str, str, int]] = []
    if isinstance(mapping_assets, dict):
        for name, info in mapping_assets.items():
            if not isinstance(info, dict):
                continue
            a = info.get("file") or info.get("asset") or name
            for use in info.get("used_in") or []:
                if isinstance(use, dict) and isinstance(use.get("figure"), str) and isinstance(use.get("stage"), str):
                    used_in_pairs.append((use["figure"], use["stage"], str(a), int(_to_int(use.get("count", use.get("occurrences", 1))) or 1)))

    known_by_fig: Dict[str, set] = {}
    ordered_ids_by_fig: Dict[str, List[str]] = {}
    all_known: set = set()
    for fi in fig_infos:
        ordered_ids = _dedupe_strings(list(fi.get("stage_ids") or []) + list(fi.get("ids") or []))
        ordered_ids_by_fig[fi["figure"]] = ordered_ids
        known = set(ordered_ids)
        known |= set(fi.get("ids") or []) | set(fi.get("stage_ids") or [])
        known_by_fig[fi["figure"]] = known
        all_known |= known

    def build_binding(stage: str, asset: Any, symbol_id: Any, occurrences: Any, source: str, fallback_info: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        base, info = _canonical_asset(asset, lookup, asset_figure_names)
        if not base:
            return None
        if fallback_info and not info:
            info = fallback_info
        occ = _to_int(occurrences)
        if occ is None or occ < 1:
            occ = 1
        sym = _safe_str(symbol_id) or _safe_str(info.get("symbol_id")) or synthetic_asset_symbol_id(base)
        kind = _safe_str(info.get("kind"))
        if not kind:
            if _is_raster_path(base):
                kind = "raster"
            elif base in asset_fig_index or Path(base).stem in asset_fig_index:
                kind = "svg"
            else:
                kind = "unknown"
        viewbox = info.get("viewBox") if isinstance(info.get("viewBox"), list) else None
        if viewbox is None:
            af = asset_fig_index.get(base) or asset_fig_index.get(Path(base).stem)
            if af and isinstance(af.get("viewBox"), list):
                viewbox = af["viewBox"]
        return {
            "stage": str(stage),
            "asset": base,
            "symbol_id": sym,
            "occurrences": occ,
            "kind": kind,
            "viewbox": viewbox,
            "source": source,
        }

    def fb_entries(name: str) -> List[Tuple[str, Any, Any, Any]]:
        """(stage, asset, symbol_id, occurrences) from figure_bindings[name]."""
        fb = fig_bindings.get(name) if isinstance(fig_bindings, dict) else None
        if not isinstance(fb, dict):
            return []
        entries: List[Tuple[str, Any, Any, Any]] = []
        for stage, info in fb.items():
            if isinstance(info, dict):
                raw_asset = info.get("asset") or info.get("file") or info.get("name")
                sym = info.get("symbol_id")
                occ = info.get("occurrences", info.get("count", 1))
            elif isinstance(info, str):
                raw_asset, sym, occ = info, None, 1
            else:
                continue
            entries.append((str(stage), raw_asset, sym, occ))
        known = known_by_fig.get(name) or set()
        if not is_v3_bindings and known:
            # Legacy v2 `resolved_bindings` may list stages a figure does not have;
            # keep only stages present in the figure (or all if none match).
            filtered = [e for e in entries if e[0] in known]
            if filtered:
                entries = filtered
        return entries

    # Mapping-listed bindings for the CURRENT figures (must be included in prompts).
    mapping_required: List[Dict[str, str]] = []

    def add_mapping_required(figure: str, stage: str, asset: Any) -> None:
        base, _info = _canonical_asset(asset, lookup, asset_figure_names)
        if not base and isinstance(asset, str):
            base = Path(asset.replace("\\", "/")).name
        if not figure or not stage or not base:
            return
        for item in mapping_required:
            if item["figure"] == figure and item["stage"] == stage and item["asset"] == base:
                return
        mapping_required.append({"figure": figure, "stage": stage, "asset": base})

    for fi in fig_infos:
        name = fi["figure"]
        for stage, raw_asset, _sym, _occ in fb_entries(name):
            add_mapping_required(name, stage, raw_asset)
        if isinstance(stage_mapping.get(name), dict):
            for stage, raw_asset in stage_mapping[name].items():
                add_mapping_required(name, stage, raw_asset)
        for u_fig, u_stage, u_asset, _u_count in used_in_pairs:
            if u_fig == name:
                add_mapping_required(name, u_stage, u_asset)

    # Global stage -> asset inheritance from mapping (for incremental figures whose
    # own bindings are absent from an older mapping); only stages present in the
    # current figure are inherited.
    inherited_stage_assets: Dict[str, str] = {}
    for _fname, binds in stage_mapping.items():
        if isinstance(binds, dict):
            for stage, val in binds.items():
                if isinstance(val, str) and stage not in inherited_stage_assets:
                    inherited_stage_assets[str(stage)] = val
    for _fname, binds in fig_bindings.items():
        if not isinstance(binds, dict):
            continue
        for stage, info in binds.items():
            if stage in inherited_stage_assets:
                continue
            raw_asset = None
            if isinstance(info, dict):
                raw_asset = info.get("asset") or info.get("file") or info.get("name")
            elif isinstance(info, str):
                raw_asset = info
            if isinstance(raw_asset, str) and raw_asset:
                inherited_stage_assets[str(stage)] = raw_asset
    for _u_fig, u_stage, u_asset, _u_count in used_in_pairs:
        if u_stage not in inherited_stage_assets:
            inherited_stage_assets[str(u_stage)] = u_asset

    result: Dict[str, List[Dict[str, Any]]] = {fi["figure"]: [] for fi in fig_infos}
    sources_used: List[str] = []

    def add_binding(bindings: List[Dict[str, Any]], binding: Optional[Dict[str, Any]]) -> None:
        if not binding:
            return
        for existing in bindings:
            if existing["stage"] == binding["stage"] and existing["asset"] == binding["asset"]:
                existing["occurrences"] = max(int(existing.get("occurrences") or 1), int(binding.get("occurrences") or 1))
                if not existing.get("symbol_id") and binding.get("symbol_id"):
                    existing["symbol_id"] = binding["symbol_id"]
                return
        bindings.append(binding)

    for fi in fig_infos:
        name = fi["figure"]
        known = known_by_fig[name]
        bindings: List[Dict[str, Any]] = []
        src_used = ""

        # 1. --assets-mapping figure_bindings (authoritative when present)
        for stage, raw_asset, sym, occ in fb_entries(name):
            if is_v3_bindings and known and stage not in known:
                warnings.append(
                    "%s: assets_mapping.figure_bindings stage '%s' is not among the figure's stage ids; kept because the mapping is authoritative for prompted figures."
                    % (name, stage)
                )
            before = len(bindings)
            add_binding(bindings, build_binding(stage, raw_asset, sym, occ, "assets_mapping.figure_bindings"))
            if len(bindings) > before and not src_used:
                src_used = "assets_mapping.figure_bindings"

        # 2. --assets-mapping assets[*].used_in for this figure (also captures
        #    multi-asset stages that a single stage key in figure_bindings may miss)
        for u_fig, u_stage, u_asset, u_count in used_in_pairs:
            if u_fig != name:
                continue
            before = len(bindings)
            add_binding(bindings, build_binding(u_stage, u_asset, None, u_count, "assets_mapping.assets.used_in"))
            if len(bindings) > before and not src_used:
                src_used = "assets_mapping.assets.used_in"

        # 3. --assets-mapping stage_mapping[name]
        if isinstance(stage_mapping.get(name), dict):
            for stage, raw_asset in stage_mapping[name].items():
                before = len(bindings)
                add_binding(bindings, build_binding(str(stage), raw_asset, None, 1, "assets_mapping.stage_mapping"))
                if len(bindings) > before and not src_used:
                    src_used = "assets_mapping.stage_mapping"

        # 4. raw assets_map per-figure mapping for this figure
        if not bindings and name in raw_per_figure:
            for stage, raw_asset in raw_per_figure[name]:
                add_binding(bindings, build_binding(stage, raw_asset, None, 1, "inspection.assets_map"))
            if bindings:
                src_used = "inspection.assets_map"

        # 5. raw assets_map stage -> asset pairs applicable to this figure's stages
        if not bindings and raw_pairs:
            if known:
                for stage, raw_asset in raw_pairs:
                    if stage in known:
                        add_binding(bindings, build_binding(stage, raw_asset, None, 1, "inspection.assets_map"))
            else:
                for stage, raw_asset in raw_pairs:
                    add_binding(bindings, build_binding(stage, raw_asset, None, 1, "inspection.assets_map"))
                if bindings:
                    warnings.append(
                        "%s: no stage ids available from inspection; inferred all assets_map bindings (%s)."
                        % (name, ", ".join("%s->%s" % (b["stage"], b["asset"]) for b in bindings))
                    )
            if bindings:
                src_used = "inspection.assets_map"

        # 6. inherited stage -> asset rules from a prior mapping (incremental figure)
        if not bindings and inherited_stage_assets and known:
            for stage in [s for s in ordered_ids_by_fig.get(name, []) if s in inherited_stage_assets]:
                add_binding(bindings, build_binding(stage, inherited_stage_assets[stage], None, 1, "assets_mapping.inherited_stage_mapping"))
            if bindings:
                src_used = "assets_mapping.inherited_stage_mapping"

        # 7. figure asset_refs fallback
        if not bindings:
            refs = fi.get("asset_refs") or []
            ref_list = []
            for ref in refs:
                if isinstance(ref, dict):
                    ref_list.append(ref.get("asset") or ref.get("file") or ref.get("path"))
                elif isinstance(ref, str):
                    ref_list.append(ref)
            for ref in ref_list:
                base, _info = _canonical_asset(ref, lookup, asset_figure_names)
                if not base:
                    continue
                stage = "unspecified_stage"
                matches = [s for s in fi.get("stage_ids") or [] if Path(base).stem.split("_")[-1] and Path(base).stem.split("_")[-1] in s.lower()]
                if len(matches) == 1:
                    stage = matches[0]
                add_binding(bindings, build_binding(stage, base, None, 1, "figure.asset_refs"))
            if bindings:
                src_used = "figure.asset_refs"
                warnings.append("%s: stage bindings inferred from figure.asset_refs (%s)." % (name, ", ".join("%s->%s" % (b["stage"], b["asset"]) for b in bindings)))

        result[name] = bindings
        if src_used and src_used not in sources_used:
            sources_used.append(src_used)

    # Mapping-listed bindings for prompted figures must be included; enforce and
    # report anything that could not be materialised.
    unresolved_mapping: List[Dict[str, str]] = []
    enforced_required: List[Dict[str, str]] = []
    for item in mapping_required:
        fname, stage, asset = item["figure"], item["stage"], item["asset"]
        present = any(b["stage"] == stage and b["asset"] == asset for b in result.get(fname, []))
        if not present:
            enforced = build_binding(stage, asset, None, 1, "assets_mapping.enforced")
            if enforced:
                add_binding(result.setdefault(fname, []), enforced)
                if "assets_mapping.enforced" not in sources_used:
                    sources_used.append("assets_mapping.enforced")
                warnings.append(
                    "%s: mapping-listed asset '%s' at stage '%s' was not resolved from inspection stage ids; included from the assets mapping."
                    % (fname, asset, stage)
                )
                present = True
        if present:
            enforced_required.append(item)
        else:
            unresolved_mapping.append({"figure": fname, "stage": stage, "asset": asset})
    mapping_required = enforced_required

    # Required assets = assets bound to the prompted figures (+ assets_map entries
    # that apply to the current figures when no mapping is supplied).
    required_assets: List[str] = []
    for fi in fig_infos:
        for b in result[fi["figure"]]:
            if b["asset"] not in required_assets:
                required_assets.append(b["asset"])
    for item in mapping_required:
        if item["asset"] not in required_assets:
            required_assets.append(item["asset"])
    has_mapping = bool(isinstance(mapping, dict) and mapping)
    if not has_mapping:
        applicable_raw: List[str] = []
        for _fname, binds in raw_per_figure.items():
            for _stage, raw_asset in binds:
                base, _info = _canonical_asset(raw_asset, lookup, asset_figure_names)
                if base:
                    applicable_raw.append(base)
        if raw_pairs:
            if all_known:
                for stage, raw_asset in raw_pairs:
                    if stage in all_known:
                        base, _info = _canonical_asset(raw_asset, lookup, asset_figure_names)
                        if base:
                            applicable_raw.append(base)
            else:
                for _stage, raw_asset in raw_pairs:
                    base, _info = _canonical_asset(raw_asset, lookup, asset_figure_names)
                    if base:
                        applicable_raw.append(base)
        for a in _dedupe_strings(applicable_raw):
            if a not in required_assets:
                required_assets.append(a)

    # Spare assets: present in the input dir / mapping / assets_map but NOT bound
    # to any prompted figure (e.g. an asset used by a prior turn). Informational
    # only; they must never fail the gate.
    seen_assets: List[str] = []

    def add_seen(raw_asset: Any) -> None:
        if isinstance(raw_asset, dict):
            raw_asset = raw_asset.get("file") or raw_asset.get("asset") or raw_asset.get("name")
        if not isinstance(raw_asset, str) or not raw_asset.strip():
            return
        base, _info = _canonical_asset(raw_asset, lookup, asset_figure_names)
        nm = base or Path(raw_asset.replace("\\", "/")).name
        if nm and nm not in seen_assets:
            seen_assets.append(nm)

    for a in asset_figures:
        if isinstance(a, dict):
            add_seen(a.get("name"))
    for a in inspection.get("referenced_assets") or []:
        add_seen(a)
    for a in inspection.get("asset_files") or []:
        add_seen(a)
    for _stage, raw_asset in raw_pairs:
        add_seen(raw_asset)
    for raw_asset in _collect_asset_names_from_map(raw_assets_map):
        add_seen(raw_asset)
    if isinstance(mapping_assets, dict):
        for aname, info in mapping_assets.items():
            if isinstance(info, dict):
                add_seen(info.get("file") or info.get("asset") or aname)
    for r in inspection.get("raster_inputs") or []:
        if isinstance(r, dict) and r.get("kind") == "asset":
            add_seen(r.get("path"))
    for fi in fig_infos:
        for ref in fi.get("asset_refs") or []:
            add_seen(ref)
    spare_assets = [a for a in seen_assets if a not in required_assets]

    assets_source = "+".join(sources_used) if sources_used else ("inspection.assets_map" if raw_pairs else "none")
    return result, required_assets, spare_assets, mapping_required, unresolved_mapping, assets_source


# ---------------------------------------------------------------------------
# Contract / task analysis + branch decision
# ---------------------------------------------------------------------------

GEN_KEY_RE = re.compile(r"(generated|restyled|imagegen|image_gen|image-generation|gen_images|generated_images|prompt_bundle|image_prompts|restyle|image_generation)", re.I)
GEN_REQUIRED_FIELD_NAMES = {
    "generated_images", "generated_figures", "generated_image_paths", "restyled_images",
    "restyled_figures", "imagegen_outputs", "image_generation_required",
    "require_image_generation", "generated_files",
}
GEN_REQUIRED_KEYS = {"require_image_generation", "image_generation_required"}
GEN_PATH_RE = re.compile(r"(^|/)(gen|generated|restyled|imagegen|image_gen)/|(generated|restyled|imagegen|image_gen)[^/]*\.(png|jpg|jpeg|webp)$", re.I)

TASK_GEN_RE = re.compile(
    r"必须(?:调用|使用|通过)?\s*(?:生图|图像生成|图片生成|图像)?\s*模型"
    r"|需要(?:调用|使用|通过)?\s*(?:生图|图像生成|图片生成)\s*模型"
    r"|务必(?:调用|使用|通过)?\s*(?:生图|图像生成)\s*模型"
    r"|生图模型\s*(?:重绘|重新生成|重新绘制|还原)"
    r"|必须\s*(?:使用|调用)\s*生图"
    r"|风格迁移"
    r"|image[- ]to[- ]image"
    r"|text[- ]to[- ]image"
    r"|image generation (?:is )?required"
    r"|must (?:call|use|invoke|run) (?:the )?image(?:[ -]generation)? (?:model|tool|api)"
    r"|must (?:re)?generate (?:the )?(?:figures?|images?) (?:with|using|via) (?:the )?image"
    r"|restyle (?:the )?(?:figures?|images?) with (?:the )?image model",
    re.I,
)


def analyze_contract(inspection: Dict[str, Any]) -> Dict[str, Any]:
    contract = inspection.get("output_contract")
    case_data = inspection.get("case_data")
    normalized = inspection.get("normalized_contract")
    blobs = [x for x in (contract, case_data, normalized) if isinstance(x, (dict, list))]
    required = False
    mentions = False
    keys: List[str] = []
    gen_paths: List[str] = []

    def walk(obj: Any, parent_key: str = "") -> None:
        nonlocal required, mentions
        if isinstance(obj, dict):
            for k, v in obj.items():
                kl = str(k).lower()
                if GEN_KEY_RE.search(kl):
                    mentions = True
                    if kl not in keys:
                        keys.append(kl)
                    if kl in GEN_REQUIRED_FIELD_NAMES and v not in (None, False, "", [], {}):
                        required = True
                    if kl in GEN_REQUIRED_KEYS and v not in (None, False, "", []):
                        required = True
                    if kl == "image_generation":
                        if v is True:
                            required = True
                        elif isinstance(v, dict) and (v.get("required") is True or v.get("generate") is True):
                            required = True
                if isinstance(v, str):
                    if GEN_PATH_RE.search(v):
                        if kl in ("path", "file", "output", "target", "files", "required_files", "generated", "restyled"):
                            required = True
                            if v not in gen_paths:
                                gen_paths.append(v)
                        mentions = True
                    if ("generated_images" in kl or "restyled" in kl or "image_gen" in kl or "imagegen" in kl) and v.strip():
                        required = True
                walk(v, kl)
        elif isinstance(obj, list):
            for item in obj:
                if isinstance(item, str) and GEN_KEY_RE.search(item):
                    mentions = True
                    if item.lower() in GEN_REQUIRED_FIELD_NAMES:
                        required = True
                    if item not in keys:
                        keys.append(item.lower())
                walk(item, parent_key)

    for blob in blobs:
        walk(blob)

    # normalized_contract.files roles/kinds
    if isinstance(normalized, dict):
        files = normalized.get("files")
        if isinstance(files, list):
            for item in files:
                path = ""
                role = ""
                if isinstance(item, dict):
                    path = _safe_str(item.get("path"))
                    role = _safe_str(item.get("role")).lower()
                elif isinstance(item, str):
                    path = item.strip()
                if not path:
                    continue
                if role in ("generated_image", "imagegen", "restyled_image", "generated_figure"):
                    required = True
                    mentions = True
                    if path not in gen_paths:
                        gen_paths.append(path)
                elif GEN_PATH_RE.search(path):
                    required = True
                    mentions = True
                    if path not in gen_paths:
                        gen_paths.append(path)
    return {
        "mentions_image_generation": bool(mentions),
        "requires_generated_images": bool(required),
        "matched_keys": keys,
        "generated_paths": gen_paths,
    }


def analyze_task_md(task_text: str) -> Dict[str, Any]:
    text = task_text or ""
    return {
        "present": bool(text.strip()),
        "languages": detect_languages([text]) if text.strip() else [],
        "requires_image_generation": bool(TASK_GEN_RE.search(text)) if text.strip() else False,
    }


def decide_branch(
    raster_inputs: Sequence[Dict[str, str]],
    contract_info: Dict[str, Any],
    task_info: Dict[str, Any],
    profile: Any,
    inspection: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Decide deterministic_svg_png / hybrid_imagegen / imagegen and explain why.

    Signals considered, strongest wins (deterministic < hybrid < imagegen):
      * raster figure inputs / contract-required generated images / explicit task
        requirement -> imagegen
      * raster reference or raster asset inputs / contract image-generation or
        prompt_bundle references -> hybrid_imagegen
      * case profile or inspection `recommended_branch` / `task_requirements` ->
        merged in when stronger than the local signals (never downgraded).
    """
    raster_figure_inputs = [r for r in raster_inputs if r.get("kind") == "figure"]
    raster_reference_inputs = [r for r in raster_inputs if r.get("kind") == "reference"]
    raster_asset_inputs = [r for r in raster_inputs if r.get("kind") == "asset"]
    has_raster = bool(raster_inputs)
    contract_requires = bool(contract_info.get("requires_generated_images"))
    contract_mentions = bool(contract_info.get("mentions_image_generation"))
    task_requires = bool(task_info.get("requires_image_generation"))
    insp = inspection if isinstance(inspection, dict) else {}

    signals = {
        "raster_inputs_present": has_raster,
        "raster_figure_inputs": [r["path"] for r in raster_figure_inputs],
        "raster_reference_inputs": [r["path"] for r in raster_reference_inputs],
        "raster_asset_inputs": [r["path"] for r in raster_asset_inputs],
        "contract_requires_generated_images": contract_requires,
        "contract_mentions_image_generation": contract_mentions,
        "contract_matched_keys": list(contract_info.get("matched_keys") or []),
        "task_requires_image_generation": task_requires,
        "profile_recommended_branch": None,
        "inspection_recommended_branch": None,
        "external_branch_candidates": [],
    }

    if not has_raster and not contract_requires and not contract_mentions and not task_requires:
        computed = "deterministic_svg_png"
        rationale = (
            "No raster reference/figure inputs, no contract field or generated-image path asking for "
            "image generation, and no explicit image-generation requirement in task.md: deterministic "
            "SVG -> PNG unification is sufficient; prompts are compiled for optional use."
        )
    elif raster_figure_inputs or contract_requires or task_requires:
        computed = "imagegen"
        reasons = []
        if raster_figure_inputs:
            reasons.append("raster figure input(s) cannot be restyled deterministically (%s)" % ", ".join(r["path"] for r in raster_figure_inputs))
        if contract_requires:
            reasons.append("output contract requires generated/restyled images")
        if task_requires:
            reasons.append("task.md explicitly requires image generation")
        rationale = "; ".join(reasons) + ". Use the image-generation branch as primary for those figures, while keeping deterministic SVG/PNG artifacts for all vector figures."
    else:
        computed = "hybrid_imagegen"
        reasons = []
        if raster_reference_inputs:
            reasons.append("raster style/reference input(s) present (%s)" % ", ".join(r["path"] for r in raster_reference_inputs))
        if raster_asset_inputs:
            reasons.append("raster asset input(s) present (%s)" % ", ".join(r["path"] for r in raster_asset_inputs))
        if contract_mentions:
            reasons.append("contract references image-generation/prompt artifacts")
        rationale = "; ".join(reasons) + ". Deterministic SVG -> PNG remains authoritative for editable figures; image generation is recommended for style-matched restyle/preview conditioned on the originals."

    # External branch hints from the case profile / inspection report.
    rank = {"deterministic_svg_png": 0, "hybrid_imagegen": 1, "imagegen": 2}
    external: List[tuple] = []  # (source, branch)
    if isinstance(profile, dict):
        env = profile.get("environment") if isinstance(profile.get("environment"), dict) else {}
        ig = env.get("image_generation") if isinstance(env.get("image_generation"), dict) else {}
        pb = _safe_str(profile.get("recommended_branch")) or _safe_str(env.get("recommended_branch")) or _safe_str(ig.get("recommended_branch"))
        if pb in rank:
            external.append(("profile.recommended_branch", pb))
        tr = env.get("task_requirements") if isinstance(env.get("task_requirements"), dict) else {}
        if tr.get("wants_image_generation") is True:
            external.append(("profile.environment.task_requirements.wants_image_generation", "hybrid_imagegen"))
    insp_branch = _safe_str(insp.get("recommended_branch"))
    if insp_branch in rank:
        external.append(("inspection.recommended_branch", insp_branch))
        signals["inspection_recommended_branch"] = insp_branch
    insp_tr = insp.get("task_requirements") if isinstance(insp.get("task_requirements"), dict) else {}
    if insp_tr.get("wants_image_generation") is True:
        external.append(("inspection.task_requirements.wants_image_generation", "hybrid_imagegen"))
    case_profile = insp.get("case_profile") if isinstance(insp.get("case_profile"), dict) else None
    if isinstance(case_profile, dict):
        cb = _safe_str(case_profile.get("recommended_branch"))
        if cb in rank and not any(s == "profile.recommended_branch" for s, _ in external):
            external.append(("inspection.case_profile.recommended_branch", cb))

    branch_source = "signals"
    for source_name, ext_branch in external:
        signals["external_branch_candidates"].append({"source": source_name, "branch": ext_branch})
        if source_name == "profile.recommended_branch":
            signals["profile_recommended_branch"] = ext_branch
        if rank[ext_branch] > rank[computed]:
            computed = ext_branch
            rationale = "%s recommends '%s' (stronger than local signals). %s" % (source_name, ext_branch, rationale)
            branch_source = "signals+external"
        elif branch_source == "signals" and rank[ext_branch] == rank[computed]:
            branch_source = "signals+external(agree)"
    return {
        "recommended": computed != "deterministic_svg_png",
        "recommended_branch": computed,
        "branch_rationale": rationale,
        "branch_source": branch_source,
        "signals": signals,
    }


def _normalize_resources(raw: Any) -> List[Dict[str, Any]]:
    """Normalize case_profile image resources to a list of redacted records."""
    resources: List[Dict[str, Any]] = []
    if raw is None:
        return resources
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                rec = {str(k): _redact_value(v) for k, v in item.items()}
                resources.append(rec)
            elif isinstance(item, str) and item.strip():
                resources.append({"name": item.strip(), "type": "unknown", "kind": "image_generation", "source": "resources.yaml"})
    elif isinstance(raw, dict):
        # Either a single resource record or a mapping category -> list.
        if any(k in raw for k in ("name", "type", "kind", "source")):
            resources.append({str(k): _redact_value(v) for k, v in raw.items()})
        else:
            for category, value in raw.items():
                items = value if isinstance(value, list) else [value]
                for item in items:
                    if isinstance(item, dict):
                        rec = {"kind": str(category)}
                        rec.update({str(k): _redact_value(v) for k, v in item.items()})
                        resources.append(rec)
                    elif isinstance(item, str) and item.strip():
                        resources.append({"name": item.strip(), "type": "unknown", "kind": str(category), "source": "resources.yaml"})
    return resources


def build_image_generation(
    inspection: Dict[str, Any],
    profile: Any,
    raster_inputs: Sequence[Dict[str, str]],
    branch: Dict[str, Any],
    fig_infos: Sequence[Dict[str, Any]],
    warnings: List[str],
    required_assets: Optional[Sequence[str]] = None,
    spare_assets: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    required_assets = list(required_assets or [])
    spare_assets = list(spare_assets or [])
    profile_source = "none"
    profile_data: Any = None
    if isinstance(profile, dict):
        profile_source = "profile"
        profile_data = profile
    elif isinstance(inspection.get("case_profile"), dict):
        profile_source = "inspection.case_profile"
        profile_data = inspection.get("case_profile")

    resources: List[Dict[str, Any]] = []
    probe: Dict[str, Any] = {}
    availability: Optional[bool] = None
    if isinstance(profile_data, dict):
        env = profile_data.get("environment") if isinstance(profile_data.get("environment"), dict) else profile_data
        ig = env.get("image_generation") if isinstance(env.get("image_generation"), dict) else {}
        resources = _normalize_resources(ig.get("resources"))
        if "available" in ig and isinstance(ig.get("available"), bool):
            availability = bool(ig["available"])
        elif resources:
            availability = True
        for key in ("resources_yaml_paths", "env_var_names", "cli_tools", "python_modules"):
            value = env.get(key)
            if isinstance(value, list):
                probe[key] = [_redact_value(v) for v in value if isinstance(v, (str, int, float))]
        if isinstance(env.get("resources_summary"), dict):
            probe["resources_summary"] = _redact_value(env["resources_summary"])
        renderers = env.get("renderers")
        if isinstance(renderers, dict):
            probe["renderers"] = {str(k): bool(v) for k, v in renderers.items()}
    elif profile is not None:
        warnings.append("--profile was provided but unreadable or empty; image-generation resources unknown.")
    if availability is None and resources:
        availability = True

    resources_yaml_paths = probe.get("resources_yaml_paths") or []
    candidate_paths = list(resources_yaml_paths)
    for p in (
        "/input/environment/resources.yaml",
        "/app/environment/resources.yaml",
        "/environment/resources.yaml",
        "/input/resources.yaml",
        "/app/work/resources.yaml",
    ):
        if p not in candidate_paths:
            candidate_paths.append(p)

    if resources:
        res_summary = "; ".join(
            "%s (type=%s, kind=%s, source=%s)" % (
                r.get("name", "?"), r.get("type", "?"), r.get("kind", "?"), r.get("source", "?")
            )
            for r in resources
        )
        resource_note = "Case profile lists image-generation resource(s): %s. Use the runtime-exposed tool/model name found there; do not assume a fixed vendor." % res_summary
    elif availability is False:
        resource_note = (
            "Case profile reports environment.image_generation.available=false (no image-generation "
            "tool/model detected). Re-probe environment/resources.yaml at runtime; if nothing is exposed, "
            "treat the deterministic SVG -> PNG path as the final delivery and never fabricate generated images."
        )
    else:
        resource_note = (
            "No image-generation resources were recorded in a case profile; probe environment/resources.yaml "
            "at runtime to discover the image tool/model."
        )

    spare_note = ""
    if spare_assets:
        spare_note = (
            " Spare assets present in the input dir but NOT bound to any prompted figure (e.g. assets used by "
            "prior turns; informational only — do not place them and do not fail the gate on them): %s."
            % ", ".join(spare_assets)
        )
    how_to_invoke = (
        "1) Probe environment/resources.yaml at these candidate paths: %s. Look for image-generation "
        "tool/model entries (MCP servers/tools, CLI commands, Python SDK modules, HTTP endpoints, model ids). "
        "Record only names/model ids; never write credentials, tokens, or API keys into any output file. "
        "2) %s "
        "3) Call whatever tool the runtime actually exposes — an MCP image tool (use the real tool name from "
        "resources.yaml), a CLI command, a Python SDK, or an HTTP endpoint; do not assume a fixed vendor. "
        "4) Save each generated figure to /app/work/gen/<figure_stem>.png (e.g. /app/work/gen/series_a.png; "
        "see per_figure_output). For restyles, always condition on the original input image (image-to-image); "
        "never restyle from text alone. Max 2-3 attempts per figure, always restarting from the original input "
        "image, never re-encoding degraded candidates. 5) If no image-generation tool/model is available at "
        "runtime, explicitly proceed with the deterministic SVG -> PNG artifacts from unify_series.py "
        "(and QA/validate them) and state the limitation in result.json; never fabricate generated images "
        "and never claim an image model was called.%s"
        % (", ".join(candidate_paths), resource_note, spare_note)
    )

    per_figure_output = {fi["figure"]: fi["output_path"] for fi in fig_infos}
    return {
        "recommended": bool(branch["recommended"]),
        "recommended_branch": branch["recommended_branch"],
        "branch_rationale": branch["branch_rationale"],
        "branch_source": branch["branch_source"],
        "signals": branch["signals"],
        "available_resources": resources,
        "resource_source": profile_source,
        "resource_probe": probe,
        "image_tool_available": availability,
        "raster_inputs": [dict(r) for r in raster_inputs],
        "available_assets": required_assets,
        "available_unused_assets": spare_assets,
        "per_figure_output": per_figure_output,
        "output_naming": "/app/work/gen/<figure_stem>.png (e.g. /app/work/gen/series_a.png)",
        "max_attempts": MAX_ATTEMPTS,
        "restyle_conditioning": "Always condition image-to-image restyles on the original input figure (or its deterministic render); never restyle from text alone and never feed a degraded candidate back as the next input.",
        "how_to_invoke": how_to_invoke,
    }


# ---------------------------------------------------------------------------
# Figure info assembly
# ---------------------------------------------------------------------------


def collect_figure_infos(
    inspection: Dict[str, Any],
    terms: Sequence[Dict[str, str]],
    contract_output_map: Dict[str, str],
    warnings: List[str],
) -> List[Dict[str, Any]]:
    raw_series = inspection.get("series_figures")
    if not isinstance(raw_series, list):
        raw_series = []
    raw_raster_inputs = normalize_raster_inputs(inspection, [])
    raster_figure_paths = [r["path"] for r in raw_raster_inputs if r.get("kind") == "figure"]

    entries: List[Tuple[Dict[str, Any], str]] = []
    seen_paths = set()
    seen_names = set()
    for fig in raw_series:
        if not isinstance(fig, dict):
            continue
        path = _safe_str(fig.get("path"))
        name = _safe_str(fig.get("name")) or (Path(path.replace("\\", "/")).name if path else "")
        if not name:
            name = "figure_%d.svg" % (len(entries) + 1)
        kind = "raster" if (_is_raster_path(path) or _is_raster_path(name)) else "svg"
        if path:
            seen_paths.add(path)
        seen_names.add(name)
        entries.append(({**fig, "name": name, "path": path}, kind))

    # Append raster figure inputs not already represented as SVG figures.
    for rpath in raster_figure_paths:
        name = Path(rpath.replace("\\", "/")).name
        if rpath in seen_paths or name in seen_names:
            continue
        seen_paths.add(rpath)
        seen_names.add(name)
        entries.append(({
            "name": name,
            "path": rpath,
            "texts": [],
            "text_details": [],
            "stage_ids": [],
            "ids": [],
            "markers": [],
            "asset_refs": [],
            "raster_refs": [],
            "orientation": None,
            "viewBox": None,
            "stage_or_node_count": None,
        }, "raster"))

    fig_infos: List[Dict[str, Any]] = []
    for fig, kind in entries:
        name = fig["name"]
        path = fig["path"]
        stem = Path(name).stem or re.sub(r"[^A-Za-z0-9_]+", "_", name)
        texts = figure_texts(fig)
        term_mappings: List[Dict[str, Any]] = []
        texts_to_render: List[str] = []
        used_term_keys = set()
        for text in texts:
            rendered, applied = apply_terms(text, terms)
            texts_to_render.append(rendered)
            for pair in applied:
                key = (pair["source"], pair["target"])
                if key in used_term_keys:
                    for mapping in term_mappings:
                        if (mapping["source"], mapping["target"]) == key and text not in mapping["applies_to"]:
                            mapping["applies_to"].append(text)
                    continue
                used_term_keys.add(key)
                term_mappings.append({
                    "source": pair["source"],
                    "target": pair["target"],
                    "applies_to": [text],
                })
        geometry = figure_geometry(fig, kind)
        node_count = figure_node_count(fig) if kind == "svg" else figure_node_count(fig)
        stage_ids = figure_stage_ids(fig)
        markers = [str(m) for m in (fig.get("markers") or []) if isinstance(m, (str, int, float))]
        ids = [str(i) for i in (fig.get("ids") or []) if isinstance(i, (str, int, float))]
        raster_refs = []
        for ref in fig.get("raster_refs") or []:
            if isinstance(ref, dict):
                p = ref.get("path") or ref.get("file")
                if isinstance(p, str) and p:
                    raster_refs.append(p)
            elif isinstance(ref, str) and ref:
                raster_refs.append(ref)
        raster_refs = _dedupe_strings(raster_refs)
        asset_refs = []
        for ref in fig.get("asset_refs") or []:
            if isinstance(ref, dict):
                p = ref.get("asset") or ref.get("file") or ref.get("path")
                if isinstance(p, str) and p:
                    asset_refs.append(p)
            elif isinstance(ref, str) and ref:
                asset_refs.append(ref)
        output_path = GEN_DIR + "/" + stem + ".png"
        contract_path = contract_output_map.get(name) or contract_output_map.get(stem) or None
        fig_infos.append({
            "figure": name,
            "stem": stem,
            "path": path,
            "figure_kind": kind,
            "texts": texts,
            "texts_to_render": texts_to_render,
            "term_mappings": term_mappings,
            "text_ids": figure_text_ids(fig),
            "text_meta": figure_text_meta(fig),
            "geometry": geometry,
            "node_count": node_count,
            "stage_ids": stage_ids,
            "ids": ids,
            "markers": markers,
            "asset_refs": asset_refs,
            "raster_refs": raster_refs,
            "titles": _safe_str(fig.get("title")),
            "output_path": output_path,
            "contract_path": contract_path,
            "source_figure": fig,
        })
    if not fig_infos:
        warnings.append("inspection report contains no series figures and no raster figure inputs.")
    return fig_infos


def build_contract_output_map(inspection: Dict[str, Any]) -> Dict[str, str]:
    """Map figure name/stem -> contract output path (for reference in prompts)."""
    out: Dict[str, str] = {}
    normalized = inspection.get("normalized_contract")
    contract = inspection.get("output_contract")
    files: List[Any] = []
    if isinstance(normalized, dict) and isinstance(normalized.get("files"), list):
        files.extend(normalized["files"])
    if isinstance(contract, dict):
        for key in ("files", "outputs", "expected_outputs", "required_files"):
            if isinstance(contract.get(key), list):
                files.extend(contract[key])
    for item in files:
        if isinstance(item, dict):
            path = _safe_str(item.get("path"))
            role = _safe_str(item.get("role")).lower()
            kind = _safe_str(item.get("kind")).lower()
            if not path:
                continue
            if role not in ("", "figure", "preview") and kind not in ("svg", "png", ""):
                continue
            if re.search(r"(^|/)(gen|generated|restyled|imagegen|image_gen)/", path.replace(chr(92), "/").lower()):
                continue
            if "/gen/" in path.replace("\\", "/"):
                continue
            base = Path(path.replace("\\", "/")).name
            if not base:
                continue
            out.setdefault(base, path)
            out.setdefault(Path(base).stem, path)
        elif isinstance(item, str):
            base = Path(item.replace("\\", "/")).name
            out.setdefault(base, item)
            out.setdefault(Path(base).stem, item)
    return out


# ---------------------------------------------------------------------------
# Prompt builders
# ---------------------------------------------------------------------------


def _orientation_line(orientation: Optional[str], node_count: Optional[int], stage_ids: Sequence[str]) -> str:
    if orientation == "horizontal":
        what = "%d stage nodes" % node_count if node_count else "content"
        return "Orientation: horizontal — %s arranged in a left-to-right flow, matching the source layout and reading order." % what
    elif orientation == "vertical":
        what = "%d stage nodes" % node_count if node_count else "content"
        return "Orientation: vertical — %s arranged in a top-to-bottom flow, matching the source layout and reading order." % what
    return "Orientation: preserve the source figure's layout orientation and reading order exactly; do not rotate, flip, or re-flow it."


def _stage_order_sentence(fi: Dict[str, Any]) -> str:
    sids = fi.get("stage_ids") or []
    if sids:
        return " → ".join(sids)
    known = [i for i in fi.get("ids") or [] if "stage" in i.lower()]
    if known:
        return " → ".join(known)
    return ""


def _node_line(fi: Dict[str, Any]) -> str:
    n = fi.get("node_count")
    orient = fi["geometry"].get("orientation")
    order = _stage_order_sentence(fi)
    if n:
        word = "stage nodes" if fi.get("figure_kind") == "svg" else "nodes"
        line = "Nodes: exactly %d %s" % (n, word)
        if order:
            direction = "left to right" if orient == "horizontal" else ("top to bottom" if orient == "vertical" else "in source order")
            line += "; stage order (%s): %s" % (direction, order)
        line += ". Keep each stage as one node; do not merge, split, add, or remove nodes."
        return line
    if fi.get("figure_kind") == "raster":
        return "Nodes: preserve the exact node/stage count and positions of the source raster image (count unavailable from inspection); do not add, remove, merge, or reorder nodes."
    return "Nodes: preserve the exact node/stage count and reading order of the source figure (count unavailable from inspection); do not add, remove, merge, or split nodes."


def _connector_line(fi: Dict[str, Any], style: Dict[str, Any]) -> str:
    markers = fi.get("markers") or []
    if markers:
        return (
            "Connectors: directed arrows between stages, matching the source connector count and direction "
            "(source marker ids: %s); draw each arrowhead as a %s." % (", ".join(markers), style["arrow_style"])
        )
    return (
        "Connectors: keep the source connector/arrow structure, count and direction unchanged; "
        "if arrows are present, draw each arrowhead as a %s." % style["arrow_style"]
    )


def _canvas_line(fi: Dict[str, Any]) -> str:
    geo = fi["geometry"]
    if geo.get("aspect_ratio") and geo.get("target_size_px"):
        tw, th = geo["target_size_px"]
        if geo.get("viewbox_str"):
            return (
                "Output canvas: aspect ratio %s, target size %dx%d px (derived from source viewBox %s). "
                "Keep this exact aspect ratio; do not crop, pad, rotate, or mirror." % (geo["aspect_ratio"], tw, th, geo["viewbox_str"])
            )
        return (
            "Output canvas: aspect ratio %s, target size %dx%d px (from the source image dimensions). "
            "Keep this exact aspect ratio; do not crop, pad, rotate, or mirror." % (geo["aspect_ratio"], tw, th)
        )
    if fi.get("figure_kind") == "raster":
        return (
            "Output canvas: preserve the source raster's aspect ratio exactly (dimensions unavailable from "
            "inspection; read them from the original image at runtime and match them); do not crop, pad, rotate, or mirror."
        )
    return (
        "Output canvas: preserve the source figure's aspect ratio exactly (no viewBox/dimensions available from "
        "inspection; do not change the canvas shape); do not crop, pad, rotate, or mirror."
    )


def _label_bullets(fi: Dict[str, Any]) -> List[str]:
    lines: List[str] = []
    texts = fi["texts"]
    rendered = fi["texts_to_render"]
    text_ids = fi.get("text_ids") or {}
    text_meta = fi.get("text_meta") or {}
    for idx, text in enumerate(texts):
        target = rendered[idx] if idx < len(rendered) else text
        info = text_meta.get(text) or {}
        eid = info.get("id") or text_ids.get(text, "")
        stage = info.get("stage") or ""
        role = info.get("role") or ""
        parts: List[str] = []
        low_bits = (eid + " " + role).lower()
        if "title" in low_bits:
            parts.append("figure title")
        elif role and role.lower() not in ("label", "text", "body"):
            parts.append(role)
        if not stage and eid:
            for sid in fi.get("stage_ids") or []:
                if sid and sid.lower() in eid.lower():
                    stage = sid
                    break
        if stage:
            parts.append("stage: %s" % stage)
        if eid and "figure title" not in parts:
            parts.append("element id: %s" % eid)
        elif eid and len(parts) > 1:
            parts.append("element id: %s" % eid)
        note = (" (" + ", ".join(parts) + ")") if parts else ""
        line = '  - "%s"%s' % (text, note)
        if target != text:
            line += (
                ' → render as "%s" (terms.csv canonical spelling; render only the canonical target, unchanged, '
                "in the same position; keep the original string protected)" % target
            )
        lines.append(line)
    return lines


def _figure_protected_terms(fi: Dict[str, Any], protected_terms: Sequence[Dict[str, str]]) -> List[Dict[str, str]]:
    """Protected terms sourced from this figure or applied to it via terms.csv."""
    name = fi["figure"]
    label_set = set(fi["texts"])
    canonical_set = set(fi["texts_to_render"])
    out: List[Dict[str, str]] = []
    for term in protected_terms:
        src = term.get("source", "")
        is_fig_src = ("figure:" + name) in [s.strip() for s in src.split(";")]
        is_applied = term["text"] in canonical_set and term["text"] not in label_set and "terms.csv" in src
        if is_fig_src or is_applied:
            out.append(term)
    return out


def _asset_lines(fi: Dict[str, Any], style: Dict[str, Any], has_assets_map: bool) -> List[str]:
    bindings = fi.get("assets") or []
    pal = style["palette"]
    fill = pal.get("fill_light", "#EFF6FF")
    outline = pal.get("primary", "#1D4ED8")
    stroke = style["stroke_width"]
    if not bindings:
        if has_assets_map:
            return ["- No assets are bound to this figure's stages; do not add decorative icons or borrow assets assigned to other figures."]
        return ["- None required — this case has no asset mapping; do not add decorative icons."]
    lines: List[str] = []
    for b in bindings:
        occ = int(b.get("occurrences") or 1)
        occ_text = "one instance" if occ == 1 else ("%d instances" % occ)
        if b.get("kind") == "raster":
            asset_note = ' (symbol #%s; raster asset file — match its shape and meaning as a flat vector icon in the series palette)' % b["symbol_id"]
        else:
            asset_note = " (symbol #%s)" % b["symbol_id"]
        lines.append(
            '- Stage "%s": place asset "%s"%s as the icon for stage %s — %s. '
            "Keep the stage label fully readable and unobstructed; draw the asset as a clean flat vector icon with "
            "fill %s and outline %s at stroke width %s px; do not substitute a different object."
            % (
                b["stage"], b["asset"], asset_note, b["stage"], occ_text,
                fill, outline, _fmt_num(stroke),
            )
        )
    lines.append("- Place exactly the assets listed above, once per listed stage; do not add extra, duplicate, or substituted icons, and do not cover labels or connectors with icons.")
    return lines


def _reference_lines(fi: Dict[str, Any], all_figs: Sequence[Dict[str, Any]], raster_inputs: Sequence[Dict[str, str]], style_source: str) -> List[str]:
    lines: List[str] = []
    src = fi["path"]
    kind_desc = "raster image figure" if fi["figure_kind"] == "raster" else "SVG vector figure"
    lines.append("- Figure: %s (%s); source file: %s." % (fi["figure"], kind_desc, src) if src else "- Figure: %s (%s)." % (fi["figure"], kind_desc))
    geo = fi["geometry"]
    if geo.get("viewbox_str"):
        lines.append("- Source viewBox: %s." % geo["viewbox_str"])
    elif geo.get("raster_dims"):
        lines.append("- Source raster dimensions: %dx%d px." % geo["raster_dims"])
    others = [f["figure"] for f in all_figs if f["figure"] != fi["figure"]]
    if others:
        lines.append(
            "- Series context: this figure is one panel of the series (%s); apply the shared style tokens below so every panel matches."
            % ", ".join([f["figure"] for f in all_figs])
        )
    else:
        lines.append("- Series context: single-figure series; apply the shared style tokens below so any future panel matches.")
    refs = [r["path"] for r in raster_inputs if r.get("kind") == "reference"]
    if refs:
        lines.append("- Series style reference image(s): %s — match their visual system (palette, typography, stroke weight, icon treatment)." % ", ".join(refs))
    else:
        lines.append("- Series style reference image(s): none supplied; use the shared style tokens below as the reference.")
    if fi.get("raster_refs"):
        lines.append("- Raster reference(s) embedded in / linked from this figure: %s." % ", ".join(fi["raster_refs"]))
    raster_assets = [r["path"] for r in raster_inputs if r.get("kind") == "asset"]
    if raster_assets:
        lines.append("- Raster asset files available in this case: %s." % ", ".join(raster_assets))
    if fi.get("contract_path"):
        lines.append("- Deterministic unified SVG (authoritative editable version of this figure, when present): %s." % fi["contract_path"])
    lines.append("- Style tokens source: %s." % style_source)
    return lines


def _language_lines(langs: Sequence[str]) -> List[str]:
    if not langs:
        return [
            "- Language lock: keep every label in its original language verbatim; never translate because task.md is Chinese.",
            "- This figure's original language(s): none (no text elements were extracted from this raster figure).",
        ]
    phrase = language_phrase(langs)
    if len(langs) > 1:
        detail = "Mixed-language figure: %s. Keep each label in its own language exactly as written — Chinese stays Chinese, English stays English; never translate, romanize, re-case, or switch scripts." % phrase
    elif langs == ["und"]:
        detail = "This figure's text is symbolic/numeric only (%s); keep every symbol, number, and unit exactly as written." % phrase
    else:
        detail = "This figure's original language(s): %s. Keep every label in that language exactly as quoted below; never translate, romanize, re-case, or switch scripts." % phrase
    return [
        "- Language lock: keep every label in its original language verbatim; never translate because task.md is Chinese. Do not romanize, re-case, abbreviate, or switch scripts.",
        "- " + detail,
    ]


def build_figure_prompt(
    fi: Dict[str, Any],
    all_figs: Sequence[Dict[str, Any]],
    style: Dict[str, Any],
    lang_lock: Dict[str, Any],
    protected_for_fig: Sequence[Dict[str, str]],
    raster_inputs: Sequence[Dict[str, str]],
    style_source: str,
    has_assets_map: bool,
) -> str:
    langs = lang_lock["figure_languages"].get(fi["figure"], [])
    geo = fi["geometry"]
    lines: List[str] = []
    lines.append("Scientific Figure Restyle — %s" % fi["figure"])
    lines.append("")
    lines.append("Role")
    lines.append(
        "Restyle and unify this existing scientific figure into the shared visual style of the series. "
        "Recreate it as a clean, flat vector-style scientific illustration: the scientific content, node count, "
        "layout orientation and labels stay exactly as in the source; only the visual system changes to the shared "
        "style tokens below. This prompt is self-contained."
    )
    lines.append("")
    lines.append("Source & References")
    lines.extend(_reference_lines(fi, all_figs, raster_inputs, style_source))
    lines.append("")
    lines.append("Canvas & Layout")
    lines.append("- " + _canvas_line(fi))
    lines.append("- " + _orientation_line(geo.get("orientation"), fi.get("node_count"), fi.get("stage_ids") or []))
    lines.append("- " + _node_line(fi))
    lines.append("- " + _connector_line(fi, style))
    lines.append("")
    lines.append("Exact Text (Protected, Verbatim)")
    lines.extend(_language_lines(langs))
    if fi["texts"]:
        lines.append("- Labels in source reading order (each quoted string must appear exactly as written, in the same position(s) and reading order as the source; do not add any other text):")
        lines.extend(_label_bullets(fi))
        mappings = fi.get("term_mappings") or []
        if mappings:
            parts = ['"%s" → "%s"' % (m["source"], m["target"]) for m in mappings]
            lines.append("- Terms normalization (terms.csv; only these canonical spellings may change a label): %s. Do not change any other label." % "; ".join(parts))
        label_set = set(fi["texts"])
        token_line: List[str] = []
        for term in protected_for_fig:
            if term["text"] not in label_set and term["text"] not in token_line:
                token_line.append(term["text"])
        if token_line:
            lines.append("- Protected scientific tokens (keep units, formulas, sub/superscripts, comparisons, proper nouns and spacing exactly): %s." % ", ".join('"%s"' % t for t in token_line))
        else:
            lines.append("- No separate scientific tokens beyond the quoted labels; all labels are protected verbatim.")
    else:
        lines.append("- No labels were extracted from the source figure. Preserve every existing character/pixel of text in the source image exactly as it appears; do not add, rewrite, translate, remove, or restyle the wording; if text is tiny, keep the original text pixels or restore them deterministically after generation.")
        lines.append("- Treat every visible number, unit, formula, and symbol in the source image as protected; do not alter or invent any scientific value.")
    lines.append("")
    lines.append("Style Tokens (Shared Series Style — Reproduce Exactly)")
    lines.extend(_style_prompt_lines(style))
    lines.append("")
    lines.append("Assets to Place")
    lines.extend(_asset_lines(fi, style, has_assets_map))
    lines.append("")
    lines.append("Preservation Rules (Hard Constraints — These Override Aesthetics)")
    lines.append("- Preserve all scientific content, node count, layout orientation and text verbatim; do not add/remove/translate/abbreviate labels; do not alter numbers or units.")
    if fi.get("node_count"):
        order = _stage_order_sentence(fi)
        order_note = (" and stage order (%s)" % order) if order else ""
        lines.append("- Keep the exact node count (%d stage nodes)%s; do not merge, split, add, or drop nodes." % (fi["node_count"], order_note))
    else:
        lines.append("- Keep the exact node/stage count and order of the source figure; do not merge, split, add, or drop nodes.")
    lines.append("- Keep every quoted label exactly as written (spelling, case, punctuation, sub/superscripts, units) and in its original language; never translate because task.md is Chinese; do not add captions, legends, footnotes, or any other text.")
    lines.append("- Do not invent scientific values, numbers, units, formulas, or claims; every number and unit must come from the source labels quoted above (or terms.csv canonical spellings).")
    lines.append("- Render a clean flat vector scientific illustration, white/light background, consistent stroke weight, no photorealistic elements, no three-dimensional or glossy effects, no gradients or drop shadows, no textures or hand-drawn strokes.")
    lines.append("- Keep labels crisp and legible; icons and connectors must not cover or cross text; keep the same visual system as the other panels in the series.")
    lines.append("")
    lines.append("Output")
    if geo.get("aspect_ratio") and geo.get("target_size_px"):
        tw, th = geo["target_size_px"]
        lines.append("- One image at aspect ratio %s, target size %dx%d px, flat vector style on %s background, all quoted labels legible, nothing cropped, padded, flipped, or added." % (geo["aspect_ratio"], tw, th, style["background"]))
    else:
        lines.append("- One image preserving the source aspect ratio and layout, flat vector style on %s background, all quoted labels legible, nothing cropped, padded, flipped, or added." % style["background"])
    return "\n".join(lines)


def build_negative_prompt(fi: Dict[str, Any], style: Dict[str, Any]) -> str:
    geo = fi["geometry"]
    lines: List[str] = []
    lines.append("Negative Prompt — %s (do not include any of the following)" % fi["figure"])
    if fi.get("node_count"):
        lines.append("- Do not add, remove, merge, or split stages/nodes: keep exactly %d stage nodes in the same order." % fi["node_count"])
    else:
        lines.append("- Do not add, remove, merge, or split stages/nodes: keep the exact node count and order of the source.")
    lines.append("- Do not add extra text or any text beyond the quoted labels: no captions, subtitles, legends, footnotes, axis titles, watermarks, signatures, logos, web links, or UI elements; no gibberish or pseudo-text.")
    lines.append("- Do not produce misspelled, duplicated, clipped, or garbled characters; every quoted label must be spelled exactly as written.")
    lines.append("- Do not translate, romanize, re-case, abbreviate, hyphenate, or paraphrase labels; do not alter numbers, units, formulas, sub/superscripts, or punctuation.")
    if geo.get("orientation") and geo.get("aspect_ratio"):
        flow = "horizontal left-to-right flow" if geo["orientation"] == "horizontal" else "vertical top-to-bottom flow"
        lines.append("- Do not flip, mirror, rotate, crop, pad, or re-layout the figure; keep the %s and aspect ratio %s." % (flow, geo["aspect_ratio"]))
    elif geo.get("aspect_ratio"):
        lines.append("- Do not flip, mirror, rotate, crop, pad, or re-layout the figure; keep the source layout orientation and aspect ratio %s." % geo["aspect_ratio"])
    else:
        lines.append("- Do not flip, mirror, rotate, crop, pad, or re-layout the figure; keep the source layout orientation and aspect ratio.")
    lines.append("- Do not drift in style: no photorealistic or three-dimensional rendering, no glossy gradients, drop shadows, glows, bevels, textures, hand-drawn or sketchy strokes, painterly effects, or mixed stroke weights or fonts.")
    lines.append("- Do not drift in color: no colors outside the series palette (%s), no neon or oversaturated fills, no gradient fills." % ", ".join(style["palette_hexes"]))
    lines.append("- Do not omit, duplicate, substitute, or misplace assets; do not cover labels or connectors with icons; do not invent extra icons.")
    lines.append("- Do not invent data, numbers, units, or scientific claims.")
    return "\n".join(lines)


def build_restyle_prompt(
    fi: Dict[str, Any],
    all_figs: Sequence[Dict[str, Any]],
    style: Dict[str, Any],
    lang_lock: Dict[str, Any],
    protected_for_fig: Sequence[Dict[str, str]],
    raster_inputs: Sequence[Dict[str, str]],
    style_source: str,
    has_assets_map: bool,
) -> str:
    geo = fi["geometry"]
    langs = lang_lock["figure_languages"].get(fi["figure"], [])
    condition_sources = []
    if fi["figure_kind"] == "raster":
        condition_sources.append(fi["path"])
    else:
        condition_sources.append(
            "the original figure render of %s (rasterize %s at the target size first, or pass the original input SVG as the condition image)"
            % (fi["figure"], fi["figure"])
        )
    refs = [r["path"] for r in raster_inputs if r.get("kind") == "reference"]
    style_ref = ", ".join(refs) if refs else "the shared series tokens below (and /app/work/prompts/series.prompt.txt for the unified overview)"
    lines: List[str] = []
    lines.append("Restyle Prompt — %s (image-to-image style transfer only; keep content locked)" % fi["figure"])
    lines.append("")
    lines.append("Use this prompt when an image-editing / image-to-image model is available. Always condition on the ORIGINAL input figure image or its deterministic render; never restyle from text alone. If this case uses the deterministic-only branch, the same prompt works as a style-reference render brief.")
    lines.append("")
    lines.append("Input")
    lines.append("- Condition image (locked): %s." % "; ".join(condition_sources))
    lines.append("- Style reference: %s." % style_ref)
    lines.append("- Optional style guide: /app/work/prompts/series.prompt.txt; per-figure prompt: /app/work/prompts/%s.prompt.txt." % fi["stem"])
    if fi.get("raster_refs"):
        lines.append("- Raster reference(s) inside this figure: %s." % ", ".join(fi["raster_refs"]))
    if fi.get("contract_path"):
        lines.append("- Deterministic unified SVG (authoritative editable figure, when present): %s." % fi["contract_path"])
    lines.append("")
    lines.append("Goal")
    lines.append("Apply image-to-image style transfer only: keep pixel layout, node positions, connector routing, icon geometry, and text placement locked; change only the visual styling (palette, typography, stroke weight, corner radius, arrowheads, background) to the shared series tokens below.")
    lines.append("")
    lines.append("Locked Content (Do Not Move, Redraw, Add, Remove, or Rewrite)")
    lines.append("- " + _canvas_line(fi))
    lines.append("- " + _orientation_line(geo.get("orientation"), fi.get("node_count"), fi.get("stage_ids") or []))
    lines.append("- " + _node_line(fi))
    lines.append("- " + _connector_line(fi, style))
    lines.extend(["- " + ln.lstrip("- ") if not ln.startswith("  ") else ln for ln in _language_lines(langs)])
    if fi["texts"]:
        lines.append('- Labels: keep every quoted string in its original position and original language, rendered crisply in the series font; never translate because task.md is Chinese; no extra text:')
        for idx, text in enumerate(fi["texts"]):
            target = fi["texts_to_render"][idx] if idx < len(fi["texts_to_render"]) else text
            if target != text:
                lines.append('  - "%s" → render as "%s" (terms.csv canonical spelling; same position)' % (text, target))
            else:
                lines.append('  - "%s"' % text)
        mappings = fi.get("term_mappings") or []
        if mappings:
            lines.append("- Terms normalization (terms.csv; only these canonical spellings may change a label): %s." % "; ".join('"%s" → "%s"' % (m["source"], m["target"]) for m in mappings))
    else:
        lines.append("- No labels were extracted from this raster figure: keep every existing character/pixel of text in the source image untouched, including wording, position, font shape and size; do not add or remove any text.")
    bindings = fi.get("assets") or []
    if bindings:
        parts = []
        for b in bindings:
            occ = int(b.get("occurrences") or 1)
            occ_text = "one instance" if occ == 1 else ("%d instances" % occ)
            parts.append('stage "%s" → "%s" (#%s, %s)' % (b["stage"], b["asset"], b["symbol_id"], occ_text))
        lines.append("- Assets: keep the specified icons at their stages and unchanged in shape/position — %s; do not replace, duplicate, or move them." % "; ".join(parts))
    else:
        lines.append("- Assets: none bound to this figure; do not add icons or decorative objects.")
    label_set = set(fi["texts"])
    token_line = [t["text"] for t in protected_for_fig if t["text"] not in label_set and isinstance(t["text"], str)]
    token_line = _dedupe_strings(token_line)
    if token_line:
        lines.append("- Protected scientific tokens: %s; keep them pixel-identical in content." % ", ".join('"%s"' % t for t in token_line))
    lines.append("")
    lines.append("Style to Apply")
    lines.extend(_style_prompt_lines(style))
    lines.append("- Overall look: clean flat vector scientific illustration, white/light background, consistent stroke weight, no photorealistic elements.")
    lines.append("")
    lines.append("Restyle Rules")
    lines.append("- Preserve all scientific content, node count, layout orientation and text verbatim; do not add/remove/translate/abbreviate labels; do not alter numbers or units.")
    lines.append("- Only restyle; never re-layout. If inpainting tiny text, keep the exact characters and positions; prefer keeping original text pixels when the model cannot render the series font cleanly, then restore them with a deterministic feather-mask composite or local patch repair.")
    lines.append("- If the model cannot satisfy the locked content, return the original image unchanged rather than inventing, dropping, or moving content.")
    return "\n".join(lines)


def build_checklist(
    fi: Dict[str, Any],
    style: Dict[str, Any],
    branch: str,
    protected_for_fig: Sequence[Dict[str, str]],
) -> List[str]:
    geo = fi["geometry"]
    items: List[str] = []
    orient_word = geo.get("orientation") or "source"
    flow = "left-to-right flow" if orient_word == "horizontal" else ("top-to-bottom flow" if orient_word == "vertical" else "source reading order")
    order = _stage_order_sentence(fi)
    node_txt = ("exactly %d stage nodes" % fi["node_count"]) if fi.get("node_count") else "the exact source node count"
    if order:
        items.append("Figure identity: %s, %s %s, %s (stage order: %s)." % (fi["figure"], orient_word, flow, node_txt, order))
    else:
        items.append("Figure identity: %s, %s %s, %s." % (fi["figure"], orient_word, flow, node_txt))
    if geo.get("aspect_ratio") and geo.get("target_size_px"):
        tw, th = geo["target_size_px"]
        vb = (" (source viewBox %s)" % geo["viewbox_str"]) if geo.get("viewbox_str") else ""
        items.append("Canvas: aspect ratio %s, target size %dx%d px%s; nothing cropped, padded, rotated, or mirrored." % (geo["aspect_ratio"], tw, th, vb))
    elif geo.get("raster_dims"):
        items.append("Canvas: preserve the source raster aspect ratio (%dx%d px source); nothing cropped, padded, rotated, or mirrored." % geo["raster_dims"])
    else:
        items.append("Canvas: preserve the source aspect ratio exactly; nothing cropped, padded, rotated, or mirrored.")
    langs = detect_languages(fi["texts"])
    if fi["texts"]:
        labels = ", ".join('"%s"' % t for t in fi["texts"])
        items.append("Labels verbatim in their original language %s (never translated because task.md is Chinese): %s." % (language_phrase(langs), labels))
        mappings = fi.get("term_mappings") or []
        if mappings:
            items.append("Terms normalization (terms.csv) applied only as specified: %s; no other label changed." % "; ".join('"%s" → "%s"' % (m["source"], m["target"]) for m in mappings))
        label_set = set(fi["texts"])
        tokens = _dedupe_strings([t["text"] for t in protected_for_fig if t["text"] not in label_set])
        if tokens:
            items.append("Protected scientific tokens unchanged: %s." % ", ".join('"%s"' % t for t in tokens))
        else:
            items.append("No separate scientific tokens beyond the quoted labels; every label is verbatim.")
    else:
        items.append("Raster figure: all existing text pixels, numbers, units and symbols preserved untouched; no text added or removed.")
    pal = style["palette"]
    items.append("Palette exactly: %s; no off-palette colors." % "; ".join("%s %s" % (role, pal[role]) for role in pal))
    weight = style["title_font_weight"]
    items.append(
        'Typography: "%s"; title %s px %s; labels %s px; small %s px.'
        % (style["font_family"], _fmt_num(style["title_font_size"]), ("weight %s" % weight), _fmt_num(style["label_font_size"]), _fmt_num(style["small_font_size"]))
    )
    items.append(
        "Strokes & shapes: stroke width %s px; corner radius %s px; %s; flat vector fills."
        % (_fmt_num(style["stroke_width"]), _fmt_num(style["corner_radius"]), style["arrow_style"])
    )
    bindings = fi.get("assets") or []
    if bindings:
        parts = []
        for b in bindings:
            occ = int(b.get("occurrences") or 1)
            parts.append('stage "%s" → "%s" (#%s, %s)' % (b["stage"], b["asset"], b["symbol_id"], "one instance" if occ == 1 else ("%d instances" % occ)))
        items.append("Assets placed with stage bindings: %s; no extra, substituted, or misplaced icons; labels unobstructed." % "; ".join(parts))
    else:
        items.append("Assets: none required for this figure; no decorative or borrowed icons added.")
    items.append("No extra text, captions, legends, watermarks, signatures, logos, or UI elements; no photorealistic, three-dimensional, glossy, gradient, shadow, texture, or hand-drawn effects; clean light background.")
    items.append(
        "Image generation branch: %s; if a generated image is produced, QA it against this checklist and restore drifted non-target regions with the deterministic feather-mask composite against the original, documenting the repair in result.json."
        % branch
    )
    return items


def _protected_term_groups(protected_terms: Sequence[Dict[str, str]], all_texts: Sequence[str]) -> Tuple[List[str], List[str]]:
    """Return (labels, other_terms) covering every protected term at least once."""
    label_set = set(all_texts)
    labels = _dedupe_strings(list(all_texts) + [t["text"] for t in protected_terms if t["text"] in label_set])
    others = _dedupe_strings([t["text"] for t in protected_terms if t["text"] not in label_set])
    return labels, others


def build_series_prompt(
    case_id: str,
    fig_infos: Sequence[Dict[str, Any]],
    protected_terms: Sequence[Dict[str, str]],
    style: Dict[str, Any],
    lang_lock: Dict[str, Any],
    branch: str,
    has_assets_map: bool,
) -> str:
    all_texts: List[str] = []
    for fi in fig_infos:
        all_texts.extend(fi["texts"])
    all_texts = _dedupe_strings(all_texts)
    labels, others = _protected_term_groups(protected_terms, all_texts)
    lines: List[str] = []
    lines.append("Series Overview / Style Sheet — %s" % case_id)
    lines.append("")
    lines.append("Goal")
    lines.append("Create one unified multi-panel overview (style sheet) that shows every figure of this scientific figure series together so the whole set reads as one coherent visual system. Include exactly one panel per figure listed below, in the listed order; each panel recreates its source figure's scientific content, node count, layout orientation and labels; all panels share the exact same palette, font family, type hierarchy, stroke weight, corner radius, arrowhead style and background. Do not invent, merge, reorder, or drop content.")
    lines.append("")
    lines.append("Global Style Tokens (Identical Across Every Panel)")
    lines.extend(_style_prompt_lines(style))
    lines.append("")
    lines.append("Panels (One Panel per Figure, in This Order; Keep Each Panel's Own Aspect Ratio and Orientation)")
    for fi in fig_infos:
        geo = fi["geometry"]
        orient = geo.get("orientation")
        flow_txt = "horizontal left-to-right flow" if orient == "horizontal" else ("vertical top-to-bottom flow" if orient == "vertical" else "source reading order")
        if fi.get("node_count"):
            node_txt = "exactly %d stage nodes" % fi["node_count"]
        else:
            node_txt = "exact source node count"
        if geo.get("aspect_ratio") and geo.get("target_size_px"):
            tw, th = geo["target_size_px"]
            canvas_txt = "aspect ratio %s (target %dx%d px)" % (geo["aspect_ratio"], tw, th)
        else:
            canvas_txt = "source aspect ratio"
        if fi["texts"]:
            label_txt = ", ".join('"%s"' % t for t in fi["texts"])
            render_txt = "labels verbatim: " + label_txt
            mappings = fi.get("term_mappings") or []
            if mappings:
                render_txt += "; terms.csv: " + "; ".join('"%s" → "%s"' % (m["source"], m["target"]) for m in mappings)
        else:
            render_txt = "raster panel: preserve all existing text pixels untouched"
        bindings = fi.get("assets") or []
        if bindings:
            asset_txt = "; assets: " + ", ".join(
                'stage "%s" → "%s" (#%s, %s)' % (b["stage"], b["asset"], b["symbol_id"], "one instance" if int(b.get("occurrences") or 1) == 1 else ("%d instances" % int(b.get("occurrences") or 1)))
                for b in bindings
            )
        else:
            asset_txt = "; assets: none"
        lines.append("- %s: %s; %s; %s; %s%s." % (fi["figure"], flow_txt, node_txt, canvas_txt, render_txt, asset_txt))
    lines.append("")
    lines.append("Protected Terms (Verbatim Across Every Panel — Never Translate, Re-case, Abbreviate, or Alter)")
    if labels:
        lines.append("- Labels: %s." % ", ".join('"%s"' % t for t in labels))
    if others:
        lines.append("- Scientific tokens and canonical terms: %s." % ", ".join('"%s"' % t for t in others))
    if not labels and not others:
        lines.append("- No text labels were extracted for this series; preserve all text pixels in raster panels untouched.")
    lines.append("")
    lines.append("Multi-panel Layout")
    lines.append("- Arrange the panels in a single vertical stack (one panel per row) in the order listed, or side by side only if a single stack would become impractically tall; keep each panel's own aspect ratio without stretching.")
    lines.append("- Use equal outer margins and consistent gutters on the shared %s background; keep every panel visually balanced and all labels legible." % style["background"])
    lines.append("- Do not add extra panels, decorative captions, legends, watermarks, signatures, logos, or UI elements; panel content is composed only of the source figure content and its quoted labels.")
    lines.append("")
    lines.append("Preservation Rules")
    lines.append("- Preserve all scientific content, node count, layout orientation and text verbatim; do not add/remove/translate/abbreviate labels; do not alter numbers or units.")
    lines.append("- Language lock: keep every label in its original language verbatim; never translate because task.md is Chinese. Chinese labels stay Chinese, English labels stay English, and mixed-language labels stay mixed exactly as written.")
    lines.append("- Do not invent scientific values, numbers, units, formulas, or claims; every number and unit must come from the source labels quoted above (or terms.csv canonical spellings).")
    lines.append("- Render clean flat vector scientific illustrations, white/light background, consistent stroke weight, no photorealistic elements, no three-dimensional or glossy effects, no gradients, shadows, textures, or hand-drawn strokes.")
    lines.append("- Keep every label crisp, legible, and unobstructed; icons and connectors must not cover text.")
    lines.append("")
    lines.append("Output")
    lines.append("- One unified overview image containing exactly the panels listed above, in order, with consistent palette, typography, stroke weight and background; nothing cropped, flipped, or added.")
    return "\n".join(lines)


def build_contact_sheet_prompt(
    case_id: str,
    fig_infos: Sequence[Dict[str, Any]],
    style: Dict[str, Any],
) -> str:
    lines: List[str] = []
    lines.append("Contact Sheet — %s" % case_id)
    lines.append("")
    lines.append("Goal")
    lines.append("Create a clean, labeled contact sheet that presents every unified figure of this scientific figure series as one panel, for visual QA review. Each panel reproduces its source figure's content, node count, orientation and labels in the shared series style; the only text outside the panels is the figure filename caption under each panel.")
    lines.append("")
    lines.append("Layout")
    lines.append("- Single vertical stack (one panel per row), in this order: %s; equal outer margins and consistent gutters." % ", ".join(fi["figure"] for fi in fig_infos))
    lines.append("- Solid %s background; each panel keeps its own aspect ratio and orientation without stretching or cropping." % style["background"])
    lines.append('- Under each panel add one small caption containing only the exact figure filename (e.g. "%s") in %s px "%s" %s.' % (fig_infos[0]["figure"] if fig_infos else "series_a.svg", _fmt_num(style["small_font_size"]), style["font_family"], style["palette"].get("neutral", "#334155")))
    lines.append("")
    lines.append("Shared Style Tokens")
    lines.extend(_style_prompt_lines(style))
    lines.append("")
    lines.append("Panels (Content Locked; Labels Verbatim; Never Translate)")
    for fi in fig_infos:
        geo = fi["geometry"]
        orient = geo.get("orientation")
        flow_txt = "horizontal left-to-right flow" if orient == "horizontal" else ("vertical top-to-bottom flow" if orient == "vertical" else "source reading order")
        node_txt = ("exactly %d stage nodes" % fi["node_count"]) if fi.get("node_count") else "exact source node count"
        if fi["texts"]:
            label_txt = "labels: " + ", ".join('"%s"' % t for t in fi["texts"])
        else:
            label_txt = "raster panel: preserve all existing text pixels untouched"
        mappings = fi.get("term_mappings") or []
        map_txt = ("; terms.csv: " + "; ".join('"%s" → "%s"' % (m["source"], m["target"]) for m in mappings)) if mappings else ""
        bindings = fi.get("assets") or []
        if bindings:
            asset_txt = "; assets: " + ", ".join('stage "%s" → "%s" (#%s)' % (b["stage"], b["asset"], b["symbol_id"]) for b in bindings)
        else:
            asset_txt = "; assets: none"
        lines.append("- Panel %s: %s; %s; %s%s%s." % (fi["figure"], flow_txt, node_txt, label_txt, map_txt, asset_txt))
    lines.append("")
    lines.append("Preservation Rules")
    lines.append("- Preserve all scientific content, node count, layout orientation and text verbatim; do not add/remove/translate/abbreviate labels; do not alter numbers or units.")
    lines.append("- Language lock: keep every label in its original language verbatim; never translate because task.md is Chinese.")
    lines.append("- No watermarks, logos, legends, decorative captions, or extra text beyond the panel content and the filename captions; no overlapping or clipped text; no photorealistic or three-dimensional effects; flat vector scientific illustrations with consistent stroke weight on a white/light background.")
    lines.append("")
    lines.append("Output")
    lines.append("- One tall contact sheet image: panels in the order listed, each fully visible with its filename caption below it, consistent margins and palette, all labels crisp and legible.")
    return "\n".join(lines)


def build_usage(branch: str, case_id: str, fig_infos: Sequence[Dict[str, Any]], gen_dir: str) -> str:
    stems = [fi["stem"] for fi in fig_infos]
    example_stem = stems[0] if stems else "series_a"
    lines = [
        "RUNTIME USAGE — compile prompts -> locate image tool -> generate -> QA -> deterministic repair -> finalize (case %s)" % case_id,
        "",
        "Step 1 — Compile prompts (deterministic; safe to re-run):",
        "  python3 /skills/weekly-skill/scripts/compile_series_prompt.py --inspection /app/work/inspection_report.json --style-config /app/output/reusable_style_config.json --assets-mapping /app/output/asset_stage_mapping.json --profile /app/work/case_profile.json --task-md /input/task.md --out /app/work/prompts.json --prompts-dir /app/work/prompts",
        "  Expect exit code 0 and prompt_gate.passed true. If exit code 2, read prompt_gate.errors and fix the inputs/prompts before generating anything; do not generate images from a failed gate.",
        "",
        "Step 2 — Decide the branch and locate the image tool:",
        "  Read image_generation.recommended_branch in /app/work/prompts.json:",
        "    - deterministic_svg_png (recommended false): no image model required; rely on deterministic SVG -> PNG artifacts from unify_series.py.",
        "    - hybrid_imagegen: raster reference/asset inputs or prompt-bundle contract present; deterministic SVG -> PNG remains authoritative for editable figures, image generation is recommended to produce style-matched restyles/previews conditioned on the originals.",
        "    - imagegen: contract/task requires generated/restyled images or the series has raster figure inputs; use image generation as the primary render path for those figures, keeping deterministic SVG/PNG as cross-check where available.",
        "  Probe environment/resources.yaml at these candidates: %s (plus resources_yaml_paths in /app/work/case_profile.json). Look for image-generation tool/model entries (MCP servers/tools, CLI commands, Python SDK modules, HTTP endpoints). Record only tool/model names; never write credentials, tokens, or API keys into outputs." % ", ".join(
            ["/input/environment/resources.yaml", "/app/environment/resources.yaml", "/environment/resources.yaml", "/input/resources.yaml"]
        ),
        "  Call whatever tool the runtime actually exposes — an MCP image tool (use the real tool name discovered, do not assume a fixed vendor), a CLI command, a Python SDK, or an HTTP endpoint. Prefer the runtime-exposed tool.",
        "",
        "Step 3 — Generate per-figure images (only when branch is hybrid_imagegen or imagegen and a tool is available):",
        "  For each figure in prompts.json figures[]: send figures[i].prompt to the image tool (per-figure file: /app/work/prompts/<figure_stem>.prompt.txt), pass figures[i].negative_prompt as the negative prompt/guidance, and for restyling pass figures[i].restyle_prompt with the ORIGINAL input image as the condition image (image-to-image; never restyle from text alone).",
        "  Save each result to the fixed path figures[i].output_path = %s/<figure_stem>.png (e.g. %s/%s.png); per_figure_output maps every figure to its path. Do not overwrite the deterministic /app/output SVG/PNG artifacts; generated images are supplementary evidence unless the contract explicitly requires generated images." % (gen_dir, gen_dir, example_stem),
        "  Max 2-3 attempts per figure (image_generation.max_attempts = 3). If an attempt drifts, retry from the ORIGINAL input image with a corrected prompt; never feed a degraded candidate back as the new input and never re-encode a lossy chain.",
        "",
        "Step 4 — Post-generation QA:",
        "  python3 /skills/weekly-skill/scripts/qa_series_consistency.py --inspection /app/work/inspection_report.json --output-dir /app/output --result-json /app/output/result.json",
        "  Inspect /app/output/qa/qa_report.json and /app/output/qa/contact_sheet.png. Verify: every quoted label is spelled exactly as in prompts.json; node/stage count, orientation and stage order unchanged; aspect ratio matches target_size_px; palette, font family, stroke weight and arrowheads consistent across figures; no extra text, watermark, or added/missing nodes.",
        "",
        "Step 5 — Deterministic repair when non-target areas drift:",
        "  - Feather-mask composite restore against the original: if a generated image drifts in background/non-target regions (color shift, noise, deformed surroundings) while the target content is acceptable, align the generated image to the original canvas size/aspect, build a mask of the protected/non-target regions (background, untouched geometry, tiny text boxes, asset pixels), blur the mask edges (feather) so the boundary blends seamlessly, and alpha-composite the ORIGINAL pixels back in the protected regions. Save deterministically to the same %s/<figure_stem>.png path." % gen_dir,
        "  - Local patch repair for tiny text: if the model corrupts small labels, restore the original or deterministic SVG-rendered text pixels by pasting a feathered crop over the generated text region (same position, same canvas) or re-rendering the label from the unified SVG; never hand-write replacement characters.",
        "  - Record exactly which regions were restored (figure, region, reason) and the final generation_method in result.json; never claim the model produced pixels that were restored from the original.",
        "",
        "Step 6 — Finalize and report honestly:",
        "  python3 /skills/weekly-skill/scripts/run_pipeline.py --case-json /input/case.json --task-md /input/task.md --input-root /input --output-dir /app/output --work-dir /app/work --finalize-only",
        "  Verify exit code 0 and that /app/output/result.json records generation_method honestly (e.g. deterministic_svg_png, hybrid_imagegen+feather_composite, imagegen+qa) and lists limitations.",
        "",
        "Honest fallback — if no image tool/model is available at runtime, or generated results cannot pass the preservation checks within max_attempts: never fabricate generated images or claim an image model was called:",
        "  - Do not fabricate /app/work/gen/*.png and do not claim an image model was called. Ignore failed candidates, keep the deterministic unified SVG + PNG artifacts and reusable configs from the deterministic pipeline as the delivered figures, set generation_method to the deterministic path, and state the limitation in result.json (e.g. limitations: [\"no image-generation tool available in runtime; delivered deterministic SVG -> PNG artifacts\"]).",
        "  - The prompt gate still applies: prompts.json and per-figure prompt txt files remain valid evidence even when the deterministic branch is used.",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# No-fabricated-scientific-values scanner
# ---------------------------------------------------------------------------

ABS_PATH_RE = re.compile(r"(?:[A-Za-z]:[\\/][^\s\"'`,;)]*|(?<![\w.])/[^\s\"'`,;)]+)")
FILENAME_RE = re.compile(r"[A-Za-z0-9_.\-]+\.(?:svg|png|jpe?g|webp|bmp|gif|json|csv|md|txt|ya?ml|html?)\b", re.I)
DIM_RE = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\s*[x×]\s*(\d+(?:\.\d+)?)(?![\w.])")
SCAN_ACRONYM_RE = re.compile(r"\b[A-Z]{2,6}\d*\b")
SCAN_ALNUM_RE = re.compile(r"\b[A-Za-z]{1,4}\d+[A-Za-z]?\b")
SCAN_FORMULA_SUB_RE = re.compile(r"[A-Z][A-Za-z0-9" + SUBSUPS + r"]*[" + SUBSUPS + r"][A-Za-z0-9" + SUBSUPS + r"]*")
SCAN_FORMULA_ASCII_RE = re.compile(r"\b(?:[A-Z][a-z]?\d*){2,}\b")
SCAN_COMPARISON_RE = re.compile(
    r"(?:[A-Za-zΑ-Ωα-ω][A-Za-z0-9Α-Ωα-ω\.]*\s*)?(?:≤|≥|<|>|±|≈)\s*-?\d+(?:\.\d+)?(?:\s*(?:%|°[CF]|[µμ]?[A-Za-z]+(?:/[A-Za-z]+)?))?"
    r"|-?\d+(?:\.\d+)?\s*(?:[A-Za-z]+\s*)?(?:≤|≥|<|>|±|≈|=)\s*-?\d+(?:\.\d+)?(?:\s*(?:%|°[CF]|[µμ]?[A-Za-z]+(?:/[A-Za-z]+)?))?"
)
SCAN_QUANTITY_RE = re.compile(
    r"(?<![\w.])-?\d+(?:\.\d+)?(?:[" + SUPS + r"]+|\s*[×x]\s*10[" + SUPS + r"]+)?\s*(?P<unit>%|°[CF]|[µμ]?[A-Za-z]+(?:/[A-Za-z]+)?)(?![A-Za-z0-9_])"
)
SCAN_UNIT_RE = re.compile(
    r"(?<![A-Za-z0-9_/])(" + "|".join(sorted((re.escape(u) for u in STANDALONE_UNITS), key=len, reverse=True)) + r")(?![A-Za-z0-9_/])"
)
HEX_RE = re.compile(r"#[0-9A-Fa-f]{3,8}\b")


def _sanitize_for_scan(text: str, known_paths: Sequence[str]) -> str:
    """Remove non-scientific noise (hex colors, paths, filenames, dimensions) before scanning."""
    s = text or ""
    s = HEX_RE.sub(" ", s)
    for path in sorted((p for p in known_paths if isinstance(p, str) and p), key=len, reverse=True):
        if path and path in s:
            s = s.replace(path, " ")
    s = ABS_PATH_RE.sub(" ", s)
    s = FILENAME_RE.sub(" ", s)
    s = DIM_RE.sub(lambda m: "%s %s" % (m.group(1), m.group(2)), s)
    return s


def _number_tokens(text: str) -> List[str]:
    out = []
    for m in NUMBER_RE.finditer(text):
        token = m.group(0)
        out.append(token)
        # '10.0' also matches '10'; keep both forms acceptable.
        if "." in token:
            trimmed = token.rstrip("0").rstrip(".")
            if trimmed and trimmed != token:
                out.append(trimmed)
    return out


def scan_prompt_values(
    text: str,
    known_paths: Sequence[str],
    allowed_numbers: Sequence[str],
    allowed_content: Sequence[str],
    allowed_design: Sequence[str],
    label: str = "prompt",
) -> Dict[str, Any]:
    """Scan prompt text for scientific tokens that cannot be traced to inputs.

    Returns {"violations": [str, ...], "numeric_count": int, "scientific_count": int,
             "scanned_label": label}. `allowed_numbers` / `allowed_content` are
    produced from the figure's input texts, protected terms, style tokens and
    geometry; `allowed_design` lists prompt-domain acronyms (SVG, PNG, QA, ...).
    """
    if not isinstance(text, str) or not text.strip():
        return {"violations": [], "numeric_count": 0, "scientific_count": 0, "scanned_label": label}
    s = _sanitize_for_scan(text, known_paths)
    allowed_num_set = set(str(a) for a in allowed_numbers if a is not None)
    allowed_content = [c for c in allowed_content if isinstance(c, str) and c]
    allowed_design_set = set(allowed_design) | set(DESIGN_ACRONYMS)

    def _in_content(tok: str) -> bool:
        if not tok:
            return True
        for c in allowed_content:
            if tok in c:
                return True
        return False

    violations: List[str] = []
    seen_viol = set()

    def add_violation(kind: str, tok: str, ctx_text: str) -> None:
        key = (kind, tok)
        if key in seen_viol:
            return
        seen_viol.add(key)
        snippet = ctx_text.strip().replace("\n", " ")
        if len(snippet) > 70:
            snippet = snippet[:67] + "..."
        violations.append('%s "%s" (context: "...%s...")' % (kind, tok, snippet))

    numeric_count = 0
    for m in NUMBER_RE.finditer(s):
        tok = m.group(0)
        numeric_count += 1
        allowed = tok in allowed_num_set
        if not allowed and "." in tok:
            allowed = tok.rstrip("0").rstrip(".") in allowed_num_set or (tok + ".0") in allowed_num_set
        if not allowed:
            lo = max(0, m.start() - 24)
            hi = min(len(s), m.end() + 24)
            add_violation("number", tok, s[lo:hi])

    scientific_count = 0
    # Comparison / threshold expressions.
    for m in SCAN_COMPARISON_RE.finditer(s):
        tok = m.group(0).strip()
        if not re.search(r"\d", tok):
            continue
        scientific_count += 1
        if not _in_content(tok):
            lo = max(0, m.start() - 24)
            hi = min(len(s), m.end() + 24)
            add_violation("comparison", tok, s[lo:hi])

    # Quantities with scientific units.
    for m in SCAN_QUANTITY_RE.finditer(s):
        unit = m.group("unit")
        if unit not in UNIT_TOKENS:
            continue
        tok = m.group(0).strip()
        scientific_count += 1
        if not _in_content(tok):
            lo = max(0, m.start() - 24)
            hi = min(len(s), m.end() + 24)
            add_violation("quantity", tok, s[lo:hi])

    # Formulas (Unicode sub/superscripts and ASCII chemical formulas).
    for m in SCAN_FORMULA_SUB_RE.finditer(s):
        tok = m.group(0)
        scientific_count += 1
        if not _in_content(tok):
            lo = max(0, m.start() - 24)
            hi = min(len(s), m.end() + 24)
            add_violation("formula", tok, s[lo:hi])
    for m in SCAN_FORMULA_ASCII_RE.finditer(s):
        tok = m.group(0)
        if not is_formula(tok):
            continue
        scientific_count += 1
        if not _in_content(tok):
            lo = max(0, m.start() - 24)
            hi = min(len(s), m.end() + 24)
            add_violation("formula", tok, s[lo:hi])

    # Detached scientific units.
    for m in SCAN_UNIT_RE.finditer(s):
        tok = m.group(1)
        scientific_count += 1
        if not _in_content(tok):
            lo = max(0, m.start() - 24)
            hi = min(len(s), m.end() + 24)
            add_violation("unit", tok, s[lo:hi])

    # Hyphenated proper nouns / codes (LC-MS, IL-6, TNF-α, ...); ordinary
    # hyphenated words such as "Re-case" or "Multi-panel" are not flagged.
    for m in HYPHEN_PROPER_RE.finditer(s):
        tok = m.group(0)
        if not is_hyphen_proper(tok):
            continue
        scientific_count += 1
        if not _in_content(tok):
            lo = max(0, m.start() - 24)
            hi = min(len(s), m.end() + 24)
            add_violation("scientific_token", tok, s[lo:hi])

    # Gene/protein-like alphanumeric tokens (p53, CD4, IL6, HEK293, OD600).
    for m in SCAN_ALNUM_RE.finditer(s):
        tok = m.group(0)
        if tok in allowed_design_set:
            continue
        scientific_count += 1
        if not _in_content(tok):
            lo = max(0, m.start() - 24)
            hi = min(len(s), m.end() + 24)
            add_violation("scientific_token", tok, s[lo:hi])

    # All-caps acronyms (DNA, ELISA, PCR, OD600, ...), ignoring prompt-domain acronyms.
    for m in SCAN_ACRONYM_RE.finditer(s):
        tok = m.group(0)
        if tok in allowed_design_set:
            continue
        if tok in DESIGN_ACRONYMS:
            continue
        scientific_count += 1
        if not _in_content(tok):
            lo = max(0, m.start() - 24)
            hi = min(len(s), m.end() + 24)
            add_violation("acronym", tok, s[lo:hi])

    return {
        "violations": violations,
        "numeric_count": numeric_count,
        "scientific_count": scientific_count,
        "scanned_label": label,
    }


# ---------------------------------------------------------------------------
# Prompt gate (hard pre-generation checks with evidence)
# ---------------------------------------------------------------------------

REQUIRED_FIGURE_KEYS = [
    "figure", "prompt", "negative_prompt", "restyle_prompt", "aspect_ratio",
    "target_size_px", "orientation", "node_count", "texts", "assets",
    "preservation_checklist",
]
VALID_BRANCHES = ("deterministic_svg_png", "hybrid_imagegen", "imagegen")


def _check_result(name: str, status: str, evidence: str) -> Dict[str, str]:
    return {"name": name, "status": status, "evidence": evidence}


def evaluate_prompt_gate(bundle: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Run hard pre-generation checks on the emitted bundle.

    Returns `{"passed", "checks", "errors", "warnings"}`. `passed` is True only
    when no check has status "fail"; warnings do not fail the gate.
    """
    checks: List[Dict[str, str]] = []
    errors: List[str] = []
    warnings: List[str] = []

    def add(name: str, status: str, evidence: str) -> None:
        checks.append(_check_result(name, status, evidence))
        if status == "fail":
            errors.append("%s: %s" % (name, evidence))
        elif status == "warn":
            warnings.append("%s: %s" % (name, evidence))

    figures = bundle.get("figures") if isinstance(bundle.get("figures"), list) else []
    fig_ctx = ctx.get("figures") or {}
    fig_order = [f.get("figure") for f in figures]

    # 1. figures_present
    if not figures:
        add("figures_present", "fail", "no series figures found (inspection report has neither series_figures nor raster figure inputs); cannot compile figure prompts")
    else:
        add("figures_present", "pass", "%d figure prompt(s) compiled: %s" % (len(figures), ", ".join(str(n) for n in fig_order)))

    # 2. bundle_schema_complete
    schema_problems: List[str] = []
    for fig in figures:
        name = fig.get("figure", "<unnamed>")
        for key in REQUIRED_FIGURE_KEYS:
            if key not in fig:
                schema_problems.append("%s missing key '%s'" % (name, key))
                continue
            val = fig.get(key)
            if key in ("prompt", "negative_prompt", "restyle_prompt"):
                if not isinstance(val, str) or not val.strip():
                    schema_problems.append("%s has empty '%s'" % (name, key))
            elif key == "preservation_checklist":
                if not isinstance(val, list) or not val:
                    schema_problems.append("%s has empty 'preservation_checklist'" % name)
            elif key == "assets":
                if not isinstance(val, list):
                    schema_problems.append("%s 'assets' is not a list" % name)
            elif key == "texts":
                if not isinstance(val, list):
                    schema_problems.append("%s 'texts' is not a list" % name)
            elif key == "aspect_ratio":
                if not isinstance(val, str) or not val:
                    schema_problems.append("%s has empty 'aspect_ratio'" % name)
            elif key == "target_size_px":
                if not (isinstance(val, list) and len(val) == 2 and all(isinstance(x, int) and x > 0 for x in val)):
                    schema_problems.append("%s has invalid 'target_size_px'" % name)
            elif key == "orientation":
                if val not in ("horizontal", "vertical"):
                    schema_problems.append("%s has invalid 'orientation' (%r)" % (name, val))
            elif key == "node_count":
                if not (val is None or (isinstance(val, int) and val > 0)):
                    schema_problems.append("%s has invalid 'node_count' (%r)" % (name, val))
    for key in ("schema_version", "case_id", "language_lock", "protected_terms", "style_tokens", "image_generation", "series_prompt", "contact_sheet_prompt", "usage"):
        if key not in bundle:
            schema_problems.append("bundle missing key '%s'" % key)
    for key in ("series_prompt", "contact_sheet_prompt", "usage"):
        if key in bundle and (not isinstance(bundle.get(key), str) or not bundle.get(key).strip()):
            schema_problems.append("bundle '%s' is empty" % key)
    if bundle.get("schema_version") != BUNDLE_SCHEMA:
        schema_problems.append("schema_version is %r, expected %r" % (bundle.get("schema_version"), BUNDLE_SCHEMA))
    if schema_problems:
        add("bundle_schema_complete", "fail", "; ".join(schema_problems[:10]))
    else:
        add("bundle_schema_complete", "pass", "all %d figures expose the required keys (%s); bundle top-level keys present" % (len(figures), ", ".join(REQUIRED_FIGURE_KEYS)))

    # 3. text_lock_verbatim
    text_problems: List[str] = []
    text_evidence: List[str] = []
    any_texts = False
    for fig in figures:
        name = fig.get("figure", "")
        fc = fig_ctx.get(name) or {}
        prompt = str(fig.get("prompt") or "")
        restyle = str(fig.get("restyle_prompt") or "")
        texts = [t for t in (fc.get("input_texts") or []) if isinstance(t, str)]
        canonical = [t for t in (fc.get("canonical_texts") or []) if isinstance(t, str)]
        if texts:
            any_texts = True
        missing_prompt = [t for t in texts if t not in prompt]
        missing_restyle = [t for t in texts if t not in restyle]
        missing_canon_prompt = [t for t in canonical if t not in prompt]
        missing_canon_restyle = [t for t in canonical if t not in restyle]
        if missing_prompt or missing_restyle or missing_canon_prompt or missing_canon_restyle:
            parts = []
            if missing_prompt:
                parts.append("prompt missing input labels %s" % json.dumps(missing_prompt, ensure_ascii=False))
            if missing_restyle:
                parts.append("restyle_prompt missing input labels %s" % json.dumps(missing_restyle, ensure_ascii=False))
            if missing_canon_prompt:
                parts.append("prompt missing canonical labels %s" % json.dumps(missing_canon_prompt, ensure_ascii=False))
            if missing_canon_restyle:
                parts.append("restyle_prompt missing canonical labels %s" % json.dumps(missing_canon_restyle, ensure_ascii=False))
            text_problems.append("%s: %s" % (name, "; ".join(parts)))
        else:
            quoted = ", ".join('"%s"' % t for t in texts)
            if canonical and canonical != texts:
                canon_quoted = ", ".join('"%s"' % t for t in canonical)
                text_evidence.append(
                    "%s: %d/%d input labels verbatim in prompt and restyle_prompt [%s]; canonical labels verbatim: [%s]"
                    % (name, len(texts), len(texts), quoted, canon_quoted)
                )
            else:
                text_evidence.append("%s: %d/%d input labels verbatim in prompt and restyle_prompt [%s]" % (name, len(texts), len(texts), quoted))
    if text_problems:
        add("text_lock_verbatim", "fail", " | ".join(text_problems))
    elif not any_texts:
        raster_only = ctx.get("raster_only", False)
        add(
            "text_lock_verbatim",
            "warn" if raster_only else "pass",
            "no text labels were extracted from the inspection report (0 labels); the labels are either absent or embedded in raster pixels. Raster prompts instruct keeping all existing text pixels unchanged, and text lock is enforced by QA/feather-mask restore.",
        )
    else:
        add("text_lock_verbatim", "pass", "; ".join(text_evidence))

    # 4. language_lock_declared
    ll = bundle.get("language_lock") if isinstance(bundle.get("language_lock"), dict) else {}
    rule = str(ll.get("rule") or "")
    figure_langs = ll.get("figure_languages") if isinstance(ll.get("figure_languages"), dict) else {}
    lang_problems: List[str] = []
    rule_low = rule.lower()
    if not rule:
        lang_problems.append("language_lock.rule is missing/empty")
    else:
        for needle in ("original language", "verbatim", "never translate", "task.md is chinese"):
            if needle not in rule_low:
                lang_problems.append("language_lock.rule does not state '%s'" % needle)
    for fig in figures:
        name = fig.get("figure", "")
        if name not in figure_langs:
            lang_problems.append("figure_languages missing entry for %s" % name)
        prompt = str(fig.get("prompt") or "")
        restyle = str(fig.get("restyle_prompt") or "")
        for label, txt in (("prompt", prompt), ("restyle_prompt", restyle)):
            if "never translate" not in txt.lower():
                lang_problems.append("%s %s does not carry the language lock ('never translate')" % (name, label))
            if "original language" not in txt.lower():
                lang_problems.append("%s %s does not state 'original language'" % (name, label))
        langs = figure_langs.get(name, [])
        if isinstance(langs, list):
            for code in langs:
                if code in ("zh", "en", "ja", "ko") and code not in prompt and LANG_NAMES.get(code, "") not in prompt:
                    lang_problems.append("%s prompt does not declare language '%s'" % (name, code))
    if lang_problems:
        add("language_lock_declared", "fail", "; ".join(lang_problems[:10]))
    else:
        mapping_txt = ", ".join("%s=%s" % (f.get("figure"), figure_langs.get(f.get("figure"), [])) for f in figures)
        add(
            "language_lock_declared",
            "pass",
            'rule declares original-language verbatim lock ("...never translate because task.md is Chinese..."); declared figure_languages: %s; language-lock clause verified in %d/%d figure prompts and restyle prompts'
            % (mapping_txt, len(figures), len(figures)),
        )

    # 5. layout_geometry_declared (node count + orientation + aspect ratio)
    layout_problems: List[str] = []
    layout_warnings: List[str] = []
    layout_evidence: List[str] = []
    for fig in figures:
        name = fig.get("figure", "")
        fc = fig_ctx.get(name) or {}
        prompt = str(fig.get("prompt") or "")
        geo = fc.get("geometry") or {}
        node_count = fc.get("node_count")
        orient = geo.get("orientation")
        ar = geo.get("aspect_ratio")
        target = geo.get("target_size_px")
        vb = geo.get("viewbox_str")
        fig_missing: List[str] = []
        fig_warn: List[str] = []
        # node count
        if node_count:
            if ("exactly %d" % node_count) not in prompt:
                fig_missing.append("node count %d not declared ('exactly %d' missing)" % (node_count, node_count))
            if "node" not in prompt.lower():
                fig_missing.append("word 'node' missing")
        else:
            if "node/stage count" not in prompt and "node count" not in prompt:
                fig_missing.append("no node-count preservation instruction")
            else:
                fig_warn.append("node count unavailable from inspection; prompt instructs preserving the source count")
        # orientation
        if orient in ("horizontal", "vertical"):
            flow = "left-to-right" if orient == "horizontal" else "top-to-bottom"
            if ("Orientation: %s" % orient) not in prompt or flow not in prompt:
                fig_missing.append("orientation '%s' / '%s' not declared" % (orient, flow))
        else:
            if "layout orientation" not in prompt and "source layout orientation" not in prompt:
                fig_missing.append("no orientation preservation instruction")
            else:
                fig_warn.append("orientation unavailable from inspection; prompt instructs preserving the source orientation")
        # aspect ratio & target
        if ar and target:
            tw, th = target
            if ("aspect ratio %s" % ar) not in prompt:
                fig_missing.append("aspect ratio %s not declared" % ar)
            if ("%dx%d" % (tw, th)) not in prompt:
                fig_missing.append("target size %dx%d px not declared" % (tw, th))
        else:
            if "source raster's aspect ratio" in prompt or "source figure's aspect ratio" in prompt or "source aspect ratio" in prompt:
                fig_warn.append("aspect ratio unavailable from inspection; prompt instructs preserving the source aspect ratio")
            else:
                fig_missing.append("no aspect-ratio declaration or preservation instruction")
        if vb and ar and target and ("viewBox %s" % vb) not in prompt:
            fig_missing.append("source viewBox %s not declared" % vb)
        if fig_missing:
            layout_problems.append("%s: %s" % (name, "; ".join(fig_missing)))
        else:
            bits = []
            bits.append("node_count=%s" % (str(node_count) if node_count else "source-preserved"))
            bits.append("orientation=%s" % (orient or "source-preserved"))
            bits.append("aspect_ratio=%s" % (ar or "source-preserved"))
            if target:
                bits.append("target=%dx%d px" % (target[0], target[1]))
            if vb:
                bits.append("viewBox=%s" % vb)
            layout_evidence.append("%s: %s" % (name, ", ".join(bits)))
            if fig_warn:
                layout_warnings.append("%s: %s" % (name, "; ".join(fig_warn)))
    if layout_problems:
        add("layout_geometry_declared", "fail", " | ".join(layout_problems))
    elif layout_warnings:
        add("layout_geometry_declared", "warn", "; ".join(layout_evidence) + " | warnings: " + "; ".join(layout_warnings))
    else:
        add("layout_geometry_declared", "pass", "; ".join(layout_evidence))

    # 6. assets_enumerated_with_stage_bindings
    asset_problems: List[str] = []
    asset_evidence: List[str] = []
    required_assets = [a for a in (ctx.get("global_assets") or ctx.get("required_assets") or []) if isinstance(a, str)]
    spare_assets = [a for a in (ctx.get("spare_assets") or []) if isinstance(a, str)]
    mapping_required = [m for m in (ctx.get("mapping_required_assets") or []) if isinstance(m, dict)]
    mapping_unresolved = [m for m in (ctx.get("mapping_required_unresolved") or []) if isinstance(m, dict)]
    prompts_by_name = {str(f.get("figure") or ""): str(f.get("prompt") or "") for f in figures}
    assets_by_name = {}
    for f in figures:
        nm = str(f.get("figure") or "")
        assets_by_name[nm] = {
            (a.get("stage"), a.get("asset")) for a in (f.get("assets") or []) if isinstance(a, dict)
        }
    expected_total = 0
    for fig in figures:
        name = fig.get("figure", "")
        fc = fig_ctx.get(name) or {}
        prompt = str(fig.get("prompt") or "")
        expected = fc.get("assets") or []
        actual = fig.get("assets") if isinstance(fig.get("assets"), list) else []
        expected_keys = [(b["stage"], b["asset"], b["symbol_id"]) for b in expected]
        actual_keys = []
        for a in actual:
            if isinstance(a, dict):
                actual_keys.append((a.get("stage"), a.get("asset"), a.get("symbol_id")))
        if expected:
            expected_total += len(expected)
            if actual_keys != expected_keys:
                asset_problems.append("%s: figures[].assets %s does not match resolved bindings %s" % (name, actual_keys, expected_keys))
            missing_bits = []
            for b in expected:
                if b["asset"] not in prompt:
                    missing_bits.append('asset "%s" missing' % b["asset"])
                if b["stage"] not in prompt:
                    missing_bits.append('stage "%s" missing' % b["stage"])
                if b["symbol_id"] not in prompt:
                    missing_bits.append('symbol_id "%s" missing' % b["symbol_id"])
                occ = int(b.get("occurrences") or 1)
                if occ == 1:
                    if "one instance" not in prompt and "1 instance" not in prompt:
                        missing_bits.append('instance count for "%s" not declared' % b["asset"])
                else:
                    if ("%d instances" % occ) not in prompt and ("%d instance" % occ) not in prompt:
                        missing_bits.append('instance count %d for "%s" not declared' % (occ, b["asset"]))
            if missing_bits:
                asset_problems.append("%s: %s" % (name, "; ".join(missing_bits)))
            else:
                asset_evidence.append(
                    "%s: %s"
                    % (
                        name,
                        "; ".join('stage %s → %s (#%s, %s)' % (b["stage"], b["asset"], b["symbol_id"], "one instance" if int(b.get("occurrences") or 1) == 1 else ("%d instances" % int(b.get("occurrences") or 1))) for b in expected),
                    )
                )
        else:
            if "Assets" not in prompt and "assets" not in prompt:
                asset_problems.append("%s: prompt has no explicit 'Assets' declaration" % name)
            else:
                asset_evidence.append("%s: no stage bindings (prompt states no assets required)" % name)

    # Required assets = assets bound to the prompted figures (or applicable raw
    # assets_map entries when no mapping was supplied). Spare/unused assets from
    # prior turns are informational only and never fail the gate.
    if required_assets and expected_total == 0:
        asset_problems.append(
            "assets required for the prompted figures (%s) but no stage bindings could be resolved" % ", ".join(required_assets)
        )
    unplaced = [a for a in required_assets if not any(a in str(f.get("prompt") or "") for f in figures)]
    if unplaced:
        asset_problems.append("required asset(s) not enumerated in any figure prompt: %s" % ", ".join(unplaced))

    spare_note = ""
    if spare_assets:
        spare_note = " | spare assets present in input/mapping but not used by the prompted figures (informational, not required): %s" % ", ".join(spare_assets)
    if asset_problems:
        add("assets_enumerated_with_stage_bindings", "fail", " | ".join(asset_problems))
    elif expected_total == 0:
        add(
            "assets_enumerated_with_stage_bindings",
            "pass",
            "no asset bindings required for the prompted figures (assets_map/mapping empty or not applicable); prompts state 'No assets ...' for every figure" + spare_note,
        )
    else:
        add("assets_enumerated_with_stage_bindings", "pass", "; ".join(asset_evidence) + spare_note)

    # 6b. mapping_assets_included_for_prompted_figures: every asset binding that
    # --assets-mapping lists for a prompted figure (figure_bindings / used_in /
    # stage_mapping) MUST appear in that figure's prompt and figures[].assets.
    # Bindings for prior figures and spare assets are ignored, not required.
    mapping_missing: List[str] = []
    for item in mapping_required:
        m_fig, m_stage, m_asset = str(item.get("figure") or ""), str(item.get("stage") or ""), str(item.get("asset") or "")
        if m_fig not in prompts_by_name:
            continue
        prompt = prompts_by_name.get(m_fig, "")
        in_assets = (m_stage, m_asset) in assets_by_name.get(m_fig, set())
        if not in_assets or m_asset not in prompt or m_stage not in prompt:
            mapping_missing.append("%s: stage '%s' → '%s' not included in prompt/figures[].assets" % (m_fig, m_stage, m_asset))
    for item in mapping_unresolved:
        mapping_missing.append("unresolved mapping binding %s: stage '%s' → '%s'" % (item.get("figure"), item.get("stage"), item.get("asset")))
    if mapping_missing:
        add(
            "mapping_assets_included_for_prompted_figures",
            "fail",
            "assets_mapping lists bindings for prompted figures that are missing from the prompts: " + "; ".join(mapping_missing[:12]),
        )
    elif mapping_required:
        examples = "; ".join("%s: %s → %s" % (x["figure"], x["stage"], x["asset"]) for x in mapping_required[:8])
        add(
            "mapping_assets_included_for_prompted_figures",
            "pass",
            "assets_mapping bindings for prompted figures verified: %d/%d included in prompt + figures[].assets (%s); bindings for prior/other figures are not required"
            % (len(mapping_required), len(mapping_required), examples),
        )
    elif ctx.get("has_assets_mapping"):
        add(
            "mapping_assets_included_for_prompted_figures",
            "pass",
            "assets_mapping supplied but lists no bindings for the prompted figures (only prior/other figures or none); inherited stage rules, if any, were applied and validated by assets_enumerated_with_stage_bindings",
        )
    else:
        add(
            "mapping_assets_included_for_prompted_figures",
            "pass",
            "no --assets-mapping supplied; mapping-listed asset enforcement not applicable (raw assets_map bindings are validated by assets_enumerated_with_stage_bindings)",
        )

    # 7. no_fabricated_scientific_values
    fab_violations: List[str] = []
    total_numeric = 0
    total_sci = 0
    for fig in figures:
        name = fig.get("figure", "")
        fc = fig_ctx.get(name) or {}
        allowed_numbers = fc.get("allowed_numbers") or []
        allowed_content = fc.get("allowed_content") or []
        for key in ("prompt", "restyle_prompt", "negative_prompt"):
            text = fig.get(key)
            if not isinstance(text, str) or not text.strip():
                continue
            res = scan_prompt_values(text, ctx.get("known_paths") or [], allowed_numbers, allowed_content, [], "%s %s" % (name, key))
            total_numeric += res["numeric_count"]
            total_sci += res["scientific_count"]
            for v in res["violations"]:
                fab_violations.append("%s %s: %s" % (name, key, v))
        checklist_txt = "\n".join(str(x) for x in (fig.get("preservation_checklist") or []))
        if checklist_txt:
            res = scan_prompt_values(checklist_txt, ctx.get("known_paths") or [], allowed_numbers, allowed_content, [], "%s checklist" % name)
            total_numeric += res["numeric_count"]
            total_sci += res["scientific_count"]
            for v in res["violations"]:
                fab_violations.append("%s checklist: %s" % (name, v))
    # Series overview + contact sheet are scanned against the union whitelist.
    global_numbers = ctx.get("global_allowed_numbers") or []
    global_content = ctx.get("global_allowed_content") or []
    for key in ("series_prompt", "contact_sheet_prompt"):
        text = bundle.get(key)
        if isinstance(text, str) and text.strip():
            res = scan_prompt_values(text, ctx.get("known_paths") or [], global_numbers, global_content, [], key)
            total_numeric += res["numeric_count"]
            total_sci += res["scientific_count"]
            for v in res["violations"]:
                fab_violations.append("%s: %s" % (key, v))
    if fab_violations:
        add("no_fabricated_scientific_values", "fail", "unexpected scientific values not traceable to inputs: " + " | ".join(fab_violations[:12]))
    else:
        checked = ", ".join(str(f.get("figure")) for f in figures)
        add(
            "no_fabricated_scientific_values",
            "pass",
            "scanned %d numeric and %d scientific tokens across figure prompts/restyle/negative/checklists (%s), series_prompt and contact_sheet_prompt; every token traces to input labels, protected terms, or declared style/geometry values (0 fabricated, 0 untraceable units/formulas/comparisons)"
            % (total_numeric, total_sci, checked),
        )

    # 8. protected_terms_embedded_or_listed
    pt_problems: List[str] = []
    protected = bundle.get("protected_terms") if isinstance(bundle.get("protected_terms"), list) else []
    prompts_by_fig = {f.get("figure"): str(f.get("prompt") or "") for f in figures}
    series_prompt = str(bundle.get("series_prompt") or "")
    for term in protected:
        if not isinstance(term, dict):
            continue
        text = term.get("text")
        if not isinstance(text, str) or not text:
            continue
        src = str(term.get("source") or "")
        fig_sources = [s.strip()[len("figure:"):] for s in src.split(";") if s.strip().startswith("figure:")]
        for fname in fig_sources:
            if fname in prompts_by_fig:
                if text not in prompts_by_fig[fname]:
                    pt_problems.append('"%s" missing from figure prompt %s' % (text, fname))
            else:
                if text not in series_prompt:
                    pt_problems.append('"%s" source figure %s not in bundle and missing from series_prompt' % (text, fname))
        if "terms.csv" in src and not fig_sources:
            if text not in series_prompt:
                pt_problems.append('"%s" (terms.csv) missing from series_prompt' % text)
        if not fig_sources and "terms.csv" not in src:
            if text not in series_prompt:
                pt_problems.append('"%s" not sourced and missing from series_prompt' % text)
    # Canonical terms applied to a figure must also be embedded in that figure's prompt.
    for fig in figures:
        name = fig.get("figure", "")
        fc = fig_ctx.get(name) or {}
        prompt = str(fig.get("prompt") or "")
        for target in fc.get("canonical_texts") or []:
            if isinstance(target, str) and target and target not in prompt:
                pt_problems.append('canonical term "%s" missing from figure prompt %s' % (target, name))
    if pt_problems:
        add("protected_terms_embedded_or_listed", "fail", "; ".join(pt_problems[:12]))
    else:
        fig_sourced = [t["text"] for t in protected if isinstance(t, dict) and "figure:" in str(t.get("source") or "")]
        examples = ", ".join('"%s"' % t for t in fig_sourced[:8])
        add(
            "protected_terms_embedded_or_listed",
            "pass",
            "%d/%d protected terms embedded in their source figure prompts or listed in series_prompt (examples: %s); all terms.csv canonical targets embedded in applicable figure prompts or listed in series_prompt"
            % (len(protected), len(protected), examples),
        )

    # 9. image_generation_guidance
    ig = bundle.get("image_generation") if isinstance(bundle.get("image_generation"), dict) else {}
    usage = str(bundle.get("usage") or "")
    how = str(ig.get("how_to_invoke") or "")
    guidance_problems: List[str] = []
    if not isinstance(ig, dict) or not ig:
        guidance_problems.append("image_generation missing")
    else:
        branch = ig.get("recommended_branch")
        if branch not in VALID_BRANCHES:
            guidance_problems.append("invalid recommended_branch %r" % (branch,))
        if not isinstance(ig.get("recommended"), bool):
            guidance_problems.append("recommended is not a bool")
        if not isinstance(ig.get("available_resources"), list):
            guidance_problems.append("available_resources is not a list")
        low_how = how.lower()
        for needle, desc in (
            ("environment/resources.yaml", "probing environment/resources.yaml"),
            ("/app/work/gen/", "/app/work/gen/<figure>.png output naming"),
            ("never fabricate", "explicit no-fabrication rule"),
            ("deterministic svg", "deterministic SVG fallback"),
        ):
            if needle not in low_how:
                guidance_problems.append("how_to_invoke missing %s" % desc)
        if not how:
            guidance_problems.append("how_to_invoke is empty")
    low_usage = usage.lower()
    for needle, desc in (
        ("compile_series_prompt.py", "compile command"),
        ("/app/work/gen/", "generation output naming"),
        ("qa_series_consistency.py", "QA command"),
        ("feather-mask", "feather-mask composite restore"),
        ("run_pipeline.py", "finalize command"),
        ("--finalize-only", "--finalize-only"),
        ("never fabricate", "honest fallback"),
    ):
        if needle not in low_usage:
            guidance_problems.append("usage missing %s" % desc)
    for fig in figures:
        name = fig.get("figure", "")
        fc = fig_ctx.get(name) or {}
        expected_out = fc.get("output_path") or ""
        if expected_out and str(fig.get("prompt") or "") and expected_out not in usage and expected_out not in json.dumps(ig.get("per_figure_output") or {}):
            guidance_problems.append("output path %s for %s not declared in image_generation/usage" % (expected_out, name))
    if guidance_problems:
        add("image_generation_guidance", "fail", "; ".join(guidance_problems[:10]))
    else:
        branch = ig.get("recommended_branch")
        avail = ig.get("image_tool_available")
        add(
            "image_generation_guidance",
            "pass",
            "branch=%s (recommended=%s, image_tool_available=%s); how_to_invoke covers resources.yaml probing, runtime-only tool invocation, /app/work/gen/<figure>.png naming and deterministic fallback; usage covers compile -> tool discovery -> generate -> QA -> feather-mask composite restore -> run_pipeline.py --finalize-only -> honest fallback"
            % (branch, str(ig.get("recommended")).lower(), str(avail).lower()),
        )

    passed = not errors
    return {"passed": passed, "checks": checks, "errors": errors, "warnings": warnings}


# ---------------------------------------------------------------------------
# Bundle compilation
# ---------------------------------------------------------------------------


def _contract_paths_for_scan(inspection: Dict[str, Any]) -> List[str]:
    paths: List[str] = []
    for key in ("style_path", "assets_map_path", "terms_path", "reuse_config_path", "reuse_mapping_path"):
        v = inspection.get(key)
        if isinstance(v, str) and v:
            paths.append(v)
    for fig in inspection.get("series_figures") or []:
        if isinstance(fig, dict):
            for key in ("path",):
                if isinstance(fig.get(key), str):
                    paths.append(fig[key])
            for ref in fig.get("raster_refs") or []:
                if isinstance(ref, str):
                    paths.append(ref)
                elif isinstance(ref, dict):
                    p = ref.get("path") or ref.get("file")
                    if isinstance(p, str):
                        paths.append(p)
    for a in inspection.get("asset_figures") or []:
        if isinstance(a, dict) and isinstance(a.get("path"), str):
            paths.append(a["path"])
    for r in inspection.get("raster_inputs") or []:
        if isinstance(r, str):
            paths.append(r)
        elif isinstance(r, dict) and isinstance(r.get("path"), str):
            paths.append(r["path"])
    normalized = inspection.get("normalized_contract")
    if isinstance(normalized, dict):
        for item in normalized.get("files") or []:
            if isinstance(item, dict) and isinstance(item.get("path"), str):
                paths.append(item["path"])
            elif isinstance(item, str):
                paths.append(item)
    contract = inspection.get("output_contract")
    if isinstance(contract, dict):
        for key in ("files", "outputs", "expected_outputs", "required_files"):
            for item in contract.get(key) or []:
                if isinstance(item, str):
                    paths.append(item)
                elif isinstance(item, dict) and isinstance(item.get("path"), str):
                    paths.append(item["path"])
    out: List[str] = []
    for p in paths:
        if p and p not in out:
            out.append(p)
    return out


def _collect_content_strings(fig_infos: Sequence[Dict[str, Any]], protected_terms: Sequence[Dict[str, str]], terms: Sequence[Dict[str, str]]) -> List[str]:
    out: List[str] = []
    for fi in fig_infos:
        out.extend(fi["texts"])
        out.extend(fi["texts_to_render"])
        out.extend(fi.get("stage_ids") or [])
        out.extend(fi.get("ids") or [])
        out.append(fi["figure"])
        out.append(fi["stem"])
        for b in fi.get("assets") or []:
            out.extend([b.get("asset", ""), b.get("symbol_id", ""), Path(str(b.get("asset", ""))).stem])
    for t in protected_terms:
        out.append(t.get("text", ""))
    for term in terms:
        out.extend([term.get("source", ""), term.get("target", "")])
    return _dedupe_strings([s for s in out if isinstance(s, str) and s])


def compile_bundle(
    inspection: Dict[str, Any],
    inspection_path: str = "",
    style_config_path: str = "",
    assets_mapping_path: str = "",
    profile_path: str = "",
    task_md_path: str = "",
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Compile the prompt bundle and its gate context. Returns (bundle, ctx)."""
    warnings: List[str] = []
    case_id = _safe_str(inspection.get("case_id")) or "case"

    # Optional inputs ------------------------------------------------------
    style_config = None
    if style_config_path:
        style_config, err = _json_load(style_config_path)
        if err:
            warnings.append("--style-config not loaded (%s); falling back to inspection style_spec/defaults." % err)
    style_tokens, style_source = build_style_tokens(style_config, inspection, warnings)

    mapping = None
    if assets_mapping_path:
        mapping, err = _json_load(assets_mapping_path)
        if err:
            warnings.append("--assets-mapping not loaded (%s); falling back to inspection assets_map." % err)

    profile = None
    if profile_path:
        profile, err = _json_load(profile_path)
        if err:
            warnings.append("--profile not loaded (%s)." % err)

    task_info = {"present": False, "languages": [], "requires_image_generation": False}
    if task_md_path:
        p = Path(task_md_path)
        if p.exists() and p.is_file():
            try:
                task_text = p.read_text(encoding="utf-8", errors="replace")
                task_info = analyze_task_md(task_text)
            except Exception as exc:  # noqa: BLE001
                warnings.append("--task-md unreadable (%s): %s" % (task_md_path, exc))
        else:
            warnings.append("--task-md not found: %s" % task_md_path)
    if not task_info.get("present"):
        warnings.append("task.md not supplied/readable; language lock rule still applies and task_language is unknown.")

    terms = read_terms(inspection, warnings)

    contract_output_map = build_contract_output_map(inspection)
    fig_infos = collect_figure_infos(inspection, terms, contract_output_map, warnings)

    asset_figures = inspection.get("asset_figures") if isinstance(inspection.get("asset_figures"), list) else []
    asset_bindings, required_assets, spare_assets, mapping_required, unresolved_mapping, assets_source = resolve_assets(
        fig_infos, inspection, mapping, asset_figures, warnings
    )
    for fi in fig_infos:
        fi["assets"] = asset_bindings.get(fi["figure"], [])
    if spare_assets:
        warnings.append(
            "spare assets present in the input/mapping but not bound to any prompted figure (informational, not required in prompts): %s"
            % ", ".join(spare_assets)
        )

    # Terms that never apply to any label: keep protected, note as warning.
    used_sources = {m["source"] for fi in fig_infos for m in fi.get("term_mappings") or []}
    unused_targets = [t["target"] for t in terms if t["source"] not in used_sources]
    if unused_targets:
        warnings.append("terms.csv mapping(s) not matched in any figure label (their canonical targets are still protected): %s" % ", ".join(_dedupe_strings(unused_targets)))

    protected_terms = build_protected_terms(fig_infos, terms)
    for fi in fig_infos:
        fi["protected"] = _figure_protected_terms(fi, protected_terms)

    # Language lock --------------------------------------------------------
    figure_languages: Dict[str, List[str]] = {}
    for fi in fig_infos:
        figure_languages[fi["figure"]] = detect_languages(fi["texts"])
    mixed = [name for name, langs in figure_languages.items() if len([c for c in langs if c in ("zh", "en", "ja", "ko")]) > 1]
    language_lock = {
        "figure_languages": figure_languages,
        "rule": LANGUAGE_RULE,
        "task_language": task_info.get("languages") or [],
        "mixed_figures": mixed,
        "never_translate": True,
    }
    if not task_info.get("present"):
        language_lock["task_language"] = []

    # Raster inputs & branch ----------------------------------------------
    asset_names = [Path(str(r.get("asset", ""))).name for fi in fig_infos for r in fi.get("assets") or []]
    asset_names.extend(spare_assets)
    for a in asset_figures:
        if isinstance(a, dict) and isinstance(a.get("name"), str):
            asset_names.append(a["name"])
    raster_inputs = normalize_raster_inputs(inspection, asset_names)
    # A raster asset that is not bound to any prompted figure (e.g. a spare asset
    # left in the input dir from a prior turn) must not trigger the image-gen branch.
    required_asset_set = set(required_assets)
    raster_inputs = [r for r in raster_inputs if r.get("kind") != "asset" or Path(r["path"]).name in required_asset_set]
    for fi in fig_infos:
        for ref in fi.get("raster_refs") or []:
            if ref and ref not in [r["path"] for r in raster_inputs]:
                raster_inputs.append({"path": ref, "kind": "reference"})
    contract_info = analyze_contract(inspection)
    branch = decide_branch(raster_inputs, contract_info, task_info, profile, inspection)
    image_generation = build_image_generation(
        inspection, profile, raster_inputs, branch, fig_infos, warnings,
        required_assets=required_assets, spare_assets=spare_assets,
    )
    branch_name = image_generation["recommended_branch"]

    # Prompts --------------------------------------------------------------
    has_assets_map = bool(inspection.get("assets_map")) or bool(required_assets) or bool(spare_assets) or bool(asset_figures) or bool(mapping)
    figures_out: List[Dict[str, Any]] = []
    for fi in fig_infos:
        prompt = build_figure_prompt(fi, fig_infos, style_tokens, language_lock, fi["protected"], raster_inputs, style_source, has_assets_map)
        negative = build_negative_prompt(fi, style_tokens)
        restyle = build_restyle_prompt(fi, fig_infos, style_tokens, language_lock, fi["protected"], raster_inputs, style_source, has_assets_map)
        checklist = build_checklist(fi, style_tokens, branch_name, fi["protected"])
        geo = fi["geometry"]
        figures_out.append({
            "figure": fi["figure"],
            "figure_stem": fi["stem"],
            "figure_kind": fi["figure_kind"],
            "source_path": fi["path"],
            "prompt": prompt,
            "negative_prompt": negative,
            "restyle_prompt": restyle,
            "aspect_ratio": geo.get("aspect_ratio") or "",
            "target_size_px": geo.get("target_size_px") or [],
            "orientation": geo.get("orientation") or "",
            "node_count": fi.get("node_count"),
            "viewBox": geo.get("viewbox"),
            "texts": list(fi["texts"]),
            "texts_to_render": list(fi["texts_to_render"]),
            "term_mappings": list(fi.get("term_mappings") or []),
            "languages": list(language_lock["figure_languages"].get(fi["figure"], [])),
            "assets": [{"stage": b["stage"], "asset": b["asset"], "symbol_id": b["symbol_id"]} for b in fi.get("assets") or []],
            "output_path": fi["output_path"],
            "preservation_checklist": checklist,
        })

    series_prompt = build_series_prompt(case_id, fig_infos, protected_terms, style_tokens, language_lock, branch_name, has_assets_map)
    contact_sheet_prompt = build_contact_sheet_prompt(case_id, fig_infos, style_tokens)
    usage = build_usage(branch_name, case_id, fig_infos, GEN_DIR)

    # Gate context ---------------------------------------------------------
    known_paths = _contract_paths_for_scan(inspection)
    for fi in fig_infos:
        for p in (fi["path"], fi["output_path"], fi.get("contract_path") or ""):
            if p:
                known_paths.append(p)
    for a in required_assets + spare_assets:
        known_paths.append(a)
    for r in raster_inputs:
        known_paths.append(r["path"])
    for p in (style_config_path, assets_mapping_path, profile_path, task_md_path):
        if p:
            known_paths.append(p)
    known_paths = _dedupe_strings(known_paths)

    all_content = _collect_content_strings(fig_infos, protected_terms, terms)
    style_nums = style_numeric_strings(style_tokens)
    case_id_nums = _number_tokens(case_id)

    fig_ctx: Dict[str, Any] = {}
    global_numbers: List[str] = []
    global_content: List[str] = []

    def add_numbers(target: List[str], values: Sequence[Any]) -> None:
        for v in values:
            if v is None:
                continue
            for tok in _number_tokens(str(v)):
                if tok not in target:
                    target.append(tok)

    for fi in fig_infos:
        geo = fi["geometry"]
        content = _dedupe_strings(
            list(fi["texts"])
            + list(fi["texts_to_render"])
            + [fi["figure"], fi["stem"]]
            + list(fi.get("stage_ids") or [])
            + list(fi.get("ids") or [])
            + [m for m in fi.get("markers") or []]
            + [b["asset"] for b in fi.get("assets") or []]
            + [b["symbol_id"] for b in fi.get("assets") or []]
            + [Path(b["asset"]).stem for b in fi.get("assets") or []]
            + [t["text"] for t in fi["protected"]]
        )
        allowed_numbers: List[str] = []
        add_numbers(allowed_numbers, list(fi["texts"]) + list(fi["texts_to_render"]))
        for m in fi.get("term_mappings") or []:
            add_numbers(allowed_numbers, [m["source"], m["target"]])
        add_numbers(allowed_numbers, style_nums)
        if geo.get("viewbox_str"):
            add_numbers(allowed_numbers, geo["viewbox_str"].split())
        if geo.get("target_size_px"):
            add_numbers(allowed_numbers, geo["target_size_px"])
        if geo.get("ratio_tuple"):
            add_numbers(allowed_numbers, list(geo["ratio_tuple"]))
        if geo.get("raster_dims"):
            add_numbers(allowed_numbers, list(geo["raster_dims"]))
        if fi.get("node_count"):
            add_numbers(allowed_numbers, [fi["node_count"]])
        add_numbers(allowed_numbers, fi.get("stage_ids") or [])
        add_numbers(allowed_numbers, fi.get("ids") or [])
        add_numbers(allowed_numbers, fi.get("markers") or [])
        add_numbers(allowed_numbers, [fi["figure"], fi["stem"]])
        for b in fi.get("assets") or []:
            add_numbers(allowed_numbers, [b["asset"], b["symbol_id"], b.get("occurrences", 1)])
        if "0" not in allowed_numbers:
            allowed_numbers.append("0")
        fixture = {
            "figure": fi["figure"],
            "input_texts": list(fi["texts"]),
            "canonical_texts": list(fi["texts_to_render"]),
            "term_mappings": list(fi.get("term_mappings") or []),
            "geometry": geo,
            "node_count": fi.get("node_count"),
            "assets": list(fi.get("assets") or []),
            "output_path": fi["output_path"],
            "allowed_numbers": allowed_numbers,
            "allowed_content": content,
        }
        fig_ctx[fi["figure"]] = fixture
        global_numbers.extend(n for n in allowed_numbers if n not in global_numbers)
        global_content.extend(c for c in content if c not in global_content)
    for n in case_id_nums:
        if n not in global_numbers:
            global_numbers.append(n)
    for n in style_nums:
        if n not in global_numbers:
            global_numbers.append(n)
    for c in [case_id] + [t["text"] for t in protected_terms]:
        if isinstance(c, str) and c and c not in global_content:
            global_content.append(c)

    ctx: Dict[str, Any] = {
        "case_id": case_id,
        "figure_order": [fi["figure"] for fi in fig_infos],
        "figures": fig_ctx,
        "protected_terms": protected_terms,
        "global_assets": required_assets,
        "required_assets": required_assets,
        "spare_assets": spare_assets,
        "mapping_required_assets": mapping_required,
        "mapping_required_unresolved": unresolved_mapping,
        "has_assets_mapping": bool(isinstance(mapping, dict) and mapping),
        "global_allowed_numbers": global_numbers,
        "global_allowed_content": global_content,
        "has_assets_map": has_assets_map,
        "raster_only": bool(fig_infos) and all(fi["figure_kind"] == "raster" for fi in fig_infos),
        "known_paths": known_paths,
        "style_tokens": style_tokens,
        "style_numeric_values": style_nums,
        "branch": branch_name,
        "warnings": list(warnings),
    }

    bundle: Dict[str, Any] = {
        "schema_version": BUNDLE_SCHEMA,
        "case_id": case_id,
        "language_lock": language_lock,
        "protected_terms": protected_terms,
        "style_tokens": style_tokens,
        "image_generation": image_generation,
        "figures": figures_out,
        "series_prompt": series_prompt,
        "contact_sheet_prompt": contact_sheet_prompt,
        "usage": usage,
        "prompt_gate": {"passed": False, "checks": [], "errors": [], "warnings": []},
        "warnings": list(warnings),
        "meta": {
            "generator": "compile_series_prompt.py",
            "bundle_schema": BUNDLE_SCHEMA,
            "inputs": {
                "inspection": inspection_path or None,
                "style_config": style_config_path or None,
                "assets_mapping": assets_mapping_path or None,
                "profile": profile_path or None,
                "task_md": task_md_path or None,
            },
            "style_source": style_source,
            "assets_source": assets_source,
            "required_assets": required_assets,
            "spare_assets": spare_assets,
            "mapping_required_assets": mapping_required,
            "branch": branch_name,
            "branch_source": branch.get("branch_source"),
            "raster_inputs": [dict(r) for r in raster_inputs],
            "output_contract_signals": contract_info,
            "task": task_info,
            "gen_dir": GEN_DIR,
            "max_generation_attempts": MAX_ATTEMPTS,
            "protected_term_count": len(protected_terms),
            "figure_count": len(fig_infos),
        },
    }
    bundle["prompt_gate"] = evaluate_prompt_gate(bundle, ctx)
    return bundle, ctx


# ---------------------------------------------------------------------------
# Output writers
# ---------------------------------------------------------------------------


def _write_prompt_text_files(
    prompts_dir: Path,
    bundle: Dict[str, Any],
    fig_infos: Sequence[Dict[str, Any]],
) -> List[str]:
    prompts_dir.mkdir(parents=True, exist_ok=True)
    written: List[str] = []
    branch = bundle["image_generation"]["recommended_branch"]
    case_id = bundle.get("case_id", "case")
    for fi in fig_infos:
        fig_out = next((f for f in bundle["figures"] if f["figure"] == fi["figure"]), None)
        if fig_out is None:
            continue
        safe_stem = re.sub(r"[^A-Za-z0-9_.\-]+", "_", fi["stem"]) or "figure"
        path = prompts_dir / (safe_stem + ".prompt.txt")
        lines: List[str] = []
        lines.append("# Prompt file: %s" % fi["figure"])
        lines.append("# case: %s" % case_id)
        lines.append("# branch: %s" % branch)
        lines.append("# aspect_ratio: %s | target_size_px: %s | orientation: %s | node_count: %s" % (
            fig_out.get("aspect_ratio") or "unknown",
            "x".join(str(x) for x in fig_out.get("target_size_px") or []) or "unknown",
            fig_out.get("orientation") or "unknown",
            fig_out.get("node_count") if fig_out.get("node_count") is not None else "unknown",
        ))
        lines.append("# output_path: %s" % fig_out.get("output_path"))
        lines.append("")
        lines.append("===== PROMPT =====")
        lines.append(fig_out["prompt"])
        lines.append("")
        lines.append("===== NEGATIVE PROMPT =====")
        lines.append(fig_out["negative_prompt"])
        lines.append("")
        lines.append("===== RESTYLE PROMPT (image-to-image; conditioned on the original input image) =====")
        lines.append(fig_out["restyle_prompt"])
        lines.append("")
        lines.append("===== PRESERVATION CHECKLIST =====")
        for item in fig_out["preservation_checklist"]:
            lines.append("- [ ] " + item)
        lines.append("")
        path.write_text("\n".join(lines), encoding="utf-8")
        written.append(str(path))

    series_path = prompts_dir / "series.prompt.txt"
    s_lines: List[str] = []
    s_lines.append("# Series prompt file: %s" % case_id)
    s_lines.append("# branch: %s" % branch)
    s_lines.append("# figures: %s" % ", ".join(f["figure"] for f in bundle["figures"]))
    s_lines.append("")
    s_lines.append("===== SERIES OVERVIEW / STYLE SHEET PROMPT =====")
    s_lines.append(bundle["series_prompt"])
    s_lines.append("")
    s_lines.append("===== CONTACT SHEET PROMPT =====")
    s_lines.append(bundle["contact_sheet_prompt"])
    s_lines.append("")
    s_lines.append("===== OUTPUT NAMING =====")
    for fig_out in bundle["figures"]:
        s_lines.append("%s -> %s" % (fig_out["figure"], fig_out.get("output_path")))
    s_lines.append("")
    s_lines.append("===== SHARED NEGATIVE PROMPT =====")
    s_lines.append(bundle["figures"][0]["negative_prompt"].replace(bundle["figures"][0]["figure"], "<figure>") if bundle["figures"] else "Do not add extra text, watermarks, or invented scientific values.")
    s_lines.append("")
    series_path.write_text("\n".join(s_lines), encoding="utf-8")
    written.append(str(series_path))
    return written


def _summary(bundle: Dict[str, Any], prompts_out: Path, prompts_dir: Path, written: Sequence[str]) -> Dict[str, Any]:
    gate = bundle.get("prompt_gate") or {}
    return {
        "prompts_out": str(prompts_out),
        "prompt_gate": {
            "passed": bool(gate.get("passed")),
            "checks": len(gate.get("checks") or []),
            "errors": list(gate.get("errors") or []),
            "warnings": list(gate.get("warnings") or []),
        },
        "figures": [f.get("figure") for f in bundle.get("figures") or []],
        "language_lock": (bundle.get("language_lock") or {}).get("figure_languages", {}),
        "protected_terms_count": len(bundle.get("protected_terms") or []),
        "branch": (bundle.get("image_generation") or {}).get("recommended_branch"),
        "prompts_dir": str(prompts_dir),
        "prompt_files": list(written),
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Compile model-ready prompts for a scientific figure series (v3, series-prompt-bundle/v1).",
    )
    parser.add_argument("--inspection", required=True, help="Path to inspection_report.json (section 3.1 schema; v2/legacy files tolerated)")
    parser.add_argument("--style-config", default="", help="Optional reusable_style_config.json (canonical section 4 schema)")
    parser.add_argument("--assets-mapping", default="", help="Optional asset_stage_mapping.json (section 5 schema)")
    parser.add_argument("--profile", default="", help="Optional case_profile.json (image-generation resources / branch)")
    parser.add_argument("--task-md", default="", help="Optional task.md path")
    parser.add_argument("--out", required=True, help="Output prompts.json path")
    parser.add_argument("--prompts-dir", default="", help="Directory for per-figure *.prompt.txt and series.prompt.txt (default: <out parent>/prompts)")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    inspection_path = Path(args.inspection)
    if not inspection_path.exists() or not inspection_path.is_file():
        sys.stderr.write("ERROR: inspection report not found: %s\n" % inspection_path)
        return 1
    inspection, err = _json_load(inspection_path)
    if err or not isinstance(inspection, dict):
        sys.stderr.write("ERROR: could not parse inspection report (%s): %s\n" % (inspection_path, err or "not a JSON object"))
        return 1

    out_path = Path(args.out)
    prompts_dir = Path(args.prompts_dir) if args.prompts_dir else (out_path.parent / "prompts")

    bundle, ctx = compile_bundle(
        inspection,
        inspection_path=str(inspection_path),
        style_config_path=args.style_config,
        assets_mapping_path=args.assets_mapping,
        profile_path=args.profile,
        task_md_path=args.task_md,
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(bundle, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    written: List[str] = []
    try:
        written = _write_prompt_text_files(prompts_dir, bundle, [
            {
                "figure": f["figure"],
                "stem": f.get("figure_stem") or Path(f["figure"]).stem,
            }
            for f in bundle["figures"]
        ])
    except Exception as exc:  # noqa: BLE001 - still emit prompts.json + exit code on write failure
        bundle.setdefault("warnings", []).append("failed to write prompt txt files: %s" % exc)
        sys.stderr.write("WARNING: failed to write prompt txt files: %s\n" % exc)

    summary = _summary(bundle, out_path, prompts_dir, written)
    print(json.dumps(summary, ensure_ascii=False))

    passed = bool((bundle.get("prompt_gate") or {}).get("passed"))
    if not passed:
        sys.stderr.write("PROMPT GATE FAILED: %d error(s); see prompt_gate.errors in %s\n" % (len(summary["prompt_gate"]["errors"]), out_path))
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
