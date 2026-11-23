from django.db import migrations, models


class Migration(migrations.Migration):
    """Give every app ad unit the AdMob format it was created for.

    Units saved before this existed are banners, which is also the default, so
    an existing installation keeps serving exactly what it served before.
    """

    dependencies = [
        ('core', '0157_appversionpolicy_appversiondevice'),
    ]

    operations = [
        migrations.AlterField(
            model_name='adunit',
            name='placement',
            field=models.CharField(
                choices=[
                    ('home', 'Home and browsing rows'),
                    ('detail', 'Movie and series pages'),
                    ('library', 'Downloads, watchlist, history, favourites'),
                ],
                default='home',
                help_text='Which page shows this unit. Banner and native units only.',
                max_length=20),
        ),
        migrations.AddField(
            model_name='adunit',
            name='format',
            field=models.CharField(
                choices=[
                    ('banner', 'Banner'),
                    ('native', 'Native advanced'),
                    ('interstitial', 'Interstitial'),
                    ('app_open', 'App open'),
                    ('rewarded', 'Rewarded'),
                    ('rewarded_interstitial', 'Rewarded interstitial'),
                ],
                default='banner',
                help_text='The AdMob format this unit was created for.',
                max_length=24),
        ),
    ]
