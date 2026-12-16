#!/usr/bin/env python3
"""Step 3b — hard validation gate for unified series outputs, reusable configs and result.json.

Checks output_contract completeness/types, cross-figure style consistency,
scientific content preservation, asset placement, PNG previews, reusable configs
and result integrity. Writes validation_report.json and refreshes result.json with
the validation (and QA, when present) evidence.

Usage:
  python3 validate_outputs.py --inspection /app/work/inspection_report.json \
      --output-dir /app/output [--result-json /app/output/result.json] \
      [--qa-report /app/output/qa/qa_report.json] [--report /app/output/validation_report.json]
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

from contract_engine import build_output_plan, final_artifact_audit  # noqa: E402
from inspect_series import update_result_files  # noqa: E402
from series_checks import compute_checks  # noqa: E402
from series_common import (  # noqa: E402
    ensure_stdout_utf8,
    load_json_if_exists,
    sanitize_for_json,
    utc_now_iso,
    write_json,
)


def main() -> None:
    ensure_stdout_utf8()
    parser = argparse.ArgumentParser(description="Validate unified scientific figure series outputs.")
    parser.add_argument("--inspection", required=True, help="Path to inspection_report.json")
    parser.add_argument("--output-dir", required=True, help="Output directory")
    parser.add_argument("--result-json", default="", help="Path to result.json (default: <output-dir>/result.json)")
    parser.add_argument("--qa-report", default="", help="Path to qa_report.json")
    parser.add_argument("--style-config", default="", help="Path to reusable_style_config.json")
    parser.add_argument("--mapping", default="", help="Path to asset_stage_mapping.json")
    parser.add_argument("--report", default="", help="Path to write validation_report.json")
    parser.add_argument("--work-dir", default="", help="Work directory (for case_profile / prompts)")
    parser.add_argument("--profile", default="", help="Path to case_profile.json")
    parser.add_argument("--strict", action="store_true", help="Treat warnings as failures")
    parser.add_argument("--no-update-result", action="store_true", help="Do not refresh result.json")
    args = parser.parse_args()

    inspection = load_json_if_exists(Path(args.inspection))
    if not isinstance(inspection, dict):
        print(f"ERROR: cannot read inspection report: {args.inspection}", file=sys.stderr)
        sys.exit(1)
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    result_path = Path(args.result_json) if args.result_json else (output_dir / "result.json")
    result = load_json_if_exists(result_path)
    if not isinstance(result, dict):
        # Self-heal: rebuild a provisional result.json from existing outputs so the
        # gate can still validate them (e.g. --finalize-only / standalone validate).
        try:
            update_result_files(
                inspection,
                output_dir,
                work_dir=Path(args.work_dir) if args.work_dir else None,
                profile=load_json_if_exists(Path(args.profile)) if args.profile and Path(args.profile).exists() else None,
            )
            result = load_json_if_exists(result_path)
        except Exception as exc:  # noqa: BLE001
            print(f"WARN: could not rebuild provisional result.json: {exc}", file=sys.stderr)
    if not isinstance(result, dict):
        print(f"ERROR: result.json missing/unreadable at {result_path}", file=sys.stderr)
        sys.exit(1)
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

    profile_path = Path(args.profile) if args.profile else (Path(args.work_dir) / "case_profile.json" if args.work_dir else None)
    profile = load_json_if_exists(profile_path) if profile_path and profile_path.exists() else {}

    checks_result = compute_checks(inspection, result, output_dir, style_cfg=style_cfg, plan=plan, profile=profile)
    checks = checks_result["checks"]
    errors: List[str] = list(checks_result["errors"])
    warnings: List[str] = list(checks_result["warnings"])

    # QA report consistency gate.
    qa_report = None
    qa_candidates: List[Path] = []
    if args.qa_report:
        qa_candidates.append(Path(args.qa_report))
    qa_candidates.extend(Path(p) for p in plan.get("qa_reports", []))
    qa_candidates.append(output_dir / "qa" / "qa_report.json")
    for qp in qa_candidates:
        d = load_json_if_exists(qp)
        if isinstance(d, dict) and d.get("checks"):
            qa_report = d
            qa_path = qp
            break
    if qa_report is None:
        warnings.append("QA report not found; run qa_series_consistency.py for pixel-level visual consistency evidence")
    else:
        qa_fail = [c.get("id") for c in qa_report.get("checks", []) if c.get("status") == "fail"]
        if qa_report.get("passed") is False or qa_fail:
            errors.append(f"QA report reports failing checks: {qa_fail or qa_report.get('errors')}")

    # Explicit artifact existence checks for common result paths.
    # validation_report / manifest / report may be written by this gate or the
    # finalizer right after, so only record their status here (no warning).
    artifact_checks: Dict[str, Any] = {}
    late_artifacts = {"validation_report", "validation_report_path", "manifest", "report_path", "contact_sheet"}
    for key in ("reusable_style_config", "asset_stage_mapping", "validation_report", "qa_report", "prompt_bundle", "report_path", "manifest", "contact_sheet"):
        val = result.get(key)
        if isinstance(val, str) and val:
            exists = Path(val).exists()
            artifact_checks[key] = exists
            if not exists and key not in late_artifacts and key not in ("validation_report", "manifest", "report_path", "contact_sheet"):
                warnings.append(f"result.{key} points to missing file: {val}")
    for key in ("unified_figures", "png_previews"):
        vals = result.get(key)
        if isinstance(vals, list):
            missing = [v for v in vals if isinstance(v, str) and not Path(v).exists()]
            artifact_checks[key] = len(missing) == 0
            if missing:
                errors.append(f"result.{key} lists missing files: {missing}")
    # Contract expected files (also checked in validate_result_contract; surface clearly).
    # Validation-role files are written by this gate, so they are checked in the final audit.
    missing_contract = []
    for f in (inspection.get("normalized_contract") or {}).get("files") or []:
        if not f.get("required", True):
            continue
        if f.get("role") == "validation":
            continue
        if not (output_dir / f["path"]).exists():
            missing_contract.append(f["path"])
    artifact_checks["contract_files_missing"] = missing_contract
    if missing_contract:
        errors.append(f"Missing required contract files: {missing_contract}")

    # Deduplicate errors/warnings.
    errors = list(dict.fromkeys(errors))
    warnings = list(dict.fromkeys(warnings))
    if args.strict and warnings:
        errors.extend([f"[strict] {w}" for w in warnings])
    passed = len(errors) == 0

    check_map: Dict[str, Any] = {}
    for c in checks:
        check_map[c["id"]] = {"status": c["status"], "details": c["details"]}
    validation_report = {
        "schema_version": "series-validation/v1",
        "case_id": inspection.get("case_id", ""),
        "passed": passed,
        "errors": errors,
        "warnings": warnings,
        "checks": check_map,
        "figures_checked": len(checks_result.get("figures") or []),
        "contract_files_checked": sum(1 for f in (inspection.get("normalized_contract") or {}).get("files") or [] if f.get("required", True)),
        "artifact_checks": artifact_checks,
        "qa_report": str(qa_path) if qa_report is not None else "",
        "qa_passed": qa_report.get("passed") if isinstance(qa_report, dict) else None,
        "qa_score": qa_report.get("score") if isinstance(qa_report, dict) else None,
        "generated_at": utc_now_iso(),
    }
    validation_report = sanitize_for_json(validation_report)

    report_paths: List[Path] = []
    if args.report:
        report_paths.append(Path(args.report))
    for vp in plan.get("validations", []) or [output_dir / "validation_report.json"]:
        p = Path(vp)
        if p not in report_paths:
            report_paths.append(p)
    for rp in report_paths:
        write_json(rp, validation_report)

    validation_summary = {
        "passed": passed,
        "errors": errors,
        "warnings": warnings,
        "checks": {cid: v["status"] for cid, v in check_map.items()},
        "figures_checked": validation_report["figures_checked"],
        "contract_files_checked": validation_report["contract_files_checked"],
        "report_path": str(report_paths[0]),
    }
    qa_summary = None
    if isinstance(qa_report, dict):
        qa_summary = {
            "passed": bool(qa_report.get("passed")),
            "score": qa_report.get("score"),
            "checks": qa_report.get("checks", []),
            "errors": qa_report.get("errors", []),
            "warnings": qa_report.get("warnings", []),
            "visual_metrics": qa_report.get("visual_metrics", {}),
            "report_path": str(qa_path),
        }

    if not args.no_update_result:
        try:
            existing_warnings = list(result.get("warnings") or [])
            merged_warnings = list(dict.fromkeys(existing_warnings + [w for w in warnings if w not in existing_warnings]))
            updated_result = update_result_files(
                inspection,
                output_dir,
                work_dir=Path(args.work_dir) if args.work_dir else None,
                validation_summary=validation_summary,
                qa_summary=qa_summary,
                profile=profile if isinstance(profile, dict) and profile else None,
                warnings=merged_warnings,
            )
            # Final audit: validation report, report.md, manifest and all contract
            # files now exist on disk; re-verify result.json against the contract.
            audit_errors, audit_warnings, final_artifacts = final_artifact_audit(
                updated_result if isinstance(updated_result, dict) else (load_json_if_exists(result_path) or {}),
                inspection.get("normalized_contract") or {},
                output_dir,
            )
            artifact_checks["final"] = final_artifacts
            new_errors = [e for e in audit_errors if e not in errors]
            new_warnings = [w for w in audit_warnings if w not in warnings]
            if new_errors or new_warnings:
                errors.extend(new_errors)
                warnings.extend(new_warnings)
                if args.strict and new_warnings:
                    errors.extend([f"[strict] {w}" for w in new_warnings])
                passed = len(errors) == 0
                validation_report.update(
                    {
                        "passed": passed,
                        "errors": errors,
                        "warnings": warnings,
                        "artifact_checks": artifact_checks,
                        "contract_files_verified": sum(1 for f in (inspection.get("normalized_contract") or {}).get("files") or [] if f.get("required", True) and (output_dir / f["path"]).exists()),
                    }
                )
                for rp in report_paths:
                    write_json(rp, validation_report)
                validation_summary.update({"passed": passed, "errors": errors, "warnings": warnings})
                update_result_files(
                    inspection,
                    output_dir,
                    work_dir=Path(args.work_dir) if args.work_dir else None,
                    validation_summary=validation_summary,
                    qa_summary=qa_summary,
                    profile=profile if isinstance(profile, dict) and profile else None,
                    warnings=list(dict.fromkeys(merged_warnings + warnings)),
                )
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"result.json refresh failed: {exc}")
            print(f"WARN: could not refresh result.json: {exc}", file=sys.stderr)

    summary = {
        "case_id": validation_report["case_id"],
        "passed": passed,
        "errors": errors,
        "warnings": warnings,
        "figures_checked": validation_report["figures_checked"],
        "contract_files_checked": validation_report["contract_files_checked"],
        "checks": validation_report["checks"],
        "reports": [str(p) for p in report_paths],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if errors:
        sys.exit(1)


if __name__ == "__main__":
    main()
