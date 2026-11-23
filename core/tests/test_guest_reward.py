"""A guest can earn extra previews by watching a rewarded ad.

The app shows a rewarded AdMob unit once the free allowance is used up and calls
/api/guest/reward/ when the viewer earned the reward. The grant is reported by
the app, so it is capped per device per day; these tests cover the grant, the
play it buys, the cap and the daily rollover.
"""
import base64
import json
from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from core.guest_access import MAX_REWARDS_PER_DAY
from core.models import AndroidApp, GuestPlayQuota, SyncedUser


class GuestRewardBase(TestCase):
    def setUp(self):
        self.app = AndroidApp.objects.create(
            name='CineStream', slug='cinestream', access_username='u',
            access_password='p',
            json_payload={'login_required': 0, 'no_login_play': 1})
        self.auth = 'Basic ' + base64.b64encode(b'u:p').decode()

    def reward(self, device='device-1', email=''):
        return self.client.post(
            reverse('api_guest_reward'),
            data=json.dumps({'deviceId': device, 'email': email}),
            content_type='application/json',
            HTTP_AUTHORIZATION=self.auth)

    def play(self, device='device-1'):
        return self.client.post(
            reverse('api_guest_play'),
            data=json.dumps({'deviceId': device, 'titleId': '1'}),
            content_type='application/json',
            HTTP_AUTHORIZATION=self.auth)

    def quota(self, device='device-1'):
        return self.client.get(
            reverse('api_guest_quota'), {'deviceId': device},
            HTTP_AUTHORIZATION=self.auth).json()


class GuestRewardTest(GuestRewardBase):
    def test_a_reward_buys_the_next_play(self):
        self.assertEqual(200, self.play().status_code)
        blocked = self.play()
        self.assertEqual(403, blocked.status_code)
        self.assertEqual('limit_reached', blocked.json()['status'])

        granted = self.reward().json()

        self.assertEqual('ok', granted['status'])
        self.assertEqual(1, granted['remaining'])
        self.assertEqual(1, granted['rewards_today'])
        # The play the reward paid for is accepted.
        self.assertEqual(200, self.play().status_code)
        self.assertEqual(0, self.quota()['remaining'])

    def test_the_reward_is_kept_apart_from_the_admin_allowance(self):
        self.assertEqual(200, self.play().status_code)
        self.reward()
        self.reward()

        quota = GuestPlayQuota.objects.get(device_id='device-1')

        self.assertEqual(1, quota.limit)
        self.assertEqual(2, quota.bonus_plays)
        self.assertEqual(3, quota.allowance)
        self.assertEqual(2, quota.remaining)

    def test_the_admin_allowance_can_change_without_losing_a_reward(self):
        self.reward()

        self.app.json_payload['no_login_play'] = 4
        self.app.save()
        served = self.quota()

        quota = GuestPlayQuota.objects.get(device_id='device-1')
        self.assertEqual(4, quota.limit)
        self.assertEqual(1, quota.bonus_plays)
        self.assertEqual(5, served['limit'])

    def test_the_daily_cap_stops_the_rewards(self):
        for _ in range(MAX_REWARDS_PER_DAY):
            self.assertEqual('ok', self.reward().json()['status'])

        refused = self.reward()

        self.assertEqual(429, refused.status_code)
        self.assertEqual('reward_limit', refused.json()['status'])
        self.assertEqual(MAX_REWARDS_PER_DAY,
                         GuestPlayQuota.objects.get(device_id='device-1').bonus_plays)

    def test_a_new_day_hands_out_rewards_again(self):
        for _ in range(MAX_REWARDS_PER_DAY):
            self.reward()
        quota = GuestPlayQuota.objects.get(device_id='device-1')
        quota.reward_date = timezone.localdate() - timedelta(days=1)
        quota.save(update_fields=['reward_date'])

        self.assertEqual('ok', self.reward().json()['status'])
        quota.refresh_from_db()
        self.assertEqual(1, quota.rewards_today)
        self.assertEqual(MAX_REWARDS_PER_DAY + 1, quota.bonus_plays)

    def test_a_verified_account_is_unlimited_and_earns_nothing(self):
        SyncedUser.objects.create(email='member@example.com', is_email_verified=True)

        payload = self.reward(email='member@example.com').json()

        self.assertTrue(payload['unlimited'])
        self.assertIsNone(payload['remaining'])
        self.assertFalse(GuestPlayQuota.objects.filter(device_id='device-1').exists())

    def test_a_guest_cannot_reward_an_unnamed_device(self):
        response = self.client.post(
            reverse('api_guest_reward'), data=json.dumps({}),
            content_type='application/json', HTTP_AUTHORIZATION=self.auth)

        self.assertEqual(400, response.status_code)

    def test_a_get_is_refused(self):
        response = self.client.get(reverse('api_guest_reward'),
                                   HTTP_AUTHORIZATION=self.auth)

        self.assertEqual(405, response.status_code)
