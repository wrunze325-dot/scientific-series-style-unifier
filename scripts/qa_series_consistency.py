#!/usr/bin/env python3
"""Step 3a — cross-figure consistency QA gate (structural + pixel-level visual).

Computes a scored QA report over the produced series, verifies asset placement,
content preservation, palette/typography/stroke/marker consistency and real PNG
previews, and builds a labelled contact sheet of all figures.

Usage:
  python3 qa_series_consistency.py --inspection /app/work/inspection_report.json \
      --output-dir /app/output [--result-json /app/output/result.json] \
      [--report /app/output/qa/qa_report.json] \
      [--contact-sheet /app/output/qa/contact_sheet.png] [--strict]
"""

import sys

sys.dont_write_bytecode = True

import argparse
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

import svg_raster  # noqa: E402
from contract_engine import build_output_plan  # noqa: E402
from inspect_series import update_result_files  # noqa: E402
from series_checks import compute_checks, score_checks  # noqa: E402
from series_common import (  # noqa: E402
    ensure_stdout_utf8,
    load_json_if_exists,
    sanitize_for_json,
    sha256_file,
    utc_now_iso,
    write_json,
)

RECOMMENDATIONS = {
    "result_integrity": "Re-run `run_pipeline.py` so result.json is finalised with status=completed and real QA/validation evidence.",
    "contract_fields": "Inspect `inspection_report.json -> normalized_contract` and fill every required field/file; use `run_pipeline.py --finalize-only`.",
    "figure_outputs": "Re-run unification; check input SVG parse errors in `inspection_report.json`.",
    "figure_coverage": "Ensure every input figure is processed and prior multi-turn figures are merged.",
    "font_family_consistency": "Re-run `unify_series.py`; check for CSS/font declarations not covered (e.g. complex selectors) and remove leftover fonts.",
    "font_size_hierarchy": "Check text roles: only title/label/small canonical sizes should remain; verify sub/superscripts are in `<tspan>`, not standalone `<text>`.",
    "palette_compliance": "Find off-palette hex colours in the reported figures (e.g. gradients/stops) and re-run harmonisation.",
    "stroke_width_consistency": "Ensure every stroked element (including assets and connectors) uses the canonical stroke_width.",
    "marker_consistency": "Normalise all marker-start/mid/end references to `url(#unified_arrow)`.",
    "background_consistency": "Ensure each figure has a full-canvas background rect using the canonical background colour.",
    "text_color_contrast": "Use only canonical text colour or accent for highlighting; check dark-background contrast.",
    "content_preservation": "Restore missing texts/stages/images; terms.csv is the only allowed text transformation.",
    "asset_usage": "Verify `assets_map.json` keys match stage ids/labels and assets exist; check collisions and symbol/data-URI resolution.",
    "reusable_configs": "Regenerate `reusable_style_config.json` and `asset_stage_mapping.json` via `unify_series.py`.",
    "png_previews": "Ensure a rasteriser backend is available (PyMuPDF/CairoSVG/rsvg/PIL fallback) and re-render previews.",
    "visual_palette": "Check rendered PNGs for off-palette fills (e.g. unsupported SVG features or images) and harmonise them.",
    "visual_density": "Large ink-density differences between figures may indicate layout/asset placement issues; review the contact sheet.",
    "visual_scale": "PNG render scales differ noticeably across figures; target a consistent pixels-per-viewBox-unit factor.",
    "generated_images": "Inspect `/app/work/gen/*.png`; regenerate with locked prompts or fall back to deterministic SVG→PNG previews.",
}


def main() -> None:
    ensure_stdout_utf8()
    parser = argparse.ArgumentParser(description="Cross-figure consistency QA for a unified scientific figure series.")
    parser.add_argument("--inspection", required=True, help="Path to inspection_report.json")
    parser.add_argument("--output-dir", required=True, help="Output directory")
    parser.add_argument("--result-json", default="", help="Path to result.json (default: <output-dir>/result.json)")
    parser.add_argument("--style-config", default="", help="Path to reusable_style_config.json")
    parser.add_argument("--assets-mapping", default="", help="Path to asset_stage_mapping.json")
    parser.add_argument("--report", default="", help="Path to write qa_report.json")
    parser.add_argument("--contact-sheet", default="", help="Path for the labelled contact sheet PNG")
    parser.add_argument("--work-dir", default="", help="Work directory (for generated-image checks/profile)")
    parser.add_argument("--no-contact-sheet", action="store_true", help="Skip contact sheet composition")
    parser.add_argument("--strict", action="store_true", help="Exit non-zero when QA has any fail check")
    args = parser.parse_args()

    inspection = load_json_if_exists(Path(args.inspection))
    if not isinstance(inspection, dict):
        print(f"ERROR: cannot read inspection report: {args.inspection}", file=sys.stderr)
        sys.exit(1)
    output_dir = Path(args.output_dir)
    if not output_dir.is_absolute():
        output_dir = output_dir.resolve()
    result_path = Path(args.result_json) if args.result_json else (output_dir / "result.json")
    result = load_json_if_exists(result_path)
    if not isinstance(result, dict):
        # Self-heal: rebuild a provisional result.json from existing artifacts.
        try:
            update_result_files(inspection, output_dir, work_dir=Path(args.work_dir) if args.work_dir else None)
            result = load_json_if_exists(result_path)
        except Exception as exc:  # noqa: BLE001
            print(f"WARN: could not rebuild provisional result.json: {exc}", file=sys.stderr)
        if not isinstance(result, dict):
            print(f"WARN: result.json not found at {result_path}; QA will report missing result.", file=sys.stderr)
            result = {}
    plan = build_output_plan(inspection, output_dir, require_png=bool((inspection.get("normalized_contract") or {}).get("require_png", True)))
    style_cfg: Optional[Dict[str, Any]] = None
    if args.style_config and Path(args.style_config).exists():
        style_cfg = load_json_if_exists(Path(args.style_config))
    if not isinstance(style_cfg, dict):
        for sp in plan.get("style_configs", []):
            d = load_json_if_exists(Path(sp))
            if isinstance(d, dict) and d.get("palette"):
                style_cfg = d
                break
    if not isinstance(style_cfg, dict):
        style_cfg = inspection.get("style_spec") or {}

    prof_path = Path(args.work_dir) / "case_profile.json" if args.work_dir else None
    profile = load_json_if_exists(prof_path) if prof_path and prof_path.exists() else {}

    checks_result = compute_checks(inspection, result, output_dir, style_cfg=style_cfg, plan=plan, profile=profile, work_dir=Path(args.work_dir) if args.work_dir else None)
    checks = checks_result["checks"]
    errors = checks_result["errors"]
    warnings = checks_result["warnings"]
    score = score_checks(checks)

    # Contact sheet.
    contact_path: Optional[Path] = None
    if not args.no_contact_sheet:
        items = []
        fd_list = result.get("figure_details") or []
        for fd in fd_list:
            png_s = fd.get("output_png") or ""
            p = Path(png_s) if png_s and Path(png_s).is_absolute() else (output_dir / png_s if png_s else None)
            if p and p.exists():
                label = f"{fd.get('figure', p.stem)}  ·  {fd.get('orientation', '')}  ·  stages {fd.get('stage_count', '?')}  ·  texts {fd.get('text_count', '?')}"
                items.append((p, label))
        if not items:
            for f in checks_result.get("figures") or []:
                png_s = str(f.get("png_path") or "")
                p = Path(png_s) if png_s else None
                if p is not None and p.is_file():
                    items.append((p, f.get("figure", p.stem)))
        if items:
            target: Optional[Path] = None
            if args.contact_sheet:
                target = Path(args.contact_sheet)
            else:
                for cand in plan.get("overview_pngs") or []:
                    target = Path(cand)
                    break
                if target is None:
                    target = output_dir / "qa" / "contact_sheet.png"
            ok, meta = svg_raster.compose_contact_sheet(items, target, title=f"Series overview — {inspection.get('case_id', '')}")
            if ok:
                contact_path = target
                canon = output_dir / "qa" / "contact_sheet.png"
                if canon != target:
                    svg_raster.compose_contact_sheet(items, canon, title=f"Series overview — {inspection.get('case_id', '')}")
                if args.contact_sheet and target != canon:
                    pass
            else:
                warnings.append(f"Contact sheet not generated: {meta}")
        else:
            warnings.append("No PNG previews available to compose a contact sheet.")

    # Recommendations from non-pass checks.
    recs: List[str] = []
    for c in checks:
        if c.get("status") in ("fail", "warn"):
            rec = RECOMMENDATIONS.get(c.get("id", ""))
            if rec and rec not in recs:
                recs.append(rec)
    if not recs:
        recs.append("All consistency, preservation, asset and visual checks passed; deliver as-is.")

    passed = len(errors) == 0
    # `figures` is keyed by figure name so downstream consumers can look up per-figure
    # evidence directly (and it always covers every unified figure).
    fig_entries: Dict[str, Any] = {}
    vm_figs = (checks_result.get("visual_metrics") or {}).get("figures") or {}
    for f in checks_result.get("figures") or []:
        name = str(f.get("figure") or Path(str(f.get("path", ""))).name)
        entry = dict(f)
        entry["figure"] = name
        entry["visual_metrics"] = vm_figs.get(name, {})
        fig_entries[name] = entry
    for name, metrics in vm_figs.items():
        if name not in fig_entries:
            fig_entries[name] = {"figure": name, "visual_metrics": metrics}
    for fd in result.get("figure_details") or []:
        name = str(fd.get("figure") or Path(str(fd.get("output_svg", ""))).name)
        if name and name not in fig_entries:
            fig_entries[name] = {
                "figure": name,
                "path": fd.get("output_svg", ""),
                "png_path": fd.get("output_png", ""),
                "source": fd.get("source", "input"),
                "visual_metrics": vm_figs.get(name, {}),
            }
    report = {
        "schema_version": "series-qa/v1",
        "case_id": inspection.get("case_id", ""),
        "passed": passed,
        "score": score,
        "errors": errors,
        "warnings": warnings,
        "checks": checks,
        "figures": fig_entries,
        "visual_metrics": checks_result.get("visual_metrics", {}),
        "asset_metrics": checks_result.get("asset_metrics", {}),
        "contact_sheet": str(contact_path) if contact_path else "",
        "recommendations": recs,
        "engine": {"pymupdf": svg_raster._load_pymupdf() is not None, "pillow": _has_pil()},
        "generated_at": utc_now_iso(),
    }
    report = sanitize_for_json(report)

    report_paths: List[Path] = []
    if args.report:
        report_paths.append(Path(args.report))
    for qp in plan.get("qa_reports", []) or [output_dir / "qa" / "qa_report.json"]:
        p = Path(qp)
        if p not in report_paths:
            report_paths.append(p)
    for rp in report_paths:
        write_json(rp, report)

    summary = {
        "case_id": report["case_id"],
        "passed": passed,
        "score": score,
        "checks": {c["id"]: c["status"] for c in checks},
        "errors": errors,
        "warnings": warnings,
        "figures_measured": len(report["visual_metrics"].get("figures", {})),
        "contact_sheet": report["contact_sheet"],
        "reports": [str(p) for p in report_paths],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if args.strict and not passed:
        sys.exit(1)


def _has_pil() -> bool:
    try:
        import PIL  # noqa: F401

        return True
    except Exception:
        return False


if __name__ == "__main__":
    main()
