"""Paid-TV brands that public GitHub playlists cannot be authorized to share.
Kept identical to lib/core/paid_filter.dart in the app."""
import re

PAID_BRANDS = ['star plus', 'star bharat', 'star gold', 'star movies', 'star sports', 'star jalsha', 'star pravah', 'star maa', 'star vijay', 'star suvarna', 'star world', 'star life', 'star utsav movies', 'jiostar', 'hotstar', 'jio cinema', 'colors', 'colours', 'mtv', 'nick', 'sonic', 'vh1', 'comedy central', 'sports18', 'zee tv', 'zee bangla', 'zee cinema', 'zee marathi', 'zee telugu', 'zee tamil', 'zee kannada', 'zee keralam', 'zee punjabi', 'zee odia', 'zee sarthak', 'zee anmol cinema', 'zee classic', 'zee action', 'zee bollywood', 'zee cafe', 'zee zest', '&tv', 'and tv', '&pictures', 'and pictures', '&flix', 'and flix', 'zee5', 'zing', 'sony', 'set max', 'sab tv', 'sony sab', 'sony aath', 'sony marathi', 'sony pix', 'sony ten', 'sony liv', 'sonyliv', 'sun tv', 'sun music', 'gemini', 'surya tv', 'udaya', 'kiran tv', 'ktv', 'discovery', 'animal planet', 'tlc', 'nat geo', 'national geographic', 'history tv18', 'hbo', 'cinemax', 'warner', 'cartoon network', 'pogo', 'disney', 'hungama', 'eurosport', 'ten sports', 'ptc punjabi', 'bein', 'sky sports', 'tnt sports', 'espn', 'dazn', 'willow']

_PATTERNS = [re.compile(r"(^|[^a-z0-9])" + re.escape(b) + r"([^a-z0-9]|$)", re.I) for b in PAID_BRANDS]


def is_paid_channel(name: str, group: str = "") -> bool:
    text = f"{name} {group or ''}".lower()
    return any(p.search(text) for p in _PATTERNS)
