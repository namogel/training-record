import datetime as dt

from django.db import migrations, models


def populate_local_date(apps, schema_editor):
    TrainingSession = apps.get_model("training", "TrainingSession")
    sessions = list(
        TrainingSession.objects.only("id", "started_at", "timezone_offset_minutes")
    )
    for session in sessions:
        session.local_date = (
            session.started_at + dt.timedelta(minutes=session.timezone_offset_minutes)
        ).date()
    TrainingSession.objects.bulk_update(sessions, ["local_date"], batch_size=500)


class Migration(migrations.Migration):
    dependencies = [("training", "0001_initial")]

    operations = [
        migrations.AddField(
            model_name="trainingsession",
            name="local_date",
            field=models.DateField(null=True),
        ),
        migrations.RunPython(populate_local_date, migrations.RunPython.noop),
    ]
