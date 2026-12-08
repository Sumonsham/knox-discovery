"""Knox TV — GitHub, GitHub Gist & GitLab IPTV discovery engine (cloud runner).

Same rules as the app's lib/services/github_discovery/discovery_engine.dart:
  * discovers repositories & gists by search across GitHub, Gist, and GitLab;
  * Activity score + Quality score;
  * statuses: active / watchlist / review / quarantined / archived / blocked;
  * repos/gists with usable playlists are auto-approved (paid filter disabled);
  * ETag caching, rate-limit handling, retries with exponential back-off;
  * real validation: manifest -> media playlist -> newest segment bytes;
  * every status change is written to gh_repos/{id}/events (history is kept);
  * usable playlists of active/watchlist repos become shared `sources`.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urljoin

import requests

from paid_filter import is_paid_channel

QUERIES = [
    "iptv m3u",
    "iptv playlist m3u8",
    "free-to-air iptv",
    "india iptv",
    "bangla iptv",
    "hindi iptv",
    "topic:iptv",
    "topic:m3u",
]

GITLAB_QUERIES = [
    "iptv",
    "m3u8",
    "bangla tv",
    "hindi tv",
    "india iptv",
]

UTC = timezone.utc


def now() -> datetime:
    return datetime.now(UTC)


# =========================================================== pure logic (tested)

def activity_score(pushed_at, release_at=None, stars=0, forks=0, has_license=False, archived=False, at=None) -> int:
    if archived:
        return 0
    n = at or now()

    def recency(d):
        if d is None:
            return 0
        days = (n - d).days
        if days <= 7:
            return 50
        if days <= 30:
            return 40
        if days <= 90:
            return 25
        if days <= 365:
            return 10
        return 0

    s = max(recency(pushed_at), recency(release_at))
    s += min(25, round(math.log10(stars + 1) * 10))
    s += min(10, round(math.log10(forks + 1) * 5))
    s += 5 if has_license else 0
    s += 10  # not archived
    return max(0, min(100, s))


def quality_score(entries, with_logo, with_tvg, paid_hits, dupes, tested, working) -> int:
    if entries == 0:
        return 0
    live = 0.5 if tested == 0 else working / tested
    s = 55 * live + 15 * (with_logo / entries) + 15 * (with_tvg / entries) + 15 * (1 - dupes / entries) - 40 * (paid_hits / entries)
    return max(0, min(100, round(s)))


def next_status(current, archived, approved, activity, fail_count) -> str:
    if current == "blocked":
        return "blocked"
    if archived:
        return "archived"
    if fail_count >= 3:
        return "quarantined"
    if not approved:
        return "review"
    if activity < 20:
        return "watchlist"
    return "active"


def serves_users(status: str) -> bool:
    return status in ("active", "watchlist")


def repo_doc_id(full_name: str) -> str:
    return full_name.replace("/", "__")


def fnv1a(s: str) -> str:
    h = 0x811C9DC5
    for c in s.encode("utf-16-le")[::2]:  # same code units as Dart for ASCII URLs
        h = ((h ^ c) * 0x01000193) & 0xFFFFFFFF
    return format(h, "x")


def dup_key(name: str, country: str) -> str:
    n = name.lower()
    n = re.sub(r"\(.*?\)|\[.*?\]", " ", n)
    n = re.sub(r"\b(hd|sd|fhd|uhd|4k|live)\b", " ", n)
    n = re.sub(r"[^a-z0-9]", "", n)
    return f"{n}|{country.upper()}"


_ATTR = re.compile(r'([\w-]+)="([^"]*)"')


def parse_m3u(text: str):
    """Returns (epg_url, entries). Each entry: dict(name, attrs, url, group, referrer, ua)."""
    epg, out = None, []
    attrs = name = ref = ua = grp = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTM3U"):
            for k, v in _ATTR.findall(line):
                if k.lower() in ("url-tvg", "x-tvg-url"):
                    epg = v.split(",")[0].strip()
            continue
        if line.startswith("#EXTINF"):
            attrs = {k.lower(): v for k, v in _ATTR.findall(line)}
            name, inq = "", False
            for i, ch in enumerate(line):
                if ch == '"':
                    inq = not inq
                elif ch == "," and not inq:
                    name = line[i + 1:].strip()
                    break
            continue
        if line.startswith("#EXTVLCOPT:"):
            o = line[11:]
            if o.startswith("http-referrer="):
                ref = o[14:]
            if o.startswith("http-user-agent="):
                ua = o[16:]
            continue
        if line.startswith("#EXTGRP:"):
            grp = line[8:].strip()
            continue
        if line.startswith("#"):
            continue
        geo = re.compile(r"geo[\s_-]*block", re.I)
        if attrs is not None and re.match(r"^(https?|rtmp|rtsp)://[^/\s]+", line) and not (
                geo.search(name or "") or geo.search(attrs.get("tvg-name", "")) or geo.search(attrs.get("group-title", ""))):
            out.append({
                "name": name or attrs.get("tvg-name", "Unknown"),
                "attrs": attrs,
                "url": line,
                "group": attrs.get("group-title", grp),
                "referrer": ref or attrs.get("http-referrer"),
                "ua": ua or attrs.get("http-user-agent"),
            })
        attrs = name = ref = ua = grp = None
    return epg, out


# =========================================================== HTTP: GitHub, Gist, GitLab & streams

class RateLimited(Exception):
    pass


class GitHub:
    """HTTP client with GitHub token, public plain session (for GitLab), ETag cache, back-off."""

    def __init__(self, token: str | None, cache_path: str):
        self.s = requests.Session()
        self.s.headers.update({
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "KnoxTV-Discovery-Action",
        })
        if token:
            self.s.headers["Authorization"] = f"Bearer {token}"

        # Plain session without GitHub auth headers (used for GitLab public API)
        self.plain_s = requests.Session()
        self.plain_s.headers.update({
            "Accept": "application/json, text/plain, */*",
            "User-Agent": "KnoxTV-Discovery-Action",
        })

        self.cache_path = cache_path
        try:
            with open(cache_path, encoding="utf-8") as f:
                self.cache = json.load(f)
        except Exception:
            self.cache = {}
        self.sent = 0

    def save(self):
        os.makedirs(os.path.dirname(self.cache_path), exist_ok=True)
        # keep the cache bounded
        if len(self.cache) > 3000:
            for k in list(self.cache)[: len(self.cache) - 3000]:
                del self.cache[k]
        with open(self.cache_path, "w", encoding="utf-8") as f:
            json.dump(self.cache, f)

    def _request(self, session: requests.Session, url: str, retries: int = 3):
        """Returns (text, changed)."""
        cached = self.cache.get(url)
        delay = 2
        for attempt in range(retries + 1):
            headers = {"If-None-Match": cached["etag"]} if cached else {}
            try:
                self.sent += 1
                r = session.get(url, headers=headers, timeout=30)
            except requests.RequestException:
                if attempt >= retries:
                    raise
                time.sleep(delay)
                delay *= 2
                continue
            if r.status_code == 304 and cached:
                return cached["body"], False
            if r.status_code in (403, 429) and r.headers.get("x-ratelimit-remaining") == "0":
                reset = int(r.headers.get("x-ratelimit-reset", "0") or 0)
                wait = reset - time.time()
                if 0 < wait <= 120:  # short wait: sleep it off
                    time.sleep(wait + 2)
                    continue
                raise RateLimited(f"Rate limit until {datetime.fromtimestamp(reset, UTC).isoformat()}")
            if r.status_code == 429 and attempt < retries:
                time.sleep(delay * 2)
                delay *= 2
                continue
            if r.status_code >= 500 and attempt < retries:
                time.sleep(delay)
                delay *= 2
                continue
            r.raise_for_status()
            text = r.text
            if r.headers.get("etag") and len(text) < 8_000_000:
                self.cache[url] = {"etag": r.headers["etag"], "body": text}
            return text, True
        raise RuntimeError("unreachable")

    def get(self, url: str, retries: int = 3):
        return self._request(self.s, url, retries=retries)

    def json(self, url: str):
        return json.loads(self.get(url)[0])

    def plain_get(self, url: str, retries: int = 3):
        return self._request(self.plain_s, url, retries=retries)

    def plain_json(self, url: str):
        return json.loads(self.plain_get(url)[0])


_TOKEN_PARAM = re.compile(r"[?&](token|expires|exp|hdnts|hdnea|e|st|wmsauthsign)=", re.I)


def _peek(url, headers, max_bytes=65536, rng=False):
    h = dict(headers)
    if rng:
        h["Range"] = "bytes=0-4095"
    r = requests.get(url, headers=h, timeout=(10, 8), stream=True)
    data = b""
    try:
        for chunk in r.iter_content(8192):
            data += chunk
            if len(data) >= max_bytes:
                break
    finally:
        r.close()
    return r.status_code, r.headers.get("content-type", "").lower(), data.decode("utf-8", "replace")


def check_stream(url: str, referrer=None, ua=None) -> str:
    """WORKING / DEGRADED / FAILED — never 'working' on HTTP 200 alone."""
    if not url.startswith("http"):
        return "unknown"
    headers = {"User-Agent": ua or "Mozilla/5.0 KnoxTV"}
    if referrer:
        headers["Referer"] = referrer
    t0 = time.time()
    try:
        code, ct, body = _peek(url, headers)
        if code in (401, 403, 410) or code >= 400:
            return "failed"
        if "<MPD" in body:
            return "working"
        if not body.lstrip().startswith("#EXTM3U"):
            return "working" if (ct.startswith("video/") or "mp2t" in ct) else "failed"
        media, media_url = body, url
        if "#EXT-X-STREAM-INF" in body:
            lines = body.splitlines()
            variant = None
            for i, l in enumerate(lines):
                if l.startswith("#EXT-X-STREAM-INF"):
                    for nxt in lines[i + 1:]:
                        if nxt.strip() and not nxt.startswith("#"):
                            variant = nxt.strip()
                            break
                    break
            if not variant:
                return "failed"
            media_url = urljoin(url, variant)
            c2, _, b2 = _peek(media_url, headers)
            if c2 >= 400 or not b2.lstrip().startswith("#EXTM3U"):
                return "degraded"
            media = b2
        if "#EXTINF" not in media:
            return "failed"
        segs = [l.strip() for l in media.splitlines() if l.strip() and not l.startswith("#")]
        if not segs:
            return "failed"
        c3, _, _ = _peek(urljoin(media_url, segs[-1]), headers, max_bytes=4096, rng=True)
        if c3 >= 400:
            return "degraded"
        return "degraded" if time.time() - t0 > 4 else "working"
    except Exception:
        return "failed"


# =========================================================== engine (Firestore)

class Engine:
    def __init__(self, db, gh: GitHub, log=print):
        from firebase_admin import firestore as fs

        self.db = db
        self.gh = gh
        self.log = log
        self.SERVER = fs.SERVER_TIMESTAMP

    # ---------------------------------------------------- config & history
    def config(self):
        d = self.db.collection("gh_meta").document("config").get()
        return (d.to_dict() or {}) if d.exists else {}

    def due(self, cfg, job) -> bool:
        hours = {
            "discovery": cfg.get("discoveryHours", 24),
            "activity": cfg.get("activityHours", 6),
            "playlists": cfg.get("playlistHours", 6),
            "recheck": cfg.get("recheckHours", 2),
        }[job]
        last = (cfg.get("lastRun") or {}).get(job)
        return last is None or now() - last >= timedelta(hours=hours) - timedelta(minutes=10)

    def history(self, job, started, ok, summary):
        self.db.collection("sync_history").add({
            "job": job, "startedAt": started, "finishedAt": self.SERVER,
            "ok": ok, "summary": summary, "requests": self.gh.sent, "runner": "github-actions",
        })
        fields = {"runner": "github-actions", "runnerSeenAt": self.SERVER}
        if ok:
            fields.update({"lastRun": {job: self.SERVER}, "lastSuccess": self.SERVER})
        self.db.collection("gh_meta").document("config").set(fields, merge=True)

    def event(self, ref, frm, to, reason):
        ref.collection("events").add({"at": self.SERVER, "from": frm, "to": to, "reason": reason})

    def run(self, job, sample):
        started = now()
        try:
            summary = {
                "discovery": lambda: self.discover(sample),
                "activity": self.activity,
                "playlists": lambda: self.sync_all(sample, only_quarantined=False),
                "recheck": lambda: self.sync_all(sample, only_quarantined=True),
            }[job]()
            self.history(job, started, True, summary)
            self.log(f"[{job}] {summary}")
        except Exception as e:  # recorded, never crashes the whole run
            msg = re.sub(r"(username|password|token)=[^&\s]+", r"\1=***", str(e))[:200]
            self.history(job, started, False, msg)
            self.log(f"[{job}] FAILED: {msg}")

    # ---------------------------------------------------- 1. discovery (GitHub + Gist + GitLab)
    def discover(self, sample):
        gh_added = self._discover_github()
        gist_added = self._discover_gists()
        gl_added = self._discover_gitlab()

        for d in self.db.collection("gh_repos").where("activity", "==", None).limit(100).get():
            try:
                self.inspect(d.reference, d.to_dict())
                fresh = d.reference.get()
                self.sync_repo(fresh.reference, fresh.to_dict(), sample)
            except Exception as e:
                self.log(f"[discover-sync] skipped {d.id}: {str(e)[:120]}")

        return f"{gh_added} GitHub repos, {gist_added} Gists, {gl_added} GitLab projects"

    def _discover_github(self) -> int:
        seen, added = set(), 0
        for q in QUERIES:
            url = f"https://api.github.com/search/repositories?q={quote(q)}&sort=updated&order=desc&per_page=30"
            try:
                items = self.gh.json(url).get("items", [])
            except Exception as e:
                self.log(f"[github-search] {q}: {str(e)[:100]}")
                continue
            for r in items:
                full = r.get("full_name")
                if not full or full in seen:
                    continue
                seen.add(full)
                ref = self.db.collection("gh_repos").document(repo_doc_id(full))
                if ref.get().exists:
                    continue
                ref.set({
                    "fullName": full, "provider": "github", "url": r.get("html_url"),
                    "status": "review", "approved": False,
                    "failCount": 0, "activity": None, "discoveredAt": self.SERVER,
                })
                self.event(ref, "", "review", f'discovered on GitHub by "{q}"')
                added += 1
                if added >= 45:
                    break
            if added >= 45:
                break
            time.sleep(2)  # search API: 30 requests/minute with a token
        return added

    def _discover_gists(self) -> int:
        seen, added = set(), 0
        for page in range(1, 4):
            url = f"https://api.github.com/gists/public?per_page=100&page={page}"
            try:
                gists = self.gh.json(url)
            except Exception as e:
                self.log(f"[gist-discover] page {page}: {str(e)[:100]}")
                break
            if not isinstance(gists, list) or not gists:
                break
            for g in gists:
                gid = g.get("id")
                if not gid or gid in seen:
                    continue
                seen.add(gid)
                files = g.get("files") or {}
                m3u_files = [
                    fname for fname, info in files.items()
                    if isinstance(info, dict)
                    and re.search(r"\.m3u8?$", fname, re.I)
                    and (info.get("size") or 0) < 20_000_000
                ]
                if not m3u_files:
                    continue
                owner = ((g.get("owner") or {}).get("login")) or "anonymous"
                full = f"gist/{owner}/{gid[:8]}"
                ref = self.db.collection("gh_repos").document(f"gist__{gid}")
                if ref.get().exists:
                    continue
                ref.set({
                    "fullName": full, "provider": "gist", "gistId": gid,
                    "url": g.get("html_url"), "status": "review", "approved": False,
                    "failCount": 0, "activity": None, "discoveredAt": self.SERVER,
                })
                self.event(ref, "", "review", f"discovered public Gist ({', '.join(m3u_files[:3])})")
                added += 1
                if added >= 25:
                    break
            if added >= 25:
                break
            time.sleep(1)
        return added

    def _discover_gitlab(self) -> int:
        seen, added = set(), 0
        for q in GITLAB_QUERIES:
            url = f"https://gitlab.com/api/v4/projects?search={quote(q)}&order_by=last_activity_at&sort=desc&per_page=25"
            try:
                projects = self.gh.plain_json(url)
            except Exception as e:
                self.log(f"[gitlab-search] {q}: {str(e)[:100]}")
                continue
            if not isinstance(projects, list):
                continue
            for p in projects:
                pid = p.get("id")
                path_ns = p.get("path_with_namespace")
                if not pid or not path_ns or pid in seen:
                    continue
                seen.add(pid)
                full = f"gitlab/{path_ns}"
                ref = self.db.collection("gh_repos").document(f"gitlab__{pid}")
                if ref.get().exists:
                    continue
                ref.set({
                    "fullName": full, "provider": "gitlab", "gitlabId": pid,
                    "url": p.get("web_url"), "status": "review", "approved": False,
                    "failCount": 0, "activity": None, "discoveredAt": self.SERVER,
                })
                self.event(ref, "", "review", f'discovered on GitLab by "{q}"')
                added += 1
                if added >= 30:
                    break
            if added >= 30:
                break
            time.sleep(1)
        return added

    # ---------------------------------------------------- 2. activity
    def activity(self):
        n = 0
        for d in self.db.collection("gh_repos").where("status", "in", ["active", "watchlist", "review", "quarantined"]).get():
            try:
                self.inspect(d.reference, d.to_dict())
                n += 1
            except Exception as e:
                self.log(f"[activity] skipped {d.id}: {str(e)[:100]}")
        return f"{n} repositories checked"

    def inspect(self, ref, data):
        provider = data.get("provider") or "github"
        if provider == "gist":
            self._inspect_gist(ref, data)
        elif provider == "gitlab":
            self._inspect_gitlab(ref, data)
        else:
            self._inspect_github(ref, data)

    def _inspect_github(self, ref, data):
        full = data["fullName"]
        body, changed = self.gh.get(f"https://api.github.com/repos/{full}")
        m = json.loads(body)
        release = None
        try:
            rel = self.gh.json(f"https://api.github.com/repos/{full}/releases/latest")
            release = _dt(rel.get("published_at"))
        except Exception:
            pass
        pushed = _dt(m.get("pushed_at"))
        archived = bool(m.get("archived"))
        lic = m.get("license") or {}
        license_ = lic.get("spdx_id") or lic.get("name")
        branch = m.get("default_branch") or "main"
        act = activity_score(pushed, release, m.get("stargazers_count") or 0, m.get("forks_count") or 0,
                             bool(license_) and license_ != "NOASSERTION", archived)
        playlists = data.get("playlists") or []
        if changed or not playlists:
            try:
                tree = self.gh.json(f"https://api.github.com/repos/{full}/git/trees/{quote(branch)}?recursive=1")
                playlists = sorted(
                    [t["path"] for t in tree.get("tree", [])
                     if t.get("type") == "blob" and re.search(r"\.m3u8?$", t["path"], re.I) and (t.get("size") or 0) < 20_000_000],
                    key=len)[:25]
            except Exception:
                pass
        old = data.get("status") or "review"
        status = next_status(old, archived, bool(data.get("approved")), act, int(data.get("failCount") or 0))
        ref.set({
            "url": m.get("html_url") or data.get("url"), "branch": branch, "license": license_, "archived": archived,
            "stars": m.get("stargazers_count"), "forks": m.get("forks_count"),
            "pushedAt": pushed, "updatedAt": _dt(m.get("updated_at")), "releaseAt": release,
            "activity": act, "playlists": playlists, "status": status, "checkedAt": self.SERVER,
        }, merge=True)
        if status != old:
            self.event(ref, old, status, "activity check")
        if not serves_users(status):
            self.set_sources_enabled(ref.id, False)

    def _inspect_gist(self, ref, data):
        gid = data.get("gistId") or ref.id.replace("gist__", "", 1)
        body, _ = self.gh.get(f"https://api.github.com/gists/{gid}")
        g = json.loads(body)
        updated = _dt(g.get("updated_at"))
        created = _dt(g.get("created_at"))
        act = activity_score(updated or created, None, 0, 0, False, False)
        files = g.get("files") or {}
        playlists = sorted(
            [info["raw_url"] for fname, info in files.items()
             if isinstance(info, dict)
             and re.search(r"\.m3u8?$", fname, re.I)
             and (info.get("size") or 0) < 20_000_000
             and info.get("raw_url")],
            key=len)[:25]
        old = data.get("status") or "review"
        status = next_status(old, False, bool(data.get("approved")), act, int(data.get("failCount") or 0))
        ref.set({
            "url": g.get("html_url") or data.get("url"), "branch": "main", "archived": False,
            "pushedAt": updated, "updatedAt": updated,
            "activity": act, "playlists": playlists, "status": status, "checkedAt": self.SERVER,
        }, merge=True)
        if status != old:
            self.event(ref, old, status, "gist activity check")
        if not serves_users(status):
            self.set_sources_enabled(ref.id, False)

    def _inspect_gitlab(self, ref, data):
        pid = data.get("gitlabId") or ref.id.replace("gitlab__", "", 1)
        body, changed = self.gh.plain_get(f"https://gitlab.com/api/v4/projects/{pid}")
        m = json.loads(body)
        pushed = _dt(m.get("last_activity_at"))
        archived = bool(m.get("archived"))
        branch = m.get("default_branch") or "main"
        act = activity_score(pushed, None, m.get("star_count") or 0, m.get("forks_count") or 0, False, archived)
        playlists = data.get("playlists") or []
        if changed or not playlists:
            try:
                tree_url = f"https://gitlab.com/api/v4/projects/{pid}/repository/tree?ref={quote(branch, safe='')}&recursive=1&per_page=100"
                tree = self.gh.plain_json(tree_url)
                if isinstance(tree, list):
                    playlists = sorted(
                        [t["path"] for t in tree
                         if t.get("type") == "blob" and re.search(r"\.m3u8?$", t.get("path", ""), re.I)],
                        key=len)[:25]
            except Exception:
                pass
        old = data.get("status") or "review"
        status = next_status(old, archived, bool(data.get("approved")), act, int(data.get("failCount") or 0))
        ref.set({
            "url": m.get("web_url") or data.get("url"), "branch": branch, "archived": archived,
            "stars": m.get("star_count"), "forks": m.get("forks_count"),
            "pushedAt": pushed, "updatedAt": pushed,
            "activity": act, "playlists": playlists, "status": status, "checkedAt": self.SERVER,
        }, merge=True)
        if status != old:
            self.event(ref, old, status, "gitlab activity check")
        if not serves_users(status):
            self.set_sources_enabled(ref.id, False)

    # ---------------------------------------------------- 3. playlists + validation
    def sync_all(self, sample, only_quarantined):
        q = (self.db.collection("gh_repos").where("status", "==", "quarantined") if only_quarantined
             else self.db.collection("gh_repos").where("status", "in", ["active", "watchlist", "review"]))
        docs = sorted(q.get(), key=lambda d: -(d.to_dict().get("activity") or 0))  # active first
        for d in docs:
            data = d.to_dict()
            if data.get("playlists") is None:
                self.inspect(d.reference, data)
                data = d.reference.get().to_dict()
            self.sync_repo(d.reference, data, sample)
        return f"{len(docs)} repositories synced"

    def _raw_playlist_url(self, ref, data, path: str) -> str:
        provider = data.get("provider") or "github"
        if provider == "gist" or path.startswith("http"):
            return path
        if provider == "gitlab":
            pid = data.get("gitlabId") or ref.id.replace("gitlab__", "", 1)
            branch = data.get("branch") or "main"
            return f"https://gitlab.com/api/v4/projects/{pid}/repository/files/{quote(path, safe='')}/raw?ref={quote(branch, safe='')}"
        full = data["fullName"]
        branch = data.get("branch") or "main"
        return f"https://raw.githubusercontent.com/{full}/{branch}/{'/'.join(quote(p, safe="!*'()") for p in path.split('/'))}"

    def sync_repo(self, ref, data, sample):
        provider = data.get("provider") or "github"
        full = data["fullName"]
        paths = (data.get("playlists") or [])[:10]
        entries = logo = tvg = paid = fetched = failed = dupes = 0
        keys, candidates, usable = set(), [], {}
        for path in paths:
            raw = self._raw_playlist_url(ref, data, path)
            try:
                if provider == "gitlab":
                    body, _ = self.gh.plain_get(raw)
                else:
                    body, _ = self.gh.get(raw)
                if not body.lstrip().startswith("#EXTM3U"):
                    failed += 1
                    continue
                fetched += 1
                _, items = parse_m3u(body)
                free = 0
                for e in items:
                    entries += 1
                    logo += 1 if e["attrs"].get("tvg-logo") else 0
                    tvg += 1 if e["attrs"].get("tvg-id") else 0
                    if is_paid_channel(e["name"], e.get("group") or ""):
                        paid += 1
                    free += 1
                    k = dup_key(e["name"], e["attrs"].get("tvg-country", ""))
                    if k in keys:
                        dupes += 1
                    keys.add(k)
                    if e["url"].startswith("http"):
                        candidates.append(e)
                if free:
                    usable[raw] = free
            except Exception:
                failed += 1
        random.shuffle(candidates)
        tested = working = 0
        for e in candidates[:sample]:
            s = check_stream(e["url"], e.get("referrer"), e.get("ua"))
            tested += 1
            working += 1 if s in ("working", "degraded") else 0
        quality = quality_score(entries, logo, tvg, paid, dupes, tested, working)
        broken = bool(paths) and (fetched == 0 or (tested > 0 and working == 0))
        fail_count = int(data.get("failCount") or 0) + 1 if broken else 0
        approved = bool(data.get("approved"))
        if not data.get("reviewedByAdmin"):
            approved = bool(usable)  # auto-approve all usable repos (paid filter disabled)
        old = data.get("status") or "review"
        status = next_status(old, bool(data.get("archived")), approved, int(data.get("activity") or 0), fail_count)
        ref.set({
            "approved": approved, "quality": quality, "entries": entries, "paidHits": paid, "duplicates": dupes,
            "tested": tested, "working": working, "playlistsFetched": fetched, "playlistsFailed": failed,
            "failCount": fail_count, "status": status, "lastSync": self.SERVER,
        }, merge=True)
        if status != old:
            reason = (f"failed {fail_count} syncs in a row" if status == "quarantined"
                      else "recovered" if old == "quarantined" else "playlist sync")
            self.event(ref, old, status, reason)
        self.publish_sources(ref.id, full, usable, serves_users(status), provider)

    def publish_sources(self, repo_id, full, usable, enabled, provider="github"):
        keep = set()
        label = {"gist": "Gist", "gitlab": "GitLab"}.get(provider, "GitHub")
        for url, free in usable.items():
            sid = f"gh_{fnv1a(url)}"
            keep.add(sid)
            if "/repository/files/" in url and "/raw" in url:
                encoded_path = url.split("/repository/files/", 1)[1].split("/raw", 1)[0]
                fname = requests.utils.unquote(encoded_path).rsplit("/", 1)[-1]
            else:
                fname = requests.utils.unquote(url.split("?", 1)[0].rsplit("/", 1)[-1])
            self.db.collection("sources").document(sid).set({
                "name": f"{label} · {full} · {fname}", "type": "m3uUrl", "url": url, "enabled": enabled,
                "origin": provider, "repo": repo_id, "freeChannels": free, "createdAt": self.SERVER,
            }, merge=True)
        for d in self.db.collection("sources").where("repo", "==", repo_id).get():
            if d.id not in keep:
                d.reference.update({"enabled": False})  # never delete history

    def set_sources_enabled(self, repo_id, on):
        for d in self.db.collection("sources").where("repo", "==", repo_id).get():
            d.reference.update({"enabled": on})


def _dt(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None
