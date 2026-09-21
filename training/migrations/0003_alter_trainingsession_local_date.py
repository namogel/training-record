from django.db import migrations, models


# Separate from 0002: PostgreSQL refuses to ALTER a table in the same
# transaction that just updated its rows while FK triggers are pending.
class Migration(migrations.Migration):
    dependencies = [("training", "0002_trainingsession_local_date")]

    operations = [
        migrations.AlterField(
            model_name="trainingsession",
            name="local_date",
            field=models.DateField(db_index=True),
        ),
    ]
