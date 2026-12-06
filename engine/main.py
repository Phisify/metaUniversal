"""Entry point.

  python -m engine.main run            one carousel now (respects DRY_RUN)
  python -m engine.main run --dry      render only, never publish
  python -m engine.main schedule       run forever on POST_TIMES + weekly token refresh
  python -m engine.main refresh-token  refresh the Instagram token now
  python -m engine.main pause|resume   kill switch (stored in Supabase)
  python -m engine.main event [--dry]  one event promo post now
  python -m engine.main event-preview  render one of every event format (never posts)
  python -m engine.main event-pause|event-resume   kill switch for the event branch only
"""
import argparse
import logging
import sys

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger

from .config import settings
from .db import DB
from .crosspost import LinkedIn, Threads
from .instagram import Instagram
from .pipeline import run

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("engine")


def safe_run():
    try:
        log.info("run result: %s", run())
    except Exception:
        log.exception("run crashed")  # never kill the scheduler


def safe_refresh():
    db = DB()
    for name, fn in (
        ("instagram", lambda: Instagram(db).refresh_token()),
        ("threads", lambda: Threads(db).refresh_token() if Threads(db).ready else None),
        ("linkedin", lambda: LinkedIn(db).refresh_token() if LinkedIn(db).ready else None),
    ):
        try:
            fn()
        except Exception:
            log.exception("%s token refresh failed", name)


def collect_metrics():
    """Pull views, reach, saves and shares for posts from the last 7 days into Supabase."""
    from datetime import datetime, timezone

    db = DB()
    ig = Instagram(db)
    now = datetime.now(timezone.utc)
    done = 0
    for row in db.recent_payloads(7):
        media_id = row.get("ig_media_id")
        if not media_id:
            continue
        try:
            age_h = (now - datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))).total_seconds() / 3600
        except Exception:
            age_h = 99
        if age_h < 2:  # too early for meaningful numbers
            continue
        try:
            metrics = ig.media_insights(media_id)
        except Exception as e:
            if "permission" in str(e).lower() or "(#10)" in str(e) or "(#200)" in str(e):
                log.warning("insights need the instagram_business_manage_insights permission; skipping until it is added")
                return
            log.info("insights failed for %s: %s", media_id, e)
            continue
        metrics["checked_at"] = now.isoformat()
        metrics["age_hours"] = round(age_h, 1)
        if db.set_metrics(media_id, metrics):
            done += 1
    log.info("metrics updated for %d posts", done)


def safe_metrics():
    try:
        collect_metrics()
    except Exception:
        log.exception("metrics collection crashed")


def safe_event():
    try:
        from .event import run_event

        log.info("event result: %s", run_event())
    except Exception:
        log.exception("event run crashed")


def event_preview(n: int = 8):
    """Simulates the next n posts in a row (each one sees the ones before it), rendered but never posted."""
    from datetime import datetime

    from .event import run_event

    base = settings.out_dir / ("event-preview-" + datetime.now().strftime("%Y%m%d-%H%M%S"))
    history: list[dict] = []
    for i in range(n):
        res = run_event(dry_run=True, out_dir=base / f"post-{i + 1:02d}", history_override=list(history))
        if res.get("status") == "dry_run":
            history.insert(0, res["payload"])
        print(f"{i + 1:02d}", res.get("mission"), res.get("structure"), "->", res.get("status"), res.get("issues", ""))
    print("preview folder:", base)


def schedule():
    sched = BlockingScheduler(timezone=settings.timezone)
    for t in settings.post_times:
        hour, minute = t.split(":")
        sched.add_job(safe_run, CronTrigger(hour=int(hour), minute=int(minute), timezone=settings.timezone),
                      misfire_grace_time=1800, coalesce=True, max_instances=1)
    sched.add_job(safe_refresh, CronTrigger(day_of_week="mon", hour=3, minute=10, timezone=settings.timezone))
    sched.add_job(safe_metrics, CronTrigger(hour="*/6", minute=40, timezone=settings.timezone), coalesce=True, max_instances=1)
    from .event import load_event_config

    ev = load_event_config()
    if ev.get("enabled"):
        for t in ev.get("post_times", []):
            hour, minute = t.split(":")
            sched.add_job(safe_event, CronTrigger(hour=int(hour), minute=int(minute), timezone=settings.timezone),
                          misfire_grace_time=1800, coalesce=True, max_instances=1)
        log.info("event branch on: posts at %s", ev.get("post_times"))
    log.info("scheduler up: posts at %s %s, dry_run=%s", settings.post_times, settings.timezone, settings.dry_run)
    sched.start()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["run", "schedule", "refresh-token", "pause", "resume", "metrics", "event", "event-preview",
                                             "event-pause", "event-resume"])
    parser.add_argument("--dry", action="store_true")
    args = parser.parse_args()

    if args.command == "run":
        print(run(dry_run=True if args.dry else None))
    elif args.command == "schedule":
        schedule()
    elif args.command == "refresh-token":
        safe_refresh()
    elif args.command == "metrics":
        collect_metrics()
    elif args.command == "event":
        from .event import run_event

        print(run_event(dry_run=True if args.dry else None))
    elif args.command == "event-preview":
        event_preview()
    elif args.command in ("event-pause", "event-resume"):
        DB().set_setting("event_paused", "true" if args.command == "event-pause" else "false")
        print(f"event branch {args.command.split('-')[1]}d")
    elif args.command in ("pause", "resume"):
        DB().set_setting("paused", "true" if args.command == "pause" else "false")
        print(f"engine {args.command}d")


if __name__ == "__main__":
    main()
