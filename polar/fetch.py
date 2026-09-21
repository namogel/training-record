"""Download Polar Flow training sessions to disk.

    python -m polar.fetch --last 90 --index-only    # just look at what is there
    python -m polar.fetch --last 90 --limit 5       # summaries for 5 sessions
    python -m polar.fetch --last 90 --with-tracks   # also pull TCX/GPX (MBs each)

Summaries are ~3 kB and hold every field the app lists, so tracks are opt-in.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

from .client import Activity, PolarFlowClient, PolarFlowError
from .summary import parse_summary

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = PROJECT_ROOT / "data" / "raw"
DEFAULT_FORMATS = ("tcx", "gpx")
REQUEST_DELAY_SECONDS = 0.3

logger = logging.getLogger("polar.fetch")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    window = parser.add_mutually_exclusive_group()
    window.add_argument("--last", type=int, metavar="DAYS", help="window ending today")
    window.add_argument("--since", type=dt.date.fromisoformat, metavar="YYYY-MM-DD")
    parser.add_argument("--until", type=dt.date.fromisoformat, metavar="YYYY-MM-DD")
    parser.add_argument(
        "--limit", type=int, help="only the N most recent sessions in the window"
    )
    parser.add_argument(
        "--index-only",
        action="store_true",
        help="save the calendar index without fetching sessions",
    )
    parser.add_argument(
        "--with-tracks",
        action="store_true",
        help="also download track exports (several MB per session)",
    )
    parser.add_argument(
        "--formats",
        default=",".join(DEFAULT_FORMATS),
        help=f"track formats for --with-tracks (default: {','.join(DEFAULT_FORMATS)})",
    )
    parser.add_argument("--force", action="store_true", help="re-download existing files")
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    args.until = args.until or dt.date.today()
    if args.since is None:
        args.since = args.until - dt.timedelta(days=args.last if args.last else 90)
    if args.since > args.until:
        parser.error(f"--since {args.since} is after --until {args.until}")
    args.formats = [f.strip().lower() for f in args.formats.split(",") if f.strip()]
    return args


def _write_json(path: Path, payload: object) -> None:
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
    )


def fetch_session(
    client: PolarFlowClient,
    activity: Activity,
    data_dir: Path,
    *,
    with_tracks: bool,
    formats: list[str],
    force: bool,
) -> dict | None:
    """Save calendar entry, summary, and optionally tracks. Returns parsed fields."""
    session_dir = data_dir / "sessions" / activity.polar_id
    session_dir.mkdir(parents=True, exist_ok=True)
    _write_json(session_dir / "calendar.json", activity.raw)

    summary_path = session_dir / "summary.json"
    if summary_path.exists() and not force:
        payload = json.loads(summary_path.read_text(encoding="utf-8"))
    else:
        payload = client.summary(activity.polar_id)
        if payload is None:
            logger.warning("%s: no summary (deleted?)", activity.polar_id)
            return None
        _write_json(summary_path, payload)
        time.sleep(REQUEST_DELAY_SECONDS)

    if with_tracks:
        for fmt in formats:
            target = session_dir / f"session.{fmt}"
            if target.exists() and not force:
                continue
            body = client.download_export(activity.polar_id, fmt)
            if body is None:
                logger.info("%s: no %s export", activity.polar_id, fmt)
                continue
            target.write_bytes(body)
            logger.info(
                "%s: %s (%.1f MB)", activity.polar_id, target.name, len(body) / 1e6
            )
            time.sleep(REQUEST_DELAY_SECONDS)

    return parse_summary(payload, client.sports())


def _format_row(fields: dict) -> str:
    started = fields.get("started_local")
    duration = fields.get("duration_s") or 0
    distance = (fields.get("distance_m") or 0) / 1000
    return (
        f"  {started:%Y-%m-%d %H:%M}  {str(fields.get('sport') or '?'):<18}"
        f" {dt.timedelta(seconds=int(duration))!s:>9}"
        f" {distance:6.2f} km  {fields.get('ascent_m') or 0:5.0f} m D+"
        f"  {fields.get('calories') or 0:5} kcal"
    )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)-7s %(message)s",
    )
    load_dotenv(PROJECT_ROOT / ".env")

    index_dir = args.data_dir / "index"
    index_dir.mkdir(parents=True, exist_ok=True)

    try:
        with PolarFlowClient.from_env() as client:
            events = client.calendar_events(args.since, args.until)
            _write_json(index_dir / f"calendar_{args.since}_{args.until}.json", events)
            activities = client.activities(events)
            logger.info("%d training sessions in range", len(activities))
            if args.index_only:
                return 0

            _write_json(args.data_dir / "sports.json", client.sports())

            selected = activities[-args.limit :] if args.limit else activities
            parsed = []
            for position, activity in enumerate(selected, start=1):
                logger.info("[%d/%d] %s", position, len(selected), activity.polar_id)
                fields = fetch_session(
                    client,
                    activity,
                    args.data_dir,
                    with_tracks=args.with_tracks,
                    formats=args.formats,
                    force=args.force,
                )
                if fields:
                    parsed.append(fields)

            logger.info("fetched %d/%d sessions", len(parsed), len(selected))
            if parsed:
                print("\n" + "\n".join(_format_row(f) for f in parsed))
    except PolarFlowError as exc:
        logger.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
