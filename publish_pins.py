#!/usr/bin/env python3
"""Publish queued pins by sending them to a Make.com webhook (Make posts them to Pinterest).

Usage:  python publish_pins.py --limit 1 [--dry-run]
"""
import argparse
import json
import os
import random
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).parent
DEFAULT_QUEUE = ROOT / "output" / "pins_queue.json"
TIMEOUT = 30
MAX_429_RETRIES = 3


class WebhookError(RuntimeError):
    def __init__(self, msg, fatal=False):
        super().__init__(msg)
        self.fatal = fatal  # fatal -> abort the run (bad URL, rate limit exhausted, ambiguous timeout)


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


def mask(url):
    p = urllib.parse.urlsplit(url)
    return f"{p.scheme}://{p.netloc}/…{p.path[-6:]}" if p.path else url


def post_webhook(url, payload):
    """POST JSON. Success = any 2xx. Retries only 429; other failures are not retried (avoid duplicate pins)."""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    for attempt in range(1, MAX_429_RETRIES + 2):
        req = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                return r.status, r.read().decode(errors="replace")[:200]
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")[:300]
            msg = f"webhook returned HTTP {e.code}: {body}"
            if e.code == 429 and attempt <= MAX_429_RETRIES:
                try:
                    wait = float(e.headers.get("Retry-After", ""))
                except ValueError:
                    wait = 5 * 2 ** attempt
                wait = min(wait, 120) + random.uniform(0, 1)
                print(f"  {msg}\n  rate-limited; retrying in {wait:.0f}s (attempt {attempt}/{MAX_429_RETRIES})...")
                time.sleep(wait)
                continue
            if e.code in (404, 410):
                msg += " - webhook URL invalid or scenario deleted/off; check MAKE_WEBHOOK_URL."
            raise WebhookError(msg, fatal=e.code in (404, 410, 429)) from None
        except (socket.timeout, TimeoutError, urllib.error.URLError, ConnectionError) as e:
            raise WebhookError(f"network error/timeout ({e}); not retried to avoid duplicate pins - "
                               "check the Make scenario history before re-running.", fatal=True) from None


def save_queue(path, queue):
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(queue, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)  # atomic replace: never a half-written queue


def build_payload(rec, image_base_url):
    filename = Path(rec["image_path"]).name
    return {
        "title": rec["seo_title"][:100],
        "description": rec["seo_description"],
        "alt_text": rec["alt_text"],
        "link": rec["link"],
        "target_board": rec["target_board"],
        "angle": rec.get("angle", ""),
        "image_filename": filename,
        "image_url": f"{image_base_url.rstrip('/')}/{urllib.parse.quote(filename)}" if image_base_url else "",
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=1, help="max pins to send this run (default 1)")
    ap.add_argument("--dry-run", action="store_true", help="print payloads, send nothing, change nothing")
    ap.add_argument("--queue", type=Path, default=DEFAULT_QUEUE, help=argparse.SUPPRESS)
    args = ap.parse_args()

    load_env()
    webhook = os.environ.get("MAKE_WEBHOOK_URL", "").strip()
    image_base = os.environ.get("PINS_IMAGE_BASE_URL", "").strip()
    if not args.dry_run:
        missing = [k for k, v in (("MAKE_WEBHOOK_URL", webhook), ("PINS_IMAGE_BASE_URL", image_base)) if not v]
        if missing:
            sys.exit(f"Missing or empty: {', '.join(missing)}. Set it as an environment variable "
                     "(GitHub: Settings > Secrets and variables > Actions, and pass it in the workflow env) "
                     "or in .env (see .env.example) - or use --dry-run.")

    if not args.queue.exists():
        sys.exit(f"{args.queue} not found. Run generate_pins.py first.")
    queue = json.loads(args.queue.read_text(encoding="utf-8"))
    pending = [r for r in queue if r.get("status", "pending") != "published"]
    print(f"Queue: {len(queue)} total, {len(pending)} pending. Webhook: "
          f"{mask(webhook) if webhook else '(not set)'}. Mode: {'DRY-RUN' if args.dry_run else 'LIVE'}. "
          f"Limit: {args.limit}")

    sent = failed = 0
    batch = pending[:max(args.limit, 0)]
    for rec in batch:
        payload = build_payload(rec, image_base)
        print(f"\n[{rec.get('id', '?')}] {payload['title'][:70]} -> board '{payload['target_board']}' "
              f"(angle: {payload['angle']})")
        if args.dry_run:
            print("  DRY-RUN payload:\n" + json.dumps(payload, ensure_ascii=False, indent=2))
            if not payload["image_url"]:
                print("  note: PINS_IMAGE_BASE_URL not set; image_url empty")
            continue
        if not (ROOT / rec["image_path"]).exists():
            print(f"  WARNING: local image {rec['image_path']} not found (webhook still gets image_url)")
        try:
            status, body = post_webhook(webhook, payload)
        except WebhookError as e:
            rec["last_error"] = str(e)
            save_queue(args.queue, queue)
            print(f"  ERROR: {e}")
            failed += 1
            if e.fatal:
                print("Aborting run (fatal error).")
                break
            continue
        rec.update(status="published", published_at=datetime.now().isoformat(timespec="seconds"))
        rec.pop("last_error", None)
        save_queue(args.queue, queue)  # persist right after each success
        sent += 1
        print(f"  SENT (HTTP {status}) response: {body!r}")
        time.sleep(1)

    print(f"\nDone. sent={sent} failed={failed} remaining_pending={len(pending) - sent}")


if __name__ == "__main__":
    main()
