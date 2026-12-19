#!/usr/bin/env python3
# Copyright (c) 2026 EazyWhale (https://github.com/lonion-1)
# SPDX-License-Identifier: MIT
"""Index scout: tiered fetch, low rate, clean snapshot.

Tier 1 httpx[http2]; escalate to curl_cffi (TLS impersonate) on
401/403/406/429/451/503 or transport error. UA profile rotates per
cycle and stays sticky inside it. Backoff + jitter, Retry-After
honoured, per-host breaker, ETag conditional requests, robots.txt
checked before the first cycle. Log lines carry counts only.
"""
import json
import random
import subprocess
import sys
import time
import tomllib
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "out"

UA_PROFILES = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) "
    "Gecko/20100101 Firefox/133.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/18.2 Safari/605.1.15",
]
ESCALATE = {401, 403, 406, 429, 451, 503}


class Fetcher:
    def __init__(self, cfg):
        self.delay = float(cfg.get("request_delay_seconds", 2))
        self.ua = random.choice(UA_PROFILES)
        self.errors = 0
        self.etags = {}
        state = OUT / ".etag.json"
        if state.exists():
            try:
                self.etags = json.loads(state.read_text())
            except Exception:
                self.etags = {}

    def headers(self, url):
        h = {
            "User-Agent": self.ua,
            "Accept": "application/json,text/plain,*/*;q=0.8",
            "Accept-Language": "id-ID,id;q=0.9,en;q=0.7",
            "Accept-Encoding": "gzip, deflate, br",
        }
        if url in self.etags:
            h["If-None-Match"] = self.etags[url]
        return h

    def _tier1(self, url):
        import httpx
        with httpx.Client(http2=True, timeout=20, follow_redirects=True) as c:
            r = c.get(url, headers=self.headers(url))
        return r.status_code, r.headers, r.content

    def _tier2(self, url):
        from curl_cffi import requests as cr
        r = cr.get(url, headers=self.headers(url),
                   impersonate="chrome", timeout=25)
        return r.status_code, r.headers, r.content

    def _tier0(self, url):
        # Local fallback when optional deps are absent.
        args = ["curl", "-sS", "--compressed", "--max-time", "30",
                "-w", "\n%{http_code}", "-A", self.ua,
                "-H", "Accept-Language: id-ID,id;q=0.9,en;q=0.7"]
        if url in self.etags:
            args += ["-H", f"If-None-Match: {self.etags[url]}"]
        out = subprocess.run(args + [url], capture_output=True,
                             timeout=40, check=True).stdout
        body, _, code = out.rpartition(b"\n")
        return int(code), {}, body

    def get_json(self, url):
        """Return parsed JSON, or None on 304 (unchanged)."""
        if self.errors >= 3:
            raise RuntimeError("breaker open")
        last = None
        for attempt in range(3):
            time.sleep(self.delay * random.uniform(0.75, 1.5))
            try:
                try:
                    status, headers, body = self._tier1(url)
                except ImportError:
                    status, headers, body = self._tier0(url)
                if status in ESCALATE:
                    try:
                        status, headers, body = self._tier2(url)
                    except ImportError:
                        pass
            except Exception as e:  # transport error: try stealth once
                last = e
                try:
                    status, headers, body = self._tier2(url)
                except Exception:
                    self.errors += 1
                    time.sleep(min(60, 2 ** attempt * 2) + random.uniform(0, 2))
                    continue
            if status == 304:
                return None
            if status == 429 or status >= 500:
                wait = float(headers.get("retry-after", 0) or 0)
                time.sleep(min(120, wait or 2 ** attempt * 3)
                           + random.uniform(0, 2))
                last = RuntimeError(f"http {status}")
                continue
            if status != 200:
                self.errors += 1
                raise RuntimeError(f"http {status}")
            try:
                parsed = json.loads(body.decode("utf-8", "replace"))
            except Exception:
                # Dirty DC IP can earn an HTML challenge with HTTP 200:
                # escalate stealth, then plain curl, before giving up.
                parsed = None
                for tier in (self._tier2, self._tier0):
                    try:
                        s2, h2, b2 = tier(url)
                        if s2 == 200:
                            parsed = json.loads(b2.decode("utf-8", "replace"))
                            headers = h2
                            break
                    except Exception:
                        continue
                if parsed is None:
                    last = RuntimeError("non-json body")
                    self.errors += 1
                    time.sleep(min(60, 2 ** attempt * 2)
                               + random.uniform(0, 2))
                    continue
            etag = headers.get("etag") if hasattr(headers, "get") else None
            if etag:
                self.etags[url] = etag
            self.errors = 0
            return parsed
        self.errors += 1
        raise RuntimeError(str(last))

    def save_state(self):
        OUT.mkdir(exist_ok=True)
        (OUT / ".etag.json").write_text(json.dumps(self.etags))


def robots_allows(fetcher, base, path):
    try:
        time.sleep(1)
        out = subprocess.run(
            ["curl", "-sS", "--compressed", "--max-time", "15",
             "-A", fetcher.ua, base + "/robots.txt"],
            capture_output=True, timeout=20, check=True).stdout.decode(
                "utf-8", "replace")
    except Exception:
        return True
    allow, disallow = [], []
    for line in out.splitlines():
        line = line.strip()
        if line.lower().startswith("allow:"):
            allow.append(line.split(":", 1)[1].strip())
        elif line.lower().startswith("disallow:"):
            disallow.append(line.split(":", 1)[1].strip())
    if any(path.startswith(a) for a in allow if a):
        return True
    return not any(path.startswith(d) for d in disallow if d)


def clean(it):
    return {
        "slug": it.get("slug"), "title": it.get("title"),
        "category": it.get("category"), "reward_usd": it.get("rewardAmount"),
        "paid_places": it.get("paidPlaces"), "deadline": it.get("deadline"),
        "status": it.get("status"), "entry_fee_list_usd": it.get("entryFeeUsd"),
        "submissions": it.get("submissionCount"),
        "url": "https://make.fun" + (it.get("url") or f"/bounty/{it.get('slug')}"),
    }


def main():
    cfg = tomllib.loads((ROOT / "config.toml").read_text())["source"]
    base = cfg["base"]
    categories = set(cfg.get("categories", []))
    min_reward = float(cfg.get("min_reward_usd", 50))
    now = datetime.now(timezone.utc)
    fetcher = Fetcher(cfg)
    errors = []

    if not robots_allows(fetcher, base, "/api/competitions"):
        print("robots: disallowed, stopping")
        return 1

    items, cursor = [], None
    for _ in range(int(cfg.get("max_pages", 5))):
        q = {"limit": cfg.get("page_limit", 200), "status": "open"}
        if cursor:
            q["cursor"] = cursor
        url = base + "/api/competitions?" + urllib.parse.urlencode(q)
        try:
            page = fetcher.get_json(url)
        except Exception as e:
            errors.append(f"list: {type(e).__name__}")
            break
        if page is None:  # 304: reuse previous snapshot wholesale
            print("unchanged (304)")
            fetcher.save_state()
            return 0
        items.extend(page.get("items", []))
        cursor = page.get("next_cursor")
        if not cursor:
            break

    if not items:
        # Never overwrite a good snapshot with an empty failure.
        print(f"open=0 shortlist=0 errors={len(errors)} kept_prev=1 entries=***")
        fetcher.save_state()
        return 1
    cleaned = [clean(i) for i in items]
    exclude = tuple(cfg.get("exclude_slug_prefixes", []))
    shortlist = [c for c in cleaned
                 if c["category"] in categories
                 and not (c["slug"] or "").startswith(exclude)
                 and (c["reward_usd"] or 0) >= min_reward
                 and c["deadline"]
                 and c["deadline"] > now.isoformat().replace("+00:00", "Z")]
    for c in shortlist:
        subs = c["submissions"] or 0
        c["paid_odds_pct"] = round(100 * (c["paid_places"] or 0) / subs, 3) if subs else None
        c["ev_usd_per_entry"] = round((c["reward_usd"] or 0) / subs, 4) if subs else None
    shortlist.sort(key=lambda c: (-(c["paid_odds_pct"] or 999), c["deadline"]))

    for c in shortlist:
        try:
            req = fetcher.get_json(
                f"{base}/api/competitions/{c['slug']}/requirements")
            if req is None:
                continue
            fee = req.get("entry_fee")
            c["entry_fee_verified"] = (
                None if fee is None
                else float(fee.get("amount_usd")) if isinstance(fee, dict)
                else fee)
            c["closes"] = (req.get("deadlines") or {}).get("entries_close")
        except Exception as e:
            c["entry_fee_verified"] = "unknown"
            errors.append(f"req: {type(e).__name__}")

    prev = {}
    prev_file = OUT / "index.jsonl"
    if prev_file.exists():
        try:
            for line in prev_file.read_text().splitlines():
                row = json.loads(line)
                if row.get("kind") == "entry":
                    prev[row["slug"]] = row
        except Exception:
            prev = {}
    cur = {c["slug"]: c for c in shortlist}
    diff = {
        "new": sorted(set(cur) - set(prev)),
        "gone": sorted(set(prev) - set(cur)),
        "fee_changed": sorted(
            s for s in set(cur) & set(prev)
            if cur[s].get("entry_fee_verified")
            != prev[s].get("entry_fee_verified")),
    }
    OUT.mkdir(exist_ok=True)
    rows = [{"kind": "meta",
             "checked_at_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
             "open_total": len(cleaned), "diff_vs_prev": diff,
             "errors": errors}]
    rows += [{"kind": "entry", **c} for c in shortlist]
    prev_file.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
    fetcher.save_state()
    # Public log: counts only, entries masked.
    print(f"open={len(cleaned)} shortlist={len(shortlist)} "
          f"new={len(diff['new'])} gone={len(diff['gone'])} "
          f"errors={len(errors)} entries=***")
    return 0


if __name__ == "__main__":
    sys.exit(main())
