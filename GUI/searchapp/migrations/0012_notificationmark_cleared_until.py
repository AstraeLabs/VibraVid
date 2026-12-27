from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("searchapp", "0010_notificationmark")]
    operations = [
        migrations.AddField("notificationmark", "cleared_until", models.FloatField(default=0.0)),
    ]
