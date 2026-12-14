from django.conf import settings
from django.db import migrations, models
from django.db.models import Max
from django.db.models.deletion import CASCADE


def record_baselines(apps, schema_editor):
    db = schema_editor.connection.alias
    baseline = apps.get_model("events", "EventReadBaseline")
    for name in ("EventsNotApprovedNew", "EventsNotApprovedProposed", "Events2Post", "Event"):
        model = apps.get_model("events", name)
        last_pk = model.objects.using(db).aggregate(value=Max("pk"))["value"]
        baseline.objects.using(db).create(model_name=model._meta.model_name, last_existing_pk=last_pk or 0)


class Migration(migrations.Migration):
    dependencies = [
        ("events", "0011_city_check_db_only"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations = [
        migrations.CreateModel(
            name="EventReadBaseline",
            fields=[
                ("model_name", models.CharField(max_length=40, primary_key=True, serialize=False)),
                ("last_existing_pk", models.PositiveBigIntegerField()),
            ],
        ),
        migrations.CreateModel(
            name="EventListView",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("model_name", models.CharField(max_length=40)),
                ("event_pk", models.PositiveBigIntegerField()),
                ("user", models.ForeignKey(on_delete=CASCADE, to=settings.AUTH_USER_MODEL)),
            ],
            options={
                "constraints": [models.UniqueConstraint(fields=("user", "model_name", "event_pk"), name="unique_event_list_view")],
            },
        ),
        migrations.RunPython(record_baselines, migrations.RunPython.noop),
    ]
