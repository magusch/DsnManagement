from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("content_generator", "0005_city_check_db_only"),
    ]

    operations = [
        migrations.AlterField(
            model_name="postingschedule",
            name="status",
            field=models.CharField(
                choices=[("ReadyToPost", "Ready To Post"), ("Posted", "Posted"),
                         ("ForFuture", "For Future"), ("Skipped", "Пропущен"),
                         ("Spam", "Spam")],
                db_index=True,
                default="ReadyToPost",
                max_length=15,
            ),
        ),
    ]
