---
name: scientific-series-style-unifier
description: Unify the visual style (palette, typography, stroke weights, arrow markers, icons) of a series of scientific figures and reuse designated assets across figures while preserving scientific content, layout orientation and node counts; produces editable SVG, real PNG previews, reusable style/asset configs, an image-generation prompt bundle with a preservation gate, cross-figure QA evidence, and an output_contract-compliant /app/output/result.json.
---

# Scientific Figure Series — Asset Reuse & Style Unification

Use this skill when a task gives you a series of related scientific figures (existing, newly added, or to be replaced) plus style specifications, reusable asset SVGs/raster icons, a terminology table, and/or raster reference images, and asks for a visually unified series with reusable asset-mapping and style configuration.

The task is **consistency without content loss**: every figure must share one palette, font family/size hierarchy, stroke weight, corner radius and arrow style; designated assets must be reused in the right stages; scientific labels, units, node counts and flow orientation must stay intact; and the deliverables must satisfy the case's `output_contract`.

## Runtime paths (Harbor)

| Item | Path |
|---|---|
| Case input | `/input/case.json`, `/input/task.md`, `/input/inputs/series/...`, optional `/input/environment/resources.yaml` |
| Working dir | `/app/work` |
| Result dir | `/app/output` |
| Mandatory metadata | `/app/output/result.json` (`case_id` + all `output_contract` fields) |
| Skill root | `/skills/weekly-skill` |

All scripts are pure standard-library Python (Pillow/PyMuPDF are used only when present) and set `sys.dont_write_bytecode = True` themselves, so no `__pycache__` is left behind.

## Quick start — run this first (one command)

```bash
python3 /skills/weekly-skill/scripts/run_pipeline.py \
  --case-json /input/case.json \
  --task-md /input/task.md \
  --input-root /input \
  --output-dir /app/output \
  --work-dir /app/work
```

Run this command first for the editable, deterministic deliverables and preservation checks. It does not call an image model. Then check the current case and the Image-generation model branch below.

1. **Inspect** — parses `case.json`, `task.md`, `style.json`, `assets_map.json`, `terms.csv`, all SVGs/raster inputs; probes `environment/resources.yaml`, installed renderers/fonts and image-generation tools (names only, never secret values); normalises the `output_contract`; writes a **safe fallback `result.json`** in Step 1 so `/app/output` is never empty.
2. **Unify** — harmonises every figure (palette, typography, stroke width/caps/joins, corner radius, arrow marker, background; CSS `<style>`, inline `style="..."` and presentation attributes all handled), embeds/reuses assets collision-free in their designated stages (`<symbol>`+`<use>` for SVG assets, self-contained `<image>` data URI for raster assets, flat-colour raster icons recoloured to the palette), applies `terms.csv`, and renders real PNG previews.
3. **Prompts** — compiles a model-ready image-generation prompt bundle (`/app/work/prompts.json`, copied to `/app/output/prompts/`) with language lock, protected scientific terms, style tokens, per-figure/negative/restyle prompts, and a hard pre-generation gate (exit 0 pass / 2 fail).
4. **QA** — structural + pixel-level cross-figure consistency checks, asset-placement checks, content-preservation checks, and a labelled contact sheet (`/app/output/qa/contact_sheet.png`, `/app/output/qa/qa_report.json`).
5. **Validate** — hard contract/content/consistency gate; writes `validation_report.json` and refreshes `result.json` with QA + validation evidence.
6. **Finalize** — writes `report.md`, `manifest.json` and the final contract-filled `result.json`.

**How to finish (do not improvise):**

- Read the printed summary line (`passed=True/False`). Exit `0` means the deterministic checks passed, not that an image tool was called. If the actual case or contract calls for image generation, still follow the branch below. Exit `2`: read the validation report. If only genuine generated outputs are missing and a suitable authorized tool is available, follow the image branch before finalizing rather than repeating the deterministic pass. Exit `1` = fatal (e.g. `case.json` missing).
- **Never hand-edit `result.json` or the output SVGs.** Every change goes through the scripts (see the flags below).
- Do not run a second full pass when the first one exited 0.
- Useful flags: `--json` (machine-readable summary), `--strict` (fail on warnings too), `--no-png` only if PNG previews are truly unwanted, `--generation-method "..."` / `--limitation "..."` (record honest provenance/limits), `--finalize-only` (re-validate existing outputs after a real image-model call; auto-runs the full pipeline if outputs are missing or are only Step-1 bootstrap copies).

## What gets produced

Under `/app/output/` (exact paths follow the case `output_contract`; canonical defaults are also written):

- `series/series_*.svg` — unified, editable SVG figures (or contract-specified paths such as `figures/unified/*.svg`).
- `series/series_*.png` — real PNG previews rendered from the unified SVGs (or contract-specified paths).
- `reusable_style_config.json` — canonical palette, typography, stroke/corner/arrow rules and `_meta` provenance; consumed by `--reuse-config`.
- `asset_stage_mapping.json` — asset → symbol/data-URI → figure/stage bindings, occurrence counts and placements; consumed by `--reuse-mapping`.
- `prompts/prompts.json` + `prompts/*.prompt.txt` — image-generation prompt bundle + gate result.
- `qa/qa_report.json`, `qa/contact_sheet.png` — consistency score/checks and overview image.
- `validation_report.json`, `report.md`, `manifest.json` — gate evidence, human summary, artifact inventory.
- `result.json` — `case_id`, `status: "completed"`, every `output_contract` field with the required type and existing paths/values, plus evidence (`unified_figures`, `png_previews`, `figure_details`, `style_summary`, `assets_used`, `validation_passed`, `qa`, `generation_method`, `warnings`, `limitations`, …).

## Incremental new or replaced figures (multi-turn / reuse)

When a new figure is added to an already unified series, or one figure is replaced:

```bash
python3 /skills/weekly-skill/scripts/run_pipeline.py \
  --case-json /input/case.json --task-md /input/task.md --input-root /input \
  --output-dir /app/output --work-dir /app/work \
  --reuse-config /app/output/reusable_style_config.json \
  --reuse-mapping /app/output/asset_stage_mapping.json
```

- Confirmed rules persist: `--reuse-config` takes precedence over any new `style.json`. Even without the flags, a confirmed prior config already present in `/app/output` or `/app/work` (for the same case, never a Step-1 bootstrap fallback) is auto-detected and wins over a re-supplied `style.json`; the Quick start command above therefore already reuses confirmed rules on later turns.
- Previously unified figures already in `/app/output` are preserved and merged into `unified_figures`, `figure_count`, validation and QA (sorted naturally, e.g. `series_a..series_d`). Missing asset bindings for new stages are inherited from `--reuse-mapping` / the prior `asset_stage_mapping.json`.
- Assets used in earlier turns are cached under `/app/work/asset_cache`, so a later turn that does not resend `sample_tube.svg` etc. still resolves them.
- Standalone SVG/raster assets present in the input but **not** referenced by `assets_map.json` are treated as spare assets: only `series_*`/`fig_*`/`panel_*`-style figures (or SVGs with explicit `data-stage`/`stage_*` markers when no such figure exists) become figures. Unused spare assets are listed as `available_unused_assets` in the prompt bundle and never fail the gate.
- Re-running the same inputs with the emitted config is **idempotent**: SVG bytes are unchanged.
- To replace a figure, provide the new version under the same figure filename; it overwrites that output while the other figures and confirmed rules stay intact.

## Image-generation model branch

The official workflow uses image generation; judge the exact case and available tools before deciding which steps can run. Keep the deterministic SVG→PNG outputs as editable figures and exact previews. If this case requires generation and the runtime exposes a suitable authorized tool, perform the model step. If that requirement cannot be met, retain truthful partial deliverables and record the limitation instead of passing off a preview as model output:

1. Read `/app/work/case_profile.json` → `environment.image_generation` (`available`, `resources`, `env_var_names`, `cli_tools`, `python_modules`) and `recommended_branch`, plus `/app/work/prompts.json` → `prompt_gate`, `figures[*].prompt` / `restyle_prompt` / `negative_prompt`.
2. **If `available` is false and no image tool is exposed by your harness: stop here.** Do not hunt for models or credentials; do not fabricate images. The deterministic SVGs + real PNG previews are the final deliverables; `result.json.limitations` already records that a model was requested but none was detected. (A mere mention of "生图模型" in `task.md` does **not** make the branch available.)
3. If a model/tool **is** available, run the bundled bridge (it calls an OpenAI-compatible images endpoint discovered from the profile/env and exits immediately with `generated=false` when none is usable; retries ≤ 2):

```bash
python3 /skills/weekly-skill/scripts/generate_with_model.py \
  --profile /app/work/case_profile.json --prompts /app/work/prompts.json \
  --case-json /input/case.json --out-dir /app/work/gen
```

   If your harness exposes an image tool directly (MCP tool / CLI / SDK), you may call it instead with the compiled prompt and the original figure image, saving each result to `/app/work/gen/<figure-stem>.png`. Never spend more than ~2 tool calls on this step.
4. Re-run to register the results. Use the hybrid command below **only if the tool actually returned a reviewed, acceptable model result** for this run. Otherwise omit the hybrid method flag, keep the real deterministic artifacts, and record the unmet requirement or failure with `--limitation`:

```bash
python3 /skills/weekly-skill/scripts/run_pipeline.py \
  --case-json /input/case.json --task-md /input/task.md --input-root /input \
  --output-dir /app/output --work-dir /app/work --finalize-only \
  --generation-method "hybrid_imagegen+deterministic_svg_png" \
  --limitation "Optional image-generation outputs saved under /app/output/gen; deterministic SVG/PNG remain the primary deliverables."
```

   The pipeline keeps non-blank generated PNGs as **supplementary** outputs under `/app/output/gen/` (and materialises any contract-declared `generated/` path from them), lists them in `result.json.image_generation_outputs`, and ignores blank/failed candidates with a warning — they never fail validation. If non-target areas drift, restore original pixels outside the target region with a feather-mask composite; if tiny text is corrupted, keep the deterministic preview; disclose the real method in `generation_method`.

Keep intake folders specific to this case and run. Before registering candidates, isolate prior or unknown files, and only intake PNGs actually produced by an image tool for this figure in this run. Verify labels, units, stage count, orientation, and designated assets. A successful bridge exit alone is not evidence of an image call or acceptable image.

Full checklist: `references/image_generation_branch.md`.

## Non-negotiable rules

1. **Preserve scientific content.** Never invent, drop, translate, abbreviate or reorder labels, units, formulas, numbers, stage/node counts, node ids, or flow orientation. The only permitted text change is exact, boundary-safe substitution from `terms.csv` (or inline `terms` in `case.json`).
2. **Language lock.** If figure labels are English, keep them English even when `task.md` is Chinese (and vice versa / mixed labels stay mixed).
3. **No hardcoding.** Derive paths, `case_id`, assets, style rules and `output_contract` fields from `/input/*` at runtime.
4. **Honest reporting.** `status` in `result.json` is `"completed"` when the pipeline ran to completion; report real checks and limitations in `warnings`/`limitations`/`validation_report.json`. Never write placeholder values, `NaN`/`Infinity`, or claim a model was called when it was not; use `--generation-method` / `--limitation` on `run_pipeline.py` instead of editing `result.json`.
5. **Deliver real files.** Every unified SVG must exist and be non-empty; PNG previews must be real, non-blank renders (multi-backend: PyMuPDF → CairoSVG → rsvg-convert → Inkscape → resvg → ImageMagick → built-in PIL rasteriser, so no backend absence is an excuse to skip previews).
6. **No secrets, no bytecode.** Never print/store tokens, keys or credentials (environment probing only records variable *names*); keep the skill directory free of `__pycache__`/`.pyc`.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Pipeline exits `2` | Read `/app/output/validation_report.json` → `errors`. Do **not** edit `/input` (read-only) and do not hand-edit `result.json` or SVGs. Re-run the full one-line Quick start **at most once**; if errors persist they are usually a contract-declared file no input can produce (the pipeline never fabricates it) or an unresolvable asset — record the remaining issue with `--limitation "..."` (via `--finalize-only`) and finish with the files that exist. |
| `assets_map.json` keys are object labels, not stage ids | Matching order: exact normalised stage `id`/`data-stage`/`label` → meaningful-token subset against `id`/`data-stage` (e.g. `tube` → `stage_tube`) → label-token subset for non-id-like keys (e.g. `Incubation` → label `Incubation Step`) → CJK containment (`孵育` → `孵育 30 min`). Single-letter/digit tokens never match labels, and id-like keys (`stage_*`) never match labels. Unmatched global keys and missing asset files are recorded in `asset_stage_mapping.json.unresolved` and reported as warnings. |
| A required asset file is missing from the input | Recorded in `asset_stage_mapping.json.unresolved` and `warnings`; the remaining assets are still placed and the pipeline completes (validation passes with a warning rather than crashing). |
| `output_contract` declares a figure/preview that no input figure can produce | The pipeline never fabricates or copies an unrelated figure into that path; the missing file is reported as a validation error (exit `2`) and listed in `warnings`. Check the contract paths against `inspection_report.json.series_figures`. |
| Asset SVG is a raster PNG/JPG | Supported: raster assets are embedded as self-contained `<image>` data URIs inside the stage group (flat-colour icons are recoloured to the series palette when ≤64 colours). |
| Figure uses `<style>` CSS / `@import` / CSS variables | Supported: matched CSS is inlined onto elements (and `:root` vars resolved) before harmonisation; output SVGs carry explicit canonical attributes and no external CSS. |
| Custom `output_contract` paths/fields | Supported: `files` (strings or dicts), `required_fields` (list/dict/schema), custom directories, `report.md`, `configs/*.json`, `reports/*.json`, nested/typed fields, `prompt_bundle`, `png_previews`. Missing ordinary contract files are materialised at finalize; generated-image directory paths (`generated/`, `gen/`, `imagegen/`, `image_gen/`, `generated_images/`, `ai_images/`) are filled only from real model outputs and otherwise reported missing (never fabricated). |
| No PNG renderer in container | The built-in PIL rasteriser (or, if PIL is absent, any available backend) is used; inspect `result.json.tools_used` and `figure_details[*].png_backend`. |
| Ran `inspect_series.py` alone, then `--finalize-only` | The pipeline detects Step-1 bootstrap copies in `/app/output` and automatically runs the full pipeline; you can also just run the Quick start one-liner instead of the step-by-step flow. |
| An image model was really called | Put results in `/app/work/gen/<figure-stem>.png`, then `run_pipeline.py ... --finalize-only --generation-method "..." --limitation "..."`. Blank candidates are ignored (warning only); valid ones are registered under `/app/output/gen` and in `result.json.image_generation_outputs`. |
| Need to change the style/preview without re-running everything | Edit the relevant input or pass `--reuse-config`; then run `run_pipeline.py ... --finalize-only`. `--finalize-only` keeps existing SVGs/PNGs and reruns prompts/QA/validation/finalize; if unified outputs, recorded PNG previews or `result.json` are missing (or only bootstrap copies exist), it self-heals by running the full pipeline. |

## Step-by-step fallback (debugging only)

Use only if the one-liner fails and you need to inspect an intermediate stage. Note that Step 1 writes bootstrap **raw copies** into `/app/output`; you must run Step 2 (or the full one-liner) afterwards — never jump straight from Step 1 to `--finalize-only` (the pipeline now auto-detects and repairs this, but it wastes time).

```bash
# 1) Inspect inputs + contract, write Step-1 fallback outputs
python3 /skills/weekly-skill/scripts/inspect_series.py \
  --case-json /input/case.json --task-md /input/task.md --input-root /input \
  --out /app/work/inspection_report.json --profile-out /app/work/case_profile.json \
  --output-dir /app/output

# 2) Unify figures, reuse assets, render PNGs, write configs + provisional result.json
python3 /skills/weekly-skill/scripts/unify_series.py \
  --case-json /input/case.json --task-md /input/task.md --input-root /input \
  --output-dir /app/output --work-dir /app/work \
  --inspection /app/work/inspection_report.json

# 3) Compile prompts, run QA, validate, finalize
python3 /skills/weekly-skill/scripts/run_pipeline.py \
  --case-json /input/case.json --task-md /input/task.md --input-root /input \
  --output-dir /app/output --work-dir /app/work --finalize-only
```

Individual gates can also be run directly: `qa_series_consistency.py` and `validate_outputs.py` take `--inspection`, `--output-dir`, `--result-json`; `compile_series_prompt.py` takes `--inspection`, `--style-config`, `--assets-mapping`, `--profile`, `--out`, `--prompts-dir`; `generate_with_model.py` takes `--profile`, `--prompts`, `--case-json`, `--out-dir`.

## Files in this skill

- `SKILL.md` — this entry.
- `scripts/run_pipeline.py` — single-command closed loop (inspect → unify → prompts → QA → validate → finalize).
- `scripts/inspect_series.py` — deep input/contract/environment inspection + Step-1 bootstrap fallback.
- `scripts/unify_series.py` — style harmoniser, asset reuse/layout engine, terms normaliser, reuse/multi-turn merge, asset cache, PNG preview renderer, result writer.
- `scripts/svg_raster.py` — multi-backend SVG→PNG rendering (CSS inlining + `<use>`/marker expansion + PIL fallback), contact sheet composer.
- `scripts/compile_series_prompt.py` — image-generation prompt bundle compiler + hard preservation gate.
- `scripts/generate_with_model.py` — optional, guarded bridge that calls an OpenAI-compatible images endpoint discovered from `case_profile.json`/env (stdlib only; exits `generated=false` when none is usable; never prints secrets).
- `scripts/qa_series_consistency.py` — structural + pixel-level consistency QA + contact sheet.
- `scripts/validate_outputs.py` — hard contract/content/consistency validation gate + result refresh.
- `scripts/series_common.py`, `scripts/contract_engine.py`, `scripts/series_checks.py` — shared inspection/style/contract/check libraries.
- `references/style_and_contract_guide.md` — detailed style, asset-layout, contract and rendering rules.
- `references/image_generation_branch.md` — image-generation branch checklist (prompt compilation, guarded invocation, QA, composite restore, honest fallback).
