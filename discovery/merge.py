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
* every channel gets its language and category (classify.py — the app uses
  the very same rules) and the links of the same channel sit together;
* every channel gets a fixed number (config/channel_numbers*), the same on
  every phone and TV; a number, once given, never changes.
"""
from __future__ import annotations

import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests

import classify as C
from auto_approve import looks_paid
from engine import parse_m3u

OUT_DIR = "out"
OUT_FILE = os.path.join(OUT_DIR, "knox.m3u")
MAX_BYTES = 8 * 1024 * 1024
MAX_LINKS = 8          # servers kept per channel
SHARD = 8000           # channel numbers per Firestore document (1 MB limit)
IPTV_ORG = "https://iptv-org.github.io/api"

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
    if _INDIAN.search(text):
        return True
    # A channel in an Indian language (well-known name, or written in
    # Bengali / Hindi / ... script) is Indian too.
    lang = C.language(e["name"], a.get("tvg-language"), e.get("group"))
    return lang is not None and lang not in ("English", "Urdu", "Nepali")


def country_of(attrs: dict) -> str:
    """Same as the app (adapters.dart): tvg-country, else from tvg-id, else IN."""
    raw = attrs.get("tvg-country")
    if not raw:
        m = re.search(r"\.([a-zA-Z]{2})(@|$)", attrs.get("tvg-id") or "")
        raw = m.group(1) if m else "IN"
    first = re.split(r"[;, ]", raw.upper())[0]
    return first or "IN"


def _sort_key(ch):
    lo = C.LANG_ORDER.index(ch["lang"]) if ch["lang"] in C.LANG_ORDER else len(C.LANG_ORDER)
    go = C.GENRES.index(ch["cat"]) if ch["cat"] in C.GENRES else len(C.GENRES)
    return (lo, ch["lang"] or "~", go, ch["name"].lower())


def assign_numbers(db, keys: dict, server_ts) -> int:
    """New channels get the next free numbers (Bengali, Hindi, English, ...,
    then category, then name). Numbers already given never change."""
    head = db.collection("config").document("channel_numbers").get()
    h = (head.to_dict() or {}) if head.exists else {}
    nums = {}
    for i in range(int(h.get("shards") or 0)):
        d = db.collection("config").document(f"channel_numbers_{i}").get()
        nums.update(((d.to_dict() or {}).get("map") or {}) if d.exists else {})
    nxt = int(h.get("next") or (max(nums.values()) + 1 if nums else 1))
    new = sorted((ch for k, ch in keys.items() if k not in nums), key=_sort_key)
    for ch in new:
        nums[ch["key"]] = nxt
        nxt += 1
    if new:
        shards = {}
        for k, n in nums.items():
            shards.setdefault((n - 1) // SHARD, {})[k] = n
        count = max(shards) + 1
        for i in range(count):
            db.collection("config").document(f"channel_numbers_{i}").set({"map": shards.get(i, {})})
        db.collection("config").document("channel_numbers").set(
            {"next": nxt, "shards": count, "count": len(nums), "updatedAt": server_ts})
    for k, ch in keys.items():
        ch["num"] = nums.get(k)
    return len(new)


def iptv_org_keys(all_countries: bool) -> dict:
    """The app's iptv-org channels, so they get numbers too."""
    out = {}
    try:
        chans = requests.get(f"{IPTV_ORG}/channels.json", timeout=120).json()
        streams = requests.get(f"{IPTV_ORG}/streams.json", timeout=120).json()
    except Exception:
        return out
    with_stream = {s.get("channel") for s in streams if isinstance(s.get("url"), str)}
    for c in chans:
        if c.get("id") not in with_stream or c.get("is_nsfw") or c.get("closed"):
            continue
        country = c.get("country") or "INT"
        if not all_countries and country != "IN":
            continue
        name = c.get("name") or ""
        lang = C.language(name)
        key = C.dup_key(name, country)
        out.setdefault(key, {"key": key, "name": name, "lang": lang,
                             "cat": C.category(name, " ".join(c.get("categories") or []), lang)})
    return out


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

    def describe(e):
        a, name, group = e["attrs"], (e["name"] or "").replace("\n", " ").strip(), e.get("group") or ""
        country = country_of(a)
        lang = C.language(name, a.get("tvg-language"), group)
        return {"key": C.dup_key(name, country), "name": name, "lang": lang,
                "cat": C.category(name, group, lang), "country": country}

    seen: set[str] = set()
    chans: dict = {}       # channels inside the one public file
    numbered: dict = {}    # every channel that gets a number
    merged_ids, kept_apart, failed = [], 0, 0
    for d, body in zip(docs, bodies):
        if body is None:
            failed += 1
            continue
        _, entries = parse_m3u(body)
        if any(looks_paid(e["name"], e.get("group") or "") for e in entries):
            kept_apart += 1  # stays its own source, as approved (only numbered here)
            for e in entries:
                if all_countries or indian(e):
                    ch = describe(e)
                    if not ch["key"].startswith("|"):
                        numbered.setdefault(ch["key"], ch)
            continue
        merged_ids.append(d.id)
        for e in entries:
            if e["url"] in seen or not (all_countries or indian(e)):
                continue
            seen.add(e["url"])
            ch0 = describe(e)
            if ch0["key"].startswith("|"):
                continue
            ch = chans.get(ch0["key"])
            if ch is None:
                a = e["attrs"]
                ch = chans[ch0["key"]] = {**ch0, "logo": a.get("tvg-logo") or "", "tvg": a.get("tvg-id") or "", "links": []}
                numbered.setdefault(ch["key"], ch)
            if not ch["logo"] and e["attrs"].get("tvg-logo"):
                ch["logo"] = e["attrs"]["tvg-logo"]
            if len(ch["links"]) < MAX_LINKS:
                ch["links"].append((e["url"], e.get("referrer"), e.get("ua")))

    if not chans:
        return f"nothing merged ({failed} failed) — apps keep the separate playlists"
    for k, ch in iptv_org_keys(all_countries).items():
        numbered.setdefault(k, ch)
    new_numbers = assign_numbers(db, numbered, server_ts)

    # Channel order = channel number; language, category and number written
    # in, so every phone and TV puts each channel in the same place.
    lines = ["#EXTM3U"]
    links = 0
    for ch in sorted(chans.values(), key=lambda c: c.get("num") or 10 ** 9):
        head = (f'#EXTINF:-1 tvg-id="{_q(ch["tvg"])}" tvg-name="{_q(ch["name"])}" tvg-logo="{_q(ch["logo"])}" '
                f'tvg-language="{_q(ch["lang"] or "")}" tvg-country="{_q(ch["country"])}" '
                f'tvg-chno="{ch.get("num") or ""}" group-title="{_q(ch["cat"])}",{ch["name"]}')
        for url, ref, ua in ch["links"]:
            lines.append(head)
            if ref:
                lines.append(f"#EXTVLCOPT:http-referrer={ref}")
            if ua:
                lines.append(f"#EXTVLCOPT:http-user-agent={ua}")
            lines.append(url)
            links += 1
    channels = len(chans)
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
    return (f"{len(merged_ids)} playlists → {channels} channels ({links} links) in one file; "
            f"{kept_apart} kept apart (paid names); {failed} failed; {new_numbers} new channel numbers")
