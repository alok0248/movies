from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0162_androidapp_distribution_channel_synceduser_channel_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="androidapp",
            name="sync_min_build",
            field=models.PositiveIntegerField(
                default=0,
                help_text=(
                    "Oldest app build allowed to call POST /api/user/sync. Older builds get "
                    "HTTP 426 update_required before any sync work starts. 0 = no minimum (off)."
                ),
            ),
        ),
    ]
