"""Automatic approval — only for FREE playlists.

A repository is approved without the admin when ALL of these hold:
* not one channel in it is a paid-TV brand (own list below, independent of
  paid_filter.py — the admin's own settings there are left untouched);
* at least 3 streams were tested and at least half of them play;
* it is actively maintained (activity score >= 20), not archived / blocked;
* the admin has not reviewed it yet (an admin decision always wins).
Everything else stays in Review for the admin. Switch off with
gh_meta/config.autoApproveFree = false.
"""
import re

AUTO_PAID_BRANDS = ['star plus', 'star bharat', 'star gold', 'star movies', 'star sports', 'star jalsha', 'star pravah', 'star maa', 'star vijay', 'star suvarna', 'star world', 'star life', 'star utsav movies', 'jiostar', 'hotstar', 'jio cinema', 'colors', 'colours', 'mtv', 'nick', 'sonic', 'vh1', 'comedy central', 'sports18', 'zee tv', 'zee bangla', 'zee cinema', 'zee marathi', 'zee telugu', 'zee tamil', 'zee kannada', 'zee keralam', 'zee punjabi', 'zee odia', 'zee sarthak', 'zee anmol cinema', 'zee classic', 'zee action', 'zee bollywood', 'zee cafe', 'zee zest', '&tv', 'and tv', '&pictures', 'and pictures', '&flix', 'and flix', 'zee5', 'zing', 'sony', 'set max', 'sab tv', 'sony sab', 'sony aath', 'sony marathi', 'sony pix', 'sony ten', 'sony liv', 'sonyliv', 'sun tv', 'sun music', 'gemini', 'surya tv', 'udaya', 'kiran tv', 'ktv', 'discovery', 'animal planet', 'tlc', 'nat geo', 'national geographic', 'history tv18', 'hbo', 'cinemax', 'warner', 'cartoon network', 'pogo', 'disney', 'hungama', 'eurosport', 'ten sports', 'ptc punjabi', 'bein', 'sky sports', 'tnt sports', 'espn', 'dazn', 'willow']

_PAID = [re.compile(r"(^|[^a-z0-9])" + re.escape(b) + r"([^a-z0-9]|$)", re.I) for b in AUTO_PAID_BRANDS]

MIN_TESTED = 3
MIN_ACTIVITY = 20


def looks_paid(name: str, group: str = "") -> bool:
    text = f"{name} {group or ''}".lower()
    return any(p.search(text) for p in _PAID)


def auto_ok(enabled: bool, data: dict, paid_hits: int, tested: int, working: int) -> bool:
    if not enabled or paid_hits > 0:
        return False
    if data.get("reviewedByAdmin") or data.get("archived") or data.get("status") == "blocked":
        return False
    if tested < MIN_TESTED or working * 2 < tested:
        return False
    return int(data.get("activity") or 0) >= MIN_ACTIVITY
