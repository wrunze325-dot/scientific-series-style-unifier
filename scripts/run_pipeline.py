#!/usr/bin/env python3
"""Single-command deterministic closed loop for the scientific figure series skill.

Pipeline:
  1. inspect  — parse inputs/contract, probe environment, write Step-1 bootstrap fallback
  2. unify    — deep style harmonisation, asset reuse, terms, reusable configs, PNG previews
  3. prompts  — compile structured image-generation prompt bundle + preservation hard gate
  4. qa       — structural + pixel-level cross-figure consistency QA + contact sheet
  5. validate — hard contract/content/consistency gate, refresh result.json
  6. finalize — merge QA/prompts/validation evidence, report.md, manifest.json

Usage:
  python3 run_pipeline.py --case-json /input/case.json [--task-md /input/task.md] \
      --input-root /input --output-dir /app/output --work-dir /app/work \
      [--reuse-config PATH] [--reuse-mapping PATH] [--no-png] [--strict] \
      [--finalize-only] [--skip-prompts] [--json]

Exit codes: 0 = completed & validation passed; 2 = completed but validation has
errors (result.json still written; inspect validation_report.json); 1 = fatal.
"""

import sys

sys.dont_write_bytecode = True

import argparse
import json
import os
import re
import shutil
import subprocess
import zlib
from pathlib import Path
from typing import Any, Dict, List, Optional

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from contract_engine import build_output_plan, build_manifest, final_artifact_audit, GENERATED_IMAGE_PATH_RE  # noqa: E402
from inspect_series import run_inspection, update_result_files  # noqa: E402
from series_common import (  # noqa: E402
    ensure_stdout_utf8,
    load_json_if_exists,
    sanitize_for_json,
    utc_now_iso,
    write_json,
)
from unify_series import unify_case  # noqa: E402


def _run_subprocess(cmd: List[str], cwd: Path, env: Dict[str, str], timeout: int = 300) -> Dict[str, Any]:
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
        return {"cmd": cmd, "returncode": proc.returncode, "stdout": (proc.stdout or "")[-6000:], "stderr": (proc.stderr or "")[-4000:]}
    except subprocess.TimeoutExpired:
        return {"cmd": cmd, "returncode": -9, "stdout": "", "stderr": f"timeout after {timeout}s"}
    except Exception as exc:  # noqa: BLE001
        return {"cmd": cmd, "returncode": -1, "stdout": "", "stderr": f"{type(exc).__name__}: {exc}"}


def _first_existing(paths: List[Any]) -> Optional[Path]:
    for p in paths:
        if p and Path(p).exists():
            return Path(p)
    return None


def _copy_prompt_bundle(work_dir: Path, output_dir: Path, plan: Dict[str, Any]) -> List[str]:
    """Copy compiled prompts into /app/output (default prompts/ dir + contract paths)."""
    written: List[str] = []
    src = work_dir / "prompts.json"
    if not src.exists():
        return written
    data = load_json_if_exists(src)
    targets = [Path(p) for p in plan.get("prompts", []) or []]
    if output_dir / "prompts" / "prompts.json" not in targets:
        targets.insert(0, output_dir / "prompts" / "prompts.json")
    for t in targets:
        t.parent.mkdir(parents=True, exist_ok=True)
        if t.suffix.lower() == ".json":
            shutil.copyfile(src, t)
            written.append(str(t))
        else:
            # Human-readable prompt sheet for markdown/text targets.
            lines: List[str] = [f"# Image-generation prompt bundle — {data.get('case_id', '')}", "", f"Gate passed: {data.get('prompt_gate', {}).get('passed')}", ""]
            for fig in data.get("figures") or []:
                lines += [f"## {fig.get('figure')}", "", fig.get("prompt", ""), "", f"Negative prompt: {fig.get('negative_prompt', '')}", "", "---", ""]
            t.write_text("\n".join(lines), encoding="utf-8")
            written.append(str(t))
    # Per-figure prompt text files.
    pdir = output_dir / "prompts"
    src_pdir = work_dir / "prompts"
    if src_pdir.exists():
        pdir.mkdir(parents=True, exist_ok=True)
        for f in sorted(src_pdir.glob("*.txt")):
            shutil.copyfile(f, pdir / f.name)
            if str(pdir / f.name) not in written:
                written.append(str(pdir / f.name))
    return written


def _existing_is_bootstrap_only(output_dir: Path) -> bool:
    """True when result.json in output_dir is only the Step-1 bootstrap fallback."""
    res = load_json_if_exists(output_dir / "result.json")
    if isinstance(res, dict):
        if res.get("bootstrap_fallback") is True:
            return True
        if str(res.get("generation_method", "")).startswith("step1_bootstrap"):
            return True
    return False


_IMAGE_EXT_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp")


def _png_file_ok(path: Path) -> bool:
    try:
        if path.stat().st_size < 64:
            return False
        with open(path, "rb") as fh:
            head = fh.read(8)
        return head == b"\x89PNG\r\n\x1a\n"
    except OSError:
        return False


def _collect_generation_outputs(work_dir: Path, output_dir: Path) -> List[Dict[str, Any]]:
    """Collect real image-generation outputs left in <work>/gen (never guessed or fabricated)."""
    found: List[Dict[str, Any]] = []
    seen = set()
    for gd in (work_dir / "gen", output_dir / "gen"):
        if not gd.is_dir():
            continue
        for gp in sorted(gd.glob("*.png")):
            if not gp.is_file():
                continue
            key = gp.name.lower()
            if key in seen:
                continue
            seen.add(key)
            try:
                size = gp.stat().st_size
            except OSError:
                size = 0
            found.append({"name": gp.name, "stem": gp.stem, "path": str(gp), "bytes": size, "valid_png": _png_file_ok(gp), "source_dir": str(gd)})
    return found


def _png_visual_fraction(path: Path) -> Optional[float]:
    """Rough fraction of non-background pixels in an 8-bit PNG (stdlib only; None if undecodable).

    Used to ignore blank/near-empty generated candidates before delivery; QA re-measures the
    same files for its (warning-only) generated_images check.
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
    if not width or not height or bit_depth != 8 or interlace != 0 or color_type not in (0, 2, 3, 4, 6):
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
    step_y = max(1, height // 64)
    step_x = max(1, width // 64)
    samples: List[Any] = []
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
                    samples.append((0, 0, 0, 0))
                    continue
            elif color_type in (0, 4):
                r = g = b = line[o]
            else:
                pi = line[o] * 3
                if pi + 2 >= len(palette_bytes):
                    continue
                r, g, b = palette_bytes[pi], palette_bytes[pi + 1], palette_bytes[pi + 2]
            samples.append((r >> 4, g >> 4, b >> 4))
    if not samples:
        return None
    counts: Dict[Any, int] = {}
    for s in samples:
        counts[s] = counts.get(s, 0) + 1
    _bg, bg_count = max(counts.items(), key=lambda kv: kv[1])
    return 1.0 - (bg_count / float(len(samples)))


def _deliver_generation_outputs(gen_outputs: List[Dict[str, Any]], inspection: Dict[str, Any], output_dir: Path) -> None:
    """Deliver only non-blank real generated PNGs: copy them into output/gen and materialise
    contract-declared generated/ paths from them (never fabricated, never back-filled from
    deterministic previews). Runs BEFORE QA so contract checks see the delivered files."""
    for g in gen_outputs:
        if not g.get("valid_png"):
            continue
        frac = _png_visual_fraction(Path(g["path"]))
        if frac is not None and frac < 0.002:
            g["valid_png"] = False
            g["blank"] = True
            continue
        dst = output_dir / "gen" / g["name"]
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if Path(g["path"]).resolve() != dst.resolve():
                shutil.copyfile(g["path"], dst)
            g["output_path"] = str(dst)
        except OSError:
            g["output_path"] = ""
    for cf in (inspection.get("normalized_contract") or {}).get("files") or []:
        try:
            cpath = str(cf.get("path") or "") if isinstance(cf, dict) else ""
            cp = output_dir / cpath
            if not cpath or cp.exists() or cp.suffix.lower() not in _IMAGE_EXT_SUFFIXES:
                continue
            if not GENERATED_IMAGE_PATH_RE.search(cpath):
                continue
            cstem = cp.stem.lower()
            c_tokens = [t for t in re.split(r"[_\-\.\s]+", cstem) if t]
            match = None
            for g in gen_outputs:
                if not g.get("valid_png"):
                    continue
                gs = g["stem"].lower()
                if gs == cstem:
                    match = g
                    break
                g_tokens = [t for t in re.split(r"[_\-\.\s]+", gs) if t]
                # Only accept an exact token match or an added purely numeric index
                # (series_a.png <-> series_a_01.png); never a different figure stem.
                if g_tokens and c_tokens:
                    if g_tokens == c_tokens:
                        match = g
                        break
                    if len(g_tokens) < len(c_tokens) and c_tokens[:len(g_tokens)] == g_tokens and all(t.isdigit() for t in c_tokens[len(g_tokens):]):
                        match = g
                        break
                    if len(c_tokens) < len(g_tokens) and g_tokens[:len(c_tokens)] == c_tokens and all(t.isdigit() for t in g_tokens[len(c_tokens):]):
                        match = g
                        break
            if match:
                cp.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(match["path"], cp)
                g["contract_path"] = str(cp)
        except Exception:
            continue


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the complete figure-series unification pipeline (inspect → unify → prompts → QA → validate → finalize).")
    parser.add_argument("--case-json", required=True, help="Path to /input/case.json")
    parser.add_argument("--task-md", default="", help="Optional path to task.md")
    parser.add_argument("--input-root", default="", help="Input root directory (default: case.json parent)")
    parser.add_argument("--output-dir", default="/app/output", help="Output directory (default: /app/output)")
    parser.add_argument("--work-dir", default="/app/work", help="Work directory (default: /app/work)")
    parser.add_argument("--reuse-config", default="", help="Existing reusable_style_config.json (or directory)")
    parser.add_argument("--reuse-mapping", default="", help="Existing asset_stage_mapping.json (or directory)")
    parser.add_argument("--no-png", action="store_true", help="Disable PNG preview rendering")
    parser.add_argument("--strict", action="store_true", help="Pass --strict to QA and validation gates")
    parser.add_argument("--finalize-only", action="store_true", help="Skip inspect/unify; rerun prompts, QA, validation and finalize on existing outputs")
    parser.add_argument("--skip-prompts", action="store_true", help="Skip prompt bundle compilation")
    parser.add_argument("--no-bootstrap", action="store_true", help="Skip Step-1 bootstrap fallback outputs")
    parser.add_argument("--generation-method", default="", help="Override result.json generation_method (e.g. 'hybrid_imagegen+deterministic_svg_png' after a real image-model call).")
    parser.add_argument("--limitation", action="append", default=[], help="Extra honest limitation line(s) for result.json (repeatable).")
    parser.add_argument("--json", action="store_true", help="Print only the JSON summary")
    args = parser.parse_args()

    case_json = Path(args.case_json)
    if not case_json.exists():
        print(f"ERROR: case.json not found: {case_json}", file=sys.stderr)
        sys.exit(1)
    input_root = Path(args.input_root) if args.input_root else case_json.parent
    output_dir = Path(args.output_dir)
    work_dir = Path(args.work_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    task_md = Path(args.task_md) if args.task_md else None
    reuse_config = Path(args.reuse_config) if args.reuse_config else None
    reuse_mapping = Path(args.reuse_mapping) if args.reuse_mapping else None
    child_env = dict(os.environ)
    child_env["PYTHONDONTWRITEBYTECODE"] = "1"
    child_env["PYTHONIOENCODING"] = "utf-8"

    log: Dict[str, Any] = {"case_id": "", "started_at": utc_now_iso(), "steps": {}, "warnings": []}
    inspection_path = work_dir / "inspection_report.json"
    profile_path = work_dir / "case_profile.json"
    steps: Dict[str, Any] = log["steps"]

    # --finalize-only expects existing unified outputs. If the output directory has
    # no unified SVG figures (fresh/cleared dir), self-heal by running the full
    # pipeline instead of producing an empty result or failing.
    finalize_only = bool(args.finalize_only)
    if finalize_only:
        existing_svgs: List[Path] = []
        if output_dir.exists():
            for svg_cand in output_dir.rglob("*.svg"):
                if svg_cand.is_file() and not any(k in svg_cand.stem.lower() for k in ("overview", "contact", "combined", "sheet", "all")):
                    existing_svgs.append(svg_cand)
        if not existing_svgs:
            finalize_only = False
            log["finalize_only_fallback"] = "no existing unified SVG figures found; running full pipeline"
            log["warnings"].append("--finalize-only was requested but no existing unified figures were found; running the full pipeline (inspect + unify + prompts + QA + validate + finalize).")
        elif _existing_is_bootstrap_only(output_dir):
            # Step-1 fallback copies raw inputs into output/ — they are NOT unified results.
            finalize_only = False
            log["finalize_only_fallback"] = "existing outputs are only Step-1 bootstrap fallback copies; running full pipeline"
            log["warnings"].append("--finalize-only was requested but the existing outputs are only Step-1 bootstrap fallback copies (not yet style-harmonised); running the full pipeline (inspect + unify + prompts + QA + validate + finalize).")
        elif not (output_dir / "result.json").exists():
            # A deleted/corrupt result.json means the outputs are incomplete; self-heal.
            finalize_only = False
            log["finalize_only_fallback"] = "result.json is missing; running full pipeline"
            log["warnings"].append("--finalize-only was requested but result.json is missing; running the full pipeline (inspect + unify + prompts + QA + validate + finalize) to rebuild outputs consistently.")
        elif not args.no_png:
            prev_result = load_json_if_exists(output_dir / "result.json") or {}
            prev_pngs = [p for p in (prev_result.get("png_previews") or []) if isinstance(p, str)]
            missing_prev_pngs = [p for p in prev_pngs if not Path(p).exists() and not (output_dir / p).exists()]
            missing_sibling_pngs = (not prev_pngs) and any(not s.with_suffix(".png").exists() for s in existing_svgs)
            if missing_prev_pngs or missing_sibling_pngs:
                finalize_only = False
                log["finalize_only_fallback"] = "PNG previews are missing; running full pipeline"
                log["warnings"].append("--finalize-only was requested but recorded PNG previews are missing; running the full pipeline (inspect + unify + prompts + QA + validate + finalize) to regenerate them.")

    try:
        # ------------------------------------------------------------------
        # 1. Inspect (+ Step-1 bootstrap fallback)
        # ------------------------------------------------------------------
        if not finalize_only:
            inspection = run_inspection(
                case_json,
                task_md_path=task_md,
                input_root=input_root,
                output_dir=output_dir,
                reuse_config=reuse_config,
                reuse_mapping=reuse_mapping,
                bootstrap=not args.no_bootstrap,
                out_path=inspection_path,
                profile_out=profile_path,
            )
            steps["inspect"] = {"ok": True, "inspection_report": str(inspection_path), "case_profile": str(profile_path), "bootstrap": inspection.get("_bootstrap", {})}
            log["case_id"] = inspection.get("case_id", "")
        else:
            inspection = load_json_if_exists(inspection_path)
            if not isinstance(inspection, dict):
                inspection = run_inspection(
                    case_json,
                    task_md_path=task_md,
                    input_root=input_root,
                    output_dir=output_dir,
                    reuse_config=reuse_config,
                    reuse_mapping=reuse_mapping,
                    bootstrap=False,
                    out_path=inspection_path,
                    profile_out=profile_path,
                )
            steps["inspect"] = {"ok": True, "skipped": "finalize_only", "inspection_report": str(inspection_path)}
            log["case_id"] = inspection.get("case_id", "")

        # ------------------------------------------------------------------
        # 2. Unify
        # ------------------------------------------------------------------
        if not finalize_only:
            summary = unify_case(
                case_json,
                input_root=input_root,
                task_md=task_md,
                output_dir=output_dir,
                work_dir=work_dir,
                inspection_path=inspection_path if inspection_path.exists() else None,
                reuse_config=reuse_config,
                reuse_mapping=reuse_mapping,
                render_png=not args.no_png,
                merge_existing=True,
            )
            # Persist the reconciled inspection (style config + contract) for QA/validate/prompts.
            reconciled = dict(summary.get("report") or inspection)
            reconciled["output_contract"] = summary.get("report", {}).get("output_contract", inspection.get("output_contract", {}))
            reconciled["normalized_contract"] = summary.get("report", {}).get("normalized_contract", inspection.get("normalized_contract", {}))
            reconciled["style_spec"] = summary.get("style_cfg", inspection.get("style_spec"))
            reconciled["recommended_branch"] = inspection.get("recommended_branch", "deterministic_svg_png")
            reconciled.pop("_bootstrap", None)
            reconciled.pop("_profile", None)
            write_json(inspection_path, reconciled)
            inspection = reconciled
            steps["unify"] = {
                "ok": True,
                "figures": len(summary.get("figure_details") or []),
                "prior_figures_merged": summary.get("prior_figures_merged", []),
                "png_previews": len(summary.get("png_previews") or []),
                "assets_used": len(summary.get("assets_used") or {}),
                "terms_applied": len(summary.get("terms_applied") or []),
                "tools_used": summary.get("tools_used", []),
                "reuse_config_used": summary.get("reuse_config_used", False),
                "reuse_mapping_used": summary.get("reuse_mapping_used", False),
                "warnings": summary.get("warnings", []),
            }
        else:
            summary = {"case_id": inspection.get("case_id", ""), "warnings": [], "tools_used": []}
            steps["unify"] = {"ok": True, "skipped": "finalize_only"}

        plan = build_output_plan(inspection, output_dir, require_png=bool((inspection.get("normalized_contract") or {}).get("require_png", True)))
        style_cfg_path = _first_existing(plan.get("style_configs", []))
        mapping_path = _first_existing(plan.get("asset_mappings", []))
        result_path = output_dir / "result.json"

        # ------------------------------------------------------------------
        # 2b. Discover real supplementary image-generation outputs (never guessed)
        # ------------------------------------------------------------------
        gen_outputs = _collect_generation_outputs(work_dir, output_dir)

        # ------------------------------------------------------------------
        # 3. Prompt bundle compilation (image-generation branch readiness + hard gate)
        # ------------------------------------------------------------------
        prompts_summary: Dict[str, Any] = {}
        prompts_script = _THIS_DIR / "compile_series_prompt.py"
        if args.skip_prompts:
            steps["prompts"] = {"ok": True, "skipped": True}
        elif not prompts_script.exists():
            steps["prompts"] = {"ok": False, "skipped": "compile_series_prompt.py not present"}
            log["warnings"].append("compile_series_prompt.py not found; prompt bundle skipped")
        else:
            cmd = [
                sys.executable,
                str(prompts_script),
                "--inspection",
                str(inspection_path),
                "--out",
                str(work_dir / "prompts.json"),
                "--prompts-dir",
                str(work_dir / "prompts"),
            ]
            if style_cfg_path:
                cmd += ["--style-config", str(style_cfg_path)]
            if mapping_path:
                cmd += ["--assets-mapping", str(mapping_path)]
            if profile_path.exists():
                cmd += ["--profile", str(profile_path)]
            if task_md and task_md.exists():
                cmd += ["--task-md", str(task_md)]
            res = _run_subprocess(cmd, work_dir, child_env, timeout=120)
            prompts_written = _copy_prompt_bundle(work_dir, output_dir, plan) if (work_dir / "prompts.json").exists() else []
            pdata = load_json_if_exists(work_dir / "prompts.json") or {}
            gate = pdata.get("prompt_gate") if isinstance(pdata, dict) else {}
            prompts_summary = {
                "path": str(output_dir / "prompts" / "prompts.json"),
                "work_path": str(work_dir / "prompts.json"),
                "gate_passed": bool(gate.get("passed")) if isinstance(gate, dict) else False,
                "prompt_gate": gate if isinstance(gate, dict) else {},
                "figures": len(pdata.get("figures") or []) if isinstance(pdata, dict) else 0,
                "language_lock": pdata.get("language_lock", {}) if isinstance(pdata, dict) else {},
                "image_generation": pdata.get("image_generation", {}) if isinstance(pdata, dict) else {},
                "files": prompts_written,
            }
            steps["prompts"] = {"ok": res["returncode"] in (0, 2), "returncode": res["returncode"], "gate_passed": prompts_summary["gate_passed"], "files": prompts_written, "stderr": res["stderr"][-1000:] if res["returncode"] not in (0, 2) else ""}
            if res["returncode"] == 2:
                log["warnings"].append("Prompt gate reported hard failures; deterministic SVG/PNG path still completed.")
            elif res["returncode"] not in (0, 2):
                log["warnings"].append(f"Prompt compilation exited {res['returncode']}: {res['stderr'][-300:]}")

        # If result.json is missing (e.g. --finalize-only on outputs without metadata),
        # rebuild a provisional result from existing artifacts so QA/validate can run.
        if not result_path.exists():
            try:
                update_result_files(
                    inspection,
                    output_dir,
                    work_dir=work_dir,
                    warnings=list(log.get("warnings") or []),
                )
            except Exception as exc:  # noqa: BLE001
                log["warnings"].append(f"provisional result rebuild failed: {exc}")

        # ------------------------------------------------------------------
        # 3b. Deliver supplementary image-generation outputs (non-blank real PNGs only)
        #     before QA so contract-declared generated/ paths exist when QA checks them.
        # ------------------------------------------------------------------
        _deliver_generation_outputs(gen_outputs, inspection, output_dir)

        # ------------------------------------------------------------------
        # 4. QA gate (structural + pixel-level visual consistency + contact sheet)
        # ------------------------------------------------------------------
        qa_script = _THIS_DIR / "qa_series_consistency.py"
        if qa_script.exists():
            qa_cmd = [
                sys.executable,
                str(qa_script),
                "--inspection",
                str(inspection_path),
                "--output-dir",
                str(output_dir),
                "--result-json",
                str(result_path),
                "--work-dir",
                str(work_dir),
            ]
            if style_cfg_path:
                qa_cmd += ["--style-config", str(style_cfg_path)]
            if mapping_path:
                qa_cmd += ["--assets-mapping", str(mapping_path)]
            if args.strict:
                qa_cmd += ["--strict"]
            qa_res = _run_subprocess(qa_cmd, work_dir, child_env, timeout=180)
            qa_report_path = _first_existing(plan.get("qa_reports", []) + [output_dir / "qa" / "qa_report.json"])
            qa_data = load_json_if_exists(qa_report_path) if qa_report_path else None
            steps["qa"] = {
                "ok": isinstance(qa_data, dict) and bool(qa_data.get("passed")),
                "returncode": qa_res["returncode"],
                "score": qa_data.get("score") if isinstance(qa_data, dict) else None,
                "passed": qa_data.get("passed") if isinstance(qa_data, dict) else None,
                "report": str(qa_report_path) if qa_report_path else "",
                "contact_sheet": qa_data.get("contact_sheet") if isinstance(qa_data, dict) else "",
                "stderr": qa_res["stderr"][-800:] if qa_res["returncode"] not in (0,) else "",
            }
        else:
            qa_data = None
            steps["qa"] = {"ok": False, "skipped": "qa_series_consistency.py not present"}
            log["warnings"].append("qa_series_consistency.py not found; QA skipped")

        # ------------------------------------------------------------------
        # 5. Validate gate (also refreshes result.json with QA + validation evidence)
        # ------------------------------------------------------------------
        finalize_only_existing_warnings: List[str] = []
        validate_script = _THIS_DIR / "validate_outputs.py"
        validation_summary: Optional[Dict[str, Any]] = None
        qa_summary: Optional[Dict[str, Any]] = None
        if qa_data:
            qa_summary = {
                "passed": bool(qa_data.get("passed")),
                "score": qa_data.get("score"),
                "checks": qa_data.get("checks", []),
                "errors": qa_data.get("errors", []),
                "warnings": qa_data.get("warnings", []),
                "visual_metrics": qa_data.get("visual_metrics", {}),
                "report_path": steps["qa"].get("report", ""),
            }
        if validate_script.exists():
            val_cmd = [
                sys.executable,
                str(validate_script),
                "--inspection",
                str(inspection_path),
                "--output-dir",
                str(output_dir),
                "--result-json",
                str(result_path),
                "--work-dir",
                str(work_dir),
                "--profile",
                str(profile_path),
                "--no-update-result",
            ]
            if style_cfg_path:
                val_cmd += ["--style-config", str(style_cfg_path)]
            if mapping_path:
                val_cmd += ["--mapping", str(mapping_path)]
            if steps.get("qa", {}).get("report"):
                val_cmd += ["--qa-report", steps["qa"]["report"]]
            if args.strict:
                val_cmd += ["--strict"]
            val_res = _run_subprocess(val_cmd, work_dir, child_env, timeout=180)
            val_report_path = _first_existing(plan.get("validations", []) + [output_dir / "validation_report.json"])
            val_data = load_json_if_exists(val_report_path) if val_report_path else None
            if isinstance(val_data, dict):
                validation_summary = {
                    "passed": bool(val_data.get("passed")),
                    "errors": val_data.get("errors", []),
                    "warnings": val_data.get("warnings", []),
                    "checks": val_data.get("checks", {}),
                    "figures_checked": val_data.get("figures_checked", 0),
                    "contract_files_checked": val_data.get("contract_files_checked", 0),
                    "report_path": str(val_report_path),
                }
            steps["validate"] = {
                "ok": isinstance(val_data, dict) and bool(val_data.get("passed")),
                "returncode": val_res["returncode"],
                "passed": val_data.get("passed") if isinstance(val_data, dict) else None,
                "errors": val_data.get("errors", []) if isinstance(val_data, dict) else [],
                "warnings": val_data.get("warnings", []) if isinstance(val_data, dict) else [],
                "report": str(val_report_path) if val_report_path else "",
                "stderr": val_res["stderr"][-800:] if val_res["returncode"] not in (0,) else "",
            }
        else:
            steps["validate"] = {"ok": False, "skipped": "validate_outputs.py not present"}
            log["warnings"].append("validate_outputs.py not found; validation skipped")

        # ------------------------------------------------------------------
        # 6. Finalize result.json / report.md / manifest.json
        # ------------------------------------------------------------------
        existing_result = load_json_if_exists(result_path) or {}
        final_limitations: List[str] = list(existing_result.get("limitations") or [])
        for extra_lim in (args.limitation or []):
            extra_lim = str(extra_lim).strip()
            if extra_lim and extra_lim not in final_limitations:
                final_limitations.append(extra_lim)
        valid_gen = [g for g in gen_outputs if g.get("valid_png")]
        final_generation_method = (args.generation_method or "").strip() or str(existing_result.get("generation_method") or "")
        if not final_generation_method:
            final_generation_method = "deterministic_svg_style_unification+png_preview"
        if (args.generation_method or "").strip() == "" and valid_gen and final_generation_method.startswith("deterministic"):
            final_generation_method = "hybrid_imagegen+deterministic_svg_png"
        gen_fields = {
            "image_generation_outputs": [g.get("output_path") or g.get("contract_path") or g.get("path") for g in valid_gen],
            "image_generation_summary": {
                "detected": len(gen_outputs),
                "valid_png": len(valid_gen),
                "used_as_primary_deliverable": False,
                "note": "Supplementary image-model outputs detected in <work>/gen; deterministic unified SVG + real PNG previews remain the primary deliverables.",
            },
        } if gen_outputs else {}
        all_warnings: List[str] = []
        for w in list(existing_result.get("warnings") or []) + list(summary.get("warnings") or []) + list(log.get("warnings") or []) + list((qa_summary or {}).get("warnings") or []) + list((validation_summary or {}).get("warnings") or []):
            if w and w not in all_warnings:
                all_warnings.append(w)
        tools_used = sorted(set(list(existing_result.get("tools_used") or []) + list(summary.get("tools_used") or [])))
        result = update_result_files(
            inspection,
            output_dir,
            work_dir=work_dir,
            validation_summary=validation_summary,
            qa_summary=qa_summary,
            prompts_summary=prompts_summary,
            profile=load_json_if_exists(profile_path) if profile_path.exists() else None,
            tools_used=tools_used,
            warnings=all_warnings,
            limitations=final_limitations,
            generation_method=final_generation_method,
        )
        if gen_fields:
            result.update(gen_fields)
            for rp in (plan.get("results") or [result_path]):
                try:
                    write_json(Path(rp), result)
                except OSError:
                    pass
        # Copy final prompts path into result if contract requires prompt_bundle.
        for pp in plan.get("prompts", []):
            if Path(pp).exists() and not result.get("prompt_bundle"):
                result["prompt_bundle"] = str(pp)
        final_manifest = build_manifest(output_dir, {"case_id": inspection.get("case_id", "")})
        for mp in plan.get("manifests", []) or [output_dir / "manifest.json"]:
            write_json(Path(mp), final_manifest)

        # Final artifact audit (post-finalize): every contract file & result path must exist.
        audit_errors, audit_warnings, final_artifacts = final_artifact_audit(result, inspection.get("normalized_contract") or {}, output_dir)
        if audit_errors or audit_warnings:
            val_report_paths = [Path(p) for p in plan.get("validations", []) or [output_dir / "validation_report.json"]]
            for vp in val_report_paths:
                d = load_json_if_exists(vp)
                if isinstance(d, dict):
                    errs = list(d.get("errors") or [])
                    for e in audit_errors:
                        if e not in errs:
                            errs.append(e)
                    warns = list(d.get("warnings") or [])
                    for w in audit_warnings:
                        if w not in warns:
                            warns.append(w)
                    d["errors"] = errs
                    d["warnings"] = warns
                    d["passed"] = len(errs) == 0
                    d["artifact_checks"] = dict(d.get("artifact_checks") or {}, final=final_artifacts)
                    write_json(vp, d)
            if validation_summary is None:
                validation_summary = {"passed": True, "errors": [], "warnings": [], "checks": {}}
            validation_summary["errors"] = list(dict.fromkeys(list(validation_summary.get("errors") or []) + audit_errors))
            validation_summary["warnings"] = list(dict.fromkeys(list(validation_summary.get("warnings") or []) + audit_warnings))
            validation_summary["passed"] = len(validation_summary["errors"]) == 0
            for w in audit_warnings:
                if w not in all_warnings:
                    all_warnings.append(w)
            result = update_result_files(
                inspection,
                output_dir,
                work_dir=work_dir,
                validation_summary=validation_summary,
                qa_summary=qa_summary,
                prompts_summary=prompts_summary,
                profile=load_json_if_exists(profile_path) if profile_path.exists() else None,
                tools_used=tools_used,
                warnings=all_warnings,
                limitations=final_limitations,
                generation_method=final_generation_method,
            )
            if gen_fields:
                result.update(gen_fields)
                for rp in (plan.get("results") or [result_path]):
                    try:
                        write_json(Path(rp), result)
                    except OSError:
                        pass
            final_manifest = build_manifest(output_dir, {"case_id": inspection.get("case_id", "")})
            for mp in plan.get("manifests", []) or [output_dir / "manifest.json"]:
                write_json(Path(mp), final_manifest)
        steps["finalize"] = {"ok": True, "result_json": str(result_path), "manifest": str(output_dir / "manifest.json"), "output_files": final_manifest.get("file_count", 0), "final_audit_errors": audit_errors, "final_audit_warnings": audit_warnings}

        passed = bool(validation_summary.get("passed")) if validation_summary is not None else False
        log["finished_at"] = utc_now_iso()
        log["passed"] = passed
        log["summary"] = {
            "case_id": inspection.get("case_id", ""),
            "status": "completed",
            "passed": passed,
            "output_dir": str(output_dir),
            "work_dir": str(work_dir),
            "figures": len(result.get("unified_figures") or []),
            "png_previews": len(result.get("png_previews") or []),
            "assets_used": len(result.get("assets_used") or {}),
            "terms_applied": len(result.get("terms_applied") or []),
            "validation": {"passed": (validation_summary or {}).get("passed"), "errors": (validation_summary or {}).get("errors", []), "warnings": (validation_summary or {}).get("warnings", [])},
            "qa": {"passed": (qa_summary or {}).get("passed"), "score": (qa_summary or {}).get("score")},
            "prompts": {"gate_passed": prompts_summary.get("gate_passed"), "path": prompts_summary.get("path")},
            "contact_sheet": result.get("contact_sheet", ""),
            "result_json": str(result_path),
            "report_md": result.get("report_path", ""),
            "warnings": all_warnings,
        }
        write_json(work_dir / "pipeline_log.json", log)

        if args.json:
            print(json.dumps(sanitize_for_json(log["summary"]), ensure_ascii=False, indent=2))
        else:
            s = log["summary"]
            print(f"[pipeline] case={s['case_id']} status=completed passed={s['passed']}")
            print(f"[pipeline] figures={s['figures']} png={s['png_previews']} assets={s['assets_used']} terms={s['terms_applied']}")
            print(f"[pipeline] validation passed={s['validation']['passed']} errors={len(s['validation']['errors'])} warnings={len(s['validation']['warnings'])}")
            print(f"[pipeline] qa passed={s['qa']['passed']} score={s['qa']['score']}; prompt gate passed={s['prompts']['gate_passed']}")
            print(f"[pipeline] result={s['result_json']}")
            if s["validation"]["errors"]:
                print("[pipeline] validation errors:")
                for e in s["validation"]["errors"][:12]:
                    print(f"  - {e}")
            if s["warnings"]:
                print(f"[pipeline] warnings: {len(s['warnings'])} (see pipeline_log.json)")
        if not passed:
            sys.exit(2)
        sys.exit(0)
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        import traceback

        traceback.print_exc()
        log["finished_at"] = utc_now_iso()
        log["fatal_error"] = f"{type(exc).__name__}: {exc}"
        try:
            write_json(work_dir / "pipeline_log.json", log)
        except Exception:
            pass
        print(f"ERROR: pipeline failed: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
