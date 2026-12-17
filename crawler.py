#!/usr/bin/env python3
"""senja-recall: crawler daftar pantau bounty publik, rps rendah.

Satu siklus: ambil daftar kompetisi open dari make.fun (API publik,
tanpa login), parse jadi ringkasan bersih kecil (out/watch.json +
out/summary.md), verifikasi entry_fee shortlist di requirements
(list bisa bohong), dan hitung diff lawan snapshot sebelumnya.
Hasil bersih = token hemat: pembaca cukup membuka summary.md.

Stdlib saja. Request sekuensial dengan jeda dari watch.toml
(default 2 detik = 0,5 rps). Gagal satu request tidak membunuh
siklus; dicatat di summary.
"""
import gzip
import json
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "out"
UA = "senja-recall/1.0 (public bounty watchlist; low-rate)"


def fetch_json(url, delay):
    time.sleep(delay)
    # curl lebih tahan chunked-response make.fun daripada urllib
    # (IncompleteRead); fallback urllib bila curl tidak ada.
    try:
        out = subprocess.run(
            ["curl", "-sS", "--compressed", "--fail", "--max-time", "30",
             "-A", UA, url],
            capture_output=True, timeout=40, check=True)
        return json.loads(out.stdout.decode("utf-8", "replace"))
    except FileNotFoundError:
        req = urllib.request.Request(
            url, headers={"User-Agent": UA, "Accept-Encoding": "gzip"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
        return json.loads(raw.decode("utf-8", "replace"))


def clean_item(it):
    return {
        "slug": it.get("slug"),
        "title": it.get("title"),
        "category": it.get("category"),
        "reward_usd": it.get("rewardAmount"),
        "paid_places": it.get("paidPlaces"),
        "deadline": it.get("deadline"),
        "status": it.get("status"),
        "entry_fee_list_usd": it.get("entryFeeUsd"),
        "submissions": it.get("submissionCount"),
        "url": "https://make.fun" + (it.get("url") or f"/bounty/{it.get('slug')}"),
    }


def main():
    cfg = tomllib.loads((ROOT / "watch.toml").read_text())["source"]["makefun"]
    delay = float(cfg.get("request_delay_seconds", 2))
    categories = set(cfg.get("categories", ["Games"]))
    min_reward = float(cfg.get("min_reward_usd", 50))
    now = datetime.now(timezone.utc)
    errors = []

    items, cursor = [], None
    for _ in range(int(cfg.get("max_pages", 5))):
        q = {"limit": cfg.get("page_limit", 200), "status": "open"}
        if cursor:
            q["cursor"] = cursor
        url = cfg["base"] + "/api/competitions?" + urllib.parse.urlencode(q)
        try:
            page = fetch_json(url, delay)
        except Exception as e:  # noqa: BLE001 - catat, jangan mati
            errors.append(f"list: {type(e).__name__}: {e}")
            break
        items.extend(page.get("items", []))
        cursor = page.get("next_cursor")
        if not cursor:
            break

    cleaned = [clean_item(i) for i in items]
    shortlist = [
        c for c in cleaned
        if c["category"] in categories
        and (c["reward_usd"] or 0) >= min_reward
        and c["deadline"] and c["deadline"] > now.isoformat().replace("+00:00", "Z")
    ]
    shortlist.sort(key=lambda c: c["deadline"])

    # Verifikasi fee shortlist di requirements (sumber kebenaran).
    for c in shortlist:
        url = f"{cfg['base']}/api/competitions/{c['slug']}/requirements"
        try:
            req = fetch_json(url, delay)
            fee = req.get("entry_fee")
            # null = gratis; dict = berfee, ambil nominalnya saja
            c["entry_fee_verified"] = (
                None if fee is None
                else float(fee.get("amount_usd")) if isinstance(fee, dict)
                else fee)
            c["closes"] = (req.get("deadlines") or {}).get("entries_close")
        except Exception as e:  # noqa: BLE001
            c["entry_fee_verified"] = "unknown"
            errors.append(f"requirements {c['slug']}: {type(e).__name__}: {e}")

    prev = {}
    prev_file = OUT / "watch.json"
    if prev_file.exists():
        try:
            prev = {c["slug"]: c for c in
                    json.loads(prev_file.read_text()).get("shortlist", [])}
        except Exception:  # noqa: BLE001
            prev = {}
    cur = {c["slug"]: c for c in shortlist}
    diff = {
        "new": sorted(set(cur) - set(prev)),
        "gone": sorted(set(prev) - set(cur)),
        "fee_changed": sorted(
            s for s in set(cur) & set(prev)
            if cur[s].get("entry_fee_verified") != prev[s].get("entry_fee_verified")),
    }

    snapshot = {
        "checked_at_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "open_total": len(cleaned),
        "shortlist": shortlist,
        "diff_vs_prev": diff,
        "errors": errors,
    }
    OUT.mkdir(exist_ok=True)
    prev_file.write_text(json.dumps(snapshot, ensure_ascii=False, indent=1) + "\n")

    lines = [
        f"# Pantauan bounty — {snapshot['checked_at_utc']}",
        "",
        f"Kompetisi open: **{len(cleaned)}** · shortlist "
        f"({', '.join(sorted(categories))} ≥ ${min_reward:g}): **{len(shortlist)}**",
        "",
        "| Ronde | Hadiah | Tempat | Fee terverifikasi | Tutup (UTC) | Subs |",
        "|---|---|---|---|---|---|",
    ]
    for c in shortlist:
        fee = c.get("entry_fee_verified")
        fee_txt = "**GRATIS**" if fee is None else f"${fee}"
        lines.append(
            f"| [{c['title']}]({c['url']}) | ${c['reward_usd']:g} | "
            f"{c['paid_places']} | {fee_txt} | {c.get('closes') or c['deadline']} | "
            f"{c['submissions']} |")
    if not shortlist:
        lines.append("| (kosong) | | | | | |")
    lines += ["", f"Diff vs siklus lalu: baru={diff['new'] or '-'} "
                  f"hilang={diff['gone'] or '-'} fee-berubah={diff['fee_changed'] or '-'}"]
    if errors:
        lines += ["", "Error: " + "; ".join(errors)]
    summary = "\n".join(lines) + "\n"
    (OUT / "summary.md").write_text(summary)
    print(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
