# Image-Generation Branch Guide (生图分支指南)

How to use the compiled prompt bundle when the runtime exposes an image model, and how to fall back honestly when it does not. The deterministic SVG -> PNG path is always part of the delivery; this guide only governs the optional/required image-generation step.

## 1. Which branch? (deterministic vs hybrid vs imagegen)

Read `image_generation` in `/app/work/prompts.json` (written by `compile_series_prompt.py`) or `recommended_branch` in `/app/work/case_profile.json`:

| `recommended_branch` | When | What to do |
|---|---|---|
| `deterministic_svg_png` | No raster inputs; no image-generation tool/model endpoint detected (`environment.image_generation.available` is `false` or unknown); contract has no generated-image/prompt artifacts. A mere mention of an image-generation model in `task.md` does not change this. | Rely on unified SVG + PNG + configs. Prompts exist for optional use; no model call is required. If the task text mentions image generation but no resource is detected, `result.json.limitations` records that automatically. |
| `hybrid_imagegen` | Raster style/reference or raster asset inputs exist, or an image-generation tool/model endpoint is really detected in the runtime (`available=true`), or contract references `prompt_bundle` / generated images | Deterministic SVG -> PNG stays authoritative for editable figures. Image generation is recommended to produce style-matched restyles/previews, always conditioned on the original input. |
| `imagegen` | Raster figure inputs (cannot be restyled deterministically), contract requires generated/restyled image files, or `task.md` explicitly requires image generation **and** a resource is available | Image generation is the primary render path for those figures. Keep deterministic SVG/PNG for vector figures and as a cross-check. |

- The decision uses `image_generation.signals` + `branch_rationale`; profile/inspection `recommended_branch` can only upgrade the branch (never downgrade a stronger signal).
- **Multi-turn / incremental**: only the current `series_figures` are prompted. `image_generation.available_assets` lists the assets bound to the prompted figures; input assets not bound to any current figure are **spare assets** (`image_generation.available_unused_assets`, e.g. `incubator.svg` left from a prior turn): informational only — never place them and never fail the gate on them. Prior figures are not re-prompted.
- **Gate**: the branch only upgrades on real signals (raster reference/asset inputs, raster figure inputs, a detected image-generation resource, or contract-required generated artifacts). Task wording alone never upgrades it; when the task asks for generation but `available=false`, the pipeline stays deterministic and appends a limitation to `result.json.limitations`.
- If `image_tool_available` is `false` or unknown, probe `environment/resources.yaml` at runtime; if nothing is exposed, use the honest fallback in section 6.

## 2. Exact commands

Compile prompts (deterministic; re-runnable; `run_pipeline.py` already calls this for you):

```bash
python3 /skills/weekly-skill/scripts/compile_series_prompt.py \
  --inspection /app/work/inspection_report.json \
  --style-config /app/output/reusable_style_config.json \
  --assets-mapping /app/output/asset_stage_mapping.json \
  --profile /app/work/case_profile.json \
  --task-md /input/task.md \
  --out /app/work/prompts.json --prompts-dir /app/work/prompts
```

- Exit `0` = `prompt_gate.passed` true. Exit `2` = hard gate failed (prompts.json and prompt txt files are still written; read `prompt_gate.errors`, fix the inputs/prompts, re-run — do not generate images against a failed gate). Exit `1` = inspection report missing/unreadable.
- `--style-config`, `--assets-mapping`, `--profile`, `--task-md` are optional; missing/unreadable files produce warnings and fall back to inspection/defaults. Legacy inspection reports with only `case_id` / `series_figures` / `style_spec` / `assets_map` are accepted.
- Outputs: `/app/work/prompts.json`; `/app/work/prompts/<figure_stem>.prompt.txt` (prompt + negative prompt + restyle prompt + checklist); `/app/work/prompts/series.prompt.txt` (overview + contact sheet prompts).
- Gate checks (all with explicit evidence in `prompt_gate.checks`): `figures_present`, `bundle_schema_complete`, `text_lock_verbatim`, `language_lock_declared`, `layout_geometry_declared`, `assets_enumerated_with_stage_bindings`, `mapping_assets_included_for_prompted_figures`, `no_fabricated_scientific_values`, `protected_terms_embedded_or_listed`, `image_generation_guidance`. Any `fail` → exit 2; `warn` does not fail (e.g. raster-only figures without extractable labels).

Generate per-figure images (only when branch is `hybrid_imagegen` / `imagegen` and a tool is available):

- Send `figures[i].prompt` (same as `<figure_stem>.prompt.txt`) and `figures[i].negative_prompt`; for an existing raster use `restyle_prompt` with the **original** image as condition.
- Save each result to the fixed path `figures[i].output_path` = `/app/work/gen/<figure_stem>.png` (e.g. `/app/work/gen/series_a.png`; `image_generation.per_figure_output` maps every figure). Never overwrite the deterministic `/app/output` SVG/PNG artifacts.

Register real model outputs (only when images were actually generated): put PNGs in `/app/work/gen/<figure_stem>.png`, then re-run the finalize step so blank/failed candidates are filtered and valid ones are delivered:

```bash
python3 /skills/weekly-skill/scripts/run_pipeline.py \
  --case-json /input/case.json --task-md /input/task.md --input-root /input \
  --output-dir /app/output --work-dir /app/work --finalize-only \
  --generation-method "hybrid_imagegen+deterministic_svg_png" \
  --limitation "Optional image-generation outputs are supplementary; deterministic SVG/PNG remain primary."
```

`--finalize-only` re-runs QA/validate/finalize; non-blank generated PNGs in `/app/work/gen/` (or `/app/output/gen/`) are copied to `/app/output/gen/` and listed in `result.json.image_generation_outputs` with an `image_generation_summary`. Only real, non-blank candidates are used to materialise any contract-declared path under a generated-image directory (`generated/`, `gen/`, `imagegen/`, `image_gen/`, `gen_images/`, `generated_images/`, `ai_images/`, `generated-images/`): such a path is materialised only from a validated candidate whose stem matches (exact, or with a numeric-index suffix); with no valid candidate the file is reported missing by validation — it is never back-filled from the deterministic preview. File names that merely contain the substring “generated” (e.g. `figures/series_a_generated.png`) are ordinary preview names, not generated-output paths. Blank/low-variance candidates are ignored with a warning and never fail validation. If unified outputs, PNG previews or `result.json` are missing (or only Step-1 bootstrap copies exist), `--finalize-only` automatically falls back to the full pipeline.

QA and finalize:

```bash
python3 /skills/weekly-skill/scripts/qa_series_consistency.py \
  --inspection /app/work/inspection_report.json \
  --output-dir /app/output --result-json /app/output/result.json
# inspect /app/output/qa/qa_report.json and /app/output/qa/contact_sheet.png

python3 /skills/weekly-skill/scripts/run_pipeline.py \
  --case-json /input/case.json --task-md /input/task.md --input-root /input \
  --output-dir /app/output --work-dir /app/work --finalize-only
```

`--finalize-only` re-runs prompts + QA + validate + finalize while keeping existing unified SVG/PNG files. `run_pipeline.py` copies `work/prompts.json` to `/app/output/prompts/prompts.json` (+ contract prompt paths) and all `work/prompts/*.txt` to `/app/output/prompts/`. Verify exit `0` and that `/app/output/result.json` records the real `generation_method` and any `limitations`.

## 3. Finding and calling the runtime image tool (no fixed vendor)

1. Probe `environment/resources.yaml` at these paths: `/input/environment/resources.yaml`, `/app/environment/resources.yaml`, `/environment/resources.yaml`, `/input/resources.yaml`, plus `environment.resources_yaml_paths` in `/app/work/case_profile.json`.
2. `case_profile.json` already reports `environment.image_generation`: `available`, `resources` (name / type / kind / source), `env_var_names` (names only), `cli_tools`, `python_modules`. Record only names and model ids; **never write credentials, tokens, or API keys** into prompts, logs, or `result.json`.
3. Call whatever the runtime actually exposes — an MCP image tool (use the real tool name found in `resources.yaml`), a CLI command, a Python SDK, or an HTTP endpoint. Do not assume a specific vendor, model, or API shape.
4. Max 2–3 attempts per figure (`image_generation.max_attempts = 3`).

Bundled bridge (optional, only when a model is really exposed): `scripts/generate_with_model.py --profile /app/work/case_profile.json --prompts /app/work/prompts.json --case-json /input/case.json --out-dir /app/work/gen [--api-base URL --model NAME --api-key-env ENV]`. It discovers an OpenAI-compatible endpoint from `environment.image_generation.resources` in the profile and/or `*_API_KEY` + `*_BASE_URL` (+ `*_MODEL`) environment pairs, POSTs `{base}/images/generations`, saves `b64_json`/`url` results to `<out-dir>/<figure-stem>.png`, makes at most 2 attempts per figure, prints a JSON summary and exits `0` with `generated: false` (writing `generation_log.json`) when no endpoint is usable. It never prints or stores credential values. PNG responses are saved as `<figure-stem>.png`; JPEG/other responses are re-encoded to real PNG when Pillow is available, otherwise saved with their native extension and noted in `generation_log.json` (the pipeline collects `*.png` generated candidates only).

## 4. Hard preservation rules (enforced by the prompt gate)

- **Language lock**: keep every label in its original language verbatim; never translate because `task.md` is Chinese. Chinese stays Chinese, English stays English, mixed-language labels stay mixed.
- **Verbatim scientific content**: labels, units, formulas, comparisons, proper nouns — e.g. `10 μm`, `H₂O₂`, `OD600`, `p < 0.05`, `T ≤ 80 °C`, `IL-6`, `LC-MS` — exact case, spacing, punctuation, sub/superscripts. Only `terms.csv` canonical targets may replace a label (original + canonical are both protected and embedded in the prompt).
- **Structure**: exact node/stage count and stage order; layout orientation (`horizontal` left-to-right / `vertical` top-to-bottom); aspect ratio and `target_size_px`; no crop, pad, flip, rotate, or re-layout.
- **Assets**: place exactly the stage-bound assets in `figures[].assets` (stage -> asset -> symbol id); nothing spare, substituted, or duplicated; icons must not cover labels.
- **Style**: exact palette hexes, `font_family`, title/label/small sizes, `stroke_width`, `corner_radius`, arrowhead style, `background`. No off-palette colors; no photorealistic/3D/glossy/gradient/shadow/texture/hand-drawn drift.
- **No fabrication**: no invented numbers, units, formulas, data, or claims; no extra text, captions, legends, watermarks, logos, or UI elements; no added/missing nodes. `negative_prompt` repeats these constraints — pass it to the model or use it as negative guidance.
- The deterministic SVG is the single source of truth; generated images are supplementary unless the contract explicitly requires generated/restyled image files.

## 5. Pixel-level QA + deterministic repair

- **QA pass/fail items** (compare `/app/work/gen/*.png` against `prompts.json` and the original inputs): every quoted label spelled and scripted exactly; node count/order unchanged; orientation and aspect ratio match `target_size_px`; palette/font/stroke consistent across figures; bound assets present and correct; no extra text/watermark; text crisp, legible, unclipped.
- Generated images are **supplementary** by default: the QA `generated_images` check reports blank or low-variance candidates as warnings only (never a failure), and the pipeline filters blank files out before delivery. Valid candidates are copied to `/app/output/gen/` and recorded in `result.json.image_generation_outputs` / `image_generation_summary`.
- **Feather-mask composite restore** (against the original input image or deterministic render): align the candidate to the original canvas size/aspect; build a mask of protected/non-target regions (background, untouched geometry, icon pixels, tiny-text boxes); blur the mask edges (Gaussian feather) so boundaries blend; alpha-composite the **original** pixels back into the protected regions; save deterministically to the same `/app/work/gen/<figure_stem>.png`. Use when non-target areas drift (background color/errors, deformed surroundings) while target content is acceptable. Fix mask/radius/offsets deterministically; never loop lossy re-encodes.
- **Local patch repair for tiny text**: if the model corrupts small labels, crop the same text region from the original or deterministic SVG render (same canvas/position), feather the crop edges, and paste over the generated text; or re-render the label from the unified SVG at the same position. Never hand-write replacement characters.
- **Record repairs** in `result.json`: `generation_method` (e.g. `hybrid_imagegen+feather_composite`, `imagegen+local_text_patch`, `deterministic_svg_png`) and which figures/regions were restored and why. Never claim the model produced pixels that were restored from the original.

## 6. Retry policy and honest fallback

- Retry only from the **original** input image (or its deterministic render) with a corrected prompt; never feed a degraded candidate back as the next input and never re-encode a lossy chain. Stop retrying a figure when labels corrupt, node count/order changes, orientation flips, aspect ratio changes, palette drifts, or extra text appears.
- If no image tool/model is available, or a figure still fails preservation checks after `max_attempts`: **never fabricate** `/app/work/gen/*.png` and never claim an image model was called. Keep the deterministic unified SVG + PNG + reusable configs as the delivered figures, ignore failed candidates, set `generation_method` to the deterministic path, and state the limitation in `result.json` — the pipeline already appends `"Task text mentions an image-generation model, but no image-generation tool/model endpoint was detected..."` automatically; add further limits through `run_pipeline.py --finalize-only --limitation "..."` (never hand-edit `result.json`).
- The prompt bundle and gate result remain valid evidence in the deterministic fallback. Report only real measured checks and tool availability; no invented scores.

## 7. Worked example (excerpt from a mixed-language `series_a.svg` prompt)

```text
Scientific Figure Restyle — series_a.svg
Role: Restyle and unify this existing scientific figure into the shared visual style of the series...
Canvas & Layout:
- Output canvas: aspect ratio 2:1, target size 1600x800 px (derived from source viewBox 0 0 800 400).
- Orientation: horizontal — 3 stage nodes arranged in a left-to-right flow...
- Nodes: exactly 3 stage nodes; stage order (left to right): stage_sample → stage_incubate → stage_read.
Exact Text (Protected, Verbatim):
- Language lock: keep every label in its original language verbatim; never translate because task.md is Chinese.
- Mixed-language figure: Chinese and English (zh, en). Keep each label in its own language exactly as written.
  - "细胞活力检测流程" (figure title, element id: fig_title)
  - "10 μm" (stage: stage_sample, element id: stage_sample_label)
  - "H₂O₂" (stage: stage_incubate, element id: stage_incubate_label)
  - "Incubate 37C" (stage: stage_incubate, element id: stage_incubate_sub)
  - "OD 600" → render as "OD600" (terms.csv canonical spelling; render only the canonical target, unchanged...)
  - "p < 0.05" (element id: stat_note)
- Terms normalization (terms.csv): "OD 600" → "OD600".
- Protected scientific tokens: "10", "μm", "37", "0.05", "OD600".
Style Tokens: primary #1D4ED8; secondary #3B82F6; accent #D97706; ...; font "DejaVu Sans, Arial, Helvetica, sans-serif";
  title 16 px weight 700; labels 12 px; small 10 px; stroke width 2 px; corner radius 8 px; arrowheads size 8 px.
Assets to Place:
- Stage "stage_sample": place asset "sample_tube.svg" (symbol #asset_sample_tube) — one instance; keep the label readable...
- Stage "stage_incubate": place asset "incubator.svg" ...
Preservation Rules: Preserve all scientific content, node count, layout orientation and text verbatim;
  do not add/remove/translate/abbreviate labels; do not alter numbers or units...
```

For restyling an existing raster, `restyle_prompt` repeats the locked labels, node count, orientation, aspect ratio, assets and style tokens, and adds: *"Condition on the ORIGINAL input image; keep pixel layout, node positions, connector routing, icon geometry and text placement locked; change only visual styling; if the model cannot satisfy the locked content, return the original image unchanged."*
