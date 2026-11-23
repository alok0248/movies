"""Every AdMob format is managed from the Ads page and published to the app.

Banner and native units are drawn inside a page; interstitial, app open, rewarded
and rewarded interstitial units open full screen at the break that format belongs
to. The format therefore has to travel with the unit, and the Ads page has to show
how many units of each format are switched on.
"""
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from core import views
from core.forms import AdUnitForm
from core.models import AdUnit

BANNER_ID = 'ca-app-pub-3676720856033816/3976174493'


def unit_data(**overrides):
    data = {
        'name': 'testing',
        'ad_unit_id': BANNER_ID,
        'format': 'banner',
        'placement': 'home',
        'refresh_seconds': 60,
        'is_active': 'on',
        'order': 0,
    }
    data.update(overrides)
    return data


class AdUnitTestBase(TestCase):
    """Start from an empty unit list.

    The seed migration ships one banner unit with every installation, so each
    test clears the table first and adds exactly the units it is about.
    """

    def setUp(self):
        AdUnit.objects.all().delete()


class AdUnitFormatTest(AdUnitTestBase):
    def test_a_saved_unit_is_a_banner_unless_it_says_otherwise(self):
        unit = AdUnit.objects.create(name='testing', ad_unit_id=BANNER_ID)

        self.assertEqual('banner', unit.format)
        self.assertTrue(unit.is_inline)

    def test_every_admob_format_can_be_saved(self):
        for index, (key, label) in enumerate(AdUnit.FORMAT_CHOICES):
            form = AdUnitForm(data=unit_data(
                name=label, ad_unit_id='ca-app-pub-3676720856033816/39761745%02d' % index,
                format=key))
            self.assertTrue(form.is_valid(), '%s: %s' % (key, form.errors))
            self.assertEqual(key, form.save().format)

    def test_the_full_screen_formats_are_not_drawn_inline(self):
        screen_formats = ('interstitial', 'app_open', 'rewarded', 'rewarded_interstitial')
        for index, key in enumerate(screen_formats):
            unit = AdUnit.objects.create(
                name=key,
                ad_unit_id='ca-app-pub-3676720856033816/39761744%02d' % index,
                format=key)
            self.assertFalse(unit.is_inline, '%s should take the whole screen' % key)

    def test_the_native_and_banner_formats_are_drawn_inline(self):
        for key in ('banner', 'native'):
            self.assertIn(key, AdUnit.INLINE_FORMATS)

    def test_a_format_the_app_cannot_serve_is_refused(self):
        form = AdUnitForm(data=unit_data(format='popunder'))

        self.assertFalse(form.is_valid())
        self.assertIn('format', form.errors)

    def test_each_format_carries_a_hint_for_the_page(self):
        for key, label in AdUnit.FORMAT_CHOICES:
            self.assertTrue(AdUnit.FORMAT_HELP.get(key), '%s has no hint' % label)


class AdUnitPayloadTest(AdUnitTestBase):
    def setUp(self):
        super().setUp()
        self.banner = AdUnit.objects.create(
            name='home banner', ad_unit_id=BANNER_ID, format='banner',
            placement='home', refresh_seconds=60, order=1)
        self.rewarded = AdUnit.objects.create(
            name='free preview reward', ad_unit_id='ca-app-pub-3676720856033816/3976174501',
            format='rewarded', refresh_seconds=0, order=2)
        self.off = AdUnit.objects.create(
            name='retired interstitial', ad_unit_id='ca-app-pub-3676720856033816/3976174502',
            format='interstitial', is_active=False, order=3)

    def test_the_format_travels_with_every_unit(self):
        published = views._ad_unit_payload()

        self.assertEqual(
            [('banner', 'home', 60), ('rewarded', 'home', 0)],
            [(row['format'], row['placement'], row['refresh']) for row in published])

    def test_a_switched_off_unit_is_not_published(self):
        ids = [row['ad_unit_id'] for row in views._ad_unit_payload()]

        self.assertNotIn(self.off.ad_unit_id, ids)

    def test_units_are_published_in_the_order_the_page_shows(self):
        AdUnit.objects.create(
            name='detail native', ad_unit_id='ca-app-pub-3676720856033816/3976174503',
            format='native', placement='detail', order=0)

        self.assertEqual(
            ['detail native', 'home banner', 'free preview reward'],
            [row['name'] for row in views._ad_unit_payload()])


class AdUnitPageTest(AdUnitTestBase):
    def setUp(self):
        super().setUp()
        self.staff = User.objects.create_user('boss', 'boss@example.com', 'pw',
                                              is_staff=True)
        self.client.force_login(self.staff)

    def page(self):
        response = self.client.get(reverse('ad_list'))
        self.assertEqual(200, response.status_code)
        return response.content.decode()

    def test_the_format_picker_offers_every_admob_format(self):
        html = self.page()

        self.assertIn('AdMob format', html)
        for key, label in AdUnit.FORMAT_CHOICES:
            self.assertIn(label, html)

    def test_the_page_counts_what_is_switched_on_per_format(self):
        AdUnit.objects.create(name='one', ad_unit_id=BANNER_ID, format='banner')
        AdUnit.objects.create(name='two', ad_unit_id='ca-app-pub-3676720856033816/3976174511',
                              format='banner', is_active=False)
        AdUnit.objects.create(name='three', ad_unit_id='ca-app-pub-3676720856033816/3976174512',
                              format='interstitial')

        html = self.page()

        self.assertIn('Banner: 1 on of 2', html)
        self.assertIn('Interstitial: 1 on', html)
        # A format with no units of its own is not advertised as available.
        self.assertNotIn('App open:', html)

    def test_the_table_names_the_format_of_each_unit(self):
        AdUnit.objects.create(name='open ad', ad_unit_id=BANNER_ID, format='app_open')

        html = self.page()

        self.assertIn('<th>Format</th>', html)
        self.assertIn('App open', html)
        # A full-screen unit does not claim a page placement.
        self.assertIn('Full screen', html)
