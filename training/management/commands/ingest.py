"""Load downloaded Polar summaries into the database.

    python manage.py ingest
    python manage.py ingest --no-geocode      # skip reverse-geocoding lookups
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from polar.summary import parse_summary
from training.geocode import resolve_place
from training.models import TrainingSession


def load_sports(data_dir: Path) -> dict[int, str]:
    """Sport id -> name, tolerating either the raw API payload or a saved mapping."""
    path = data_dir / "sports.json"
    if not path.exists():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    entries = payload.get("sports", payload) if isinstance(payload, dict) else payload
    if isinstance(entries, list):
        return {s["id"]: s["name"] for s in entries if "id" in s and "name" in s}
    return {int(k): v for k, v in entries.items()}


class Command(BaseCommand):
    help = "Ingest Polar session summaries from disk into the database"

    def add_arguments(self, parser) -> None:
        parser.add_argument("--data-dir", type=Path, default=settings.POLAR_DATA_DIR)
        parser.add_argument(
            "--no-geocode", action="store_true", help="skip city/département lookups"
        )
        parser.add_argument(
            "--regeocode",
            action="store_true",
            help="look up locations again even for sessions that already have one",
        )

    def handle(self, *args, **options) -> None:
        data_dir: Path = options["data_dir"]
        sessions_dir = data_dir / "sessions"
        if not sessions_dir.is_dir():
            raise CommandError(
                f"{sessions_dir} does not exist -- run `python -m polar.fetch` first"
            )

        sports = load_sports(data_dir)
        summaries = sorted(sessions_dir.glob("*/summary.json"))
        if not summaries:
            raise CommandError(f"no summary.json files under {sessions_dir}")

        created = updated = skipped = geocoded = 0
        for path in summaries:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                self.stderr.write(f"{path}: invalid JSON ({exc})")
                skipped += 1
                continue

            fields = parse_summary(payload, sports)
            if not fields["polar_id"] or fields["started_at"] is None:
                self.stderr.write(f"{path}: no id or start time, skipping")
                skipped += 1
                continue

            defaults = {
                "started_at": fields["started_at"],
                "timezone_offset_minutes": fields["timezone_offset_minutes"],
                "sport": fields["sport"] or "",
                "sport_parent": fields["sport_parent"] or "",
                "duration": dt.timedelta(seconds=fields["duration_s"] or 0),
                "distance_m": fields["distance_m"],
                "avg_speed_kmh": fields["avg_speed_kmh"],
                "max_speed_kmh": fields["max_speed_kmh"],
                "ascent_m": fields["ascent_m"],
                "descent_m": fields["descent_m"],
                "calories": fields["calories"],
                "hr_avg": fields["hr_avg"],
                "hr_max": fields["hr_max"],
                "latitude": fields["latitude"],
                "longitude": fields["longitude"],
                "device": fields["device"] or "",
                "name": fields["name"] or "",
                "note": fields["note"] or "",
            }
            session, was_created = TrainingSession.objects.update_or_create(
                polar_id=fields["polar_id"], defaults=defaults
            )
            created += was_created
            updated += not was_created

            needs_place = session.place_id is None or options["regeocode"]
            if not options["no_geocode"] and session.has_location and needs_place:
                place = resolve_place(session.latitude, session.longitude)
                if place is not None:
                    session.place = place
                    session.save(update_fields=["place"])
                    geocoded += 1

        self.stdout.write(
            self.style.SUCCESS(
                f"ingested {created} new, {updated} updated, {skipped} skipped, "
                f"{geocoded} geocoded"
            )
        )
