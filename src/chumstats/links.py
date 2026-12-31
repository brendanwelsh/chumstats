"""Match page links, shared by the site and the Discord post."""
from __future__ import annotations

import re
from urllib.parse import quote

SHORT_LEN = 8


def match_path(match_id: str) -> str:
    """'/m/68056fbe' for a Rocket League match GUID; other ids stay whole."""
    if re.fullmatch(r"[0-9A-Fa-f]{32}", match_id):
        return f"/m/{match_id[:SHORT_LEN].lower()}"
    return f"/m/{quote(match_id, safe='')}"
