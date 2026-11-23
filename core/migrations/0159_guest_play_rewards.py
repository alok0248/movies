from django.db import migrations, models


class Migration(migrations.Migration):
    """Let a guest earn extra previews by watching a rewarded ad.

    The rewarded play is kept in its own column instead of being folded into the
    admin's ``limit``, so changing the allowance on the app edit page never
    discards what a device has already earned.
    """

    dependencies = [
        ('core', '0158_adunit_format'),
    ]

    operations = [
        migrations.AddField(
            model_name='guestplayquota',
            name='bonus_plays',
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name='guestplayquota',
            name='rewards_today',
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name='guestplayquota',
            name='reward_date',
            field=models.DateField(blank=True, null=True),
        ),
    ]
