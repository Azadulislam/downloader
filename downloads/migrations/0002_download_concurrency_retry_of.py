from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("downloads", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="download",
            name="concurrency",
            field=models.PositiveSmallIntegerField(default=2),
        ),
        migrations.AddField(
            model_name="download",
            name="retry_of",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="retries",
                to="downloads.download",
            ),
        ),
    ]
