"""Knox TV — one ready playlist instead of hundreds (every 6 hours).

Phones and TVs used to download every approved GitHub playlist one by one
(500+ files) — a weak TV box hung for a long time on the first start. Here the
cloud does that work once:

* reads every enabled GitHub source (`sources`, origin "github");
* a playlist with any paid-channel name stays a separate source, exactly as
  the admin approved it (never copied into the public file);
* the rest are merged: Indian channels only (all countries when the admin
  switch config/app.allCountries is on), duplicate links removed;
* the file goes to the repo's `merged` branch (replaced each time, no
  history build-up) and one source `knox_merged` points the apps at it;
  every merged GitHub source is marked `merged: true`, so the apps skip it.
"""
from __future__ import annotations

import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests

from auto_approve import looks_paid
from engine import parse_m3u

OUT_DIR = "out"
OUT_FILE = os.path.join(OUT_DIR, "knox.m3u")
MAX_BYTES = 8 * 1024 * 1024

_INDIAN = re.compile(
    r"\b(india|indian|hindi|bangla|bengali|tamil|telugu|kannada|malayalam|marathi|gujarati|punjabi|odia|oriya|"
    r"assamese|bhojpuri|urdu|kolkata|mumbai|delhi|dd |doordarshan)\b", re.I)


def indian(e: dict) -> bool:
    a = e["attrs"]
    if "in" in [c.strip().lower() for c in (a.get("tvg-country") or "").replace(";", ",").split(",")]:
        return True
    if (a.get("tvg-id") or "").lower().split("@")[0].endswith(".in"):
        return True
    text = f"{e['name']} {e.get('group') or ''} {a.get('tvg-language') or ''}"
    return bool(_INDIAN.search(text))


def due(db, hours: int = 6) -> bool:
    d = db.collection("gh_meta").document("config").get()
    last = ((d.to_dict() or {}).get("lastRun") or {}).get("merge") if d.exists else None
    return last is None or datetime.now(timezone.utc) - last >= timedelta(hours=hours) - timedelta(minutes=10)


def _fetch(url: str) -> str | None:
    try:
        r = requests.get(url, timeout=(8, 25), stream=True)
        if r.status_code != 200:
            return None
        body = b""
        for chunk in r.iter_content(64 * 1024):
            body += chunk
            if len(body) > MAX_BYTES:
                return None  # far too big for phones / TVs anyway
        return body.decode("utf-8", "replace")
    except Exception:
        return None


def _q(v: str) -> str:
    return (v or "").replace('"', "'")


def run(db, server_ts, log=print) -> str:
    app = db.collection("config").document("app").get()
    all_countries = (app.to_dict() or {}).get("allCountries") is True if app.exists else False
    docs = [d for d in db.collection("sources").where("origin", "==", "github").get()
            if (d.to_dict() or {}).get("enabled") is True and (d.to_dict() or {}).get("url")]
    log(f"[merge] {len(docs)} enabled GitHub playlists")
    with ThreadPoolExecutor(max_workers=16) as pool:
        bodies = list(pool.map(lambda d: _fetch(d.to_dict()["url"]), docs))

    seen: set[str] = set()
    lines = ["#EXTM3U"]
    merged_ids, kept_apart, failed = [], 0, 0
    for d, body in zip(docs, bodies):
        if body is None:
            failed += 1
            continue
        _, entries = parse_m3u(body)
        if any(looks_paid(e["name"], e.get("group") or "") for e in entries):
            kept_apart += 1  # stays its own source, as approved
            continue
        merged_ids.append(d.id)
        for e in entries:
            if e["url"] in seen or not (all_countries or indian(e)):
                continue
            seen.add(e["url"])
            a = e["attrs"]
            attrs = " ".join(f'{k}="{_q(a.get(k))}"' for k in
                             ("tvg-id", "tvg-name", "tvg-logo", "tvg-country", "tvg-language") if a.get(k))
            grp = _q(e.get("group") or "")
            lines.append(f'#EXTINF:-1 {attrs} group-title="{grp}",{e["name"].replace(chr(10), " ")}')
            if e.get("referrer"):
                lines.append(f"#EXTVLCOPT:http-referrer={e['referrer']}")
            if e.get("ua"):
                lines.append(f"#EXTVLCOPT:http-user-agent={e['ua']}")
            lines.append(e["url"])

    channels = len(seen)
    if channels == 0:
        return f"nothing merged ({failed} failed) — apps keep the separate playlists"
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(OUT_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    repo = os.environ.get("GITHUB_REPOSITORY", "")
    url = f"https://raw.githubusercontent.com/{repo}/merged/knox.m3u"
    db.collection("sources").document("knox_merged").set({
        "name": "Knox TV — সব GitHub চ্যানেল (একসাথে)", "type": "m3uUrl", "url": url, "enabled": True,
        "origin": "merged", "channels": channels, "playlists": len(merged_ids), "updatedAt": server_ts,
    }, merge=True)
    merged_set = set(merged_ids)
    batch, n = db.batch(), 0
    for d in docs:
        want = d.id in merged_set
        if ((d.to_dict() or {}).get("merged") is True) != want:
            batch.update(d.reference, {"merged": want})
            n += 1
            if n % 400 == 0:
                batch.commit()
                batch = db.batch()
    batch.commit()
    return f"{len(merged_ids)} playlists → {channels} channels in one file; {kept_apart} kept apart (paid names); {failed} failed"
