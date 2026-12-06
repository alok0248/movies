"""Copy one Android app's settings onto another app row.

The Play build and the GitHub build are the same product with the same
operational settings, but they are two rows in the dashboard (their slugs and
credentials differ, and so does the channel they report). This command copies
the settings an operator would otherwise have to retype by hand:

    python manage.py clone_android_app --from 1 --to 4 --channel play

Identity is never copied: name, slug and the access credentials stay whatever
the target row already has, unless they are passed explicitly. Counters and the
APK file are also left alone, because they belong to the target's own traffic.
"""

from django.core.management.base import BaseCommand, CommandError

from core.models import AndroidApp

# Operational settings that describe how the app is served, not who it is.
COPIED_FIELDS = (
    'allowed_endpoint',
    'allowed_build_id',
    'json_payload',
    'is_active',
    'data_retention_days',
    'sync_min_interval_seconds',
    'sync_max_per_minute',
    'sync_ip_max_per_minute',
    'log_collection_enabled',
    'legacy_user_auth_until',
    'strict_client_validation',
    'require_android_platform',
    'allowed_package_names',
    'allowed_signing_cert_sha256',
    'allowed_installers',
    'block_emulators',
    'block_rooted_devices',
    'block_debug_builds',
    'require_request_signature',
    'request_signing_secret',
    'log_retention_days',
    'distribution_channel',
)


class Command(BaseCommand):
    help = 'Copy an Android app\'s settings onto another app row (identity is kept).'

    def add_arguments(self, parser):
        parser.add_argument('--from', dest='source', type=int, required=True,
                            help='AndroidApp id to copy settings from.')
        parser.add_argument('--to', dest='target', type=int, required=True,
                            help='AndroidApp id to copy settings onto.')
        parser.add_argument('--channel', choices=['play', 'github', 'other', ''],
                            help='Override the target distribution channel (play / github).')
        parser.add_argument('--package', help='Set the target allowed_package_names to this package.')
        parser.add_argument('--slug', help='Rename the target slug (default: keep it).')
        parser.add_argument('--name', help='Rename the target app name (default: keep it).')
        parser.add_argument('--username', help='Set the target access username (default: keep it).')
        parser.add_argument('--password', help='Set the target access password (default: keep it).')
        parser.add_argument('--dry-run', action='store_true',
                            help='Print what would change without saving.')

    def handle(self, *args, **options):
        try:
            source = AndroidApp.objects.get(pk=options['source'])
        except AndroidApp.DoesNotExist:
            raise CommandError(f'Source app {options["source"]} does not exist.')
        try:
            target = AndroidApp.objects.get(pk=options['target'])
        except AndroidApp.DoesNotExist:
            raise CommandError(f'Target app {options["target"]} does not exist.')
        if source.pk == target.pk:
            raise CommandError('Source and target are the same app.')

        changed = []
        for field in COPIED_FIELDS:
            value = getattr(source, field)
            if getattr(target, field) != value:
                setattr(target, field, value)
                changed.append(field)

        for field, value in (
            ('distribution_channel', options.get('channel')),
            ('allowed_package_names', options.get('package')),
            ('slug', options.get('slug')),
            ('name', options.get('name')),
            ('access_username', options.get('username')),
            ('access_password', options.get('password')),
        ):
            if value is not None and getattr(target, field) != value:
                setattr(target, field, value)
                changed.append(field)

        if not changed:
            self.stdout.write(f'App {target.pk} ({target.slug}) already matches app {source.pk}.')
            return

        self.stdout.write(f'Copying settings {source.pk} ({source.slug}) -> {target.pk} ({target.slug})')
        for field in changed:
            self.stdout.write(f'  {field} = {getattr(target, field)!r}')

        if options['dry_run']:
            self.stdout.write(self.style.WARNING('Dry run: nothing saved.'))
            return

        target.save()
        self.stdout.write(self.style.SUCCESS(f'Saved app {target.pk} ({target.slug}).'))
