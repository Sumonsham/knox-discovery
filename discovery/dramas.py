"""Knox TV — automated short-drama discovery (YouTube Data API, official uploads).

Why YouTube only: ReelShort, DramaBox, ShortMax, FlexTV, Kuku TV etc. expose no
public, authorized catalog API, so they cannot be fetched automatically. Many
producers publish their micro-dramas on YouTube as episode playlists, and the
YouTube Data API is an authorized public API; playback uses YouTube's own
embedded player (no stream URLs are generated, nothing is bypassed).

Each run:
  * searches playlists per category/language (no manual entry);
  * a playlist = one drama; its videos = episodes (numbered from titles);
  * keeps only embeddable, short (<= 20 min) episodes;
  * classifies language (script + query), country, genres (keywords);
  * detects new episodes, duplicates, missing metadata;
  * views -> popular / trending; firstSeen -> recently added;
  * marks dramas whose episodes vanished as stale (hidden, never deleted);
  * health log in sync_history; retries with back-off; ETag/metadata cache.
Quota: ~100 units per search; defaults stay far below the free 10,000/day.
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone

import requests

UTC = timezone.utc

DEFAULT_QUERIES = {
    # category label: (search terms, language, country)
    "Hindi Mini Drama": ("hindi mini drama episode", "Hindi", "IN"),
    "Indian Short Drama": ("indian short drama series episode", "Hindi", "IN"),
    "Bengali Short Drama": ("bengali short drama episode", "Bengali", "IN"),
    "Bengali Mini Series": ("bangla mini web series episode", "Bengali", "IN"),
    "Hindi Dubbed Mini Drama": ("chinese mini drama hindi dubbed episode", "Hindi", "IN"),
    "Bengali Web Series": ("bengali web series all episodes", "Bengali", "IN"),
    # every kind of story
    "Hindi Romantic Drama": ("hindi romantic short drama episode", "Hindi", "IN"),
    "Hindi Thriller Series": ("hindi thriller web series episode", "Hindi", "IN"),
    "Hindi Horror Series": ("hindi horror web series episode", "Hindi", "IN"),
    "Hindi Comedy Series": ("hindi comedy web series episode", "Hindi", "IN"),
    "Bengali Thriller Series": ("bengali thriller web series episode", "Bengali", "IN"),
    "Bengali Romantic Drama": ("bangla romantic natok episode", "Bengali", "IN"),
}

# Trending: the most watched new series of the last 60 days (search by views).
TRENDING_QUERIES = {
    "Trending Hindi Drama": ("hindi drama episode", "Hindi", "IN"),
    "Trending Bengali Drama": ("bengali drama episode", "Bengali", "IN"),
    "Trending Mini Drama": ("mini drama hindi episode", "Hindi", "IN"),
}

GENRE_WORDS = {
    "Romantic": ["love", "romance", "romantic", "pyaar", "pyar", "ishq", "bhalobasha", "valobasa", "প্রেম", "ভালোবাসা", "प्यार", "इश्क", "wife", "marriage", "ceo"],
    "Thriller": ["revenge", "murder", "thriller", "mystery", "secret", "badla", "रहस्य", "बदला", "রহস্য", "প্রতিশোধ"],
    "Comedy": ["comedy", "funny", "hasi", "মজার", "কমেডি", "कॉमेडी"],
    "Family": ["family", "mother", "saas", "bahu", "parivar", "পরিবার", "परिवार", "sasural", "শ্বশুরবাড়ি"],
    "Action": ["action", "fight", "gangster", "mafia", "boss", "warrior", "এ্যাকশন", "एक्शन"],
    "Historical": ["historical", "kingdom", "palace", "emperor", "princess", "dynasty", "rajkumari", "রাজকন্যা", "राजकुमारी"],
}

EP_RE = re.compile(r"(?:ep(?:isode)?|epi|part|pt|পর্ব|পার্ট|এপিসোড|एपिसोड|भाग|पार्ट|第)\s*[-.:#]?\s*(\d{1,4})", re.I)


def now():
    return datetime.now(UTC)


def detect_language(text: str, fallback: str) -> str:
    if re.search(r"[ঀ-৿]", text):
        return "Bengali"
    if re.search(r"[ऀ-ॿ]", text):
        return "Hindi"
    if re.search(r"[가-힯]", text):
        return "Korean"
    if re.search(r"[一-鿿]", text):
        return "Chinese"
    return fallback


def genres_of(text: str) -> list[str]:
    t = text.lower()
    out = [g for g, words in GENRE_WORDS.items() if any(w.lower() in t for w in words)]
    return out


def episode_number(title: str, fallback: int) -> int:
    m = EP_RE.search(title)
    return int(m.group(1)) if m else fallback


_WORD = re.compile(r"[a-z\u0980-\u09ff\u0900-\u097f]{3,}")
_COMMON = {"episode", "full", "part", "new", "latest", "drama", "short", "series", "web", "hindi", "bangla", "bengali",
           "the", "and", "with", "official", "video", "mini", "story", "natok", "এপিসোড", "পর্ব", "नाटक", "एपिसोड"}


def _words(title: str) -> set[str]:
    t = EP_RE.sub(" ", title.lower())
    return {w for w in _WORD.findall(t) if w not in _COMMON}


def one_series(episodes: list[dict], playlist_title: str) -> list[dict] | None:
    """Keeps only the episodes of ONE story, numbered in order.

    * The series name: words that appear in most episode titles (or the
      playlist title). Videos without them are other videos → dropped.
    * Episode numbers must come from the titles ("Ep 12", "পর্ব ১২", "भाग 12");
      duplicates are dropped, and the numbers must run without big gaps.
    Returns None when the playlist is a mix or has no clear order."""
    if len(episodes) < 3:
        return None
    counts: dict[str, int] = {}
    for e in episodes:
        for w in _words(e["t"]):
            counts[w] = counts.get(w, 0) + 1
    series = {w for w, c in counts.items() if c >= max(3, len(episodes) * .6)}
    series |= _words(playlist_title) & set(counts)
    if not series:
        return None
    kept = [e for e in episodes if _words(e["t"]) & series]
    if len(kept) < 3 or len(kept) < len(episodes) * .7:
        return None  # many unrelated videos: a mixed playlist
    # Episode numbers from the titles (Bangla / Hindi digits too).
    digits = str.maketrans("০১২৩৪৫৬৭৮৯०१२३४५६७८९", "01234567890123456789")
    numbered, seen = [], set()
    for e in kept:
        m = EP_RE.search(e["t"].translate(digits))
        if not m:
            continue
        n = int(m.group(1))
        if n in seen or n == 0:
            continue  # a re-upload of the same episode
        seen.add(n)
        e["n"] = n
        numbered.append(e)
    if len(numbered) < 3 or len(numbered) < len(kept) * .6:
        return None  # no clear order
    numbered.sort(key=lambda e: e["n"])
    first, last = numbered[0]["n"], numbered[-1]["n"]
    if first > 3:
        return None  # the start of the story is missing
    # Keep the run from episode 1 up to the first big gap.
    run = [numbered[0]]
    for e in numbered[1:]:
        if e["n"] - run[-1]["n"] > 3:
            break
        run.append(e)
    if len(run) < 3:
        return None
    return run


def iso_minutes(iso: str) -> float:
    m = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso or "")
    if not m:
        return 0
    h, mi, s = (int(x) if x else 0 for x in m.groups())
    return h * 60 + mi + s / 60


class YouTube:
    def __init__(self, key: str):
        self.key = key
        self.s = requests.Session()
        self.units = 0

    def get(self, path: str, params: dict, cost: int = 1, retries: int = 3):
        delay = 2
        for attempt in range(retries + 1):
            try:
                r = self.s.get(f"https://www.googleapis.com/youtube/v3/{path}", params={**params, "key": self.key}, timeout=25)
                self.units += cost
                if r.status_code == 403 and "quota" in r.text.lower():
                    raise RuntimeError("YouTube daily quota used up")
                if r.status_code >= 500 and attempt < retries:
                    time.sleep(delay)
                    delay *= 2
                    continue
                r.raise_for_status()
                return r.json()
            except requests.RequestException:
                if attempt >= retries:
                    raise
                time.sleep(delay)
                delay *= 2


def best_thumb(th: dict) -> str:
    for k in ("maxres", "standard", "high", "medium", "default"):
        if th.get(k, {}).get("url"):
            return th[k]["url"]
    return ""


class DramaEngine:
    def __init__(self, db, yt: YouTube, log=print):
        from firebase_admin import firestore as fs
        self.db, self.yt, self.log = db, yt, log
        self.SERVER = fs.SERVER_TIMESTAMP

    def config(self):
        d = self.db.collection("drama_config").document("main").get()
        c = d.to_dict() if d.exists else {}
        queries = dict(DEFAULT_QUERIES)
        for extra in (c.get("extraQueries") or []):  # admin: "Label | terms | Language | CC"
            parts = [p.strip() for p in str(extra).split("|")]
            if len(parts) >= 2 and parts[1]:
                queries[parts[0]] = (parts[1], parts[2] if len(parts) > 2 else "Other", parts[3] if len(parts) > 3 else "")
        return queries, set(c.get("blockedChannels") or []), int(c.get("playlistsPerQuery") or 8), int(c.get("hours") or 12)

    def due(self, hours) -> bool:
        d = self.db.collection("gh_meta").document("config").get()
        last = ((d.to_dict() or {}).get("lastRun") or {}).get("dramas") if d.exists else None
        return last is None or now() - last >= timedelta(hours=hours) - timedelta(minutes=10)

    def run(self):
        queries, blocked, per_q, _ = self.config()
        seen_ids, new, updated = set(), 0, 0
        after = (now() - timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
        jobs = [(l, q, {"order": "relevance"}) for l, q in queries.items()]
        jobs += [(l, q, {"order": "viewCount", "publishedAfter": after, "regionCode": "IN"}) for l, q in TRENDING_QUERIES.items()]
        for label, (terms, lang, country), extra in jobs:
            res = self.yt.get("search", {"part": "snippet", "type": "playlist", "q": terms, "maxResults": per_q,
                                         **extra}, cost=100)
            for it in res.get("items", []):
                pid = it["id"].get("playlistId")
                ch = it["snippet"].get("channelId")
                if not pid or pid in seen_ids or ch in blocked:
                    continue
                seen_ids.add(pid)
                r = self.sync_playlist(pid, label, lang, country)
                new += r == "new"
                updated += r == "updated"
        stale = self.mark_stale(seen_ids)
        return f"{len(seen_ids)} dramas checked, {new} new, {updated} with new episodes, {stale} stale; {self.yt.units} quota units"

    def sync_playlist(self, pid, label, lang_hint, country):
        ref = self.db.collection("dramas").document(pid)
        old = ref.get()
        old_d = old.to_dict() if old.exists else {}
        if old_d.get("status") == "blocked":
            return "blocked"
        pl = self.yt.get("playlists", {"part": "snippet,contentDetails", "id": pid})
        if not pl.get("items"):
            return "gone"
        p = pl["items"][0]
        sn = p["snippet"]
        # Episodes (first 200)
        vids, token = [], None
        for _ in range(4):
            r = self.yt.get("playlistItems", {"part": "contentDetails", "playlistId": pid, "maxResults": 50, **({"pageToken": token} if token else {})})
            vids += [x["contentDetails"]["videoId"] for x in r.get("items", [])]
            token = r.get("nextPageToken")
            if not token:
                break
        episodes, seen_v, views = [], set(), 0
        for i in range(0, len(vids), 50):
            chunk = [v for v in vids[i:i + 50] if v not in seen_v]
            seen_v.update(chunk)  # duplicate detection
            if not chunk:
                continue
            vr = self.yt.get("videos", {"part": "snippet,contentDetails,status,statistics", "id": ",".join(chunk)})
            for v in vr.get("items", []):
                if not v.get("status", {}).get("embeddable", False):
                    continue  # must be playable in the official embedded player
                mins = iso_minutes(v["contentDetails"].get("duration", ""))
                if mins <= 0 or mins > 20:
                    continue  # short-drama episodes only
                vv = int(v.get("statistics", {}).get("viewCount") or 0)
                views += vv
                episodes.append({
                    "v": v["id"], "t": v["snippet"]["title"][:140], "th": best_thumb(v["snippet"].get("thumbnails", {})),
                    "d": round(mins * 60), "views": vv, "at": v["snippet"].get("publishedAt"),
                })
        episodes = one_series(episodes, sn.get("title", ""))
        if episodes is None:
            # Mixed playlist (unrelated videos) or no clear episode order:
            # never shown, so a drama always plays as one story, in order.
            if old.exists and old_d.get("status") == "active":
                ref.update({"status": "mixed", "updatedAt": self.SERVER})
            return "skip"
        text = f"{sn.get('title', '')} {sn.get('description', '')} " + " ".join(e["t"] for e in episodes[:5])
        lang = detect_language(text, lang_hint)
        cats = sorted({label} | ({"Indian Short Drama"} if lang in ("Hindi", "Bengali") else set())
                      | ({"Hindi Mini Drama"} if lang == "Hindi" else set())
                      | ({"Bengali Short Drama"} if lang == "Bengali" else set())
                      | ({"Chinese Mini Drama"} if lang == "Chinese" else set())
                      | ({"Korean Mini Drama"} if lang == "Korean" else set()))
        published = sn.get("publishedAt") or ""
        newest = max((e.get("at") or "" for e in episodes), default="")
        doc = {
            "title": sn.get("title", "")[:160],
            "description": (sn.get("description") or "")[:1500],
            "poster": best_thumb(sn.get("thumbnails", {})) or episodes[0]["th"],
            "channel": sn.get("channelTitle"), "channelId": sn.get("channelId"),
            "language": lang, "country": country or {"Hindi": "IN", "Bengali": "IN", "Chinese": "CN", "Korean": "KR"}.get(lang, ""),
            "categories": cats, "genres": genres_of(text),
            "year": (published or newest)[:4], "episodeCount": len(episodes), "episodes": episodes,
            "views": views, "newestEpisodeAt": newest,
            "trending": round(views / max(1, (now() - _dt(newest)).days + 1)) if newest else 0,
            "status": "active", "ordered": True, "lastSeen": self.SERVER, "updatedAt": self.SERVER,
        }
        if not old.exists:
            doc["firstSeen"] = self.SERVER
        ref.set(doc, merge=True)
        if not old.exists:
            return "new"
        return "updated" if len(episodes) > int(old_d.get("episodeCount") or 0) else "same"

    def mark_stale(self, seen_now):
        """Hide dramas not found for 30 days (kept for history, never deleted)."""
        cutoff = now() - timedelta(days=30)
        n = 0
        for d in self.db.collection("dramas").where("status", "==", "active").get():
            last = (d.to_dict() or {}).get("lastSeen")
            if d.id not in seen_now and last is not None and last < cutoff:
                d.reference.update({"status": "stale"})
                n += 1
        return n


def _dt(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return now()
