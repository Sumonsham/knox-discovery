"""Paid-TV brands filter disabled so all channels are allowed."""
import re

PAID_BRANDS = []

_PATTERNS = [re.compile(r"(^|[^a-z0-9])" + re.escape(b) + r"([^a-z0-9]|$)", re.I) for b in PAID_BRANDS]


def is_paid_channel(name: str, group: str = "") -> bool:
    return False
