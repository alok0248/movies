"""The Play vs GitHub split on the Synced Users page.

Two things have to hold: an account is counted in the channel it signed in
through even when only its app says so (rows saved before the column existed),
and the page can be cut by channel without losing the totals.
"""

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from core.models import AndroidApp, SyncedUser


class ChannelSplitTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_user(
            username='channel-admin', email='channel-admin@example.com',
            password='x', is_staff=True, is_superuser=True)
        self.client.force_login(self.admin)

        self.play_app = AndroidApp.objects.create(
            name='CineStream Play', slug='cinestream-play',
            access_username='play-user', access_password='play-pass',
            distribution_channel='play')
        self.github_app = AndroidApp.objects.create(
            name='CineStream GitHub', slug='cinestream-github',
            access_username='github-user', access_password='github-pass',
            distribution_channel='github')

        # Tagged at sign-in...
        self.tagged_play = SyncedUser.objects.create(
            email='tagged-play@example.com', is_email_verified=True,
            source_app=self.play_app, channel='play')
        # ...and a row from before the column existed, whose app answers.
        self.legacy_github = SyncedUser.objects.create(
            email='legacy-github@example.com', is_email_verified=True,
            source_app=self.github_app)
        self.unset = SyncedUser.objects.create(
            email='nobody@example.com', is_email_verified=True)

    def test_counts_and_filter(self):
        response = self.client.get(reverse('synced_users_list'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['channel'], 'all')
        self.assertEqual(response.context['channel_counts'], {
            'all': 3, 'play': 1, 'github': 1, 'other': 0, 'unset': 1})

        response = self.client.get(reverse('synced_users_list'), {'channel': 'github'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([u.email for u in response.context['users']],
                         ['legacy-github@example.com'])
        # Totals stay global so the KPI cards do not change with the filter.
        self.assertEqual(response.context['total'], 3)

    def test_labels(self):
        self.assertEqual(self.tagged_play.channel_slug, 'play')
        self.assertEqual(self.tagged_play.channel_label, 'Google Play')
        self.assertEqual(self.legacy_github.channel_slug, 'github')
        self.assertEqual(self.legacy_github.channel_label, 'GitHub / sideload')
        self.assertEqual(self.unset.channel_slug, 'unset')
        self.assertEqual(self.unset.channel_label, 'Not set')

    def test_app_form_saves_channel(self):
        response = self.client.post(reverse('android_app_edit', args=[self.play_app.id]), {
            'name': self.play_app.name,
            'slug': self.play_app.slug,
            'allowed_endpoint': self.play_app.allowed_endpoint,
            'allowed_build_id': self.play_app.allowed_build_id,
            'access_username': self.play_app.access_username,
            'access_password': self.play_app.access_password,
            'data_retention_days': self.play_app.data_retention_days,
            'log_retention_days': self.play_app.log_retention_days,
            'distribution_channel': 'other',
            'json_payload_input': '{}',
        })
        self.assertEqual(response.status_code, 302)
        self.play_app.refresh_from_db()
        self.assertEqual(self.play_app.distribution_channel, 'other')
