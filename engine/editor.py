"""Select, write and fact-check one carousel."""
import json
import logging
import re

from . import prompts
from .llm import complete_json
from .sources import Story

log = logging.getLogger(__name__)

DASHES = re.compile(r"\s*[—–]\s*")


def kill_dashes(text: str) -> str:
    # Belt and braces on top of the prompt rule. Ranges like "3.75%–4.00%" become "3.75% to 4.00%".
    text = re.sub(r"(\d[%\w]*)\s*[–—]\s*(\d)", r"\1 to \2", text)
    return DASHES.sub(", ", text)


def sanitize(obj):
    if isinstance(obj, str):
        return kill_dashes(obj).strip()
    if isinstance(obj, list):
        return [sanitize(x) for x in obj]
    if isinstance(obj, dict):
        return {k: sanitize(v) for k, v in obj.items()}
    return obj


HIGHLIGHT = re.compile(r"\*\*(.+?)\*\*")
SLIDE_TYPES = ("stat", "quote", "points", "text")


def plain(text: str) -> str:
    """Strip the **highlight** markup."""
    return HIGHLIGHT.sub(r"\1", text or "").replace("**", "")


def select(
    candidates: list[Story],
    recent_titles: list[str],
    priority_pillar: str,
    recent_subjects: list[str] | None = None,
    performance: dict | None = None,
) -> list[int]:
    listing = [
        {"index": i, "title": s.title, "source": s.source, "pillar": s.pillar, "summary": s.summary[:280]}
        for i, s in enumerate(candidates)
    ]
    performance = performance or {}
    user = (
        f"PRIORITY PILLAR: {priority_pillar}\n\n"
        f"RECENT SUBJECTS (newest first):\n{json.dumps(recent_subjects or [], ensure_ascii=False)}\n\n"
        f"WHAT PERFORMED (last 14 days):\n"
        f"top: {json.dumps(performance.get('top', []), ensure_ascii=False)}\n"
        f"worst: {json.dumps(performance.get('worst', []), ensure_ascii=False)}\n\n"
        f"RECENTLY POSTED:\n{json.dumps(recent_titles, ensure_ascii=False)}\n\n"
        f"CANDIDATES:\n{json.dumps(listing, ensure_ascii=False)}"
    )
    out = complete_json(prompts.SELECT_SYSTEM, user, max_tokens=400)
    ranked = [i for i in out.get("ranked", []) if isinstance(i, int) and 0 <= i < len(candidates)]
    log.info("editor picked %s: %s", ranked, out.get("why", ""))
    return ranked


def write(story: Story, article_text: str, market: dict, themes: list[str]) -> dict:
    user = (
        f"WEBINAR THEMES (pick one):\n{json.dumps(themes)}\n\n"
        f"STORY: {story.title}\nOUTLET: {story.source}\nFEED PILLAR: {story.pillar}\n\n"
        f"MARKET SNAPSHOT (USD, live):\n{json.dumps(market)}\n\n"
        f"SOURCE TEXT:\n{article_text}"
    )
    draft = sanitize(complete_json(prompts.WRITE_SYSTEM, user, max_tokens=2500))
    return _tidy(draft, themes)


def _tidy_slide(s: dict) -> dict | None:
    if not isinstance(s, dict):
        return None
    kind = s.get("type") or ("text" if s.get("heading") else "")
    if kind == "stat" and s.get("number") and s.get("label"):
        return {"type": "stat", "number": s["number"], "label": s["label"], "body": s.get("body", "")}
    if kind == "quote" and s.get("quote") and s.get("speaker"):
        return {"type": "quote", "quote": s["quote"].strip('"\u201c\u201d '), "speaker": s["speaker"], "role": s.get("role", "")}
    if kind == "points" and s.get("heading") and len([p for p in s.get("points", []) if p]) >= 2:
        return {"type": "points", "heading": s["heading"], "points": [p for p in s["points"] if p][:3]}
    if kind == "text" and s.get("heading") and s.get("body"):
        return {"type": "text", "heading": s["heading"], "body": s["body"]}
    return None


def _tidy(draft: dict, themes: list[str]) -> dict:
    if draft.get("theme") not in themes:
        draft["theme"] = ""
    if draft.get("kicker", "").upper() not in prompts.KICKERS:
        draft["kicker"] = ""
    draft["kicker"] = draft.get("kicker", "").upper()
    draft["tldr"] = [t for t in draft.get("tldr", []) if isinstance(t, str) and t.strip()][:3]
    draft["slides"] = [x for x in (_tidy_slide(s) for s in draft.get("slides", [])) if x][:3]
    return draft


def revise(draft: dict, issues: list[str], article_text: str, market: dict, themes: list[str]) -> dict:
    user = (
        f"ISSUES:\n{json.dumps(issues, ensure_ascii=False)}\n\n"
        f"MARKET SNAPSHOT:\n{json.dumps(market)}\n\n"
        f"SOURCE TEXT:\n{article_text}\n\n"
        f"DRAFT:\n{json.dumps(draft, ensure_ascii=False, indent=1)}"
    )
    fixed = sanitize(complete_json(prompts.REVISE_SYSTEM, user, max_tokens=2500))
    for key in ("entity_query", "entity_type", "entity_context", "alt_entity_query", "alt_entity_type",
                "alt_entity_context", "scene_query", "pillar"):
        fixed.setdefault(key, draft.get(key, ""))
    return _tidy(fixed, themes)


def _norm(text: str) -> str:
    text = text.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    return re.sub(r"\s+", " ", text).strip().lower()


def _numbers(text: str) -> list[str]:
    return re.findall(r"\d+(?:[.,]\d+)?", text)


# Word limits per field. A little headroom over the prompt's numbers, so only real overruns get sent back.
LIMITS = {"tldr": 12, "heading": 7, "body": 30, "label": 10, "stat_body": 22, "point": 12, "quote": 28, "why": 35}


def _words(text: str) -> int:
    return len(plain(text).split())


def length_issues(draft: dict) -> list[str]:
    issues = []
    for i, t in enumerate(draft.get("tldr", []), 1):
        if _words(t) > LIMITS["tldr"]:
            issues.append(f"tldr bullet {i} has {_words(t)} words, cut it to {LIMITS['tldr'] - 2} or fewer")
    for n, s in enumerate(draft.get("slides", []), 1):
        checks = {
            "stat": [("label", "label"), ("body", "stat_body")],
            "quote": [("quote", "quote")],
            "points": [("heading", "heading")],
            "text": [("heading", "heading"), ("body", "body")],
        }[s["type"]]
        for field, limit in checks:
            if _words(s.get(field, "")) > LIMITS[limit]:
                issues.append(f"body slide {n} ({s['type']}) {field} has {_words(s[field])} words, "
                              f"cut it to {LIMITS[limit] - 5} or fewer")
        for pt in s.get("points", []):
            if _words(pt) > LIMITS["point"]:
                issues.append(f"body slide {n} point '{plain(pt)[:40]}...' is too long, max 10 words")
    if _words(draft.get("why_it_matters", "")) > LIMITS["why"]:
        issues.append(f"why_it_matters has {_words(draft['why_it_matters'])} words, cut it to 30 or fewer")
    return issues


def hard_issues(draft: dict, article_text: str, market: dict) -> list[str]:
    """Cheap, deterministic checks that run before (and catch things the model might miss in) the LLM check."""
    issues = length_issues(draft)
    if not draft.get("cover_title") or not draft.get("cover_subtitle"):
        issues.append("missing cover text")
    if len(draft.get("cover_subtitle", "").split()) > 16:
        issues.append("cover_subtitle is longer than 16 words")
    if len(draft.get("tldr", [])) != 3:
        issues.append("tldr must have exactly 3 bullets")
    slides = draft.get("slides", [])
    if not 2 <= len(slides) <= 3:
        issues.append("need 2 or 3 body slides")
    elif len({s["type"] for s in slides}) < 2:
        issues.append("body slides must use at least 2 different types")
    source = _norm(article_text)
    source_digits = source.replace(",", "") + " " + json.dumps(market)
    for s in slides:
        if s["type"] == "quote" and _norm(plain(s["quote"])) not in source:
            issues.append(f'quote slide is not word for word in the source: "{plain(s["quote"])[:80]}". Make it a text slide.')
        if s["type"] == "stat":
            missing = [n for n in _numbers(plain(s["number"])) if n.replace(",", "") not in source_digits]
            if missing:
                issues.append(f'stat slide number {s["number"]} is not in the source')
    return issues


def check(draft: dict, article_text: str, market: dict) -> tuple[bool, list[str]]:
    issues = hard_issues(draft, article_text, market)
    if issues:
        return False, issues

    user = (
        f"MARKET SNAPSHOT:\n{json.dumps(market)}\n\n"
        f"SOURCE TEXT:\n{article_text}\n\n"
        f"DRAFT:\n{json.dumps(draft, ensure_ascii=False, indent=1)}"
    )
    out = complete_json(prompts.CHECK_SYSTEM, user, max_tokens=600)
    return bool(out.get("pass")), out.get("issues", [])
