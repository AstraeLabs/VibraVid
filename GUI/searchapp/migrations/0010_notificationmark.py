from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("searchapp", "0009_arrprocessingqueue_attempts")]
    operations = [
        migrations.CreateModel(
            name="NotificationMark",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("seen_until", models.FloatField(default=0.0)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
        ),
    ]
