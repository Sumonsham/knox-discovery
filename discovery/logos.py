"""Knox TV — real channel logos (once a week).

Reads iptv-org's open logo database and keeps the best logo of every Indian
and Bangladeshi channel (PNG / JPEG / WebP; no SVG, which phones cannot show).
Writes config/logos {map: {key: url}}; the apps use it for channels whose
playlist has no logo or a broken one. The key is the same as LogoBook.key().
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import requests

URL = "https://iptv-org.github.io/api/logos.json"
KEEP = (".in", ".bd")


def key(s: str) -> str:
    k = re.sub(r"@.*$", "", s.lower())
    k = re.sub(r"\.[a-z]{2}$", "", k)
    k = re.sub(r"[^a-z0-9]", "", k)
    while True:  # same steps as LogoBook.key() in the app
        n = re.sub(r"(hd|sd|fhd|uhd|4k|tv|india|channel)$", "", k)
        if n == k or len(n) <= 3:
            return k  # never cut a name down to 3 letters ("NDTV" stays)
        k = n


def score(e: dict) -> float:
    s = 0.0
    if e.get("in_use"):
        s += 4
    if not e.get("feed"):
        s += 2
    if not e.get("tags"):
        s += 1
    fmt = (e.get("format") or "").upper()
    s += {"PNG": 2, "WEBP": 1.5, "JPEG": 1}.get(fmt, 0)
    w = e.get("width") or 0
    s += min(w, 600) / 600  # bigger is sharper, up to a point
    return s


def build() -> dict[str, str]:
    data = requests.get(URL, timeout=60).json()
    best: dict[str, tuple[float, str]] = {}
    for e in data:
        ch = e.get("channel") or ""
        url = e.get("url") or ""
        if not ch.lower().endswith(KEEP) or not url.startswith("http"):
            continue
        if (e.get("format") or "").upper() == "SVG" or url.lower().endswith(".svg"):
            continue
        k = key(ch)
        if len(k) < 2:
            continue
        sc = score(e)
        if k not in best or sc > best[k][0]:
            best[k] = (sc, url)
    return {k: v[1] for k, v in best.items()}


def run(db, server_ts, log=print) -> str:
    m = build()
    db.collection("config").document("logos").set({"map": m, "at": server_ts})
    return f"{len(m)} channel logos"


def due(db) -> bool:
    d = db.collection("gh_meta").document("config").get()
    last = ((d.to_dict() or {}).get("lastRun") or {}).get("logos") if d.exists else None
    return last is None or datetime.now(timezone.utc) - last >= timedelta(days=7) - timedelta(minutes=10)
