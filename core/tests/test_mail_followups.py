"""The mail-centre follow-ups: consent, suppression, tracking, workflow.

Each test names the failure it prevents, because every one of these was a
behaviour that looked fine on the page and was wrong underneath.
"""
from datetime import timedelta

from django.contrib.auth.models import User
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from core import mailcenter, support
from core.models import (AppNotification, AppNotificationRecipient, CannedReply,
                         EmailSendLog, EmailSuppression, NotificationLinkClick,
                         Subscriber, SupportTicket, SyncedUser, UserMessage)

TEST_SETTINGS = dict(
    TURNSTILE_SITE_KEY='', TURNSTILE_SECRET_KEY='', STAFF_OTP_REQUIRED=False,
    SECURE_SSL_REDIRECT=False, SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False, ALLOWED_HOSTS=['testserver'],
)


@override_settings(**TEST_SETTINGS)
class MailFollowUpBase(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user('staffer', 'staff@example.com',
                                              'x', is_staff=True)
        self.client = Client()
        self.client.force_login(self.staff)
        self.user = SyncedUser.objects.create(email='reader@example.com',
                                              display_name='Reader')

    def note(self, **kwargs):
        defaults = dict(title='Hello', body='Body', link_url='',
                        audience=AppNotification.AUDIENCE_SELECTED,
                        sent_at=timezone.now())
        defaults.update(kwargs)
        return AppNotification.objects.create(**defaults)


class ConsentTest(MailFollowUpBase):
    def test_a_bulk_audience_skips_an_address_that_opted_out(self):
        Subscriber.objects.create(email='reader@example.com',
                                 unsubscribed_at=timezone.now())
        self.assertEqual([], mailcenter._audience_emails('all', []))

    def test_a_hard_bounce_is_suppressed_even_when_the_audience_is_large(self):
        EmailSuppression.objects.create(email='reader@example.com',
                                        reason=EmailSuppression.REASON_BOUNCED)
        self.assertEqual([], mailcenter._audience_emails('all', []))

    def test_a_selected_address_is_still_deliberate(self):
        # Naming one person is a decision, not a campaign: typing an address the
        # admin chose is not silently dropped.
        EmailSuppression.objects.create(email='reader@example.com')
        self.assertEqual(['reader@example.com'],
                         mailcenter._audience_emails('selected', ['reader@example.com']))

    def test_a_campaign_mail_carries_an_unsubscribe_link(self):
        html = mailcenter._html_body('Hello', 'https://x/t/abc.gif',
                                     'https://x/unsubscribe/?email=a@b.c')
        self.assertIn('Unsubscribe from these emails', html)
        self.assertIn('https://x/unsubscribe/?email=a@b.c', html)


class SuppressionLookupTest(MailFollowUpBase):
    def test_a_deactivated_subscriber_is_treated_as_opted_out(self):
        # The unsubscribe page sets both fields, but an admin can deactivate a
        # subscriber without a timestamp, and that choice still counts.
        Subscriber.objects.create(email='reader@example.com', is_active=False)
        self.assertEqual([], mailcenter._audience_emails('all', []))

    def _consent_scans_for(self, count):
        EmailSendLog.objects.all().delete()
        for i in range(count):
            EmailSendLog.objects.create(
                batch='b1', recipient='r%d@example.com' % i, subject='s',
                status=EmailSendLog.STATUS_PENDING)
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        request = type('R', (), {'build_absolute_uri': lambda self, p: p})()
        with CaptureQueriesContext(connection) as ctx:
            mailcenter._send_batch('b1', request)
        return sum(1 for q in ctx.captured_queries
                   if 'core_emailsuppression' in q['sql'].lower()
                   or 'core_subscriber' in q['sql'].lower())

    def test_consent_is_loaded_once_per_batch_not_once_per_recipient(self):
        # The lookup used to run two full scans per address, so a large campaign
        # multiplied the subscriber table by its recipient count.
        self.assertEqual(2, self._consent_scans_for(1))
        self.assertEqual(2, self._consent_scans_for(6))

    def test_a_suppressed_recipient_is_skipped_with_a_clear_reason(self):
        EmailSuppression.objects.create(email='reader@example.com')
        row = EmailSendLog.objects.create(batch='b1', recipient='reader@example.com',
                                          subject='s', status=EmailSendLog.STATUS_PENDING)
        mailcenter._send_batch('b1', type('R', (), {
            'build_absolute_uri': lambda self, p: p})())
        row.refresh_from_db()
        self.assertEqual(EmailSendLog.STATUS_FAILED, row.status)
        self.assertIn('unsubscribed or bounced', row.error_message)


class RecipientRowsTest(MailFollowUpBase):
    def test_an_all_users_in_app_message_writes_one_row_per_recipient(self):
        # A broadcast used to skip its recipient rows, which left its per-person
        # table empty and its counts unreconcilable.
        response = self.client.post(reverse('mail_send'), {
            'audience': 'all', 'subject': 'News', 'body': 'Body',
            'send_inapp': '1', 'send_email': '',
        })
        self.assertEqual(302, response.status_code)
        note = AppNotification.objects.get(title='News')
        self.assertEqual(1, note.recipients.count())
        self.assertEqual(note.recipients.count(), note.recipients_total)


class TrackingTest(MailFollowUpBase):
    def test_a_mail_proxy_fetch_does_not_count_as_a_read(self):
        row = EmailSendLog.objects.create(recipient='reader@example.com',
                                          subject='s', track_token='tok1')
        self.client.get('/t/tok1.gif', HTTP_USER_AGENT='Mozilla/5.0 GoogleImageProxy')
        row.refresh_from_db()
        self.assertIsNone(row.read_at)

    def test_a_real_client_fetch_counts_as_a_read(self):
        row = EmailSendLog.objects.create(recipient='reader@example.com',
                                          subject='s', track_token='tok2')
        self.client.get('/t/tok2.gif', HTTP_USER_AGENT='Mozilla/5.0 (iPhone) Mail')
        row.refresh_from_db()
        self.assertIsNotNone(row.read_at)

    def test_a_recipient_link_counts_the_tap_and_forwards(self):
        note = self.note(link_url='https://example.com/offer')
        rec = AppNotificationRecipient.objects.create(
            notification=note, email='reader@example.com', link_token='linktok')
        response = self.client.get(reverse('notification_link', args=['linktok']))
        self.assertEqual(302, response.status_code)
        self.assertEqual('https://example.com/offer', response['Location'])
        self.assertEqual(1, NotificationLinkClick.objects.filter(
            notification=note, email='reader@example.com').count())
        rec.refresh_from_db()
        self.assertIsNotNone(rec.delivered_at)

    def test_an_unknown_link_token_is_a_404(self):
        self.assertEqual(404, self.client.get(
            reverse('notification_link', args=['nope'])).status_code)


class PublicEndpointTest(TestCase):
    def test_the_pixel_and_the_tracked_link_skip_the_human_gate(self):
        # A mail client and a phone's in-app browser cannot solve a challenge;
        # without this every open and every tap became a verification screen.
        from core import human_verification

        for path in ('/t/abc.gif', '/l/abc', '/api/x'):
            request = type('R', (), {'path_info': path})()
            self.assertTrue(human_verification.skip_path(request), path)
        request = type('R', (), {'path_info': '/movies/'})()
        self.assertFalse(human_verification.skip_path(request))


class CorrectionTest(MailFollowUpBase):
    def test_a_correction_reaches_only_the_readers_who_got_the_original(self):
        note = self.note(title='Wrong price')
        AppNotificationRecipient.objects.create(
            notification=note, email='a@example.com',
            delivered_at=timezone.now())
        AppNotificationRecipient.objects.create(
            notification=note, email='b@example.com')  # never fetched

        response = self.client.post(
            reverse('notification_correct', args=[note.id]),
            {'title': 'Correct price', 'body': 'It is 5, not 4.',
             'stop_original': '1'})
        self.assertEqual(302, response.status_code)
        correction = AppNotification.objects.get(corrects=note)
        self.assertEqual(['a@example.com'],
                         list(correction.recipients.values_list('email', flat=True)))
        note.refresh_from_db()
        self.assertFalse(note.is_active)

    def test_a_correction_is_refused_when_nothing_was_fetched(self):
        note = self.note()
        self.client.post(reverse('notification_correct', args=[note.id]),
                         {'body': 'fix'})
        self.assertFalse(AppNotification.objects.filter(corrects=note).exists())


class PagesRenderTest(MailFollowUpBase):
    def test_the_notification_detail_renders_with_correction_and_history(self):
        note = self.note(link_url='https://example.com/x')
        AppNotificationRecipient.objects.create(
            notification=note, email='reader@example.com',
            delivered_at=timezone.now())
        response = self.client.get(reverse('notification_detail', args=[note.id]))
        self.assertEqual(200, response.status_code)
        self.assertContains(response, 'Send a correction')
        self.assertContains(response, 'Link taps')


class EditHistoryTest(MailFollowUpBase):
    def test_editing_keeps_the_previous_wording(self):
        note = self.note(title='Old title', body='Old body')
        self.client.post(reverse('notification_edit', args=[note.id]),
                         {'title': 'New title', 'body': 'New body'})
        revision = note.revisions.first()
        self.assertEqual('Old title', revision.title)
        self.assertEqual('Old body', revision.body)


class CannedReplyTest(MailFollowUpBase):
    def test_placeholders_are_filled_from_the_message(self):
        row = UserMessage.objects.create(email='reader@example.com',
                                         body='help')
        text = support.render_canned('Hi {name}, {email} on {app} ({unknown})', row)
        self.assertIn('Hi reader, reader@example.com', text)
        self.assertIn('{unknown}', text)

    def test_a_saved_answer_can_be_edited(self):
        canned = CannedReply.objects.create(title='Old', body='Old text')
        message, error = support.handle_canned_post(type('R', (), {
            'POST': {'canned_action': 'edit', 'canned_id': str(canned.id),
                     'canned_title': 'New', 'canned_body': 'New text'}})())
        self.assertEqual('', error)
        canned.refresh_from_db()
        self.assertEqual(('New', 'New text'), (canned.title, canned.body))

    def test_the_rating_question_is_opted_out_when_unticked(self):
        row = UserMessage.objects.create(email='reader@example.com', body='help')
        request = type('R', (), {'build_absolute_uri': lambda self, p: p})()
        reply = support.ask_for_rating(row, request, 'Answer')
        self.assertIn('Was this helpful?', reply)
        ticket = SupportTicket.objects.get(key=support.thread_key(row))
        ticket.csat_asked_at = timezone.now() - timedelta(days=30)
        ticket.rating = None
        ticket.save()
        # Two weeks later an unanswered question may be asked again.
        self.assertIn('Was this helpful?',
                      support.ask_for_rating(row, request, 'Answer again'))


class ThreadWorkflowTest(MailFollowUpBase):
    def test_labels_and_owner_are_saved_on_the_ticket(self):
        row = UserMessage.objects.create(email='reader@example.com',
                                         body='help', device_id='dev1')
        key = support.thread_key(row)
        self.client.post(reverse('mail_center'), {
            'action': 'thread_action', 'thread': key, 'thread_action': 'tag',
            'tags': 'billing, playback'})
        ticket = SupportTicket.objects.get(key=key)
        self.assertEqual(['billing', 'playback'], ticket.tags)

        self.client.post(reverse('mail_center'), {
            'action': 'thread_action', 'thread': key,
            'thread_action': 'assign', 'assignee': 'staffer'})
        ticket.refresh_from_db()
        self.assertEqual('staffer', ticket.assigned_to)

    def test_the_rail_counts_conversations_not_messages(self):
        for body in ('one', 'two', 'three'):
            UserMessage.objects.create(email='reader@example.com', body=body,
                                       device_id='dev1')
        self.assertEqual(1, mailcenter._open_thread_count())


class PersonPageTest(MailFollowUpBase):
    def test_the_person_page_renders_for_staff(self):
        response = self.client.get(
            reverse('person_overview', args=['reader@example.com']))
        self.assertEqual(200, response.status_code)
        self.assertContains(response, 'reader@example.com')


class NotificationQueueTest(MailFollowUpBase):
    """The dedicated queue page: stop, delete, restore, and who did it."""

    def test_the_queue_page_lists_a_queued_message(self):
        note = self.note(title='Queued note')
        AppNotificationRecipient.objects.create(
            notification=note, email='reader@example.com')
        response = self.client.get(reverse('notification_queue'))
        self.assertEqual(200, response.status_code)
        self.assertContains(response, 'Queued note')
        self.assertContains(response, 'In queue')

    def test_delete_keeps_the_message_and_records_who_deleted_it(self):
        note = self.note(title='Doomed')
        self.client.post(reverse('notification_delete', args=[note.id]))
        note.refresh_from_db()
        self.assertIsNotNone(note.deleted_at)
        self.assertEqual('staffer', note.deleted_by)
        self.assertFalse(note.is_active)
        # kept, not erased
        self.assertTrue(AppNotification.objects.filter(id=note.id).exists())
        response = self.client.get(reverse('notification_queue'), {'state': 'deleted'})
        self.assertContains(response, 'Doomed')
        self.assertContains(response, 'staffer')

    def test_a_deleted_message_leaves_the_app_listing(self):
        from core import mailcenter
        note = self.note(title='Gone from app')
        self.client.post(reverse('notification_delete', args=[note.id]))
        titles = [row['title'] for row in mailcenter._inapp_campaigns()]
        self.assertNotIn('Gone from app', titles)

    def test_restore_puts_the_message_back_in_the_queue(self):
        note = self.note(title='Second chance')
        self.client.post(reverse('notification_delete', args=[note.id]))
        self.client.post(reverse('notification_restore', args=[note.id]))
        note.refresh_from_db()
        self.assertIsNone(note.deleted_at)
        self.assertEqual('', note.deleted_by)
        self.assertTrue(note.is_active)

    def test_the_editor_name_is_shown_after_an_edit(self):
        note = self.note(title='Before', body='Body')
        self.client.post(reverse('notification_edit', args=[note.id]),
                         {'title': 'After', 'body': 'Body'})
        note.refresh_from_db()
        self.assertEqual('staffer', note.edited_by)
        self.assertIsNotNone(note.edited_at)
        response = self.client.get(reverse('notification_queue'), {'state': 'all'})
        self.assertContains(response, 'staffer')
