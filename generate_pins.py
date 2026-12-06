#!/usr/bin/env python3
"""Generate Pinterest pins (1000x1500 @2x) for an Etsy product using Gemini + Playwright.

Usage:  python generate_pins.py --count 5 [--dry-run]
"""
import argparse
import csv
import hashlib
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
              "screenshot", "palette", "image_sha256", "status", "published_at", "pin_id", "link"]

ANGLES = {
    "No Subscription": "Pay once, own it forever. No monthly fees, no recurring homeschool app costs.",
    "Offline Freedom": "100% offline single-file HTML app; works anywhere, no internet, no accounts, private family data.",
    "Kid Mode": "Distraction-free Kid Mode checklist and focus timer so kids own their day.",
    "Loop Scheduling": "Guilt-free Loop Scheduler: rotate subjects, no missed days, no overdue boxes.",
    "Stress-Free Portfolio": "Portfolio, attendance, curriculum tracker and 4 printable PDF templates make records effortless.",
    "Curriculum & Grades": "Curriculum tracker plus attendance, hours, grades and reading logs keep the whole school year organized in one place.",
    "Printable PDFs": "4 printable PDF templates (Print Studio) for the days you want paper, included with the offline planner.",
    "Calm Themes": "Three calm themes - Sage Botanical, Warm Mocha and Minimal Dark - so the planner feels peaceful, not clinical.",
}
ANGLE_BOARDS = {
    "No Subscription": ["Digital Homeschool Planners", "Offline & Minimalist Planning"],
    "Offline Freedom": ["Offline & Minimalist Planning", "Digital Homeschool Planners"],
    "Kid Mode": ["Homeschool Organization Ideas", "Digital Homeschool Planners"],
    "Loop Scheduling": ["Loop Scheduling & Routines", "Homeschool Organization Ideas"],
    "Stress-Free Portfolio": ["Homeschool Portfolio & Records", "Homeschool Organization Ideas"],
    "Curriculum & Grades": ["Homeschool Organization Ideas", "Homeschool Portfolio & Records"],
    "Printable PDFs": ["Digital Homeschool Planners", "Homeschool Organization Ideas"],
    "Calm Themes": ["Offline & Minimalist Planning", "Digital Homeschool Planners"],
}


# Preferred screenshots per angle: exact filenames first, then filename keywords, then anything.
ANGLE_SHOTS = {
    "Kid Mode": (["screen4_kidmode.png"], ["kid", "mode"]),
    "Loop Scheduling": (["screen5_loop.png"], ["loop", "schedule", "planner"]),
    "Stress-Free Portfolio": (["screen5_loop.png", "screen1_sage.png"],
                              ["portfolio", "records", "curriculum", "dashboard"]),
    "No Subscription": (["screen1_sage.png", "screen2_mocha.png"], ["sage", "mocha"]),
    "Offline Freedom": (["screen2_mocha.png", "screen3_dark.png"], ["mocha", "dark"]),
    "Curriculum & Grades": (["screen1_sage.png", "screen5_loop.png"], ["curriculum", "dashboard", "sage"]),
    "Printable PDFs": (["screen1_sage.png", "screen5_loop.png"], ["dashboard", "sage", "loop"]),
    "Calm Themes": (["screen1_sage.png", "screen2_mocha.png", "screen3_dark.png"], ["sage", "mocha", "dark"]),
}

# Colour palettes applied to the templates by hex substitution (sage = templates as authored).
_BASE = ["#7A8B7B", "#F7F4EF", "#3A322C", "#5b5047", "#EFEAE2", "#EFE9DF", "#D9D2C5", "#C9C1B5", "#5d6e5e"]
PALETTES = {
    "sage": _BASE,
    "mocha": ["#A47551", "#F6EDE2", "#3B2A20", "#6B5445", "#EADFD0", "#EFE3D3", "#E3D2BD", "#CDB9A0", "#8A5E3F"],
    "dark": ["#8FA690", "#24211E", "#F2EDE4", "#CFC7B8", "#2E2A26", "#2A2622", "#4A433B", "#5A5148", "#A9BBAA"],
}
HOOK_STYLES = ["a question", "a bold benefit statement", "a calm 'finally' statement",
               "a contrast ('X without Y')", "a 'for families who...' line", "a number or feature-led line"]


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


def build_prompt(product, angle, boards, style="", avoid=()):
    return f"""You are a Pinterest SEO copywriter for an Etsy digital product.
Product: {product['name']}
Features: {'; '.join(product['features'])}
Marketing angle for THIS pin: "{angle}" - {ANGLES[angle]}
Tone: calm, editorial, warm, helpful; no hype, no emojis, no hashtags.
Only claim things listed in the features above (never invent features, prices or numbers).
Write the hook_text as {style or 'any style'}.
{('Do NOT reuse or closely paraphrase these existing hooks/titles: ' + json.dumps(list(avoid)[-160:])) if avoid else ''}

Return JSON with exactly these keys:
- hook_text: 4-7 words, the text overlaid on the image, tied to the angle
- sub_text: short subtitle for the image, max 12 words
- seo_title: max 100 characters, keyword-rich (e.g. homeschool planner, offline)
- seo_description: 300-450 characters, natural keywords and a clear call to action to get it on Etsy
- alt_text: factual description of the pin image (a homeschool planner app screenshot in a styled frame), max 400 chars
- target_board: one of {json.dumps(boards)}
"""


API_BASE = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_MODEL = "gemini-3.5-flash-lite"  # fast Flash model; auto-falls back via ListModels if unavailable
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
        "generationConfig": {"responseMimeType": "application/json", "temperature": 1.1},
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


def validate(copy, boards, avoid=()):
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
    used = {a.lower() for a in avoid}
    if copy["hook_text"].strip().lower() in used or copy["seo_title"].strip().lower() in used:
        problems.append("hook_text or seo_title duplicates an existing pin; write a different one")
    return problems


def generate_copy(product, angle, api_key, model, dry_run, style="", avoid=()):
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
    prompt = build_prompt(product, angle, boards, style, avoid)
    for attempt in range(6):
        try:
            copy = call_gemini(prompt + (f"\nFix these issues from last attempt: {last}" if last else ""),
                               api_key, model)
            last = validate(copy, boards, avoid)
            if not last:
                return copy
            print(f"  retry ({'; '.join(last)})")
        except (urllib.error.URLError, KeyError, ValueError, json.JSONDecodeError) as e:
            last = [f"error: {e}"]
            print(f"  retry ({e})")
            time.sleep(2 * (attempt + 1))
    # Last resort: salvage by trimming rather than failing the whole batch
    if (isinstance(copy := locals().get("copy"), dict) and not validate_missing(copy)
            and not any("duplicate" in x or "hook_text must" in x for x in last)):
        copy["seo_title"] = copy["seo_title"][:100]
        if copy["target_board"] not in boards:
            copy["target_board"] = boards[0]
        return copy
    raise RuntimeError(f"Gemini failed for angle {angle}: {last}")


def validate_missing(copy):
    return [k for k in ("hook_text", "sub_text", "seo_title", "seo_description", "alt_text", "target_board")
            if not isinstance(copy.get(k), str) or not copy[k].strip()]


def apply_palette(src, palette):
    # one regex pass so swapped colours (dark palette) never get re-substituted
    mapping = {a.lower(): b for a, b in zip(_BASE, PALETTES[palette])}
    return re.sub(r"#[0-9A-Fa-f]{6}\b", lambda m: mapping.get(m.group(0).lower(), m.group(0)), src)


def render_pin(page, template, screenshot, copy, out_path, palette="sage"):
    src = apply_palette(template.read_text(encoding="utf-8"), palette)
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


def build_link(base, pin_id):
    """Product URL + per-pin UTM tracking (existing query string is replaced, so this is idempotent)."""
    return f"{base.split('?')[0]}?utm_source=pinterest&utm_medium=social&utm_campaign={pin_id}"


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_queue():
    if QUEUE_JSON.exists():
        return json.loads(QUEUE_JSON.read_text(encoding="utf-8"))
    return []


def save_queue(queue):
    """Atomic JSON write, then regenerate the CSV from the full queue (always in sync)."""
    tmp = QUEUE_JSON.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(queue, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(QUEUE_JSON)
    with QUEUE_CSV.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in queue:
            w.writerow({k: r.get(k, "") for k in CSV_FIELDS})


def candidate_shots(angle, shots):
    exact, keywords = ANGLE_SHOTS.get(angle, ([], []))
    by_name = {s.name: s for s in shots}
    cands = [by_name[n] for n in exact if n in by_name]
    return cands or [s for s in shots if any(k in s.name.lower() for k in keywords)] or list(shots)


def build_plan(n, templates, shots, used_combos):
    """n x (angle, template, screenshot, palette); every combo is unused and unique across the queue."""
    order = list(ANGLES)
    random.shuffle(order)
    pools = {}
    for ang in order:
        pool = [(t, sh, pal) for sh in candidate_shots(ang, shots) for t in templates for pal in PALETTES
                if (t.name, sh.name, pal) not in used_combos]
        random.shuffle(pool)
        pools[ang] = pool
    plan, prev_t = [], None
    for i in range(n):
        ang = order[i % len(order)]
        pool = pools[ang]
        if not pool:  # preferred screenshots exhausted: widen to every screenshot
            pool = pools[ang] = [(t, sh, pal) for sh in shots for t in templates for pal in PALETTES
                                 if (t.name, sh.name, pal) not in used_combos]
            random.shuffle(pool)
        if not pool:
            sys.exit("No unused template/screenshot/palette combinations left.")
        idx = next((j for j, c in enumerate(pool) if c[0] != prev_t), 0)
        t, sh, pal = pool.pop(idx)
        for ps in pools.values():  # a combo is used at most once overall
            if (t, sh, pal) in ps:
                ps.remove((t, sh, pal))
        used_combos.add((t.name, sh.name, pal))
        plan.append((ang, t, sh, pal))
        prev_t = t
    return plan


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--count", type=int, default=5, help="number of pins to generate")
    ap.add_argument("--top-up", type=int, default=None, metavar="N",
                    help="generate just enough pins so that N are pending (overrides --count)")
    ap.add_argument("--model", default=None, help="Gemini model (default: env GEMINI_MODEL or gemini-3.5-flash-lite)")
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

    queue = load_queue()
    # backfill hashes of existing images so duplicates against old pins are caught too
    for r in queue:
        f = ROOT / r["image_path"]
        if not r.get("image_sha256") and f.exists():
            r["image_sha256"] = sha256_file(f)
    known_hashes = {r["image_sha256"] for r in queue if r.get("image_sha256")}
    used_combos = {(r.get("template"), r.get("screenshot"), r.get("palette", "sage")) for r in queue}
    avoid = [x for r in queue for x in (r.get("hook_text", ""), r.get("seo_title", "")) if x]

    count = args.count
    if args.top_up is not None:
        pending = sum(1 for r in queue if r.get("status", "pending") == "pending")
        count = max(0, args.top_up - pending)
        print(f"Pending: {pending}; target: {args.top_up}; generating {count}")
    if count == 0:
        save_queue(queue)
        return
    plan = build_plan(count, templates, shots, used_combos)

    made = 0
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(viewport={"width": 1000, "height": 1500}, device_scale_factor=2)
        page = ctx.new_page()
        for i, (angle, template, shot, palette) in enumerate(plan):
            style = HOOK_STYLES[i % len(HOOK_STYLES)]
            print(f"[{i+1}/{count}] angle: {angle} | style: {style}")
            try:
                copy = generate_copy(product, angle, api_key, model, args.dry_run, style, avoid)
            except RuntimeError as e:
                print(f"  SKIPPED this pin: {e}")  # re-run with --top-up to fill the gap
                continue
            copy["hook_text"] = copy["hook_text"].strip()
            copy["hook_text"] = copy["hook_text"][:1].upper() + copy["hook_text"][1:]
            pin_id = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
            out_path = OUTPUT / f"pin_{pin_id}.png"
            render_pin(page, template, shot, copy, out_path, palette)
            digest = sha256_file(out_path)
            if digest in known_hashes:
                out_path.unlink()
                print(f"  SKIPPED: identical image hash {digest[:12]} already exists")
                continue
            known_hashes.add(digest)
            avoid += [copy["hook_text"], copy["seo_title"]]
            queue.append({
                "id": pin_id,
                "created_at": datetime.now().isoformat(timespec="seconds"),
                "image_path": str(out_path.relative_to(ROOT)),
                **{k: copy[k].strip() for k in ("hook_text", "sub_text", "seo_title", "seo_description",
                                                  "alt_text", "target_board")},
                "angle": angle,
                "template": template.name,
                "screenshot": shot.name,
                "palette": palette,
                "image_sha256": digest,
                "link": build_link(product["link"], pin_id),
                "status": "pending",
            })
            save_queue(queue)  # persist after every pin so a crash loses nothing
            made += 1
            print(f"  saved {out_path.name} | {template.name} | {shot.name} | {palette} | sha256 {digest[:12]}")
        browser.close()
    save_queue(queue)
    print(f"Done: {made} new pin(s). Queue: {QUEUE_JSON.name}, {QUEUE_CSV.name}")


if __name__ == "__main__":
    main()
