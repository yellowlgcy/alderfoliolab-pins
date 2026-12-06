#!/usr/bin/env python3
"""Generate Pinterest pins (1000x1500 @2x) for an Etsy product using Gemini + Playwright.

Usage:  python generate_pins.py --count 5 [--dry-run]
"""
import argparse
import csv
import html
import json
import os
import random
import re
import socket
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).parent
TEMPLATES = ROOT / "templates"
ASSETS = ROOT / "assets"
OUTPUT = ROOT / "output"
QUEUE_JSON = OUTPUT / "pins_queue.json"
QUEUE_CSV = OUTPUT / "pins_queue.csv"
CSV_FIELDS = ["id", "created_at", "image_path", "hook_text", "sub_text", "seo_title",
              "seo_description", "alt_text", "target_board", "angle", "template",
              "screenshot", "link"]

ANGLES = {
    "No Subscription": "Pay once, own it forever. No monthly fees, no recurring homeschool app costs.",
    "Offline Freedom": "100% offline single-file HTML app; works anywhere, no internet, no accounts, private family data.",
    "Kid Mode": "Distraction-free Kid Mode checklist and focus timer so kids own their day.",
    "Loop Scheduling": "Guilt-free Loop Scheduler: rotate subjects, no missed days, no overdue boxes.",
    "Stress-Free Portfolio": "Portfolio, attendance, curriculum tracker and 4 printable PDF templates make records effortless.",
}
ANGLE_BOARDS = {
    "No Subscription": ["Digital Homeschool Planners", "Offline & Minimalist Planning"],
    "Offline Freedom": ["Offline & Minimalist Planning", "Digital Homeschool Planners"],
    "Kid Mode": ["Homeschool Organization Ideas", "Digital Homeschool Planners"],
    "Loop Scheduling": ["Loop Scheduling & Routines", "Homeschool Organization Ideas"],
    "Stress-Free Portfolio": ["Homeschool Portfolio & Records", "Homeschool Organization Ideas"],
}


# Preferred screenshots per angle: exact filenames first, then filename keywords, then anything.
ANGLE_SHOTS = {
    "Kid Mode": (["screen4_kidmode.png"], ["kid", "mode"]),
    "Loop Scheduling": (["screen5_loop.png"], ["loop", "schedule", "planner"]),
    "Stress-Free Portfolio": (["screen5_loop.png", "screen1_sage.png"],
                              ["portfolio", "records", "curriculum", "dashboard"]),
    "No Subscription": (["screen1_sage.png", "screen2_mocha.png"], ["sage", "mocha"]),
    "Offline Freedom": (["screen2_mocha.png", "screen3_dark.png"], ["mocha", "dark"]),
}


def pick_screenshot(angle, shots, last=None):
    """Choose the best-matching screenshot for an angle; avoid repeating `last` when possible."""
    exact, keywords = ANGLE_SHOTS.get(angle, ([], []))
    by_name = {s.name: s for s in shots}
    cands = [by_name[n] for n in exact if n in by_name]
    if not cands:
        cands = [s for s in shots if any(k in s.name.lower() for k in keywords)]
    if not cands:
        cands = list(shots)
    fresh = [c for c in cands if c.name != last]
    return random.choice(fresh or cands)


def load_env():
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                k = k.strip()
                if not os.environ.get(k):  # real environment (e.g. GitHub secrets) wins; empty counts as unset
                    os.environ[k] = v.strip().strip("'\"")


def build_prompt(product, angle, boards):
    return f"""You are a Pinterest SEO copywriter for an Etsy digital product.
Product: {product['name']}
Features: {'; '.join(product['features'])}
Marketing angle for THIS pin: "{angle}" - {ANGLES[angle]}
Tone: calm, editorial, warm, helpful; no hype, no emojis, no hashtags.

Return JSON with exactly these keys:
- hook_text: 4-7 words, the text overlaid on the image, tied to the angle
- sub_text: short subtitle for the image, max 12 words
- seo_title: max 100 characters, keyword-rich (e.g. homeschool planner, offline)
- seo_description: 300-450 characters, natural keywords and a clear call to action to get it on Etsy
- alt_text: factual description of the pin image (a homeschool planner app screenshot in a styled frame), max 400 chars
- target_board: one of {json.dumps(boards)}
"""


API_BASE = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_MODEL = "gemini-2.5-flash"  # fast Flash model; auto-falls back via ListModels if unavailable
_active_model = None  # resolved model, cached for the whole run


class GeminiError(RuntimeError):
    """Non-retryable Gemini problem (bad key, no usable model, ...)."""


REQUEST_TIMEOUT = 30   # seconds per attempt
MAX_ATTEMPTS = 4       # per request (1 try + 3 retries)


def _request(url, api_key, body=None, label="request"):
    """HTTP call with timeout and exponential backoff on timeouts, network errors, 429 and 5xx."""
    data = json.dumps(body).encode() if body is not None else None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        req = urllib.request.Request(url, method="POST" if body is not None else "GET", data=data,
                                     headers={"Content-Type": "application/json", "x-goog-api-key": api_key})
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code != 429 and e.code < 500:
                raise  # non-retryable (400/401/403/404...) -> caller decides
            reason = f"HTTP {e.code}"
        except (socket.timeout, TimeoutError, urllib.error.URLError, ConnectionError) as e:
            reason = "timeout" if isinstance(e, (socket.timeout, TimeoutError)) or \
                isinstance(getattr(e, "reason", None), (socket.timeout, TimeoutError)) else f"network error: {e}"
        if attempt == MAX_ATTEMPTS:
            raise GeminiError(f"{label} failed after {MAX_ATTEMPTS} attempts (last: {reason}). "
                              "Check your connection / try again later.")
        wait = 2 ** attempt + random.uniform(0, 1)  # ~3s, 5s, 9s
        print(f"  {label}: attempt {attempt}/{MAX_ATTEMPTS} failed ({reason}); retrying in {wait:.0f}s...")
        time.sleep(wait)


def _http_detail(e):
    try:
        return json.loads(e.read().decode())["error"]["message"]
    except Exception:
        return e.reason


def list_content_models(api_key):
    """Models from ListModels that support generateContent."""
    data = _request(f"{API_BASE}/models?pageSize=1000", api_key, label="ListModels")
    return [m["name"].split("/", 1)[-1] for m in data.get("models", [])
            if "generateContent" in m.get("supportedGenerationMethods", [])]


def pick_flash_model(names):
    """Newest non-lite Flash text model; stable preferred over preview/experimental."""
    skip = ("image", "tts", "live", "audio", "embedding", "robotics", "computer-use", "thinking")
    best, best_key = None, None
    for n in names:
        if "flash" not in n or any(x in n for x in skip):
            continue
        m = re.search(r"gemini-(\d+(?:\.\d+)?)", n)
        key = (
            "lite" not in n,
            not any(x in n for x in ("preview", "exp")),
            float(m.group(1)) if m else 0.0,
            n,
        )
        if best_key is None or key > best_key:
            best, best_key = n, key
    return best


def call_gemini(prompt, api_key, model):
    global _active_model
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.9},
    }
    model = _active_model or model
    for tried_fallback in (False, True):
        try:
            print(f"  Gemini model: {model}")
            data = _request(f"{API_BASE}/models/{model}:generateContent", api_key, body, label=model)
            _active_model = model
            break
        except urllib.error.HTTPError as e:
            detail = _http_detail(e)
            if e.code in (404, 400) and "model" in str(detail).lower() and not tried_fallback:
                print(f"  model '{model}' unavailable ({e.code}: {detail}); querying ListModels...")
                try:
                    names = list_content_models(api_key)
                except urllib.error.HTTPError as le:
                    raise GeminiError(f"ListModels failed: HTTP {le.code} {_http_detail(le)}") from None
                fallback = pick_flash_model(names)
                if not fallback:
                    raise GeminiError(f"'{model}' not found and no Flash model supports generateContent. "
                                      f"Available: {', '.join(names) or 'none'}. Set GEMINI_MODEL in .env.") from None
                print(f"  using fallback model: {fallback}")
                model = fallback
                continue
            if e.code in (400, 401, 403, 404):
                raise GeminiError(f"Gemini API HTTP {e.code} for model '{model}': {detail}") from None
            raise  # 429/5xx: let the caller retry
    cands = data.get("candidates") or []
    if not cands or "content" not in cands[0]:
        raise ValueError(f"empty response: {data.get('promptFeedback') or data}")
    text = "".join(p.get("text", "") for p in cands[0]["content"]["parts"])
    text = re.sub(r"^```(?:json)?|```$", "", text.strip()).strip()
    obj = json.loads(text)
    if isinstance(obj, list):
        obj = obj[0]
    return obj


def validate(copy, boards):
    problems = []
    for k in ("hook_text", "sub_text", "seo_title", "seo_description", "alt_text", "target_board"):
        if not isinstance(copy.get(k), str) or not copy[k].strip():
            problems.append(f"missing {k}")
    if problems:
        return problems
    if not 4 <= len(copy["hook_text"].split()) <= 7:
        problems.append("hook_text must be 4-7 words")
    if len(copy["seo_title"]) > 100:
        problems.append("seo_title > 100 chars")
    if not 300 <= len(copy["seo_description"]) <= 450:
        problems.append(f"seo_description is {len(copy['seo_description'])} chars (need 300-450)")
    if copy["target_board"] not in boards:
        problems.append("target_board not in allowed list")
    return problems


def generate_copy(product, angle, api_key, model, dry_run):
    boards = ANGLE_BOARDS[angle]
    if dry_run:
        return {
            "hook_text": f"{angle}: Plan Calmly",
            "sub_text": "A calm offline planner for homeschool families",
            "seo_title": f"Homeschool Planner Pro - {angle} Offline Homeschool Planner",
            "seo_description": ("Looking for a calm homeschool planner? Homeschool Planner Pro v2.0 is a 100% offline "
                                "single-file HTML app with no subscription. Track attendance and curriculum, use Kid Mode "
                                "and the Loop Scheduler, build your portfolio and print 4 PDF templates in three calm "
                                "themes. Get your instant download on Etsy today and simplify your homeschool days."),
            "alt_text": "Homeschool Planner Pro dashboard screenshot inside a styled frame on a sage and cream background.",
            "target_board": boards[0],
        }
    last = []
    prompt = build_prompt(product, angle, boards)
    for attempt in range(4):
        try:
            copy = call_gemini(prompt + (f"\nFix these issues from last attempt: {last}" if last else ""),
                               api_key, model)
            last = validate(copy, boards)
            if not last:
                return copy
            print(f"  retry ({'; '.join(last)})")
        except (urllib.error.URLError, KeyError, ValueError, json.JSONDecodeError) as e:
            last = [f"error: {e}"]
            print(f"  retry ({e})")
            time.sleep(2 * (attempt + 1))
    # Last resort: salvage by trimming rather than failing the whole batch
    if isinstance(copy := locals().get("copy"), dict) and not validate_missing(copy):
        copy["seo_title"] = copy["seo_title"][:100]
        if copy["target_board"] not in boards:
            copy["target_board"] = boards[0]
        return copy
    raise RuntimeError(f"Gemini failed for angle {angle}: {last}")


def validate_missing(copy):
    return [k for k in ("hook_text", "sub_text", "seo_title", "seo_description", "alt_text", "target_board")
            if not isinstance(copy.get(k), str) or not copy[k].strip()]


def render_pin(page, template, screenshot, copy, out_path):
    src = template.read_text(encoding="utf-8")
    src = (src.replace("{{HOOK}}", html.escape(copy["hook_text"]))
              .replace("{{SUB}}", html.escape(copy["sub_text"]))
              .replace("{{IMG}}", screenshot.resolve().as_uri()))
    tmp = OUTPUT / f".render_{uuid.uuid4().hex}.html"
    tmp.write_text(src, encoding="utf-8")
    try:
        page.goto(tmp.resolve().as_uri(), wait_until="load")
        page.evaluate("document.fonts.ready")
        page.evaluate("Promise.all([...document.images].map(i => i.decode()))")
        page.wait_for_timeout(300)
        page.screenshot(path=str(out_path), clip={"x": 0, "y": 0, "width": 1000, "height": 1500})
    finally:
        tmp.unlink(missing_ok=True)


def append_queue(entries):
    existing = []
    if QUEUE_JSON.exists():
        try:
            existing = json.loads(QUEUE_JSON.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    QUEUE_JSON.write_text(json.dumps(existing + entries, ensure_ascii=False, indent=2), encoding="utf-8")
    new_file = not QUEUE_CSV.exists()
    with QUEUE_CSV.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        if new_file:
            w.writeheader()
        w.writerows(entries)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--count", type=int, default=5, help="number of pins to generate")
    ap.add_argument("--model", default=None, help="Gemini model (default: env GEMINI_MODEL or gemini-2.5-flash)")
    ap.add_argument("--dry-run", action="store_true", help="skip Gemini, use placeholder copy (for testing layout)")
    args = ap.parse_args()

    load_env()
    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key and not args.dry_run:
        sys.exit("GEMINI_API_KEY missing. Put it in .env (see .env.example) or use --dry-run.")
    model = args.model or os.environ.get("GEMINI_MODEL") or DEFAULT_MODEL

    product = json.loads((ROOT / "urunler.json").read_text(encoding="utf-8"))["products"][0]
    templates = sorted(TEMPLATES.glob("*.html"))
    shots = sorted(ASSETS.glob("*.png"))
    if not templates or not shots:
        sys.exit("Need templates/*.html and assets/*.png")
    OUTPUT.mkdir(exist_ok=True)

    # Cycle through angles in shuffled order so a batch covers different angles
    angle_names = list(ANGLES)
    random.shuffle(angle_names)

    entries = []
    last_shot = None
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(viewport={"width": 1000, "height": 1500}, device_scale_factor=2)
        page = ctx.new_page()
        for i in range(args.count):
            angle = angle_names[i % len(angle_names)]
            print(f"[{i+1}/{args.count}] angle: {angle}")
            try:
                copy = generate_copy(product, angle, api_key, model, args.dry_run)
            except RuntimeError as e:
                sys.exit(f"ERROR: {e}")
            template = random.choice(templates)
            shot = pick_screenshot(angle, shots, last_shot)
            last_shot = shot.name
            pin_id = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
            out_path = OUTPUT / f"pin_{pin_id}.png"
            render_pin(page, template, shot, copy, out_path)
            entries.append({
                "id": pin_id,
                "created_at": datetime.now().isoformat(timespec="seconds"),
                "image_path": str(out_path.relative_to(ROOT)),
                **{k: copy[k].strip() for k in ("hook_text", "sub_text", "seo_title", "seo_description",
                                                  "alt_text", "target_board")},
                "angle": angle,
                "template": template.name,
                "screenshot": shot.name,
                "link": product["link"],
            })
            append_queue([entries[-1]])  # persist after every pin so a crash loses nothing
            print(f"  saved {out_path.name} | template: {template.name} | screenshot: {shot.name}")
        browser.close()
    print(f"Done: {len(entries)} pin(s). Queue: {QUEUE_JSON.name}, {QUEUE_CSV.name}")


if __name__ == "__main__":
    main()
