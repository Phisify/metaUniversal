"""Event promo branch: the night told as a game, one mission per post, never the same post twice.

Every run plans a fresh post inside variety rules (config/event.yaml -> variety):
  length 1 to 6 slides (never the same as the last 2), a hero cover never used in the last 4 posts,
  a mission (main or side) not used in the last 4, a new accent colour and photo treatment, random crops,
  and one easter egg that calls back to an earlier post or hints at a later one.
Then: Claude writes the slides from locked facts -> code + model check -> render -> publish -> log.
"""
import base64
import io
import json
import logging
import random
import re
import subprocess
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from jinja2 import Environment, FileSystemLoader, select_autoescape
from PIL import Image

from .config import ROOT, settings
from .db import DB
from .editor import kill_dashes
from .llm import complete_json
from .render import make_story, render

log = logging.getLogger(__name__)
TZ = ZoneInfo(settings.timezone)
_env = Environment(loader=FileSystemLoader(ROOT / "engine" / "templates"), autoescape=select_autoescape(["html"]))


def _hlplace(text: str, place: str):
    """Game-subtitle style: the destination name in colour."""
    from markupsafe import Markup, escape

    safe = str(escape(text or ""))
    if place:
        safe = re.sub(re.escape(str(escape(place))), lambda m: f"<b>{m.group(0)}</b>", safe, count=1, flags=re.I)
    return Markup(safe)


_env.filters["hlplace"] = _hlplace


def _boldtail(text: str, query: str):
    from markupsafe import Markup, escape

    text, query = text or "", (query or "").strip()
    if query and text.lower().startswith(query.lower()):
        return Markup(f"{escape(text[:len(query)])}<b>{escape(text[len(query):])}</b>")
    return Markup(f"<b>{escape(text)}</b>")


_env.filters["boldtail"] = _boldtail
# How many photos each slide type uses.
PHOTO_COUNT = {"mission": 1, "lockscreen": 1, "objectives": 1, "bubbles": 1, "caption": 1, "loading": 1, "call": 1,
               "achievement": 1, "countdown": 1, "map": 1, "calendar": 1, "ticket": 1, "film": 1, "polaroid": 2, "pov": 1, "headline": 1}
PHOTO_SLIDES = set(PHOTO_COUNT)
COVER_POOL = ["lockscreen", "mission", "tweet", "call", "loading", "map", "bubbles", "caption", "tarot", "achievement",
              "countdown", "notes", "calendar", "ticket", "search", "voicenote", "film", "polaroid",
              "pov", "groupchat", "starsigns", "tierlist", "headline", "failed", "pickcard"]
# Strong new hooks get picked as the cover more often.
COVER_WEIGHT = {"pov": 3, "groupchat": 3, "headline": 3, "pickcard": 3, "failed": 2, "starsigns": 2, "tierlist": 2,
                "lockscreen": 2, "search": 2, "film": 2}
BODY_POOL = ["mission", "lockscreen", "objectives", "tweet", "bubbles", "call", "map", "notes", "achievement", "tarot",
             "loading", "caption", "calendar", "ticket", "search", "voicenote", "film", "polaroid",
             "pov", "groupchat", "starsigns", "tierlist", "headline", "pickcard"]
# A slide that suits a mission gets pulled in most of the time, so missions feel different from each other.
SIGNATURE = {"The Invite": "calendar", "Get Ready": "notes", "Get to Park Lane": "map", "Enter the Labyrinth": "ticket",
             "The Reading": "starsigns", "Find the Table": "film", "The Final Table": "achievement",
             "The World Is Yours": "polaroid", "Convince the Group Chat": "groupchat", "The Magician's Trick": "pickcard",
             "Read the Room": "tierlist", "The Prize Piece": "achievement", "Beat the Price": "search", "The Lounge": "ticket"}
# The phone clock moves through the night as the missions do. A running easter egg.
MISSION_CLOCK = {"The Invite": "12:41", "Get Ready": "17:52", "Get to Park Lane": "18:47", "Enter the Labyrinth": "19:03",
                 "The Reading": "19:26", "Find the Table": "20:00", "The Final Table": "22:31", "The World Is Yours": "23:58"}
FOCUS = ["50% 50%", "35% 45%", "65% 40%", "50% 30%", "40% 65%", "60% 60%"]
# The comedy engine behind each post. Code picks one the last few posts did not use.
ANGLES = [
    "ESCALATION: each slide raises the stakes until the last one is absurd.",
    "PLOT TWIST: the first slides set up an expectation, the last story slide flips it.",
    "BRO VS THE NIGHT: Bro, the friend who always nearly bails, narrates and gets it slightly wrong.",
    "MUM FINDS OUT: a parent slowly realises where you are going on the 15th. Wholesome, not mean.",
    "OVERHEARD: lines people will say at the night, each funnier than the last.",
    "THE MAGICIAN IS ON ANOTHER LEVEL: something small and impossible keeps happening.",
    "THE TAROT READER KNEW: her prediction from an earlier slide comes true.",
    "EXCUSES: everyone's excuse for not coming, ranked, then destroyed.",
    "MAIN CHARACTER: you, walking into Park Lane like the film is about you.",
    "LONDON SPECIFIC: TfL, rain, the Central line, Uber surge, Pret, a Mayfair doorman. Very British, very real.",
    "GROUP CHAT CHAOS: the chat arguing, someone leaving it on read, a plot to get Bro there.",
    "DEALER'S POV: the night seen by the dealer, dry and unbothered.",
]
DEFAULT_TAGS = ["#TheLabyrinth", "#MayfairPokerNight", "#Mayfair", "#LondonEvents", "#PokerNight"]


# ------------------------------------------------------------------ config + calendar
def load_event_config() -> dict:
    path = ROOT / "config" / "event.yaml"
    if not path.exists():
        return {"enabled": False}
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {"enabled": False}


def current_phase(cfg: dict, now: datetime | None = None) -> dict | None:
    now = now or datetime.now(TZ)
    for phase in cfg.get("phases", []):
        if now <= datetime.fromisoformat(phase["until"]).replace(tzinfo=TZ):
            return phase
    return None


def countdown_line(cfg: dict, phase: dict, now: datetime | None = None) -> str:
    """Countdown text comes from the calendar, never from the model."""
    now = now or datetime.now(TZ)
    event_day = datetime.fromisoformat(cfg["phases"][-1]["until"]).date()
    if phase["name"] == "ticket_push":
        days = (datetime.fromisoformat(phase["until"]).date() - now.date()).days
        if days <= 0:
            return "Player seats close tonight."
        return f"{days} day{'s' if days != 1 else ''} left to get a player seat."
    days = (event_day - now.date()).days
    if days <= 0:
        return "Tonight. Doors 7pm."
    return f"{days} day{'s' if days != 1 else ''} to go."


def countdown(cfg: dict, phase: dict, now: datetime | None = None) -> dict:
    now = now or datetime.now(TZ)
    event_day = datetime.fromisoformat(cfg["phases"][-1]["until"]).date()
    if phase["name"] == "ticket_push":
        days = (datetime.fromisoformat(phase["until"]).date() - now.date()).days
        if days <= 0:
            return {"number": "LAST", "unit": "DAY"}
        return {"number": str(days), "unit": "DAY LEFT" if days == 1 else "DAYS LEFT"}
    days = (event_day - now.date()).days
    if days <= 0:
        return {"number": "TONIGHT", "unit": ""}
    return {"number": str(days), "unit": "DAY TO GO" if days == 1 else "DAYS TO GO"}


# ------------------------------------------------------------------ history + planning
def event_history(db: DB, limit: int = 40) -> list[dict]:
    """Posted event carousels, newest first."""
    rows = []
    for r in db.recent_payloads(30, limit=200):
        p = r.get("payload") or {}
        if p.get("branch") == "event":
            rows.append(p)
    return rows[:limit]


def choose_mission(cfg: dict, phase: dict, history: list[dict], rng: random.Random,
                   now: datetime | None = None) -> tuple[int, dict]:
    """The main story follows the calendar (invite early, after-party at the end); side missions fill the gaps."""
    now = now or datetime.now(TZ)
    v = cfg.get("variety", {})
    missions = cfg["missions"]
    recent = {h.get("mission") for h in history[: v.get("avoid_recent_missions", 4)]}
    eligible = [(i, m) for i, m in enumerate(missions)
                if m["title"] not in recent and (not m.get("phases") or phase["name"] in m["phases"])]
    if not eligible:
        eligible = [(i, m) for i, m in enumerate(missions) if not m.get("phases") or phase["name"] in m["phases"]]
    mains = [i for i, m in enumerate(missions) if m.get("kind", "main") == "main"]
    start = datetime.fromisoformat(cfg.get("campaign_start", "2026-12-06T00:00")).replace(tzinfo=TZ)
    end = datetime.fromisoformat(cfg["phases"][-1]["until"]).replace(tzinfo=TZ)
    progress = min(max((now - start) / (end - start), 0), 0.999)
    on_schedule = mains[int(progress * len(mains))]
    weights = []
    for i, m in eligible:
        if i == on_schedule:
            weights.append(8)
        elif i in mains and abs(mains.index(i) - mains.index(on_schedule)) == 1:
            weights.append(3)
        elif m.get("kind") == "side":
            weights.append(3)
        else:
            weights.append(0.5)
    return rng.choices(eligible, weights=weights)[0]


def plan_post(cfg: dict, phase: dict, history: list[dict], mission: dict, rng: random.Random) -> dict:
    """Shape, cover, colours and crops for one post, chosen at random inside the no-repeat rules."""
    v = cfg.get("variety", {})
    lengths = {int(k): w for k, w in (v.get("lengths") or {1: 1, 2: 2, 3: 3, 4: 3, 5: 2, 6: 1}).items()}
    recent_lengths = {len(h.get("structure") or []) for h in history[: v.get("avoid_recent_lengths", 2)]}
    options = [n for n in lengths if n not in recent_lengths] or list(lengths)
    n = rng.choices(options, weights=[lengths[o] for o in options])[0]

    recent_covers = {(h.get("structure") or [None])[0] for h in history[: v.get("avoid_recent_covers", 4)]}
    if history:
        recent_covers |= set(history[0].get("structure") or [])  # and nothing that was anywhere in the last post
    covers = [c for c in COVER_POOL if c not in recent_covers] or COVER_POOL
    cover = rng.choices(covers, weights=[COVER_WEIGHT.get(c, 1) for c in covers])[0]
    structure = [cover]
    if n > 1:
        last_types = set(history[0].get("structure") or []) if history else set()
        pool = [t for t in BODY_POOL if t != cover and t not in last_types]
        if len(pool) < n:
            pool = [t for t in BODY_POOL if t != cover]
        sig = SIGNATURE.get(mission["title"])
        body: list[str] = []
        if sig and sig != cover and sig in pool and rng.random() < 0.7:
            body.append(sig)
        rng.shuffle(pool)
        for t in pool:
            if len(body) >= n - 2:
                break
            if t not in body:
                body.append(t)
        rng.shuffle(body)
        last_end = (history[0].get("structure") or [""])[-1] if history else ""
        ends = ["passed", "countdown", "tweet", "objectives", "failed"]
        end_weights = [1 if last_end == "passed" else 5, 2, 2, 1, 0.3 if last_end == "failed" else 1]
        end = rng.choices(ends, weights=end_weights)[0]
        if end in body or end == cover:
            end = "passed"
        structure += body[: n - 2] + [end]
    # The card trick is two slides: pick a card, then it is gone. It always comes as a pair.
    if "pickcard" in structure:
        k = structure.index("pickcard")
        if len(structure) == 1:
            structure.append("passed")
        structure.insert(k + 1, "cardgone")

    recent_acc = [h.get("accent") for h in history[:2]]
    accents = [a for a in v.get("accents", ["#ff2d87"]) if a not in recent_acc] or v.get("accents", ["#ff2d87"])
    treats = [t for t in v.get("treatments", [""]) if not history or t != history[0].get("treatment")]
    recent_angles = {h.get("angle") for h in history[:5]}
    angle = rng.choice([a for a in ANGLES if a not in recent_angles] or ANGLES)
    return {
        "angle": angle,
        "structure": structure,
        "accent": rng.choice(accents),
        "treatment": rng.choice(treats or [""]),
        "crops": [{"focus": rng.choice(FOCUS), "zoom": rng.choice([100, 105, 112, 120])} for _ in structure],
    }


def list_photos(cfg: dict) -> list[Path]:
    d = ROOT / cfg.get("photo_dir", "event_photos")
    if not d.exists():
        return []
    skip = set(cfg.get("skip_photos") or [])
    return sorted(p for p in d.iterdir() if p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp") and p.name not in skip)


def pick_photos(cfg: dict, history: list[dict], n: int) -> list[Path]:
    """n photos, least used first, avoiding the last carousel's photos and repeats inside this one when possible."""
    photos = list_photos(cfg)
    if not photos or n == 0:
        return []
    used = [name for h in history for name in (h.get("photos") or [])]
    counts = {p.name: used.count(p.name) for p in photos}
    last = set(history[0].get("photos") or []) if history else set()
    ranked = sorted(photos, key=lambda p: (p.name in last, counts[p.name], p.name))
    return [ranked[i % len(ranked)] for i in range(n)]


def _photo_bytes(path: Path, max_side: int = 1600) -> bytes:
    img = Image.open(path).convert("RGB")
    img.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=88)
    return buf.getvalue()


# ------------------------------------------------------------------ prompts
SLIDE_SPECS = {
    "mission": '{"type": "mission", "title": "<max 5 words, the mission name or a twist on it>", '
               '"lines": "<max 18 words: the briefing, what you have to do>", "reward": "<max 8 words, playful in-game reward>"}',
    "lockscreen": '{"type": "lockscreen", "notifications": [{"kind": "contact", "title": "<a first name, or Bro, Mum, The group chat>", '
                  '"text": "<max 9 words>", "ago": "2m ago"}, {"kind": "app", "title": "Phisify Events", "text": "<max 14 words, in-world game notification, never an advert>", "ago": "now"}]}',
    "objectives": '{"type": "objectives", "items": [{"text": "<max 8 words>", "done": true}, {"text": "<max 8 words>", "done": false}]}  '
                  '(2 to 4 items, the first ones done, the last one or two not done yet)',
    "tweet": '{"type": "tweet", "text": "<max 18 words, one line people would screenshot, posted by @phisify>"}',
    "passed": '{"type": "passed", "payoff": "<max 10 words, what you just achieved in this mission>"}',
    "bubbles": '{"type": "bubbles", "bubbles": [{"side": "left", "text": "<max 9 words>"}, {"side": "right", "text": "<max 9 words>"}]}  '
               '(2 or 3 bubbles, two friends texting; left is the friend, right is the answer)',
    "caption": '{"type": "caption", "caption": "<max 9 words of meme text in a white box over the photo>"}',
    "countdown": '{"type": "countdown", "line": "<max 7 words, includes the event name or date>", '
                 '"sub": "<max 10 words, the reason to act now>"}  (the big number is set by code)',
    "loading": '{"type": "loading", "title": "<max 4 words, like a game chapter name>", '
               '"tip": "<max 16 words, a loading-screen tip, dry and funny>"}',
    "call": '{"type": "call", "caller": "<first name, or Bro, Mum, The group chat>", "line": "<max 12 words, what the call is about>", '
            '"decline": "<max 3 words>", "accept": "<max 3 words>"}',
    "map": '{"type": "map", "place": "<max 3 words, the destination on the waypoint, e.g. Park Lane or The Labyrinth>", '
           '"subtitle": "<max 12 words, a game subtitle line that includes the place name, e.g. Go to Park Lane. Do not be late.>"}',
    "notes": '{"type": "notes", "title": "<max 6 words, a phone note title>", "items": [{"text": "<max 7 words>", "done": true}, '
             '{"text": "<max 7 words>", "done": false}]}  (3 to 5 items, a real-looking personal to-do list for the night)',
    "calendar": '{"type": "calendar", "note": "<max 10 words, the note you left yourself on the invite>"}  '
                '(the title, date, time and place are filled in by code)',
    "ticket": '{"type": "ticket", "note": "<max 6 words, scribbled by hand on the ticket>"}  (ticket details are filled in by code)',
    "search": '{"type": "search", "query": "<max 6 words, lowercase, what someone is typing, can be half-typed>", '
              '"suggestions": ["<max 9 words, lowercase, starts with the query>", "...", "..."]}  (3 or 4 funny autocomplete suggestions)',
    "voicenote": '{"type": "voicenote", "sender": "<first name, or Bro, Mum>", "transcript": "<max 14 words, what the voice note says>", '
                 '"reply": "<max 6 words, your reply, or empty>"}',
    "film": '{"type": "film", "speaker": "<max 2 words, who is talking, or empty>", "line": "<max 12 words, one line of dialogue>"}  '
            '(a film still with subtitles, cinematic and a bit dramatic)',
    "polaroid": '{"type": "polaroid", "captions": ["<max 5 words, handwritten>", "<max 5 words, handwritten>"]}  '
                '(two polaroids; one caption per photo, in order)',
    "achievement": '{"type": "achievement", "title": "<max 4 words>", "desc": "<max 10 words>"}',
    "tarot": '{"type": "tarot", "card": "<a major arcana card: The Magician, The Fool, The Star, The Sun, The Moon, Wheel of Fortune, '
             'The Chariot, Strength, The Lovers is NOT allowed, The World, The Empress, The Emperor, The Hermit>", '
             '"numeral": "<its roman numeral>", "symbol": "<one of: ✦ ☾ ★ ◆ ♠ ∞>", '
             '"reading": "<max 16 words, what the card says about your night>"}',
    "pov": '{"type": "pov", "pov": "<max 12 words, lowercase, what comes after POV:, a scene people instantly picture>"}  '
           '(huge meme text over the photo)',
    "groupchat": '{"type": "groupchat", "name": "<group chat name, max 4 words, lowercase, funny>", '
                 '"messages": [{"from": "<first name, Bro, or me>", "text": "<max 10 words, lowercase>"}, ...]}  '
                 '(4 to 6 messages, real group chat energy, overlapping voices, a punchline at the end; "me" is you)',
    "starsigns": '{"type": "starsigns", "title": "<max 6 words, e.g. the signs at the labyrinth>", '
                 '"signs": [{"sign": "<zodiac sign>", "text": "<max 9 words>"}, ... 4 total]}  '
                 '(four different signs, each a sharp, relatable roast of how they act on the night)',
    "tierlist": '{"type": "tierlist", "title": "<max 6 words>", "tiers": {"S": ["<max 3 words>"], "A": ["..."], '
                '"B": ["..."], "C": ["..."]}}  (1 or 2 items per tier; things about the night, the C tier is the punchline)',
    "headline": '{"type": "headline", "headline": "<max 8 words, tabloid front page, all caps energy, about the night>", '
                '"sub": "<max 14 words, the sub-headline, deadpan>"}  (a fake tabloid front page over the photo; '
                'never about real people, crime or money)',
    "failed": '{"type": "failed", "reason": "<max 10 words, the funny way you failed, e.g. you stayed in. again.>"}  '
              '(a big MISSION FAILED screen; it is the twist, the retry line is added by code)',
    "pickcard": '{"type": "pickcard", "line": "<max 8 words, the magician asks you to pick a card and remember it>"}  '
                '(six playing cards are drawn by code; the NEXT slide is cardgone)',
    "cardgone": '{"type": "cardgone", "line": "<max 10 words, the magician removed your card, smug and short>"}  '
                '(five cards drawn by code; the trick works on everyone, so speak to the viewer directly)',
}

WRITE_SYSTEM = """You write Instagram carousels for THE LABYRINTH, a poker night in Mayfair, told like a video-game mission chain.
The night is the game. Each post is ONE MISSION: a short scene from the night, slide by slide, in a game voice.
Think open-world crime-game missions crossed with London streetwear brand Cernucci: cocky, funny, British, very online.

What makes a post good (this is the bar, posts that miss it are boring):
- Every slide earns the swipe. Slide 1 is a hook, the middle slides build, the last story slide is the payoff.
- Be specific. "half the chat said yes" is dry. "bro has left the chat 3 times and rejoined twice" is a picture.
  Specific beats vague every time: names, times on the night, the dealer's face, the Uber, the rain, the doorman.
- Write like a funny friend, not a brand. Lowercase for chat, texts and POV. No marketing words: never
  "exclusive experience", "unforgettable", "don't miss", "secure your seat", "join us", "elevate".
- Story slides stay in-world. NO deadlines, prices or "link in bio" on story slides: code adds the call to action
  on the final slide and in the caption. A notification from Phisify Events is in-world too
  (e.g. "mission 04 unlocked. the tarot reader has already seen you"), never an advert.
- One clear joke per slide. If a line would not make a friend reply "lmaooo", rewrite it.
- Characters you can use and grow: Bro (always nearly bails), Mum, the group chat, the magician (impossible, smug),
  the tarot reader (always right), the dealer (dry, unbothered), the doorman.
- Tweets are one sharp line people would screenshot (e.g. "nobody remembers the nights they stayed in").

Hard rules:
- Only state facts that are in FACTS. Never invent prices, dates, times, numbers, names, guests, sponsors or a dress code.
  If FACTS has no dress code, never mention one.
- This is a poker night at a licensed venue. UK advertising rules apply: never link poker or the night to winning money,
  getting rich, paying bills, status from winning, or sexual or romantic success. Exclusivity, the venue, the theme,
  the magician, the tarot, the people, the prize piece and missing out are all fine.
- No crime: no stealing, heists, guns, police, wanted levels or anything illegal, even as a joke.
- Never mention candles, sponsors, a friends-and-family price, or the centre table guests.
- Never use the names of real video games or their companies.
- No em dashes or en dashes. No emojis or hashtags in slide text.
- Each post must feel new: do not reuse a joke, line or angle from RECENT POSTS.
- Photo slides must fit the photo attached for them, but only by mood (light, colour, people, the table, the night).
  Never describe the venue's architecture, doors, signs or branding from the photos, and never call it a casino.
  The venue is only ever "The Park Lane Club" or "Park Lane". The alt text follows the same rule.

Variety and hooks:
- Slide 1 is the HERO. It must stop the scroll on its own. Lead with the most surprising, funny or curious idea.
- Find a fresh angle every time: a new character, a new moment of the night, a new joke structure. Look at RECENT POSTS
  and EASTER EGGS SO FAR and deliberately do something different.
- Plant exactly ONE easter egg: a small detail that rewards people who follow every post. Either a callback to an earlier
  post or easter egg (a running gag, a recurring character like Bro, the group chat, the magician, the dealer or the
  tarot reader), or a subtle hint at a mission still to come. Keep it subtle. Describe it in "easter_egg".

Also write:
- "caption_line": 1 or 2 short lines for under the post, same voice, max 25 words. It adds a new joke or a question
  that makes people comment or tag a friend (e.g. "tag the bro who always says maybe"). No dates, prices, deadlines,
  hashtags or link: code adds those.
- "alt": max 15 words, a plain description of the first slide for accessibility.
- "easter_egg": one sentence saying what you planted and what it refers to.

Return JSON only: {"slides": [<one object per slide, in the exact order and types given>], "caption_line": "...",
"alt": "...", "easter_egg": "..."}"""

CHECK_SYSTEM = """You are the last check before an automated event promo carousel goes live with no human review.
Fail it if ANY of these is true:
- it states a fact (price, date, time, place, number, name, guest, sponsor, dress code, perk) that is not in FACTS
- it links poker or the night to winning money, getting rich, solving money problems, status from winning,
  or sexual or romantic success
- it references crime (stealing, heists, guns, police, wanted levels), real video games or their companies
- it looks aimed at under-18s, or mentions candles, sponsors, a friends-and-family price, or centre-table guests
- it is offensive, or could embarrass the brand if screenshotted out of context
Do not fail for humour, slang, lowercase or tone.
Return JSON only: {"pass": true|false, "issues": ["<specific problem and the exact text>"]}"""

REVISE_SYSTEM = """You fix an event promo carousel that failed a check. Apply every ISSUE, keep the story, the joke and
the slide order and types. Return the complete corrected JSON only, same fields."""


def _user_blocks(cfg: dict, phase: dict, idx: int, mission: dict, structure: list[str], photos: list[Path],
                 history: list[dict], angle: str = "") -> list:
    recent = [h.get("summary", "") for h in history[:12] if h.get("summary")]
    eggs = [h.get("easter_egg", "") for h in history[:15] if h.get("easter_egg")]
    specs = "\n".join(f"Slide {i + 1}: {SLIDE_SPECS[t]}" for i, t in enumerate(structure))
    kind = "SIDE MISSION" if mission.get("kind") == "side" else "MISSION"
    text = (
        f"{kind} {idx + 1:02d}: {mission['title'].upper()}\nBRIEF: {mission['brief']}\n\n"
        f"PHASE: {phase['name']}\nGOAL OF THIS WEEK'S POSTS: {phase['goal']}\n\n"
        f"WRITE EXACTLY {len(structure)} SLIDE{'S' if len(structure) > 1 else ''}, in this order:\n{specs}\n\n"
        f"FACTS:\n{yaml.safe_dump(cfg['facts'], allow_unicode=True, sort_keys=False)}\n"
        f"CREATIVE ANGLE FOR THIS POST: {angle}\n\n"
        f"RECENT POSTS (newest first, do not repeat):\n{json.dumps(recent, ensure_ascii=False)}\n\n"
        f"EASTER EGGS SO FAR (build on these):\n{json.dumps(eggs, ensure_ascii=False)}\n"
    )
    blocks = []
    photo_iter = iter(photos)
    for i, t in enumerate(structure):
        for k in range(PHOTO_COUNT.get(t, 0)):
            photo = next(photo_iter)
            label = f"Photo {k + 1} for slide {i + 1} ({t}):" if PHOTO_COUNT[t] > 1 else f"Photo for slide {i + 1} ({t}):"
            blocks.append({"type": "text", "text": label})
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                        "data": base64.b64encode(_photo_bytes(photo, 1000)).decode()}})
    blocks.append({"type": "text", "text": text})
    return blocks


# ------------------------------------------------------------------ checks
def slide_texts(s: dict) -> list[str]:
    t = s.get("type")
    if t == "mission":
        return [s.get("title", ""), s.get("lines", ""), s.get("reward", "")]
    if t == "lockscreen":
        return [n.get("title", "") + " " + n.get("text", "") for n in s.get("notifications", [])]
    if t == "objectives":
        return [it.get("text", "") for it in s.get("items", [])]
    if t == "tweet":
        return [s.get("text", "")]
    if t == "passed":
        return [s.get("payoff", "")]
    if t == "bubbles":
        return [b.get("text", "") for b in s.get("bubbles", [])]
    if t == "caption":
        return [s.get("caption", "")]
    if t == "countdown":
        return [s.get("line", ""), s.get("sub", "")]
    if t == "loading":
        return [s.get("title", ""), s.get("tip", "")]
    if t == "call":
        return [s.get("caller", ""), s.get("line", ""), s.get("decline", ""), s.get("accept", "")]
    if t == "map":
        return [s.get("place", ""), s.get("subtitle", "")]
    if t == "notes":
        return [s.get("title", "")] + [it.get("text", "") for it in s.get("items", [])]
    if t == "calendar" or t == "ticket":
        return [s.get("note", "")]
    if t == "search":
        return [s.get("query", "")] + list(s.get("suggestions", []))
    if t == "voicenote":
        return [s.get("sender", ""), s.get("transcript", ""), s.get("reply", "")]
    if t == "film":
        return [s.get("speaker", ""), s.get("line", "")]
    if t == "polaroid":
        return list(s.get("captions", []))
    if t == "achievement":
        return [s.get("title", ""), s.get("desc", "")]
    if t == "tarot":
        return [s.get("card", ""), s.get("reading", "")]
    if t == "pov":
        return [s.get("pov", "")]
    if t == "groupchat":
        return [s.get("name", "")] + [m.get("text", "") for m in s.get("messages", [])]
    if t == "starsigns":
        return [s.get("title", "")] + [x.get("sign", "") + " " + x.get("text", "") for x in s.get("signs", [])]
    if t == "tierlist":
        return [s.get("title", "")] + [i for v in (s.get("tiers") or {}).values() for i in (v or [])]
    if t == "headline":
        return [s.get("headline", ""), s.get("sub", "")]
    if t == "failed":
        return [s.get("reason", "")]
    if t in ("pickcard", "cardgone"):
        return [s.get("line", "")]
    return []


def allowed_numbers(cfg: dict) -> set[str]:
    blob = yaml.safe_dump(cfg["facts"], allow_unicode=True) + " " + json.dumps(cfg.get("phases", []))
    missions = {f"{i:02d}" for i in range(1, len(cfg.get("missions", [])) + 1)} | {str(i) for i in range(1, 15)}
    return set(re.findall(r"\d+", blob.replace(",", ""))) | {"18", "1"} | missions


def hard_issues(cfg: dict, structure: list[str], c: dict) -> list[str]:
    issues = []
    slides = c.get("slides") or []
    if len(slides) != len(structure):
        return [f"need exactly {len(structure)} slides in order {structure}, got {len(slides)}"]
    for i, (want, s) in enumerate(zip(structure, slides), 1):
        if s.get("type") != want:
            issues.append(f"slide {i} must be type {want}")
            continue
        if want == "lockscreen" and len(s.get("notifications", [])) != 2:
            issues.append(f"slide {i}: lockscreen needs exactly 2 notifications")
        if want == "objectives" and not 2 <= len(s.get("items", [])) <= 4:
            issues.append(f"slide {i}: objectives needs 2 to 4 items")
        if want == "mission" and not (s.get("title") and s.get("lines")):
            issues.append(f"slide {i}: mission needs title and lines")
        required = {"tweet": ["text"], "bubbles": ["bubbles"], "caption": ["caption"], "countdown": ["line"],
                    "loading": ["title", "tip"], "call": ["caller", "line"], "map": ["place", "subtitle"],
                    "notes": ["title", "items"], "calendar": ["note"], "ticket": ["note"],
                    "search": ["query", "suggestions"], "voicenote": ["sender", "transcript"], "film": ["line"],
                    "polaroid": ["captions"],
                    "achievement": ["title", "desc"], "tarot": ["card", "reading"], "pov": ["pov"],
                    "groupchat": ["name", "messages"], "starsigns": ["title", "signs"], "tierlist": ["title", "tiers"],
                    "headline": ["headline"], "failed": ["reason"], "pickcard": ["line"], "cardgone": ["line"]}
        for field in required.get(want, []):
            if not s.get(field):
                issues.append(f"slide {i}: {want} needs {field}")
        if want == "bubbles" and not 2 <= len(s.get("bubbles", [])) <= 3:
            issues.append(f"slide {i}: bubbles needs 2 or 3 bubbles")
        if want == "search" and not 3 <= len(s.get("suggestions", [])) <= 4:
            issues.append(f"slide {i}: search needs 3 or 4 suggestions")
        if want == "polaroid" and len(s.get("captions", [])) != 2:
            issues.append(f"slide {i}: polaroid needs exactly 2 captions")
        if want == "notes" and not 3 <= len(s.get("items", [])) <= 5:
            issues.append(f"slide {i}: notes needs 3 to 5 items")
        if want == "groupchat" and not 4 <= len(s.get("messages", [])) <= 6:
            issues.append(f"slide {i}: groupchat needs 4 to 6 messages")
        if want == "starsigns" and len(s.get("signs", [])) != 4:
            issues.append(f"slide {i}: starsigns needs exactly 4 signs")
        if want == "tierlist" and sorted((s.get("tiers") or {}).keys()) != ["A", "B", "C", "S"]:
            issues.append(f"slide {i}: tierlist needs tiers S, A, B and C")
        if want == "tarot" and any(bad in s.get("card", "").lower() for bad in ("lovers", "death", "devil")):
            issues.append(f"slide {i}: pick a different tarot card")
    if not c.get("caption_line"):
        issues.append("missing caption_line")
    ad_words = ("link in bio", "secure your", "don't miss", "dont miss", "unforgettable", "exclusive experience", "elevate",
                "join us", "seats close", "close 9", "book now", "get your ticket")
    for i, s in enumerate(slides, 1):
        if s.get("type") in ("countdown", "ticket", "calendar"):
            continue
        for t in slide_texts(s):
            if any(w in t.lower() for w in ad_words):
                issues.append(f'slide {i} sounds like an advert, keep it in-world (code adds the CTA): "{t}"')
    cap = c.get("caption_line", "").lower()
    if any(w in cap for w in ad_words + ("december", "£")):
        issues.append(f'caption_line repeats the CTA, dates or prices (code adds those): "{c.get("caption_line")}"')
    allowed = allowed_numbers(cfg)
    texts = [t for s in slides for t in slide_texts(s)] + [c.get("caption_line", "")]
    for t in texts:
        for n in re.findall(r"\d+", t.replace(",", "")):
            if n not in allowed:
                issues.append(f'number "{n}" is not in FACTS: "{t}"')
        low = t.lower()
        for phrase in cfg.get("banned_phrases", []):
            if str(phrase).lower() in low:
                issues.append(f'banned phrase "{phrase}" in: "{t}"')
        if len(t.split()) > 30:
            issues.append(f'too long ({len(t.split())} words): "{t[:60]}"')
    return issues


def _clean(obj):
    if isinstance(obj, str):
        return kill_dashes(obj).strip()
    if isinstance(obj, list):
        return [_clean(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items()}
    return obj


def write_and_check(cfg, phase, idx, mission, structure, photos, history, angle="") -> tuple[dict | None, list[str]]:
    content = _clean(complete_json(WRITE_SYSTEM, _user_blocks(cfg, phase, idx, mission, structure, photos, history, angle),
                                   max_tokens=2500))
    facts = yaml.safe_dump(cfg["facts"], allow_unicode=True)
    issues: list[str] = []
    for attempt in range(2):
        issues = hard_issues(cfg, structure, content)
        if not issues:
            verdict = complete_json(CHECK_SYSTEM, f"FACTS:\n{facts}\n\nCAROUSEL:\n{json.dumps(content, ensure_ascii=False)}",
                                    max_tokens=500)
            if verdict.get("pass"):
                return content, []
            issues = verdict.get("issues", []) or ["failed check"]
        if attempt == 0:
            log.info("event carousel failed check, revising once: %s", issues)
            specs = "\n".join(f"Slide {i + 1}: {SLIDE_SPECS[t]}" for i, t in enumerate(structure))
            content = _clean(complete_json(
                REVISE_SYSTEM,
                f"ISSUES:\n{json.dumps(issues, ensure_ascii=False)}\n\nFACTS:\n{facts}\n\nSLIDES REQUIRED:\n{specs}\n\n"
                f"CAROUSEL:\n{json.dumps(content, ensure_ascii=False)}",
                max_tokens=2000,
            ))
    return None, issues


# ------------------------------------------------------------------ render
def build_pages(cfg, phase, idx, mission, structure, content, photos, now, plan: dict | None = None) -> list[str]:
    facts = cfg["facts"]
    missions = cfg["missions"]
    plan = plan or {"accent": "#ff2d87", "treatment": "", "crops": [{} for _ in structure]}
    event_date = " ".join(facts["date"].split()[:3])
    clock = MISSION_CLOCK.get(mission["title"], "19:00")
    # Early missions happen before the night, so the phone shows today; later ones show the night itself.
    early = mission["title"] in ("The Invite", "Convince the Group Chat", "Beat the Price")
    lock_date = now.strftime("%A %-d %B") if early else event_date
    lock_clock = now.strftime("%H:%M") if early else clock
    mains = [m for m in missions if m.get("kind", "main") == "main"]
    nxt = ""
    if mission in mains and mains.index(mission) + 1 < len(mains):
        nxt = mains[mains.index(mission) + 1]["title"]
    label = ("SIDE MISSION" if mission.get("kind") == "side" else "MISSION") + f" {idx + 1:02d}"
    count = countdown(cfg, phase, now)
    photo_iter = iter(photos)
    pages = []
    seed_rng = random.Random(f"{mission['title']}-{now:%Y%m%d%H%M}")
    for i, (t, s) in enumerate(zip(structure, content["slides"]), 1):
        uris = ["data:image/jpeg;base64," + base64.b64encode(_photo_bytes(next(photo_iter))).decode()
                for _ in range(PHOTO_COUNT.get(t, 0))]
        uri = uris[0] if uris else ""
        c = dict(s)
        if t == "mission":
            c.update(label=label, hud_time=clock, hud_date=facts.get("date_short", ""))
        elif t == "lockscreen":
            c.update(clock=lock_clock, date_line=lock_date)
        elif t == "objectives":
            c["label"] = f"{label} OBJECTIVES"
        elif t == "tweet":
            c["meta"] = now.strftime("%H:%M") + " \u00b7 " + now.strftime("%d/%m/%Y")
        elif t == "passed":
            c.update(next=nxt, cta=countdown_line(cfg, phase, now) + " Link in bio.")
        elif t == "countdown":
            c.update(number=count["number"], unit=count["unit"])
        elif t == "notes":
            c["date"] = now.strftime("%-d %B %Y at %H:%M")
        elif t == "calendar":
            c.update(event_title=facts["name"], when=facts["date"], time=facts.get("time", ""),
                     where=f"{facts.get('venue', '')}, {facts.get('area', '')}".strip(", "))
        elif t == "ticket":
            c.update(event_title=facts["name"], date=facts.get("date_short", "") + ".26", doors="19:00",
                     where=facts.get("area", "").split(",")[0], kind="PLAYER" if phase["name"] == "ticket_push" else "LOUNGE")
        elif t == "pickcard":
            c["cards"] = [("K", "♠"), ("Q", "♥"), ("J", "♣"), ("K", "♦"), ("Q", "♠"), ("J", "♥")]
        elif t == "cardgone":
            c["cards"] = [("K", "♣"), ("Q", "♦"), ("J", "♠"), ("K", "♥"), ("Q", "♣")]
        elif t == "failed":
            c["cta"] = "Retry? " + countdown_line(cfg, phase, now) + " Link in bio."
        elif t == "headline":
            c.update(masthead="THE PARK LANE POST", dateline=now.strftime("%A %-d %B %Y").upper())
        elif t == "voicenote":
            c.update(duration=f"0:{seed_rng.randint(6, 29):02d}", wave=[seed_rng.randint(18, 100) for _ in range(28)])
        crop = (plan.get("crops") or [{}] * len(structure))[i - 1] if i - 1 < len(plan.get("crops") or []) else {}
        words = len(c.get("text", "").split())
        pages.append(_env.get_template("event.html").render(
            fmt=t, c=c, photo=uri, brand="PHISIFY EVENTS", index=i, total=len(structure),
            handle=cfg.get("handle", "@phisify"), display_name=cfg.get("display_name", "Phisify Events"),
            tweet_size=84 if words <= 8 else 72 if words <= 13 else 62,
            accent=plan.get("accent"), treat=plan.get("treatment", ""), focus=crop.get("focus"), zoom=crop.get("zoom"),
            photo2=uris[1] if len(uris) > 1 else "",
        ))
    return pages


def make_reel(story_jpg: Path, out: Path, seconds: int = 8) -> Path | None:
    """Silent 9:16 static reel with a slow zoom. Post it by hand and add a trending sound in the app."""
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error", "-loop", "1", "-i", str(story_jpg),
        "-vf", f"scale=1080:1920,zoompan=z='min(zoom+0.0006,1.06)':d={seconds * 30}:s=1080x1920:fps=30,format=yuv420p",
        "-t", str(seconds), "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-an", str(out),
    ]
    try:
        subprocess.run(cmd, check=True, timeout=180)
        return out
    except Exception as e:
        log.warning("reel render failed (is ffmpeg installed?): %s", e)
        return None


def caption_text(cfg: dict, phase: dict, idx: int, mission: dict, c: dict) -> str:
    f = cfg["facts"]
    tags = cfg.get("hashtags") or DEFAULT_TAGS
    kind = "SIDE MISSION" if mission.get("kind") == "side" else "MISSION"
    parts = [f"{kind} {idx + 1:02d}: {mission['title'].upper()}", c.get("caption_line", ""), phase["cta"],
             f"{f['name']}, {f.get('tagline', '')}. {f['date']}, {f['area']}. 18+ only.", " ".join(tags[:5])]
    return kill_dashes("\n\n".join(p for p in parts if p))[:2200]


# ------------------------------------------------------------------ run
def run_event(dry_run: bool | None = None, out_dir: Path | None = None, now: datetime | None = None,
              history_override: list[dict] | None = None, seed: int | None = None) -> dict:
    dry_run = settings.dry_run if dry_run is None else dry_run
    cfg = load_event_config()
    if not cfg.get("enabled"):
        return {"status": "disabled"}
    now = now or datetime.now(TZ)
    phase = current_phase(cfg, now)
    if not phase:
        return {"status": "event_over"}
    db = DB()
    if db.get_setting("event_paused") == "true" or db.get_setting("paused") == "true":
        return {"status": "paused"}

    rng = random.Random(seed)
    history = history_override if history_override is not None else event_history(db)
    for attempt in range(2):  # a rejected draft gets one fresh plan, so a slot is never empty
        idx, mission = choose_mission(cfg, phase, history, rng, now)
        plan = plan_post(cfg, phase, history, mission, rng)
        structure = plan["structure"]
        n_photo = sum(PHOTO_COUNT.get(t, 0) for t in structure)
        photos = pick_photos(cfg, history, n_photo)
        if n_photo and not photos:
            log.warning("no photos in %s, using text-only slides", cfg.get("photo_dir"))
            structure = plan["structure"] = ["tweet", "passed"]
        log.info("event plan: %s %s %s %s", mission["title"], structure, plan["accent"], plan["treatment"] or "plain")
        log.info("event angle: %s", plan["angle"].split(":")[0])
        content, issues = write_and_check(cfg, phase, idx, mission, structure, photos, history, plan["angle"])
        if content is not None:
            break
        log.info("event attempt %d rejected, retrying with a new plan: %s", attempt + 1, issues)
    run_id = now.strftime("%Y%m%d-%H%M%S") + "-ev-" + uuid.uuid4().hex[:6]
    base = {"branch": "event", "phase": phase["name"], "mission_index": idx, "mission": mission["title"],
            "structure": structure, "photos": [p.name for p in photos], "accent": plan["accent"],
            "treatment": plan["treatment"], "angle": plan["angle"]}
    title = f"[{'side ' if mission.get('kind') == 'side' else ''}mission {idx + 1:02d}] {mission['title']}"
    if content is None:
        log.info("event carousel rejected: %s", issues)
        db.record(story_url=f"event:{run_id}", story_title=title + " (rejected)", source="event", pillar="event",
                  status="rejected", reason="; ".join(issues)[:1000], payload=base)
        return {"status": "rejected", "issues": issues}

    out = out_dir or settings.out_dir / run_id
    out.mkdir(parents=True, exist_ok=True)
    files = render(build_pages(cfg, phase, idx, mission, structure, content, photos, now, plan), out)
    story = make_story(files[0], out / "story.jpg")
    make_reel(story, out / "reel.mp4")
    caption = caption_text(cfg, phase, idx, mission, content)
    (out / "caption.txt").write_text(caption, encoding="utf-8")
    summary = f"[{mission['title']} | {'/'.join(structure)}] " + " / ".join(
        t for s in content["slides"] for t in slide_texts(s))[:260]
    payload = {**base, "content": content, "summary": summary, "caption": caption,
               "easter_egg": content.get("easter_egg", "")}

    if dry_run:
        db.record(story_url=f"event:{run_id}", story_title=title, source="event", pillar="event", status="dry_run",
                  payload=payload)
        return {"status": "dry_run", "dir": str(out), "mission": mission["title"], "structure": structure,
                "payload": payload}

    from .crosspost import event_fan_out
    from .instagram import Instagram

    ig = Instagram(db)
    collaborators = cfg.get("collaborators") or []
    try:
        urls = [db.upload_jpeg(f"{run_id}/{f.name}", f.read_bytes()) for f in files]
        story_url = db.upload_jpeg(f"{run_id}/story.jpg", story.read_bytes())
        if len(urls) == 1:
            media_id = ig.publish_image(urls[0], caption, collaborators)
        else:
            media_id = ig.publish_carousel(urls, caption, collaborators)
    except Exception as e:
        log.error("event publish failed: %s", e)
        db.record(story_url=f"event:{run_id}", story_title=title + " (failed)", source="event", pillar="event",
                  status="failed", reason=str(e)[:1000], payload=payload)
        return {"status": "failed", "error": str(e)}

    channels = event_fan_out(db, ig, cfg, files=files, image_urls=urls, story_url=story_url,
                             caption=caption, alt=content.get("alt", ""))
    db.record(story_url=f"event:{run_id}", story_title=title, source="event", pillar="event", status="posted",
              ig_media_id=media_id, channels=channels, payload={**payload, "images": urls})
    return {"status": "posted", "media_id": media_id, "mission": mission["title"], "channels": channels}
