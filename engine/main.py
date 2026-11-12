"""Entry point.

  python -m engine.main run            one carousel now (respects DRY_RUN)
  python -m engine.main run --dry      render only, never publish
  python -m engine.main schedule       run forever on POST_TIMES + weekly token refresh
  python -m engine.main refresh-token  refresh the Instagram token now
  python -m engine.main pause|resume   kill switch (stored in Supabase)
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


def schedule():
    sched = BlockingScheduler(timezone=settings.timezone)
    for t in settings.post_times:
        hour, minute = t.split(":")
        sched.add_job(safe_run, CronTrigger(hour=int(hour), minute=int(minute), timezone=settings.timezone),
                      misfire_grace_time=1800, coalesce=True, max_instances=1)
    sched.add_job(safe_refresh, CronTrigger(day_of_week="mon", hour=3, minute=10, timezone=settings.timezone))
    sched.add_job(safe_metrics, CronTrigger(hour="*/6", minute=40, timezone=settings.timezone), coalesce=True, max_instances=1)
    log.info("scheduler up: posts at %s %s, dry_run=%s", settings.post_times, settings.timezone, settings.dry_run)
    sched.start()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["run", "schedule", "refresh-token", "pause", "resume", "metrics"])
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
    elif args.command in ("pause", "resume"):
        DB().set_setting("paused", "true" if args.command == "pause" else "false")
        print(f"engine {args.command}d")


if __name__ == "__main__":
    main()
