"""Presentation-only normalization of recognized XHS structured emoji messages."""
import json
import re

_EMOJI_KEY = re.compile(r"\[[^\[\]\r\n]{1,80}\]")


def display_message(platform, text):
    """Leave ordinary text and unknown JSON untouched; never fetch emoji URLs."""
    if platform != "xhs" or not isinstance(text, str):
        return text
    candidate = text.strip()
    if not candidate.startswith("{") or len(candidate) > 32768:
        return text
    try:
        value = json.loads(candidate)
    except (ValueError, RecursionError):
        return text
    if not isinstance(value, dict):
        return text
    key = value.get("emojiKey")
    # Require a recognizable structured emoji envelope, not arbitrary user JSON.
    if (isinstance(key, str) and _EMOJI_KEY.fullmatch(key)
            and (value.get("subType") in ("greeting", "emoji", "sticker")
                 or isinstance(value.get("image"), str) and bool(value["image"]))):
        return key
    return text


def display_rows(rows, field, platform=None):
    return [{**row, field: display_message(platform or row.get("platform"), row.get(field))}
            for row in rows]
