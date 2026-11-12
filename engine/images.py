"""Licence-safe cover photos.

Order: Wikimedia Commons (named people, companies, places, CC/PD only)
       -> Pixabay (generic scenes, free commercial licence)
       -> no photo (template falls back to a branded gradient).
Only photos that need no attribution are used (public domain, CC0, Pixabay), so posts carry no credit line.
"""
import base64
import io
import logging
import random
import re
from dataclasses import dataclass

import requests
from PIL import Image

from .config import USER_AGENT, settings
from .sources import strip_html

log = logging.getLogger(__name__)

# Only licences that need no credit. CC BY / BY-SA would legally require an on-post credit, which we no longer show.
ALLOWED_LICENCES = ("cc0", "public domain", "pd")
STOPWORDS = {"the", "and", "of", "for", "inc", "ltd", "group", "company", "corp"}
MAX_VISION_CHECKS = 3

VISION_SYSTEM = """You check cover photos for an automated news account before they are published.
You are given a SUBJECT and its TYPE.

TYPE person: do NOT try to identify who it is. Identity is already confirmed by the file's name and metadata.
  Pass if it is a clear, well-lit photo where one person is the obvious main subject (portrait, speaking, at an event).
  Fail if it is a group with no clear main subject, a tiny or blurry figure, a drawing, or a document.
TYPE company: pass only if the company's logo, branded product, branded store, or its name is visible.
  A generic skyline, office or unbranded building = fail.
TYPE place or other: pass only if it clearly shows that place or thing.

Always fail anything graphic, sexual, or a chart/screenshot full of text.
Return JSON only: {"match": true|false, "reason": "<short>"}"""


def matches_subject(data: bytes, subject: str, entity_type: str = "other") -> bool:
    from .llm import complete_json  # local import keeps this module importable without the SDK configured

    content = [
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": base64.b64encode(data).decode()}},
        {"type": "text", "text": f"SUBJECT: {subject}\nTYPE: {entity_type}"},
    ]
    try:
        out = complete_json(VISION_SYSTEM, content, max_tokens=300)
    except Exception as e:
        log.warning("vision check failed, rejecting photo: %s", e)
        return False
    log.info("vision check for %r: %s (%s)", subject, out.get("match"), out.get("reason", ""))
    return bool(out.get("match"))


@dataclass
class Photo:
    data: bytes  # normalised JPEG
    credit: str
    source: str
    key: str = ""  # stable id (wm:<pageid> / px:<id>) so the same photo is never reused within the window


def _normalise(raw: bytes) -> bytes:
    img = Image.open(io.BytesIO(raw)).convert("RGB")
    img.thumbnail((1800, 1800))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=90)
    return buf.getvalue()


def _download(url: str, headers: dict | None = None) -> bytes | None:
    try:
        r = requests.get(url, headers=headers or {"User-Agent": USER_AGENT}, timeout=30)
        r.raise_for_status()
        return r.content
    except Exception as e:
        log.warning("image download failed %s: %s", url, e)
        return None


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def wikimedia(query: str, entity_type: str = "other", context: str = "", used: set | None = None) -> Photo | None:
    used = used or set()
    if not query:
        return None
    is_person = entity_type == "person"
    if is_person:
        # Every part of the name must be in the file title, so we never put the wrong face on a story.
        keywords = [w for w in _words(query) if len(w) > 1]
    else:
        keywords = [w for w in _words(query) if len(w) > 3 and w not in STOPWORDS]
    if not keywords:
        return None
    context_words = [w for w in _words(context) if len(w) > 3 and w not in STOPWORDS]
    try:
        r = requests.get(
            "https://commons.wikimedia.org/w/api.php",
            params={
                "action": "query",
                "format": "json",
                "generator": "search",
                "gsrsearch": f"{query} filetype:bitmap",
                "gsrnamespace": 6,
                "gsrlimit": 40,  # dig deep so popular faces have many unused photos to choose from
                "prop": "imageinfo",
                "iiprop": "url|size|mime|extmetadata",
                "iiurlwidth": 1600,
            },
            headers={"User-Agent": USER_AGENT},
            timeout=20,
        )
        pages = sorted(r.json().get("query", {}).get("pages", {}).values(), key=lambda p: p.get("index", 99))
    except Exception as e:
        log.warning("wikimedia search failed: %s", e)
        return None

    checks = 0
    for page in pages:
        if checks >= MAX_VISION_CHECKS:
            break
        key = f"wm:{page.get('pageid') or page.get('title')}"
        if key in used:
            continue
        title = page.get("title", "").lower()
        title_words = set(_words(title))
        if is_person:
            if not all(k in title_words for k in keywords):
                continue
        elif not any(k in title for k in keywords):
            continue
        info = (page.get("imageinfo") or [{}])[0]
        if info.get("mime") not in ("image/jpeg", "image/png") or info.get("width", 0) < 900:
            continue
        meta = info.get("extmetadata", {})
        licence = meta.get("LicenseShortName", {}).get("value", "")
        no_credit_needed = meta.get("AttributionRequired", {}).get("value", "").lower() == "false"
        if not (licence.lower().startswith(ALLOWED_LICENCES) or no_credit_needed):
            continue
        if is_person and context_words:
            # Same name, different person (a politician vs a footballer) is the main risk. The title,
            # description or categories must also mention the story's context.
            about = " ".join([
                title,
                strip_html(meta.get("ImageDescription", {}).get("value", "")),
                meta.get("Categories", {}).get("value", ""),
            ]).lower()
            if not any(c in about for c in context_words):
                log.info("skip %s: no context match for %s", title, context_words)
                continue
        raw = _download(info.get("thumburl") or info.get("url"))
        if not raw:
            continue
        data = _normalise(raw)
        checks += 1
        if not matches_subject(data, query, entity_type):
            continue
        artist = strip_html(meta.get("Artist", {}).get("value", "")) or "Unknown"
        credit = f"Photo: {artist[:60]} / Wikimedia Commons, {licence}"
        return Photo(data, credit, "wikimedia", key)
    return None


def pixabay(query: str, used: set | None = None) -> Photo | None:
    """Pixabay Content License: free commercial use, no attribution required (we credit anyway).
    Their API terms forbid hotlinking, so we download and re-host, which is what we do."""
    used = used or set()
    if not query or not settings.pixabay_api_key:
        return None
    try:
        r = requests.get(
            "https://pixabay.com/api/",
            params={
                "key": settings.pixabay_api_key,
                "q": query[:100],
                "image_type": "photo",
                "orientation": "vertical",
                "safesearch": "true",
                "min_width": 1080,
                "per_page": 30,
            },
            headers={"User-Agent": USER_AGENT},
            timeout=20,
        )
        hits = r.json().get("hits", [])
    except Exception as e:
        log.warning("pixabay search failed: %s", e)
        return None
    fresh = [h for h in hits if f"px:{h.get('id')}" not in used]
    # Pick from the top results at random so the same scene query doesn't always return the same picture.
    random.shuffle(top := fresh[:12])
    for h in top + fresh[12:]:
        raw = _download(h.get("largeImageURL", ""))
        if raw:
            return Photo(_normalise(raw), f"Photo: {h.get('user', 'Pixabay')} / Pixabay", "pixabay", f"px:{h.get('id')}")
    return None


@dataclass
class Subject:
    query: str
    type: str = "other"
    context: str = ""


def find_photo(
    subjects: list[Subject],
    scene_query: str,
    used: set | None = None,
    tired: set | None = None,
) -> Photo | None:
    """Try each named subject, then a stock scene, skipping any photo used recently.

    `tired` holds subjects that fronted recent posts. They go to the back of the queue,
    so the feed doesn't show the same face several times in a row.
    """
    used = used or set()
    tired = {t.lower() for t in (tired or set())}
    subjects = [s for s in subjects if s.query]
    subjects.sort(key=lambda s: s.query.lower() in tired)  # fresh subjects first, stable order otherwise
    for subj in subjects:
        photo = wikimedia(subj.query, subj.type, subj.context, used)
        if photo:
            log.info("cover photo: wikimedia %s for %r", photo.key, subj.query)
            return photo
    photo = pixabay(scene_query, used)
    log.info("cover photo: %s", f"pixabay {photo.key}" if photo else "none, using gradient")
    return photo
