"""Knox TV — Indian movies from the admin's official YouTube channels.

The YouTube key lives only in the GitHub secret YOUTUBE_API_KEY. Every 12 h
this job reads `movie_channels` (added in the admin app), fetches each
channel's latest uploads (up to 200), keeps full movies (60+ minutes,
embeddable, no song/scene compilations, no English/Hollywood titles), cleans
the names, tags language and genres, and writes them to
`yt_movies/{channel doc id}`. Phones only read `yt_movies`.

Once a day it also searches YouTube for Indian full movies (Bengali, Hindi,
South dubbed, horror ...) and lists the channels that upload them in
`movie_suggestions`. Nothing from there is shown to users until the admin adds
the channel (only rights holders' official channels should be added).

Quota: ~3-8 units per channel per run; suggestions ~600 units per day.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from dramas import YouTube, best_thumb

UTC = timezone.utc

# Words that mark compilations / clips rather than a movie.
NOT_MOVIE = re.compile(
    r"\b(jukebox|songs?|video songs?|audio|scenes?|back to back|compilation|trailer|teaser|"
    r"making of|interview|promo|best of|comedy scenes|dialogues?|shorts?|episode|ep\s?\d+)\b", re.I)
ENGLISH = re.compile(r"\b(hollywood|english movie|english film)\b", re.I)
DUBBED = re.compile(r"\b(dubbed|dub)\b", re.I)
SOUTH_LANGS = {"Tamil", "Telugu", "Malayalam", "Kannada"}

GENRES = {
    "Horror": ["horror", "bhoot", "bhoothnath", "ghost", "chudail", "daayan", "dayan", "haunted", "pishach",
               "aatma", "atma", "bhoutik", "bhuter", "ভূত", "ভৌতিক", "भूत", "डरावनी", "हॉरर", "হরর"],
    "Action": ["action", "gangster", "fight", "don ", "dabangg", "revenge", "badla", "एक्शन", "অ্যাকশন"],
    "Comedy": ["comedy", "comedian", "funny", "hasya", "কমেডি", "कॉमेडी", "हास्य"],
    "Romance": ["romantic", "romance", "love story", "pyaar", "pyar", "ishq", "prem", "valobasa", "bhalobasha",
                "প্রেম", "ভালোবাসা", "प्यार", "इश्क"],
    "Thriller": ["thriller", "suspense", "mystery", "murder", "crime", "detective", "রহস্য", "रहस्य", "थ्रिलर"],
    "Family": ["family", "parivar", "পরিবার", "परिवार", "emotional", "drama movie"],
    "Devotional": ["devotional", "bhakti", "mahadev", "krishna", "ramayan", "durga", "ভক্তি", "भक्ति"],
}

# Daily suggestion searches: (query, language guess).
SUGGEST_QUERIES = [
    ("bengali full movie", "Bengali"),
    ("hindi full movie", "Hindi"),
    ("south indian hindi dubbed full movie", "South Hindi Dubbed"),
    ("hindi horror full movie", "Hindi"),
    ("bengali horror full movie", "Bengali"),
    ("new bengali movie full hd", "Bengali"),
]


def _channel_param(raw: str) -> dict | None:
    s = (raw or "").strip()
    m = re.search(r"(UC[\w-]{22})", s)
    if m:
        return {"id": m.group(1)}
    h = re.search(r"@([\w.-]+)", s)
    if h:
        return {"forHandle": "@" + h.group(1)}
    return {"forHandle": "@" + s} if s else None


def _minutes(iso: str) -> int:
    m = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?", iso or "")
    if not m:
        return 0
    return int(m.group(1) or 0) * 60 + int(m.group(2) or 0)


_LABEL = (r"new|latest|released?|superhit|super hit|blockbuster|full|movies?|films?|hd|4k|1080p|720p|official|"
          r"exclusive|hindi dubbed|dubbed|in hindi|south|south indian|bengali|bangla|hindi|tamil|telugu|malayalam|"
          r"kannada|indian|bollywood|tollywood|action|romantic|comedy|horror|thriller|family|\d{4}")
_NOISE = re.compile(rf"\b({_LABEL})\b", re.I)
# At the start only words that are never part of a name ("Hindi Medium" stays).
_EDGE_START = re.compile(r"^\s*(new|latest|released?|superhit|super hit|blockbuster|full|official|exclusive|\d{4})\b[\s:-]*", re.I)
_EDGE_END = re.compile(rf"[\s:-]*\b({_LABEL})\s*$", re.I)


def _trim_labels(p: str) -> str:
    prev = None
    while prev != p:
        prev = p
        p = _EDGE_END.sub("", _EDGE_START.sub("", p)).strip(" -–—:|.,!")
    return p


def clean_title(raw: str) -> str:
    """'Hero No 1 | Full Hindi Movie | Govinda | Superhit' -> 'Hero No 1'.

    Takes the first part of the title that is a real name, not a label like
    'Full Movie' or 'New Released 2024', and trims labels around it."""
    t = re.sub(r"#\S+", " ", raw or "")
    t = re.sub(r"[\[(（【].*?[\])）】]", " ", t)  # (HD), [2024], (বাংলা নাম) ...
    parts = [p.strip(" -–—:|.,!") for p in re.split(r"\s[|｜/–—-]\s|\||｜", t)]
    for p in parts:
        if not p:
            continue
        rest = _NOISE.sub(" ", p)
        if len(re.sub(r"[^\w\u0980-\u09FF\u0900-\u097F]", "", rest)) >= 2:  # more than labels
            name = re.sub(r"\s+", " ", _trim_labels(p))
            if name:
                return name[:80]
    return (re.sub(r"\s+", " ", t).strip() or raw)[:80]


def genres_of(text: str) -> list[str]:
    t = (text or "").lower()
    return [g for g, words in GENRES.items() if any(w in t for w in words)]


def language_of(channel_lang: str, title: str) -> str | None:
    """Row language, or None for movies that should not be shown (English)."""
    if channel_lang == "English" or ENGLISH.search(title):
        return None
    if DUBBED.search(title) or channel_lang in SOUTH_LANGS and re.search(r"\bhindi\b", title, re.I):
        return "South Hindi Dubbed"
    if re.search(r"[ঀ-৿]", title) or re.search(r"\b(bengali|bangla)\b", title, re.I):
        return "Bengali"
    return channel_lang or "Other"


class MovieEngine:
    def __init__(self, db, yt: YouTube, log=print):
        from firebase_admin import firestore as fs
        self.db, self.yt, self.log = db, yt, log
        self.SERVER = fs.SERVER_TIMESTAMP

    def _last(self, job):
        d = self.db.collection("gh_meta").document("config").get()
        return ((d.to_dict() or {}).get("lastRun") or {}).get(job) if d.exists else None

    def due(self, hours: int = 12, job: str = "movies") -> bool:
        last = self._last(job)
        return last is None or datetime.now(UTC) - last >= timedelta(hours=hours) - timedelta(minutes=10)

    # ------------------------------------------------------------ channel movies
    def _channel(self, raw: str, lang: str):
        q = _channel_param(raw)
        if not q:
            return "", "", []
        ch = self.yt.get("channels", {"part": "contentDetails,snippet", **q})
        items = ch.get("items") or []
        if not items:
            return "", "", []
        cid = items[0]["id"]
        uploads = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
        title = items[0]["snippet"]["title"]
        ids, token = [], None
        for _ in range(4):  # latest 200 uploads
            pl = self.yt.get("playlistItems", {"part": "contentDetails", "maxResults": 50, "playlistId": uploads,
                                               **({"pageToken": token} if token else {})})
            ids += [it["contentDetails"]["videoId"] for it in pl.get("items") or []]
            token = pl.get("nextPageToken")
            if not token:
                break
        out = []
        for i in range(0, len(ids), 50):
            vids = self.yt.get("videos", {"part": "snippet,contentDetails,status,statistics", "id": ",".join(ids[i:i + 50])})
            for v in vids.get("items") or []:
                mins = _minutes(v.get("contentDetails", {}).get("duration", ""))
                if mins < 60 or mins > 240:
                    continue  # full movies only (not 10-hour loops)
                if (v.get("status") or {}).get("embeddable") is False:
                    continue  # must play inside the app
                sn = v.get("snippet") or {}
                raw_title = sn.get("title", "")
                if NOT_MOVIE.search(raw_title):
                    continue
                row_lang = language_of(lang, raw_title)
                if row_lang is None:
                    continue  # no English / Hollywood
                pub = sn.get("publishedAt") or ""
                out.append({
                    "id": v["id"],
                    "title": clean_title(raw_title),
                    "fullTitle": raw_title[:160],
                    "poster": best_thumb(sn.get("thumbnails") or {}),
                    "description": (sn.get("description") or "")[:400],  # keeps the document small
                    "minutes": mins,
                    "language": row_lang,
                    "genres": genres_of(raw_title + " " + (sn.get("description") or "")[:300]),
                    "views": int((v.get("statistics") or {}).get("viewCount") or 0),
                    "year": pub[:4] if len(pub) >= 4 else None,
                    "published": pub,
                })
        out.sort(key=lambda m: m["published"], reverse=True)
        return cid, title, out

    def run(self) -> str:
        channels = list(self.db.collection("movie_channels").stream())
        live, total, failed = set(), 0, 0
        for doc in channels:
            c = doc.to_dict() or {}
            lang = str(c.get("language") or "Other")
            try:
                cid, title, movies = self._channel(str(c.get("channel") or ""), lang)
            except RuntimeError:
                raise  # quota used up: stop, try next run
            except Exception as e:  # one bad channel never stops the rest
                failed += 1
                self.log(f"[movies] {c.get('name')}: {str(e)[:120]}")
                continue
            self.db.collection("yt_movies").document(doc.id).set({
                "name": c.get("name") or title,
                "channel": title,
                "channelId": cid,
                "language": lang,
                "movies": movies,
                "updatedAt": self.SERVER,
            })
            live.add(doc.id)
            total += len(movies)
            self.log(f"[movies] {c.get('name')}: {len(movies)} movies")
        keep = {x.id for x in channels}
        for d in self.db.collection("yt_movies").stream():  # channels the admin removed
            if d.id not in keep:
                d.reference.delete()
        return f"{len(live)} channels, {total} movies, {failed} failed, {self.yt.units} YouTube units"

    # ------------------------------------------------------------ suggestions
    def suggest(self) -> str:
        """Channels that upload Indian full movies, for the admin to review."""
        have = {(d.to_dict() or {}).get("channelId") for d in self.db.collection("yt_movies").stream()}
        found: dict[str, dict] = {}
        after = (datetime.now(UTC) - timedelta(days=365)).strftime("%Y-%m-%dT%H:%M:%SZ")
        for q, lang in SUGGEST_QUERIES:
            res = self.yt.get("search", {"part": "snippet", "type": "video", "q": q, "videoDuration": "long",
                                         "regionCode": "IN", "maxResults": 50, "order": "viewCount",
                                         "publishedAfter": after, "videoEmbeddable": "true"}, cost=100)
            for it in res.get("items") or []:
                sn = it.get("snippet") or {}
                cid = sn.get("channelId")
                if not cid or cid in have or ENGLISH.search(sn.get("title", "")):
                    continue
                f = found.setdefault(cid, {"name": sn.get("channelTitle", ""), "hits": 0, "samples": [], "langs": {}})
                f["hits"] += 1
                f["langs"][lang] = f["langs"].get(lang, 0) + 1
                name = clean_title(sn.get("title", ""))
                if len(f["samples"]) < 3 and name not in f["samples"]:
                    f["samples"].append(name)
        ids = [c for c, f in found.items() if f["hits"] >= 2]  # one-off uploads are skipped
        added = 0
        for i in range(0, len(ids), 50):
            r = self.yt.get("channels", {"part": "snippet,statistics", "id": ",".join(ids[i:i + 50])})
            for ch in r.get("items") or []:
                cid = ch["id"]
                f = found[cid]
                ref = self.db.collection("movie_suggestions").document(cid)
                old = ref.get()
                status = (old.to_dict() or {}).get("status") if old.exists else None
                st = ch.get("statistics") or {}
                ref.set({
                    "name": ch["snippet"].get("title") or f["name"],
                    "channel": cid,
                    "handle": ch["snippet"].get("customUrl", ""),
                    "subs": int(st.get("subscriberCount") or 0),
                    "videos": int(st.get("videoCount") or 0),
                    "hits": f["hits"],
                    "samples": f["samples"],
                    "language": max(f["langs"], key=f["langs"].get),
                    "status": status or "new",  # 'hidden' / 'added' stay as the admin set them
                    "seenAt": self.SERVER,
                }, merge=True)
                added += status is None
        return f"{len(ids)} channels seen, {added} new suggestions, {self.yt.units} YouTube units"
