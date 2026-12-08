from __future__ import annotations

import argparse
import logging
import os

import uvicorn
from dotenv import load_dotenv

from src.applier import run_daily
from src.config import ROOT
from src.parser import parse_resume


def configure_logging() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )


def main() -> None:
    load_dotenv(ROOT / ".env")
    configure_logging()
    parser = argparse.ArgumentParser(description="Discover and organize fresh job opportunities.")
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--parse-resume", action="store_true", help="Extract a structured profile from data/resume.pdf")
    actions.add_argument("--run-daily", action="store_true", help="Fetch, match, and queue fresh listings")
    actions.add_argument("--serve-app", action="store_true", help="Start the local web dashboard")
    actions.add_argument("--run-scheduler", action="store_true", help="Run the local daily scheduler until stopped")
    parser.add_argument("--dry-run", action="store_true", help="Run without submitting applications (default safe behavior)")
    args = parser.parse_args()

    if args.parse_resume:
        profile = parse_resume()
        logging.getLogger(__name__).info("Profile parsed: %d skills", len(profile.skills))
    elif args.run_daily:
        summary = run_daily(dry_run=True if args.dry_run else None)
        logging.getLogger(__name__).info("Daily run summary: %s", summary.model_dump_json())
        if summary.status != "completed":
            raise SystemExit(1)
    elif args.serve_app:
        uvicorn.run("app:app", host="127.0.0.1", port=8000, reload=False)
    elif args.run_scheduler:
        from src.scheduler import start_scheduler
        from src.config import load_config
        import time
        try:
            scheduler = start_scheduler()
            schedule_config = load_config()
            logging.getLogger(__name__).info(
                "Daily scheduler active at %02d:%02d",
                int(schedule_config["daily_schedule_hour"]),
                int(schedule_config["daily_schedule_minute"]),
            )
            while True:
                time.sleep(60)
        except (KeyboardInterrupt, RuntimeError) as error:
            logging.getLogger(__name__).info("Scheduler stopped: %s", error)


if __name__ == "__main__":
    main()
