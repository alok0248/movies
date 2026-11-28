"""Send the rows a campaign left pending, without waiting for an admin.

A compose request sends at most ``MAX_SEND_PER_REQUEST`` mails; the rest are
written ``pending`` so a slow SMTP box cannot hold a page open. Until now the
remainder sat there until somebody opened the campaign and pressed retry, which
means a 5,000-recipient send stayed half-sent.

This command is the drain: it walks the batches that still have pending or
failed rows (never one younger than ``--min-age`` seconds, so it does not race a
compose that is still working) and re-attempts them through the same
``_send_batch`` the page uses. Addresses that opted out or bounced permanently
are refused by that path, so a drain can never send to them.

Crontab:

    */15 * * * * cd /home/ubuntu/project/movies && ./venv/bin/python manage.py drain_mail_queue >> /home/ubuntu/maintenance.log 2>&1; ./venv/bin/python manage.py job_beat drain_mail_queue --status $?

``PUBLIC_SITE_URL`` supplies the origin for the tracking pixel and the
unsubscribe link, which a mail sent outside a request cannot build from Host.
"""
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from core.models import EmailSendLog


class _QueueRequest:
    """The only thing the send path asks of a request: an absolute URL."""

    def build_absolute_uri(self, path):
        base = (getattr(settings, 'PUBLIC_SITE_URL', '') or '').rstrip('/')
        if not base:
            return path
        return base + path


class Command(BaseCommand):
    help = 'Drain pending and failed mail-centre campaign rows.'

    def add_arguments(self, parser):
        parser.add_argument('--limit', type=int, default=20,
                            help='Batches to drain in one run (default 20).')
        parser.add_argument('--per-batch', type=int, default=500,
                            help='Rows to attempt per batch (default 500).')
        parser.add_argument('--min-age', type=int, default=60,
                            help='Skip batches younger than this many seconds.')

    def handle(self, *args, **options):
        cutoff = timezone.now() - timedelta(seconds=options['min_age'])
        pending = (EmailSendLog.objects
                   .filter(batch__gt='',
                           status__in=[EmailSendLog.STATUS_PENDING,
                                       EmailSendLog.STATUS_FAILED],
                           created_at__lt=cutoff)
                   .values_list('batch', flat=True).distinct())
        batches = list(pending[:options['limit']])
        if not batches:
            self.stdout.write('Mail queue is empty.')
            return

        from core.mailcenter import _send_batch

        sent = failed = 0
        for batch in batches:
            batch_sent, batch_failed = _send_batch(
                batch, _QueueRequest(), limit=options['per_batch'])
            sent += batch_sent
            failed += batch_failed

        self.stdout.write('Drained %d batch%s: %d sent, %d still failing.'
                          % (len(batches), '' if len(batches) == 1 else 'es',
                             sent, failed))
        if failed:
            self.stderr.write('Some rows still fail; open the campaign to see '
                              'the error string and the recipient.')
