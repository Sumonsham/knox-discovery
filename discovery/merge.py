"""Two classified, numbered playlists for every phone and TV.

Every enabled GitHub playlist is read here in the cloud, each channel is
* recognised as Indian or not (same rule as the app: Indian only unless the
  admin turned "All countries" on),
* put in its language and category (classify.py — the app uses the same rules),
* merged with the same channel from other playlists (up to MAX_LINKS servers),
* split into a main free/unknown feed and one consolidated paid feed,
* given a fixed channel number that never changes (config/channel_numbers*),
  shared by every phone and TV.
The main and paid files are pushed together to the repo's "merged" branch
(replaced each time, no history growth) and announced as sources/knox_merged
and sources/knox_paid. Phones and TVs load those two files instead of hundreds
of separate playlists.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor

import requests

import classify as C
from engine import parse_m3u
from indian_channels import classify_channel

MAX_LINKS = 5          # servers kept per channel
SHARD = 8000           # channel numbers per Firestore document (1 MB limit)
IPTV_ORG = "https://iptv-org.github.io/api"


def _country(attrs: dict) -> str:
    """Same as the app (adapters.dart): tvg-country, else from tvg-id, else IN."""
    raw = attrs.get("tvg-country")
    if not raw:
        m = re.search(r"\.([a-zA-Z]{2})(@|$)", attrs.get("tvg-id") or "")
        raw = m.group(1) if m else "IN"
    first = re.split(r"[;, ]", raw.upper())[0]
    return first or "IN"


def _fetch(url: str) -> str | None:
    try:
        r = requests.get(url, timeout=(15, 60), headers={"User-Agent": "KnoxTV-Merge"})
        if r.status_code != 200:
            return None
        text = r.content.decode("utf-8", "replace").lstrip("﻿")
        return text if text.lstrip().startswith("#EXTM3U") else None
    except Exception:
        return None


def _q(s) -> str:
    return str(s or "").replace('"', "'").replace("\n", " ").strip()


def _sort_key(ch):
    lo = C.LANG_ORDER.index(ch["lang"]) if ch["lang"] in C.LANG_ORDER else len(C.LANG_ORDER)
    go = C.GENRES.index(ch["cat"]) if ch["cat"] in C.GENRES else len(C.GENRES)
    return (lo, ch["lang"] or "~", go, ch["name"].lower())


# ------------------------------------------------------------ channel numbers
def load_numbers(db):
    head = db.collection("config").document("channel_numbers").get()
    h = (head.to_dict() or {}) if head.exists else {}
    nums = {}
    for i in range(int(h.get("shards") or 0)):
        d = db.collection("config").document(f"channel_numbers_{i}").get()
        nums.update(((d.to_dict() or {}).get("map") or {}) if d.exists else {})
    nxt = int(h.get("next") or (max(nums.values()) + 1 if nums else 1))
    return nums, nxt


def save_numbers(db, nums, nxt, server_ts):
    shards = {}
    for k, n in nums.items():
        shards.setdefault((n - 1) // SHARD, {})[k] = n
    count = (max(shards) + 1) if shards else 0
    for i in range(count):
        db.collection("config").document(f"channel_numbers_{i}").set({"map": shards.get(i, {})})
    db.collection("config").document("channel_numbers").set(
        {"next": nxt, "shards": count, "count": len(nums), "updatedAt": server_ts})


def assign_numbers(db, channels: dict, server_ts) -> int:
    """New channels get the next free numbers (Bengali, Hindi, English, ...
    then category, then name); a number, once given, never changes."""
    nums, nxt = load_numbers(db)
    new = sorted((ch for k, ch in channels.items() if k not in nums), key=_sort_key)
    for ch in new:
        nums[ch["key"]] = nxt
        nxt += 1
    if new or not nums:
        save_numbers(db, nums, nxt, server_ts)
    for k, ch in channels.items():
        ch["num"] = nums.get(k)
    return len(new)


# ------------------------------------------------------------ other sources (numbers only)
def iptv_org_channels(all_countries: bool) -> dict:
    """Channels of the app's iptv-org source, so they get numbers too."""
    out = {}
    try:
        chans = requests.get(f"{IPTV_ORG}/channels.json", timeout=120).json()
        streams = requests.get(f"{IPTV_ORG}/streams.json", timeout=120).json()
    except Exception:
        return out
    with_stream = {s.get("channel") for s in streams if isinstance(s.get("url"), str)}
    for c in chans:
        cid = c.get("id")
        if cid not in with_stream or c.get("is_nsfw") or c.get("closed"):
            continue
        country = c.get("country") or "INT"
        if not all_countries and country != "IN":
            continue
        name = c.get("name") or ""
        lang = C.language(name)
        cat = C.category(name, " ".join(c.get("categories") or []), lang)
        key = C.dup_key(name, country)
        out.setdefault(key, {"key": key, "name": name, "lang": lang, "cat": cat})
    return out


# ------------------------------------------------------------ publish
def push_branch(files: dict[str, str]) -> str | None:
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not repo or not token:
        return None
    tmp = tempfile.mkdtemp()
    try:
        for name, path in files.items():
            if os.path.basename(name) != name:
                raise ValueError("playlist filename must be a basename")
            shutil.copy(path, os.path.join(tmp, name))
        def git(*a):
            subprocess.run(["git", *a], cwd=tmp, check=True, capture_output=True)
        git("init", "-q")
        git("checkout", "-q", "-b", "merged")
        git("config", "user.name", "knox-bot")
        git("config", "user.email", "knox-bot@users.noreply.github.com")
        git("add", "-A")
        git("commit", "-q", "-m", "merged playlists")
        git("push", "-q", "-f", f"https://x-access-token:{token}@github.com/{repo}.git", "merged")
        return f"https://raw.githubusercontent.com/{repo}/merged/"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run_merge(engine) -> str:
    db = engine.db
    app_cfg = db.collection("config").document("app").get()
    all_countries = bool(((app_cfg.to_dict() or {}) if app_cfg.exists else {}).get("allCountries"))

    srcs = []
    for d in db.collection("sources").where("origin", "==", "github").get():
        m = d.to_dict() or {}
        if m.get("enabled") is False or not isinstance(m.get("url"), str):
            continue
        srcs.append((d.id, m))
    srcs.sort(key=lambda x: -int(x[1].get("indianChannels") or 0))  # richest playlists first

    with ThreadPoolExecutor(8) as ex:
        bodies = list(ex.map(lambda s: _fetch(s[1]["url"]), srcs))

    channels = {"main": {}, "paid": {}}
    used = {"main": 0, "paid": 0}
    ok_ids = []
    for (sid, _), body in zip(srcs, bodies):
        if body is None:
            continue
        ok_ids.append(sid)
        _, items = parse_m3u(body)
        for e in items:
            attrs, name = e["attrs"], (e["name"] or "").strip()
            group = e.get("group") or attrs.get("tvg-category") or attrs.get("category") or ""
            if not name:
                continue
            classification = classify_channel(name, attrs, group)
            if not all_countries and not classification["isIndian"]:
                # Also Indian: a channel in an Indian language (e.g. its name in Bengali script).
                lang0 = C.language(name, attrs.get("tvg-language"), group)
                if lang0 is None or lang0 in ("English", "Urdu", "Nepali"):
                    continue
            tier = str(classification["accessTier"])
            feed = "paid" if tier == "paid" else "main"
            country = _country(attrs)
            key = C.dup_key(name, country)
            if key.startswith("|"):
                continue
            lang = C.language(name, attrs.get("tvg-language"), group) or classification.get("language")
            category = C.category(name, group, lang)
            # Keep the genre when it can be inferred. If a paid channel has no
            # genre metadata, use Entertainment instead of the catch-all Other.
            if tier == "paid" and category == "Other":
                category = "Entertainment"
            ch = channels[feed].get(key)
            if ch is None:
                ch = channels[feed][key] = {
                    "key": key, "name": name, "lang": lang, "cat": category, "tier": tier,
                    "country": country, "logo": attrs.get("tvg-logo") or "", "tvg": attrs.get("tvg-id") or "",
                    "links": [], "urls": set(),
                }
            else:
                if ch["lang"] is None and lang is not None:
                    ch["lang"] = lang
                if category not in ("Other", "Entertainment") or ch["cat"] == "Other":
                    ch["cat"] = category
                if tier == "free":
                    ch["tier"] = "free"
            if not ch["logo"] and attrs.get("tvg-logo"):
                ch["logo"] = attrs["tvg-logo"]
            if e["url"] in ch["urls"] or len(ch["links"]) >= MAX_LINKS:
                continue
            ch["urls"].add(e["url"])
            ch["links"].append((e["url"], e.get("referrer"), e.get("ua")))
            used[feed] += 1

    # Numbers also for the app's other sources (iptv-org), so every channel
    # has the same number on every phone and TV.
    others = iptv_org_channels(all_countries)
    main_channels, paid_channels = channels["main"], channels["paid"]
    if not main_channels and not paid_channels:
        return f"nothing merged ({len(srcs) - len(ok_ids)} failed) — previous merged feeds preserved"
    everything = {**others, **main_channels, **paid_channels}
    added = assign_numbers(db, everything, engine.SERVER)
    for channel_group in (main_channels, paid_channels):
        for key, ch in channel_group.items():
            ch["num"] = everything[key].get("num")

    def write_playlist(path: str, entries: dict) -> None:
        with open(path, "w", encoding="utf-8") as f:
            f.write("#EXTM3U\n")
            for ch in sorted(entries.values(), key=lambda c: (c.get("num") or 10**9)):
                head = (f'#EXTINF:-1 tvg-id="{_q(ch["tvg"])}" tvg-name="{_q(ch["name"])}" tvg-logo="{_q(ch["logo"])}" '
                        f'tvg-language="{_q(ch["lang"] or "")}" tvg-country="{_q(ch["country"])}" '
                        f'tvg-chno="{ch.get("num") or ""}" knox-tier="{_q(ch["tier"])}" '
                        f'group-title="{_q(ch["cat"])}",{ch["name"]}\n')
                for url, ref, ua in ch["links"]:
                    f.write(head)
                    if ref:
                        f.write(f"#EXTVLCOPT:http-referrer={ref}\n")
                    if ua:
                        f.write(f"#EXTVLCOPT:http-user-agent={ua}\n")
                    f.write(url + "\n")

    main_path = os.path.join(tempfile.gettempdir(), "knox.m3u")
    paid_path = os.path.join(tempfile.gettempdir(), "knox-paid.m3u")
    write_playlist(main_path, main_channels)
    write_playlist(paid_path, paid_channels)

    base_url = push_branch({"knox.m3u": main_path, "paid.m3u": paid_path})
    if base_url is None:
        return (f"{len(main_channels)} main + {len(paid_channels)} paid channels built, "
                "NOT published (no GITHUB_TOKEN / GITHUB_REPOSITORY)")

    batch = db.batch()
    batch.set(db.collection("sources").document("knox_merged"), {
        "name": "Knox TV — Free and other channels", "type": "m3uUrl", "url": base_url + "knox.m3u", "enabled": True,
        "origin": "merged", "accessTier": "free_or_unknown", "complete": True,
        "channels": len(main_channels), "links": used["main"], "playlists": len(ok_ids),
        "updatedAt": engine.SERVER,
    }, merge=True)
    batch.set(db.collection("sources").document("knox_paid"), {
        "name": "Knox TV — Paid channels", "type": "m3uUrl", "url": base_url + "paid.m3u", "enabled": True,
        "origin": "merged", "accessTier": "paid", "complete": True,
        "channels": len(paid_channels), "links": used["paid"], "playlists": len(ok_ids),
        "updatedAt": engine.SERVER,
    }, merge=True)
    batch.commit()
    ok = set(ok_ids)
    batch, n = db.batch(), 0
    for sid, m in srcs:
        want = sid in ok
        if bool(m.get("merged")) != want:
            batch.update(db.collection("sources").document(sid), {"merged": want})
            n += 1
            if n % 400 == 0:
                batch.commit()
                batch = db.batch()
    batch.commit()
    return (f"{len(main_channels)} main + {len(paid_channels)} paid channels "
            f"({sum(used.values())} links) from {len(ok_ids)}/{len(srcs)} playlists; "
            f"{added} new channel numbers; {len(others)} iptv-org channels numbered")
