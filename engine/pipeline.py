"""One run = one carousel. Fetch -> pick -> write -> check -> photo -> render -> publish -> log."""
import logging
import uuid
from datetime import datetime, timezone

from rapidfuzz import fuzz

from . import editor
from .config import load_engine_config, settings
from .db import DB
from .images import Subject, find_photo
from .instagram import Instagram
from .crosspost import channel_texts, fan_out
from .render import build_pages, make_story, render
from .sources import extract_article, fetch_feeds, market_snapshot

log = logging.getLogger(__name__)
MIN_SOURCE_CHARS = 600  # below this we cannot fact-check, so we skip the story
MAX_DRAFTS = 3     # LLM-costly attempts per run
MAX_SCAN = 10      # stories looked at per run (blocked ones are free)
IMAGE_WINDOW_DAYS = 30   # a photo is never reused inside this window
TIRED_SUBJECTS = 4       # subjects that fronted the last N posts go to the back of the photo queue


def _priority_pillar(mix: dict, counts: dict) -> str:
    total_after = sum(counts.values()) + 1
    deficits = {p: share * total_after - counts.get(p, 0) for p, share in mix.items()}
    return max(deficits, key=deficits.get)


def _tags(draft: dict, cfg: dict) -> list[str]:
    tags, seen = [], set()
    for t in cfg.get("hashtags_always", []) + draft.get("hashtags", []):
        t = "#" + t.lstrip("#").replace(" ", "")
        if len(t) > 1 and t.lower() not in seen:
            seen.add(t.lower())
            tags.append(t)
    return tags[:5]  # Instagram recommends 3 to 5 specific tags


def _caption(draft: dict, cfg: dict, source_name: str, credit: str) -> str:
    tags = _tags(draft, cfg)
    headline = draft.get("caption_headline") or f"{draft['cover_title']}: {draft['cover_subtitle']}"
    parts = [
        editor.plain(headline),
        editor.plain(draft.get("caption_body", "")),
        cfg["cta_line"],
        " ".join(tags),
    ]
    return editor.kill_dashes("\n\n".join(p for p in parts if p))[:2200]


def performance_summary(recent: list[dict], days: int = 14) -> dict:
    """Best and worst recent posts by a simple reach score, for the editor to learn from."""
    cutoff = datetime.now(timezone.utc).timestamp() - days * 86400
    scored = []
    for r in recent:
        if (r.get("payload") or {}).get("branch") == "event":
            continue
        m = dict(r.get("metrics") or {})
        if not m:
            continue
        m.setdefault("views", m.get("reach", 0))
        try:
            ts = datetime.fromisoformat(r["created_at"].replace("Z", "+00:00")).timestamp()
        except Exception:
            ts = 0
        if ts < cutoff:
            continue
        # Shares and saves are what Instagram rewards most, so they count far more than a view.
        score = m.get("views", 0) + 10 * m.get("shares", 0) + 8 * m.get("saved", 0) + 3 * m.get("comments", 0)
        scored.append((score, r["story_title"], m))
    if len(scored) < 4:
        return {}
    scored.sort(key=lambda x: x[0], reverse=True)
    fmt = lambda x: f"{x[1]} (views {x[2].get('views', 0)}, shares {x[2].get('shares', 0)}, saves {x[2].get('saved', 0)})"
    return {"top": [fmt(x) for x in scored[:5]], "worst": [fmt(x) for x in scored[-3:]]}


def run(dry_run: bool | None = None) -> dict:
    dry_run = settings.dry_run if dry_run is None else dry_run
    cfg = load_engine_config()
    db = DB()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]

    if db.get_setting("paused") == "true":
        log.info("engine paused via settings table, skipping run")
        return {"status": "paused"}
    if not dry_run and not db.live:
        raise RuntimeError("live posting needs SUPABASE_URL and SUPABASE_SERVICE_KEY (media hosting + dedupe)")

    ig = Instagram(db)
    if not dry_run and ig.quota_left() < 2:
        log.warning("instagram publishing quota nearly used, skipping run")
        return {"status": "quota"}

    # 1. ingest + dedupe
    stories = fetch_feeds(cfg["feeds"], cfg["max_story_age_hours"])
    history = db.recent(cfg["dedupe_window_hours"], statuses=("posted", "rejected", "dry_run", "failed"))
    used_urls = {h["story_url"] for h in history}
    posted_titles = [h["story_title"] for h in history if h["status"] == "posted"]
    cutoff = cfg["title_similarity_cutoff"]
    candidates = [
        s
        for s in stories
        if s.url not in used_urls
        and not any(fuzz.token_set_ratio(s.title, t) >= cutoff for t in posted_titles)
    ][:60]
    if not candidates:
        log.info("no fresh candidates")
        return {"status": "no_candidates"}

    # 2. pick
    recent = db.recent_payloads(IMAGE_WINDOW_DAYS)
    used_images = {(r.get("payload") or {}).get("image_key") for r in recent} - {None, ""}
    recent_subjects = [(r.get("payload") or {}).get("entity_query", "") for r in recent[:8]]
    tired = {s for s in recent_subjects[:TIRED_SUBJECTS] if s}
    priority = _priority_pillar(cfg["mix"], db.pillar_counts_today())
    ranked = editor.select(candidates, posted_titles[-40:], priority, [s for s in recent_subjects if s],
                           performance_summary(recent))
    market = market_snapshot()

    # 3. write + check, falling back down the ranking
    drafts = 0
    for idx in ranked[:MAX_SCAN]:
        if drafts >= MAX_DRAFTS:
            break
        story = candidates[idx]
        article = extract_article(story.url)
        if len(article) < MIN_SOURCE_CHARS and len(story.content) > len(article):
            article = story.content
            log.info("using feed text for: %s (%d chars)", story.title, len(article))
        if len(article) < MIN_SOURCE_CHARS:
            log.info("skip (source too thin to verify): %s", story.title)
            db.record(story_url=story.url, story_title=story.title, source=story.source,
                      pillar=story.pillar, status="rejected", reason="source text too thin")
            continue

        drafts += 1
        draft = editor.write(story, article, market, cfg["webinar_themes"])
        ok, issues = editor.check(draft, article, market)
        if not ok and issues:
            log.info("check failed, revising once: %s", issues)
            draft = editor.revise(draft, issues, article, market, cfg["webinar_themes"])
            ok, issues = editor.check(draft, article, market)
        if not ok:
            log.info("check failed for %s: %s", story.title, issues)
            db.record(story_url=story.url, story_title=story.title, source=story.source,
                      pillar=draft.get("pillar", story.pillar), status="rejected",
                      reason="; ".join(issues)[:1000], payload=draft)
            continue

        # 4. photo + render
        subjects = [
            Subject(draft.get("entity_query", ""), draft.get("entity_type", "other"), draft.get("entity_context", "")),
            Subject(draft.get("alt_entity_query", ""), draft.get("alt_entity_type", "other"), draft.get("alt_entity_context", "")),
        ]
        photo = find_photo(subjects, draft.get("scene_query", ""), used_images, tired)
        if photo:
            draft["image_key"] = photo.key
        ctas = [tuple(c) for c in cfg.get("cta_slides", [])] or None
        pages = build_pages(draft, photo, cfg["brand"], story.source, ctas=ctas)
        out_dir = settings.out_dir / run_id
        files = render(pages, out_dir)
        caption = _caption(draft, cfg, story.source, photo.credit if photo else "")
        (out_dir / "caption.txt").write_text(caption, encoding="utf-8")
        tags = _tags(draft, cfg)
        story_cover = render(build_pages(draft, photo, cfg["brand"], story.source, story=True), out_dir / "story_src")[0]
        story_file = make_story(story_cover, out_dir / "story.jpg")
        for name, text in channel_texts(draft, tags, story.source).items():
            if name != "headline":
                (out_dir / f"{name}.txt").write_text(text, encoding="utf-8")
        pillar = draft.get("pillar") if draft.get("pillar") in cfg["mix"] else story.pillar

        if dry_run:
            log.info("DRY RUN: rendered %d slides to %s", len(files), out_dir)
            db.record(story_url=story.url, story_title=story.title, source=story.source,
                      pillar=pillar, status="dry_run", payload=draft)
            return {"status": "dry_run", "dir": str(out_dir), "story": story.title}

        # 5. publish
        try:
            urls = [db.upload_jpeg(f"{run_id}/{f.name}", f.read_bytes()) for f in files]
            media_id = ig.publish_carousel(urls, caption)
        except Exception as e:
            log.error("publish failed: %s", e)
            db.record(story_url=story.url, story_title=story.title, source=story.source,
                      pillar=pillar, status="failed", reason=str(e)[:1000], payload=draft)
            return {"status": "failed", "error": str(e)}

        # 6. cross-post. Instagram is already live, so nothing here can fail the run.
        try:
            story_url = db.upload_jpeg(f"{run_id}/{story_file.name}", story_file.read_bytes())
        except Exception as e:
            log.error("story upload failed: %s", e)
            story_url = ""
        channels = fan_out(db, ig, files=files, image_urls=urls, story_url=story_url, draft=draft,
                           tags=tags, source_name=story.source)

        db.record(story_url=story.url, story_title=story.title, source=story.source, pillar=pillar,
                  status="posted", ig_media_id=media_id, channels=channels,
                  payload={**draft, "caption": caption, "images": urls})
        return {"status": "posted", "media_id": media_id, "story": story.title, "channels": channels}

    log.info("no story passed checks this run")
    return {"status": "nothing_passed"}
