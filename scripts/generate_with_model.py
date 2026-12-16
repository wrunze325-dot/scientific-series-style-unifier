#!/usr/bin/env python3
"""Guarded bridge: call an image-generation model discovered from the runtime profile.

Design goals
------------
* Never fabricate: when no usable endpoint/model/credential is present it exits 0
  with "generated": false and writes no image files.
* Stdlib only (urllib); never prints or stores secret values.
* Small, explicit surface: OpenAI-compatible POST {base}/images/generations with
  b64_json or url responses; at most 2 attempts per figure.
* The deterministic SVG/PNG deliverables remain primary; generated PNGs are
  supplementary files under <out-dir>/<figure-stem>.png.

Usage
-----
  python3 generate_with_model.py --profile /app/work/case_profile.json \
      --prompts /app/work/prompts.json --case-json /input/case.json \
      --out-dir /app/work/gen

Exit codes: 0 = finished (generated or cleanly skipped); 2 = bad arguments.
"""

import sys

sys.dont_write_bytecode = True

import argparse
import base64
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def _load_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        if path and path.exists():
            d = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                return d
    except Exception:
        return None
    return None


def _write_json(path: Path, data: Dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def _clean_url(u: str) -> str:
    u = (u or "").strip()
    if not u:
        return ""
    if not re.match(r"^https?://", u, re.I):
        return ""
    return u.rstrip("/")


def _looks_like_url(key: str) -> bool:
    return bool(re.search(r"(base|url|endpoint|host|uri)", key or "", re.I))


def _looks_like_model(key: str) -> bool:
    return bool(re.search(r"model", key or "", re.I))


def _looks_like_key(key: str) -> bool:
    return bool(re.search(r"(api[_-]?key|secret|token|credential)", key or "", re.I))


def _discover(profile: Optional[Dict[str, Any]], args: argparse.Namespace) -> Tuple[List[Dict[str, str]], List[str]]:
    """Return (candidates, notes). Each candidate: {base, model, key_env, key, source}."""
    notes: List[str] = []
    candidates: List[Dict[str, str]] = []
    env = profile.get("environment") if isinstance(profile, dict) else {}
    ig = (env or {}).get("image_generation") if isinstance(env, dict) else {}
    resources = (ig or {}).get("resources") if isinstance(ig, dict) else []
    env_names = list((ig or {}).get("env_var_names") or []) if isinstance(ig, dict) else []

    # 1) Explicit CLI overrides.
    if args.api_base and args.api_key_env:
        key = os.environ.get(args.api_key_env, "")
        base = _clean_url(args.api_base)
        if base and key and args.model:
            candidates.append({"base": base, "model": args.model, "key_env": args.api_key_env, "key": key, "source": "cli"})
        else:
            notes.append("CLI override incomplete (need --api-base, --api-key-env with the env var set, and --model).")

    def _walk(obj: Any, source: str, depth: int = 0) -> None:
        if depth > 6 or not isinstance(obj, dict):
            return
        base = ""
        model = ""
        key_env = ""
        key_val = ""
        for k, v in obj.items():
            if isinstance(v, str) and _looks_like_url(k) and not base:
                base = _clean_url(v)
            if isinstance(v, str) and _looks_like_model(k) and k.lower() not in ("model_type", "model_family") and not model:
                model = v.strip()
            if isinstance(v, str) and _looks_like_key(k) and k.lower() in ("api_key", "key", "token", "secret"):
                # Credential literals are not expected in resources.yaml; ignore values, keep env discovery.
                continue
            if isinstance(v, str) and (k.lower() in ("env", "env_var", "environment", "api_key_env", "credential_env", "credential_source", "key_env", "token_env", "base_url_env")):
                nm = v.strip()
                if _looks_like_key(nm) and not key_env:
                    key_env = nm
            if isinstance(v, str) and k.lower() in ("api_key", "apikey"):
                key_val = v.strip()
        for k, v in obj.items():
            if isinstance(v, dict):
                _walk(v, source, depth + 1)
            elif isinstance(v, list):
                for it in v:
                    if isinstance(it, dict):
                        _walk(it, source, depth + 1)
        if base and model:
            kv = key_val or (os.environ.get(key_env, "") if key_env else "")
            if kv:
                candidates.append({"base": base, "model": model, "key_env": key_env, "key": kv, "source": source})

    for r in resources or []:
        if isinstance(r, dict):
            _walk(r, "resources.yaml")

    # 2) Generic env pairing: <PREFIX>_API_KEY + (<PREFIX>_BASE_URL|<PREFIX>_API_BASE) + model from <PREFIX>_MODEL or resources.
    lower = {n.lower(): n for n in env_names}
    base_env_keys = [orig for low, orig in lower.items() if re.search(r"(base_url|api_base|base|endpoint)$", low) and re.search(r"(image|img|openai|dall|flux|sd|seedream|qwen|wanx|kolors|doubao|ark|zhipu|cogview)", low)]
    for bk in base_env_keys:
        prefix = re.sub(r"(_base_url|_api_base|_base|_endpoint)$", "", bk.lower())
        key_name = None
        for cand in (prefix + "_api_key", prefix + "_key", "openai_api_key"):
            if cand in lower:
                key_name = lower[cand]
                break
        base = _clean_url(os.environ.get(bk, ""))
        kv = os.environ.get(key_name, "") if key_name else ""
        model_env = None
        for cand in (prefix + "_model", prefix + "_image_model", "image_model", "openai_image_model"):
            if cand in lower:
                model_env = lower[cand]
                break
        model = (os.environ.get(model_env, "") if model_env else "") or args.model or ""
        if base and kv and model:
            candidates.append({"base": base, "model": model, "key_env": key_name or "", "key": kv, "source": "env:" + bk})

    # de-dup by (base, model)
    uniq: List[Dict[str, str]] = []
    seen = set()
    for c in candidates:
        key = (c["base"], c["model"])
        if key in seen:
            continue
        seen.add(key)
        uniq.append(c)
    return uniq, notes


def _post_json(url: str, payload: Dict[str, Any], key: str, timeout: int) -> Tuple[int, Dict[str, Any], str]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", "Bearer " + key)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            try:
                body = json.loads(raw.decode("utf-8", errors="replace"))
            except Exception:
                body = {"_raw": raw[:2000].decode("utf-8", errors="replace")}
            return int(getattr(resp, "status", 200) or 200), body if isinstance(body, dict) else {"_data": body}, ""
    except urllib.error.HTTPError as exc:
        try:
            txt = exc.read()[:800].decode("utf-8", errors="replace")
        except Exception:
            txt = ""
        return int(exc.code), {}, txt[:400]
    except Exception as exc:  # noqa: BLE001
        return 0, {}, f"{type(exc).__name__}: {str(exc)[:200]}"


def _extract_image(body: Dict[str, Any], timeout: int) -> Tuple[Optional[bytes], str]:
    """Return (png_bytes, note). Supports OpenAI images + common variants."""
    items: List[Any] = []
    for key in ("data", "images", "output"):
        v = body.get(key)
        if isinstance(v, list):
            items.extend(v)
        elif isinstance(v, dict):
            items.append(v)
    items.append(body)
    for it in items:
        if isinstance(it, str) and it.startswith("http"):
            try:
                if re.match(r"^https?://", it, re.I):
                    with urllib.request.urlopen(it, timeout=timeout) as resp:
                        b = resp.read()
                        if b[:8] == b"\x89PNG\r\n\x1a\n":
                            return b, "url"
            except Exception:
                continue
        if not isinstance(it, dict):
            continue
        b64 = it.get("b64_json") or it.get("base64") or it.get("image_base64") or it.get("image")
        if isinstance(b64, str) and len(b64) > 64:
            if b64.startswith("data:"):
                b64 = b64.split(",", 1)[-1]
            try:
                raw = base64.b64decode(b64, validate=False)
                if raw[:8] == b"\x89PNG\r\n\x1a\n":
                    return raw, "b64"
                # Some providers return JPEG; accept and save with .jpg? keep PNG only to honour .png promises.
                if raw[:3] == b"\xff\xd8\xff":
                    return raw, "b64-jpeg"
            except Exception:
                continue
        url = it.get("url") or it.get("image_url")
        if isinstance(url, dict):
            url = url.get("url")
        if isinstance(url, str) and re.match(r"^https?://", url, re.I):
            try:
                with urllib.request.urlopen(url, timeout=timeout) as resp:
                    raw = resp.read()
                    if raw[:8] == b"\x89PNG\r\n\x1a\n" or raw[:3] == b"\xff\xd8\xff":
                        return raw, "url"
            except Exception:
                continue
    return None, "no image in response"


def _try_convert_to_png(raw: bytes) -> Optional[bytes]:
    """Re-encode a non-PNG provider image (e.g. JPEG) to real PNG bytes when Pillow is available."""
    try:
        import io
        from PIL import Image

        with Image.open(io.BytesIO(raw)) as im:
            has_alpha = ("A" in im.getbands()) or ("transparency" in im.info)
            out = im.convert("RGBA" if has_alpha else "RGB")
            buf = io.BytesIO()
            out.save(buf, format="PNG")
            data = buf.getvalue()
        return data if data[:8] == b"\x89PNG\r\n\x1a\n" else None
    except Exception:
        return None


def main() -> None:
    ap = argparse.ArgumentParser(description="Guarded image-generation bridge (OpenAI-compatible images endpoint discovered from case_profile.json / env).")
    ap.add_argument("--profile", default="/app/work/case_profile.json")
    ap.add_argument("--prompts", default="/app/work/prompts.json")
    ap.add_argument("--case-json", default="")
    ap.add_argument("--out-dir", default="/app/work/gen")
    ap.add_argument("--figure", action="append", default=[], help="Only generate for these figure stems (repeatable); default all prompts.")
    ap.add_argument("--api-base", default="", help="Explicit OpenAI-compatible base URL (optional override).")
    ap.add_argument("--api-key-env", default="", help="Env var NAME holding the API key for --api-base.")
    ap.add_argument("--model", default="", help="Explicit image model name.")
    ap.add_argument("--timeout", type=int, default=120)
    ap.add_argument("--max-attempts", type=int, default=2)
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    profile = _load_json(Path(args.profile)) if args.profile else None
    prompts = _load_json(Path(args.prompts)) if args.prompts else None
    log: Dict[str, Any] = {"schema_version": "imagegen-bridge/v1", "generated": False, "provider_called": False, "figures": [], "notes": [], "out_dir": str(out_dir)}

    if not isinstance(prompts, dict) or not isinstance(prompts.get("figures"), list):
        log["notes"].append("prompts.json with figures[] not found; nothing to generate.")
        _write_json(out_dir / "generation_log.json", log)
        print(json.dumps({"generated": False, "reason": "prompts missing", "figures": []}, ensure_ascii=False))
        return

    figures = [f for f in prompts.get("figures") or [] if isinstance(f, dict) and f.get("figure")]
    if args.figure:
        wanted = {str(x).lower() for x in args.figure}
        figures = [f for f in figures if Path(str(f.get("figure"))).stem.lower() in wanted or str(f.get("figure")).lower() in wanted]
    if not figures:
        log["notes"].append("no matching figures in prompt bundle.")
        _write_json(out_dir / "generation_log.json", log)
        print(json.dumps({"generated": False, "reason": "no figures", "figures": []}, ensure_ascii=False))
        return

    candidates, notes = _discover(profile, args)
    log["notes"].extend(notes)
    if not candidates:
        log["notes"].append("no usable image-generation endpoint/model/credential was detected; deterministic deliverables remain primary.")
        _write_json(out_dir / "generation_log.json", log)
        print(json.dumps({"generated": False, "provider_called": False, "reason": "no usable image-generation endpoint detected", "figures": []}, ensure_ascii=False))
        return

    out_dir.mkdir(parents=True, exist_ok=True)
    cand = candidates[0]
    log["provider"] = {"base": cand["base"], "model": cand["model"], "key_env": cand.get("key_env", ""), "source": cand.get("source", "")}
    for fig in figures:
        fname = str(fig.get("figure"))
        stem = Path(fname).stem
        target = out_dir / (stem + ".png")
        entry: Dict[str, Any] = {"figure": fname, "target": str(target), "status": "pending"}
        if target.exists() and target.stat().st_size > 64:
            entry["status"] = "kept_existing"
            log["figures"].append(entry)
            continue
        prompt = str(fig.get("prompt") or fig.get("restyle_prompt") or "").strip()
        negative = str(fig.get("negative_prompt") or "").strip()
        if negative:
            prompt = prompt + "\n\nAvoid: " + negative
        if not prompt:
            entry["status"] = "skipped_empty_prompt"
            log["figures"].append(entry)
            continue
        url = cand["base"] + "/images/generations"
        payload: Dict[str, Any] = {"model": cand["model"], "prompt": prompt, "n": 1, "response_format": "b64_json"}
        attempts = max(1, min(2, int(args.max_attempts or 2)))
        got: Optional[bytes] = None
        last_note = ""
        for attempt in range(1, attempts + 1):
            status, body, err = _post_json(url, payload, cand["key"], int(args.timeout or 120))
            entry["http_status"] = status
            if status == 400 and "response_format" in payload:
                # Some compatible servers reject response_format; retry once without it.
                payload = {k: v for k, v in payload.items() if k != "response_format"}
            if status and status < 400 and body:
                raw, note = _extract_image(body, int(args.timeout or 120))
                if raw:
                    got = raw
                    entry["image_encoding"] = note
                    break
                last_note = note
            else:
                last_note = (err or "")[:200] or ("HTTP %s" % status)
            entry["attempts"] = attempt
            if attempt < attempts:
                time.sleep(1.0)
        if got:
            if got[:8] != b"\x89PNG\r\n\x1a\n":
                converted = _try_convert_to_png(got)
                if converted:
                    got = converted
                    entry["normalized_to_png"] = True
                else:
                    ext = ".jpg" if got[:3] == b"\xff\xd8\xff" else ".img"
                    target = out_dir / (stem + ext)
                    entry["target"] = str(target)
                    entry["note"] = "provider returned a non-PNG image; saved as-is (the pipeline collects generated PNGs only)"
            target.write_bytes(got)
            entry["status"] = "generated"
            entry["bytes"] = len(got)
            log["generated"] = True
            log["provider_called"] = True
        else:
            entry["status"] = "failed"
            entry["error"] = last_note[:200]
            log["provider_called"] = True
        log["figures"].append(entry)

    _write_json(out_dir / "generation_log.json", log)
    print(json.dumps({"generated": log["generated"], "provider_called": log["provider_called"], "model": cand["model"], "base": cand["base"], "figures": [{k: v for k, v in e.items() if k in ("figure", "status", "target", "bytes", "http_status", "error")} for e in log["figures"]]}, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"generated": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
