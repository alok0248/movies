from django.db import migrations, models
import django.utils.timezone


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0163_androidapp_sync_min_build'),
    ]

    operations = [
        migrations.CreateModel(
            name='TMDBBackfillMiss',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('media_type', models.CharField(default='movie', max_length=10)),
                ('tmdb_id', models.IntegerField()),
                ('reason', models.CharField(blank=True, default='404', max_length=20)),
                ('last_attempt_at', models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                'verbose_name': 'TMDB backfill miss',
                'verbose_name_plural': 'TMDB backfill misses',
                'unique_together': {('media_type', 'tmdb_id')},
            },
        ),
    ]
