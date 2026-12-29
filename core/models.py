from django.db import IntegrityError, models, router, transaction
from django.contrib.auth.models import User
from django.core.cache import cache
from django.utils.text import slugify
from django.utils import timezone
import json
import secrets


def _epoch_ms_to_dt(value):
    """Convert an epoch-ms value (or seconds) to an aware datetime, or None."""
    if value in (None, ''):
        return None
    try:
        ms = float(value)
    except (TypeError, ValueError):
        return None
    # Values below ~1e11 are seconds, not milliseconds.
    if ms < 1e11:
        ms *= 1000.0
    try:
        return timezone.datetime.fromtimestamp(ms / 1000.0, tz=timezone.UTC)
    except (ValueError, OverflowError, OSError):
        return None


# --- deletion tombstones -------------------------------------------------
# A tombstone remembers that an item was deleted so no later sync — from this
# device, another device, or the web models — can resurrect it. Entries are
# {id: deletedAtEpochMs}; one unexpired tombstone beats any copy of the item
# that arrives in a sync payload or exists in a web model.
_TOMBSTONE_TTL_MS = 24 * 60 * 60 * 1000   # deletions stick for 24 h
_TOMBSTONE_MAX_ENTRIES = 500              # per collection, oldest pruned first


def _cloud_item_id(item):
    """Media id of a cloud-data item (dict or scalar), or None."""
    if isinstance(item, dict):
        return item.get('mediaId') or item.get('id') or item.get('tmdbId')
    return item


def _tid(value):
    """Tombstone-key form of an id: trimmed string, '' for empty."""
    if value in (None, ''):
        return ''
    return str(value).strip()


def _key_media_id(key):
    """Media id from a playback-progress key (movie_550, tv_123_2_3)."""
    parts = str(key).split('_')
    if len(parts) >= 2:
        return parts[1]
    return ''


def _now_ms():
    return int(timezone.now().timestamp() * 1000)


def _tombstone_active(field, key):
    """True when key is an unexpired tombstone in a {id: ms} map."""
    ts = (field or {}).get(key)
    if ts is None:
        return False
    try:
        return (_now_ms() - int(ts)) <= _TOMBSTONE_TTL_MS
    except (TypeError, ValueError):
        return False


def _active_keys(field):
    """Unexpired keys of a {id: ms} tombstone map."""
    return [k for k in (field or {}) if _tombstone_active(field, k)]


def _tid_back(key):
    """App-facing form of a tombstone key: numeric strings become ints."""
    return int(key) if str(key).isdigit() else key


def _tombstone_add(field, keys):
    """Record keys in a {id: ms} map, dropping expired and over-cap entries."""
    now = _now_ms()
    out = {}
    for k, ts in (field or {}).items():
        try:
            if now - int(ts) <= _TOMBSTONE_TTL_MS:
                out[k] = ts
        except (TypeError, ValueError):
            continue
    for k in keys:
        k = _tid(k)
        if k and k not in out:
            out[k] = now
    if len(out) > _TOMBSTONE_MAX_ENTRIES:
        out = dict(sorted(out.items(), key=lambda kv: kv[1])[-_TOMBSTONE_MAX_ENTRIES:])
    return out


def _playlist_item_tombstoned(playlist_id, item, tombstones):
    """True when a playlist item's key matches an active tombstone entry.

    The app has sent item keys in more than one spelling, so accept the
    canonical 'pid:iid' plus the other separators it may use. ``tombstones``
    may be a {id: ms} map or an already-filtered set of keys.
    """
    iid = _tid(_cloud_item_id(item))
    if not iid or not tombstones:
        return False
    pid = _tid(playlist_id)
    active = set(_active_keys(tombstones)) if isinstance(tombstones, dict) else {_tid(t) for t in tombstones}
    return any(c in active for c in ('%s:%s' % (pid, iid),
                                     '%s|%s' % (pid, iid),
                                     '%s_%s' % (pid, iid)))


def _backfill_from_tmdb(rows):
    """Fetch missing title+poster from TMDB for a batch of PlayHistory rows.

    Uses the project's TMDBClient (which reads API keys from the TMDBApiKey
    model) so it works on any server without credentials.json. Rows whose
    (media_type, tmdb_id) recently returned 404 are skipped so invalid app
    ids are not retried over and over.
    """
    rows = list(rows or [])
    if not rows:
        return
    missed = tmdb_backfill_missed_keys((h.media_type, h.tmdb_id) for h in rows)
    try:
        from core.tmdb_client import TMDBClient
        client = TMDBClient()
    except Exception:
        return
    for h in rows:
        try:
            key = (str(h.media_type or 'movie'), int(h.tmdb_id))
            if key in missed or h.tmdb_id <= 0:
                continue
            path = '/movie' if h.media_type == 'movie' else '/tv'
            data = client._make_request(f'{path}/{h.tmdb_id}')
            if getattr(client, 'last_status_code', None) == 404:
                record_tmdb_backfill_miss(h.media_type, h.tmdb_id, '404')
                continue
            if not data:
                continue
            fields = []
            if not h.title:
                h.title = data.get('title') or data.get('name') or ''
                if h.title:
                    fields.append('title')
            if not h.poster_path:
                h.poster_path = normalize_poster_path(data.get('poster_path') or '')
                if h.poster_path:
                    fields.append('poster_path')
            if not h.episode_title and h.season_number is not None:
                h.episode_title = data.get('episode_title') or ''
                if h.episode_title:
                    fields.append('episode_title')
            if fields:
                h.save(update_fields=fields)
        except Exception:
            continue


# poster_path columns are varchar(255); emitting anything longer makes MySQL
# abort the whole sync with "Data too long for column 'poster_path'".
POSTER_PATH_MAX_LEN = 255


def normalize_poster_path(value):
    """Normalize a poster reference to a clean TMDB-relative path.

    Accepts relative paths ('/abc.jpg'), bare paths ('abc.jpg'), full URLs
    ('https://image.tmdb.org/t/p/w500/abc.jpg') and clients that wrap the URL
    in a JSON blob ('{"url": "https://.../abc.jpg"}'), and always returns the
    relative '/abc.jpg' form (or '' when empty/unusable) so stored values stay
    consistent regardless of which client sent them. Returns '' rather than an
    over-long value, so a malformed client can never overflow the column.
    """
    if not value:
        return ''
    v = str(value).strip()
    if not v:
        return ''
    # Some clients serialize the poster as a JSON object/array rather than a
    # plain string — unwrap it instead of storing the raw JSON blob.
    if v[0] in '{[':
        try:
            parsed = json.loads(v)
        except (ValueError, TypeError):
            return ''
        if isinstance(parsed, dict):
            v = (parsed.get('url') or parsed.get('posterUrl')
                 or parsed.get('posterPath') or parsed.get('path') or '')
        elif isinstance(parsed, list) and parsed and isinstance(parsed[0], str):
            v = parsed[0]
        else:
            v = ''
        v = str(v).strip()
        if not v:
            return ''
    # Inline/embedded images (data URIs) are not usable image paths.
    if v[:5].lower() == 'data:':
        return ''
    if '://' in v:
        # Strip any image-host prefix and size segment:
        # https://image.tmdb.org/t/p/w500/abc.jpg -> /abc.jpg
        path = v.split('://', 1)[1]
        path = path.split('/', 1)[1] if '/' in path else ''
        segs = [s for s in path.split('/') if s]
        # image hosts use /t/p/{size}/... — drop the leading t/p/{size}
        if len(segs) >= 3 and segs[0] == 't' and segs[1] == 'p':
            segs = segs[3:]
        v = '/' + '/'.join(segs)
    if not v.startswith('/'):
        v = '/' + v
    # Final guard: never exceed the database column length.
    if len(v) > POSTER_PATH_MAX_LEN:
        return ''
    return v


def cap_poster_path(value, max_len=POSTER_PATH_MAX_LEN):
    """Cut a poster value to the column length so a write cannot overflow.

    None stays None (the columns are nullable); everything else becomes a
    stripped string of at most max_len characters.
    """
    if value is None:
        return None
    return str(value).strip()[:max_len]


def clean_poster_path(value):
    """Poster value safe for a varchar(255) column.

    TMDB references become clean relative paths. Posters hosted elsewhere keep
    their full URL (capped to the column length) so the image still loads.
    """
    v = cap_poster_path(value)
    if not v:
        return ''
    if '://' in v and 'image.tmdb.org' not in v:
        return v
    return normalize_poster_path(v)


class ContentRow(models.Model):
    ROW_TYPE_CHOICES = [
        ('popular', 'Popular'),
        ('top_rated', 'Top Rated'),
        ('upcoming', 'Upcoming (Movies)'),
        ('now_playing', 'Now Playing (Movies)'),
        ('on_the_air', 'On The Air (TV)'),
        ('airing_today', 'Airing Today (TV)'),
        ('genre', 'By Genre'),
        ('custom', 'Custom Filter'),
    ]

    title = models.CharField(max_length=100)
    media_type = models.CharField(max_length=10, choices=[('movie', 'Movies'), ('tv', 'TV Shows')])
    row_type = models.CharField(max_length=20, choices=ROW_TYPE_CHOICES, default='popular')
    genre_tmdb_id = models.IntegerField(blank=True, null=True)
    region = models.CharField(max_length=10, blank=True, null=True, help_text="TMDB region (e.g., US, GB, IN, FR)")
    language = models.CharField(max_length=20, blank=True, null=True, help_text="TMDB language (e.g., en-US, es-ES, fr-FR)")
    sort_by = models.CharField(max_length=50, default='popularity.desc', blank=True, help_text="TMDB sort parameter, e.g., popularity.desc, vote_average.desc")
    filter_params = models.TextField(blank=True, help_text="Additional TMDB filter params in JSON format, e.g., {\"vote_average.gte\": 7}")
    items_per_page = models.IntegerField(default=20, help_text="Number of items to load per page for this row")
    is_active = models.BooleanField(default=True)
    auto_scroll = models.BooleanField(default=False, help_text="Enable auto-scrolling for this row on the homepage")
    order = models.IntegerField(default=0)

    class Meta:
        ordering = ['order']

    def __str__(self):
        return f"{self.title} ({self.get_media_type_display()})"


class SiteSettings(models.Model):

    _SETTINGS_CACHE_KEY = 'sitesettings_row_v1'
    # The sign-in gate is re-read on every request, so it keeps its own very
    # short cache: long enough to stay off the database, short enough that
    # flipping the switch in one worker is not ignored by the others.
    _LOGIN_GATE_CACHE_KEY = 'sitesettings_login_gate_v1'
    _DOWNLOAD_ACCESS_CACHE_KEY = 'sitesettings_download_access_v1'

    DATA_SOURCE_CHOICES = [
        ('tmdb', 'TMDB API'),
        ('tmdb_db', 'TMDB Database (Extracted)'),
        ('local', 'Local Database'),
        ('xtream', 'Xtream'),
    ]
    ITEMS_PER_ROW_CHOICES = [
        (1, '1'),
        (2, '2'),
        (3, '3'),
        (4, '4'),
        (6, '6'),
    ]
    CARD_SIZE_CHOICES = [
        ('small', 'Small'),
        ('medium', 'Medium'),
        ('large', 'Large'),
    ]
    TEXT_SIZE_CHOICES = [
        ('small', 'Small'),
        ('medium', 'Medium'),
        ('large', 'Large'),
        ('xl', 'Extra Large'),
    ]
    THEME_STYLE_CHOICES = [
        ('cinevault', 'CineVault (Cinematic Dark)'),
        ('netflix', 'Netflix (Dark Red)'),
        ('amazon', 'Amazon Prime (Dark Blue)'),
        ('hbo', 'HBO Max (Dark Purple)'),
        ('disney', 'Disney+ (Dark Blue/Teal)'),
        ('spotify', 'Spotify (Dark Green)'),
    ]
    FONT_FAMILY_CHOICES = [
        ('system-ui', 'System UI'),
        ('Arial, sans-serif', 'Arial'),
        ('Helvetica, sans-serif', 'Helvetica'),
        ('\"Segoe UI\", sans-serif', 'Segoe UI'),
        ('Georgia, serif', 'Georgia'),
        ('\"Times New Roman\", serif', 'Times New Roman'),
        ('\"Courier New\", monospace', 'Courier New'),
    ]
    data_source = models.CharField(max_length=10, choices=DATA_SOURCE_CHOICES, default='tmdb')
    items_per_row = models.IntegerField(choices=ITEMS_PER_ROW_CHOICES, default=3)
    card_size = models.CharField(max_length=10, choices=CARD_SIZE_CHOICES, default='medium')
    title_size = models.CharField(max_length=10, choices=TEXT_SIZE_CHOICES, default='medium')
    text_size = models.CharField(max_length=10, choices=TEXT_SIZE_CHOICES, default='medium')
    theme_style = models.CharField(max_length=20, choices=THEME_STYLE_CHOICES, default='cinevault')
    font_family = models.CharField(max_length=50, choices=FONT_FAMILY_CHOICES, default='system-ui')
    brand_name = models.CharField(max_length=50, default='newmovies')
    brand_tagline = models.CharField(max_length=200, default='Unlimited movies, TV shows, and more')
    brand_color = models.CharField(max_length=20, default='#00c896')
    footer_enabled = models.BooleanField(default=True)
    footer_title = models.CharField(max_length=100, default='NETFLIX')
    footer_description = models.CharField(max_length=255, default='Stream movies, TV shows, calendar updates, and watchlist content in one place.')
    footer_bottom_text = models.CharField(max_length=255, default='Powered by TMDB data sources and your local media setup.')
    footer_links_title = models.CharField(max_length=100, default='')
    footer_links = models.TextField(blank=True, default='Movies\nTV-Series\nFAQ\'s\nDMCA')
    footer_genres_title = models.CharField(max_length=100, default='Genres')
    footer_genres = models.TextField(blank=True, default='Action\nAnimation\nComedy\nDrama\nHorror')
    footer_countries_title = models.CharField(max_length=100, default='Country')
    footer_countries = models.TextField(blank=True, default='Australia\nCanada\nNetherlands\nUnited Kingdom\nUnited States')
    footer_subscribe_title = models.CharField(max_length=100, default='Subscribe')
    footer_subscribe_text = models.CharField(max_length=255, default='')
    footer_subscribe_placeholder = models.CharField(max_length=100, default='Put your email')
    footer_subscribe_button_text = models.CharField(max_length=50, default='Subscribe')
    footer_logo_text = models.CharField(max_length=100, default='')
    footer_logo_tagline = models.CharField(max_length=255, default='')
    footer_copyright_text = models.CharField(max_length=255, default='')
    footer_disclaimer_text = models.CharField(max_length=255, default='')
    email_host = models.CharField(max_length=100, blank=True, null=True, default='smtp.gmail.com', help_text="Email host (e.g., smtp.gmail.com)")
    email_port = models.IntegerField(blank=True, null=True, default=587, help_text="Email port (e.g., 587 for TLS)")
    email_host_user = models.EmailField(blank=True, null=True, help_text="Email address (e.g., your@gmail.com)")
    email_host_password = models.CharField(max_length=200, blank=True, null=True, help_text="Email app password (not regular Gmail password)")
    email_use_tls = models.BooleanField(default=True, help_text="Use TLS for email")
    watch_region = models.CharField(max_length=10, blank=True, null=True, default='US', help_text="TMDB watch region (e.g., US, GB, IN, FR)")
    curated_top_movie_ids = models.TextField(blank=True, null=True, help_text="Comma-separated TMDB IDs of top movies (e.g., 123,456,789)")
    curated_top_series_ids = models.TextField(blank=True, null=True, help_text="Comma-separated TMDB IDs of top series (e.g., 123,456,789)")
    URL_FORMAT_CHOICES = [
        ('slug', 'Title (Slug)'),
        ('id', 'TMDB ID'),
    ]
    url_format = models.CharField(max_length=10, choices=URL_FORMAT_CHOICES, default='slug', help_text="URL format for movie/series detail pages")

    # TMDB Database Connection Settings
    tmdb_db_host = models.CharField(max_length=255, blank=True, null=True, default='localhost', help_text="TMDB Database Host")
    tmdb_db_port = models.IntegerField(blank=True, null=True, default=5432, help_text="TMDB Database Port")
    tmdb_db_name = models.CharField(max_length=255, blank=True, null=True, default='tmdb', help_text="TMDB Database Name")
    tmdb_db_user = models.CharField(max_length=255, blank=True, null=True, default='tmdb', help_text="TMDB Database User")
    tmdb_db_password = models.CharField(max_length=255, blank=True, null=True, default='tmdb123!', help_text="TMDB Database Password")
    tmdb_db_enabled = models.BooleanField(default=True, help_text="Enable TMDB Database access")
    tmdb_db_enable_api_fallback = models.BooleanField(default=True, help_text="Allow TMDB API access and fallback when TMDB DB is selected")
    
    # Live TV Option
    hide_live_tv = models.BooleanField(default=True, help_text="Hide Live TV from navigation")
    
    # Bot Tracking
    bot_ips = models.TextField(blank=True, null=True, help_text="Comma-separated list of IP addresses for our bot (e.g., 192.168.1.1,10.0.0.1)")

    # Google AdSense
    adsense_verification_meta = models.CharField(max_length=200, blank=True, null=True, help_text="Google AdSense verification meta tag content (e.g., abcdef123456)")
    adsense_client_id = models.CharField(max_length=100, blank=True, null=True, help_text="Google AdSense client ID (e.g., ca-pub-1234567890123456)")
    google_analytics_id = models.CharField(max_length=50, blank=True, null=True, help_text="Google Analytics 4 measurement ID (e.g., G-XXXXXXXXXX). Leave blank to disable analytics.")
    bot_user_agents = models.TextField(blank=True, null=True, help_text="Comma-separated list of user-agent strings for our bot")

    # Google Sign-In (OAuth) for the website
    google_login_enabled = models.BooleanField(
        default=True,
        help_text=("Show the \"Continue with Google\" button in the site's sign-in and "
                   "sign-up popup, and accept Google sign-in requests. Turn this off to "
                   "accept password logins only."))
    google_login_client_id = models.CharField(
        max_length=200, blank=True, null=True,
        help_text=("Google OAuth Web client ID used by the browser (e.g., "
                   "1234567890-abc123.apps.googleusercontent.com). Leave blank to use the "
                   "server default from settings.py / the GOOGLE_OAUTH_CLIENT_ID env var."))
    google_login_allowed_domains = models.TextField(
        blank=True, null=True,
        help_text=("Optional. Space or comma separated email domains allowed to sign in with "
                   "Google (e.g., yourschool.edu, mycompany.com). Leave blank to allow every "
                   "Google account."))

    # Auto-click ad cadence (count-based)
    auto_click_every_clicks = models.IntegerField(
        default=10,
        help_text="Number of user clicks (counted) between ad auto-open triggers. After this many clicks, the NEXT click triggers the ad tab to open. Set 1 to trigger on every eligible click."
    )

    # Deferred ad loading (click-threshold + consent)
    default_clicks_required = models.IntegerField(
        default=0,
        help_text="Default click threshold required before ANY ad content loads on a page. Used as the effective Clicks Required for ads whose clicks_required is 0 (or not set). Set 0 to rely solely on per-Ad clicks_required."
    )
    require_ad_consent = models.BooleanField(
        default=False,
        help_text="If checked, ad content will NEVER load until the user explicitly gives consent (GDPR/CCPA). A consent banner is shown until the user accepts or declines."
    )
    ad_consent_message = models.TextField(
        default="We use third-party ads to keep this service free. By clicking \"Accept\", you agree to ad loading and cookies as described in our Privacy Policy.",
        help_text="GDPR/CCPA consent banner copy shown to users when require_ad_consent is enabled."
    )
    max_ad_load_retries = models.IntegerField(
        default=3,
        help_text="Maximum number of automatic retries for failed ad network script/asset loads before the slot is marked failed."
    )

    # Adsterra direct-link ads
    enable_autoclick_ads = models.BooleanField(
        default=True,
        help_text="Master switch for click-count auto-click ads: when unchecked, no ad is opened from page clicks, whatever auto_click_every_clicks is set to."
    )

    # ---- Platform ad switches (admin -> App settings -> Ads) ----
    # The Android app and this website are monetised separately: the app can be
    # switched off while the site keeps its sponsor blocks, and each side decides
    # on which screens advertising may appear. Both default to on, so an install
    # from before these settings existed keeps behaving as it always did.
    ads_mobile_enabled = models.BooleanField(
        default=True,
        help_text="Master switch for advertising inside the Android app. Delivered to the app with its ad config."
    )
    ads_website_enabled = models.BooleanField(
        default=True,
        help_text="Master switch for advertising on this website (sponsor block and direct-link units)."
    )
    ads_mobile_show_home = models.BooleanField(
        default=True,
        help_text="App: show banners on the home screen and the other browsing rows."
    )
    ads_mobile_show_detail = models.BooleanField(
        default=True,
        help_text="App: show banners on movie and series detail pages."
    )
    ads_website_show_home = models.BooleanField(
        default=True,
        help_text="Website: show ad units on the home page. Other pages (search, lists, account) follow the master switch."
    )
    ads_website_show_detail = models.BooleanField(
        default=True,
        help_text="Website: show ad units on movie, series, collection and person detail pages."
    )

    IDM_VISIBILITY_CHOICES = [
        ('hide', 'Hide IDM (Disabled)'),
        ('logged_in', 'Logged-In Users Only'),
        ('admin_only', 'Admin / Staff Users Only'),
        ('all_users', 'All Users (Include Guests)'),
    ]
    idm_visibility = models.CharField(
        max_length=20,
        choices=IDM_VISIBILITY_CHOICES,
        default='all_users',
        help_text="Who can see and use the IDM Auto-Extract button and UI. Use 'Admin / Staff Users Only' to restrict this feature to site administrators, or 'Hide IDM' to disable it entirely."
    )
    tile_ad_every_n = models.IntegerField(
        default=10,
        help_text="Insert an in-grid ad tile every N movie/series cards. Set 0 to disable tile ads entirely. Example: 10 = one ad tile after every 10 cards."
    )
    enable_tile_click_gating = models.BooleanField(
        default=True,
        help_text="If enabled, the first click on a movie/series card opens an ad (new tab), the second click on the same card navigates to the detail page."
    )
    TILE_AD_SOURCE_CHOICES = [
        ('ads_table', 'Ad records with position=Tile (from Ads page)'),
        ('amazon_random', 'Amazon Affiliate Product List (Random)'),
        ('amazon_sequence', 'Amazon Affiliate Product List (In Sequence)'),
    ]
    tile_ad_source = models.CharField(
        max_length=20,
        choices=TILE_AD_SOURCE_CHOICES,
        default='ads_table',
        help_text="Where the in-grid ad tile content comes from — either individual Tile-position Ad records, or the bulk Amazon Affiliate Product list."
    )
    TILE_GATING_SOURCE_CHOICES = [
        ('autoclick_urls', 'All active ad URLs (autoclick pool)'),
        ('amazon_random', 'Amazon Affiliate Product List (Random)'),
        ('amazon_sequence', 'Amazon Affiliate Product List (In Sequence)'),
    ]
    tile_gating_source = models.CharField(
        max_length=20,
        choices=TILE_GATING_SOURCE_CHOICES,
        default='autoclick_urls',
        help_text="Where the first-click-gating ad URL comes from — the global autoclick ad pool, or the Amazon Affiliate Product list."
    )
    dev_mode_protection = models.BooleanField(
        default=False,
        help_text="If enabled, users with browser DevTools/Inspector open will see a 404 page with ads."
    )
    require_login_to_browse = models.BooleanField(
        default=False,
        help_text="If enabled, every public page needs a signed-in account. The sign-in and "
                  "password-reset pages, static files and the app's /api/ endpoints stay open."
    )
    # Who may open the Android app download page (/get-app/). Two independent
    # switches, on purpose:
    #   public_access   — anyone at all, signed in or not
    #   login_required  — only signed-in accounts
    # Public access wins when both are on, so turning the login switch on never
    # takes the page away from the people who already had it. With both off the
    # page is closed to everyone, which is what an operator wants during an
    # incident. The answer is read through core/download_access.py, which keeps
    # its own short cache so a change here applies within seconds.
    app_download_public_access = models.BooleanField(
        default=True,
        help_text="Anyone may open the Android app download page, signed in or not."
    )
    app_download_login_required = models.BooleanField(
        default=False,
        help_text="Only signed-in visitors may open the Android app download page. "
                  "Ignored while public access is on."
    )

    # Request-log retention (read by core/request_log.py at prune time). The
    # defaults reproduce the values that used to be hard-coded, so leaving these
    # untouched keeps the table exactly as it was.
    request_log_max_rows = models.PositiveIntegerField(
        default=5000,
        help_text=("How many of the newest request-log rows to keep. Older rows are "
                   "pruned; set 0 to fall back to the built-in default (5000).")
    )
    request_log_prune_every = models.PositiveIntegerField(
        default=200,
        help_text=("Prune the request log once every N recorded requests. Lower means "
                   "a tighter table but more counting; set 0 for the default (200).")
    )

    class Meta:
        verbose_name_plural = "Site Settings"

    def __str__(self):
        return f"Data Source: {self.get_data_source_display()}"

    @classmethod
    def get_settings(cls):
        # Cached singleton: this is read by middleware and context processors on
        # every request, so avoid a DB round-trip each time. Invalidate on save
        # (below) so admin changes apply immediately; the 60s TTL is a fallback
        # for out-of-process changes.
        from django.core.cache import cache
        cached = cache.get(cls._SETTINGS_CACHE_KEY)
        if cached is not None:
            return cached
        settings, created = cls.objects.get_or_create(pk=1)
        cache.set(cls._SETTINGS_CACHE_KEY, settings, 60)
        return settings

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        from django.core.cache import cache
        cache.delete(self._SETTINGS_CACHE_KEY)
        cache.delete(self._LOGIN_GATE_CACHE_KEY)
        cache.delete(self._DOWNLOAD_ACCESS_CACHE_KEY)

    def delete(self, *args, **kwargs):
        from django.core.cache import cache
        cache.delete(self._SETTINGS_CACHE_KEY)
        super().delete(*args, **kwargs)


class Ad(models.Model):
    # Only the two networks this site runs: Google (AdSense) and Amazon
    # (affiliate). Everything else was removed, so the admin no longer offers a
    # provider the site cannot render.
    PROVIDER_CHOICES = [
        ('google_adsense', 'Google AdSense'),
        ('amazon_affiliate', 'Amazon Affiliate'),
    ]

    POSITION_CHOICES = [
        ('head', 'Head (All Pages)'),
        ('sidebar', 'Sidebar'),
        ('above_player', 'Above Video Player'),
        ('below_player', 'Below Video Player'),
        ('above_content', 'Above Main Content'),
        ('below_content', 'Below Main Content'),
        ('footer', 'Footer'),
        ('popup', 'Popup / Modal'),
        ('tile', 'Tile / Card (In-Grid)'),
    ]

    name = models.CharField(max_length=255, help_text="Name of the ad for internal use")
    provider = models.CharField(max_length=50, choices=PROVIDER_CHOICES, default='google_adsense')
    position = models.CharField(max_length=50, choices=POSITION_CHOICES, default='sidebar', help_text="Where this ad will appear on the site")
    script = models.TextField(blank=True, null=True, help_text="Ad script code (for Custom Script and Google AdSense)")
    affiliate_url = models.URLField(blank=True, null=True, help_text="Amazon Associates tracking/product URL")
    affiliate_image_url = models.URLField(blank=True, null=True, help_text="Amazon product image URL")
    affiliate_title = models.CharField(max_length=255, blank=True, null=True, help_text="Product title shown in the affiliate card")
    affiliate_price = models.CharField(max_length=100, blank=True, null=True, help_text="Optional product price text")
    image_url = models.URLField(blank=True, null=True, help_text="Image URL for custom banner ad")
    link_url = models.URLField(blank=True, null=True, help_text="Destination URL for custom banner ad")
    alt_text = models.CharField(max_length=255, blank=True, null=True, help_text="Alt text for custom banner ad image")
    clicks_required = models.IntegerField(default=0, help_text="Number of user clicks required before showing this ad")
    is_active = models.BooleanField(default=True, help_text="Whether this ad is active and can be shown")
    use_for_android = models.BooleanField(default=False, help_text="Include this ad in Android app responses")
    order = models.IntegerField(default=0, help_text="Display order (lower numbers show first)")

    class Meta:
        ordering = ['order', 'name']

    def __str__(self):
        return self.name


class AdUnit(models.Model):
    """One AdMob unit from the account, managed from the Ads page.

    The app carries no compiled-in unit list: it receives the active rows here
    with its normal ad config and serves each unit in the format the row names -
    a banner or native card drawn inside a page, or a full-screen unit at the
    break that format belongs to - so a new unit, or a switch from banner to
    interstitial, goes live by saving it here rather than by shipping a build.
    """

    PLACEMENT_CHOICES = [
        ('home', 'Home and browsing rows'),
        ('detail', 'Movie and series pages'),
        ('library', 'Downloads, watchlist, history, favourites'),
    ]

    #: The AdMob formats a unit can be created for, as AdMob names them.
    FORMAT_CHOICES = [
        ('banner', 'Banner'),
        ('native', 'Native advanced'),
        ('interstitial', 'Interstitial'),
        ('app_open', 'App open'),
        ('rewarded', 'Rewarded'),
        ('rewarded_interstitial', 'Rewarded interstitial'),
    ]

    #: Formats the app draws inside a page. Every other format takes the screen.
    INLINE_FORMATS = ('banner', 'native')

    #: What each format does, in the words the Ads page shows next to it.
    FORMAT_HELP = {
        'banner': 'A strip in the app layout; can renew on a timer.',
        'native': 'A card that matches the app layout and sits inline with content.',
        'interstitial': 'A full page at a natural break, such as opening a title.',
        'app_open': 'A full page when the app opens or comes back to the foreground.',
        'rewarded': 'A full page the viewer chooses to watch, in exchange for a reward.',
        'rewarded_interstitial': 'A full page at a break that also pays the viewer a reward.',
    }

    AD_UNIT_PATTERN = r'^ca-app-pub-\d{16}/\d{6,20}$'

    name = models.CharField(max_length=80, help_text="Internal name, e.g. testing")
    ad_unit_id = models.CharField(
        max_length=120, unique=True,
        help_text="AdMob ad unit ID, e.g. ca-app-pub-3676720856033816/3976174493")
    format = models.CharField(
        max_length=24, choices=FORMAT_CHOICES, default='banner',
        help_text="The AdMob format this unit was created for.")
    placement = models.CharField(
        max_length=20, choices=PLACEMENT_CHOICES, default='home',
        help_text="Which page shows this unit. Banner and native units only.")
    refresh_seconds = models.PositiveIntegerField(
        default=60,
        help_text="Seconds between banner renewals. 30-120 suits AdMob; 0 turns automatic refresh off.")
    is_active = models.BooleanField(
        default=True, help_text="Untick to stop serving this unit without deleting it.")
    order = models.IntegerField(default=0, help_text="Rotation order (lower first).")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['order', 'name']
        verbose_name = 'App ad unit'
        verbose_name_plural = 'App ad units'

    def __str__(self):
        return self.name or self.ad_unit_id

    @property
    def is_inline(self):
        """Whether the app draws this unit inside a page instead of full screen."""
        return self.format in self.INLINE_FORMATS

    @property
    def format_help(self):
        """What this format does, for the Ads page hint under the field."""
        return self.FORMAT_HELP.get(self.format, '')

    def clean(self):
        import re

        from django.core.exceptions import ValidationError

        if not re.match(self.AD_UNIT_PATTERN, (self.ad_unit_id or '').strip()):
            raise ValidationError({'ad_unit_id': (
                'Copy the AdMob ad unit ID exactly, e.g. '
                'ca-app-pub-3676720856033816/3976174493.')})
        if self.refresh_seconds and self.refresh_seconds < 30:
            raise ValidationError({'refresh_seconds': (
                'AdMob fills better at 30 seconds or more; use 0 to turn refresh off.')})

    def save(self, *args, **kwargs):
        self.ad_unit_id = (self.ad_unit_id or '').strip()
        self.name = (self.name or '').strip()[:80]
        super().save(*args, **kwargs)


class AdImpression(models.Model):
    ad = models.ForeignKey(Ad, on_delete=models.CASCADE, related_name='impressions')
    user = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name='ad_impressions')
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    impression_date = models.DateField(auto_now_add=True)
    views = models.IntegerField(default=0)
    clicks = models.IntegerField(default=0)
    
    class Meta:
        unique_together = (('ad', 'user', 'impression_date'), ('ad', 'ip_address', 'impression_date'))
        indexes = [
            models.Index(fields=['ad', 'impression_date']),
            models.Index(fields=['user', 'impression_date']),
            models.Index(fields=['ip_address', 'impression_date']),
        ]
    
    def __str__(self):
        return f"Impression for {self.ad.name} on {self.impression_date}"


class AmazonAffiliateProduct(models.Model):
    affiliate_url = models.URLField(max_length=1000, help_text="Full Amazon affiliate link including your tracking tag (e.g. https://www.amazon.com/dp/B08XYZ/?tag=yourname-20)")
    title = models.CharField(max_length=500, blank=True, null=True, help_text="Product name shown on the ad tile.")
    image_url = models.URLField(max_length=1000, blank=True, null=True, help_text="Product cover image URL (Amazon CDN or your own).")
    price = models.CharField(max_length=100, blank=True, null=True, help_text="Optional price text, e.g. $29.99 or 'From $9.99'.")
    is_active = models.BooleanField(default=True, help_text="Uncheck to exclude this product from rotation without deleting it.")
    order = models.IntegerField(default=0, help_text="Display order / sequence position (lower numbers come first when using Sequence mode).")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['order', 'title']
        verbose_name = "Amazon Affiliate Product"
        verbose_name_plural = "Amazon Affiliate Products"

    def __str__(self):
        return self.title or self.affiliate_url[:80]


class UserActivity(models.Model):
    # Cross-DB link (external users DB) — no DB-level constraint.
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='activity', null=True, blank=True, db_constraint=False)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    activity_date = models.DateField(auto_now_add=True)
    clicks_today = models.IntegerField(default=0)
    pages_viewed_today = models.IntegerField(default=0)
    
    class Meta:
        unique_together = (('user', 'activity_date'), ('ip_address', 'activity_date'))
        indexes = [
            models.Index(fields=['user', 'activity_date']),
            models.Index(fields=['ip_address', 'activity_date']),
        ]
    
    def __str__(self):
        try:
            if self.user:
                return f"Activity for {self.user.username} on {self.activity_date}"
        except Exception:
            pass
        return f"Activity for IP {self.ip_address} on {self.activity_date}"


class WatchList(models.Model):
    MEDIA_TYPE_CHOICES = [
        ('movie', 'Movie'),
        ('tv', 'TV Show'),
    ]
    # Cross-DB link (external users DB) — no DB-level constraint.
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='watchlist', db_constraint=False)
    tmdb_id = models.IntegerField()
    media_type = models.CharField(max_length=10, choices=MEDIA_TYPE_CHOICES)
    title = models.CharField(max_length=255)
    poster_path = models.CharField(max_length=255, blank=True, null=True)
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('user', 'tmdb_id', 'media_type')
        ordering = ('-added_at',)

    def __str__(self):
        try:
            name = self.user.username
        except Exception:
            name = f'User #{self.user_id}'
        return f"{name} - {self.title} ({self.get_media_type_display()})"

    def save(self, *args, **kwargs):
        # Last guard for the varchar(255) poster_path column: no writer can
        # pass a long value that MySQL rejects with "Data too long".
        self.poster_path = clean_poster_path(self.poster_path)
        super().save(*args, **kwargs)


class TMDBGenre(models.Model):
    id = models.IntegerField(primary_key=True)
    name = models.CharField(max_length=100)
    media_type = models.CharField(max_length=10, choices=[('movie', 'Movie'), ('tv', 'TV')])

    class Meta:
        unique_together = ('id', 'media_type')
        verbose_name = "TMDB Genre"
        verbose_name_plural = "TMDB Genres"

    def __str__(self):
        return f"{self.name} ({self.media_type})"


class TMDBMovie(models.Model):
    id = models.IntegerField(primary_key=True)
    adult = models.BooleanField(default=False)
    backdrop_path = models.CharField(max_length=255, blank=True, null=True)
    belongs_to_collection = models.JSONField(blank=True, null=True)
    budget = models.BigIntegerField(blank=True, null=True)
    genres = models.JSONField(blank=True, null=True)
    homepage = models.CharField(max_length=255, blank=True, null=True)
    imdb_id = models.CharField(max_length=20, blank=True, null=True)
    original_language = models.CharField(max_length=10, blank=True, null=True)
    original_title = models.CharField(max_length=255, blank=True, null=True)
    overview = models.TextField(blank=True, null=True)
    popularity = models.FloatField(blank=True, null=True)
    poster_path = models.CharField(max_length=255, blank=True, null=True)
    production_companies = models.JSONField(blank=True, null=True)
    production_countries = models.JSONField(blank=True, null=True)
    release_date = models.CharField(max_length=20, blank=True, null=True)
    revenue = models.BigIntegerField(blank=True, null=True)
    runtime = models.IntegerField(blank=True, null=True)
    spoken_languages = models.JSONField(blank=True, null=True)
    status = models.CharField(max_length=50, blank=True, null=True)
    tagline = models.CharField(max_length=255, blank=True, null=True)
    title = models.CharField(max_length=255)
    video = models.BooleanField(default=False)
    vote_average = models.FloatField(blank=True, null=True)
    vote_count = models.IntegerField(blank=True, null=True)
    last_fetched = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "TMDB Movie"
        verbose_name_plural = "TMDB Movies"
        ordering = ('-popularity',)

    def __str__(self):
        return self.title or str(self.id)


class TMDBTV(models.Model):
    id = models.IntegerField(primary_key=True)
    adult = models.BooleanField(default=False)
    backdrop_path = models.CharField(max_length=255, blank=True, null=True)
    created_by = models.JSONField(blank=True, null=True)
    episode_run_time = models.JSONField(blank=True, null=True)
    first_air_date = models.CharField(max_length=20, blank=True, null=True)
    genres = models.JSONField(blank=True, null=True)
    homepage = models.CharField(max_length=255, blank=True, null=True)
    in_production = models.BooleanField(default=False)
    languages = models.JSONField(blank=True, null=True)
    last_air_date = models.CharField(max_length=20, blank=True, null=True)
    last_episode_to_air = models.JSONField(blank=True, null=True)
    name = models.CharField(max_length=255)
    next_episode_to_air = models.JSONField(blank=True, null=True)
    networks = models.JSONField(blank=True, null=True)
    number_of_episodes = models.IntegerField(blank=True, null=True)
    number_of_seasons = models.IntegerField(blank=True, null=True)
    origin_country = models.JSONField(blank=True, null=True)
    original_language = models.CharField(max_length=10, blank=True, null=True)
    original_name = models.CharField(max_length=255, blank=True, null=True)
    overview = models.TextField(blank=True, null=True)
    popularity = models.FloatField(blank=True, null=True)
    poster_path = models.CharField(max_length=255, blank=True, null=True)
    production_companies = models.JSONField(blank=True, null=True)
    production_countries = models.JSONField(blank=True, null=True)
    seasons = models.JSONField(blank=True, null=True)
    spoken_languages = models.JSONField(blank=True, null=True)
    status = models.CharField(max_length=50, blank=True, null=True)
    tagline = models.CharField(max_length=255, blank=True, null=True)
    type = models.CharField(max_length=50, blank=True, null=True)
    vote_average = models.FloatField(blank=True, null=True)
    vote_count = models.IntegerField(blank=True, null=True)
    last_fetched = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "TMDB TV Show"
        verbose_name_plural = "TMDB TV Shows"
        ordering = ('-popularity',)

    def __str__(self):
        return self.name or str(self.id)


class PlayerConfiguration(models.Model):
    MEDIA_TYPE_CHOICES = [
        ('movie', 'Movies'),
        ('tv', 'TV Shows'),
        ('both', 'Both'),
    ]
    ID_TYPE_CHOICES = [
        ('tmdb', 'TMDB ID'),
        ('imdb', 'IMDb ID'),
    ]
    IFRAME_MODE_CHOICES = [
        ('url', 'URL Mode - Enter URL, system creates iframe'),
        ('full', 'Full HTML Mode - Enter complete iframe HTML'),
    ]
    
    name = models.CharField(max_length=100, help_text="Name to identify this player configuration")
    media_type = models.CharField(max_length=10, choices=MEDIA_TYPE_CHOICES, default='both')
    is_active = models.BooleanField(default=True, help_text="Whether this configuration is active")
    order = models.IntegerField(default=0, help_text="Display order for dropdown")
    use_for_android = models.BooleanField(default=False, help_text="Use this player configuration for Android app endpoints")
    
    # Vidking Player options
    player_color = models.CharField(max_length=10, blank=True, null=True, help_text="Primary color (hex without #, e.g., e50914)")
    
    # Player size options
    player_width = models.CharField(max_length=20, default='100%', help_text="Player width (e.g., 100%, 800px)")
    player_height = models.CharField(max_length=20, default='600px', help_text="Player height (e.g., 600px, 100%)")
    
    # Additional iframe options
    frameborder = models.IntegerField(default=0, help_text="iframe frameborder attribute")
    allowfullscreen = models.BooleanField(default=True, help_text="Enable fullscreen mode")
    
    # Custom iframe mode and fields
    custom_iframe_mode = models.CharField(max_length=10, choices=IFRAME_MODE_CHOICES, default='url', help_text="Choose whether to use a simple URL (system creates iframe) or full HTML iframe code", db_column='custom_type')
    
    # Custom iframe URL (overrides Vidking)
    custom_iframe_id_type = models.CharField(max_length=10, choices=ID_TYPE_CHOICES, default='tmdb', help_text="Choose whether custom iframe placeholders should use the TMDB ID or IMDb ID")
    custom_iframe_url = models.TextField(blank=True, null=True, help_text="Shared custom iframe URL. Use placeholders: {content_id}, {tmdb_id}, {imdb_id}, {season}, {episode}")
    custom_movie_iframe_url = models.TextField(blank=True, null=True, help_text="Movie-specific custom iframe URL. Use placeholders: {content_id}, {tmdb_id}, {imdb_id}")
    custom_tv_iframe_url = models.TextField(blank=True, null=True, help_text="TV-specific custom iframe URL. Use placeholders: {content_id}, {tmdb_id}, {imdb_id}, {season}, {episode}")
    
    # Full iframe HTML fields
    custom_iframe_html = models.TextField(blank=True, null=True, help_text="Shared full custom iframe HTML. Use placeholders: {content_id}, {tmdb_id}, {imdb_id}, {season}, {episode}")
    custom_movie_iframe_html = models.TextField(blank=True, null=True, help_text="Movie-specific full custom iframe HTML. Use placeholders: {content_id}, {tmdb_id}, {imdb_id}")
    custom_tv_iframe_html = models.TextField(blank=True, null=True, help_text="TV-specific full custom iframe HTML. Use placeholders: {content_id}, {tmdb_id}, {imdb_id}, {season}, {episode}")
    
    class Meta:
        ordering = ['order', 'name']
        verbose_name = "Player Configuration"
        verbose_name_plural = "Player Configurations"
    
    def save(self, *args, **kwargs):
        # Clean color - remove # if present
        if self.player_color:
            self.player_color = self.player_color.replace('#', '')
        if not self.custom_iframe_id_type:
            self.custom_iframe_id_type = 'tmdb'
        super(PlayerConfiguration, self).save(*args, **kwargs)

    def __str__(self):
        return f"{self.name} ({self.get_media_type_display()})"
    
    def _replace_placeholders(self, text, tmdb_id, season=None, episode=None, imdb_id=None):
        selected_id = imdb_id if getattr(self, 'custom_iframe_id_type', 'tmdb') == 'imdb' and imdb_id else tmdb_id
        result = text
        result = result.replace('{tmdb_id}', str(tmdb_id or ''))
        result = result.replace('{imdb_id}', str(imdb_id or ''))
        result = result.replace('{content_id}', str(selected_id or ''))
        if season is not None:
            result = result.replace('{season}', str(season))
        if episode is not None:
            result = result.replace('{episode}', str(episode))
        return result

    def get_player_url(self, media_type, tmdb_id, season=None, episode=None, imdb_id=None):
        custom_url = self.custom_iframe_url
        if media_type == 'movie' and self.custom_movie_iframe_url:
            custom_url = self.custom_movie_iframe_url
        elif media_type == 'tv' and self.custom_tv_iframe_url:
            custom_url = self.custom_tv_iframe_url

        # If custom iframe URL is set, use that with placeholders
        if custom_url:
            return self._replace_placeholders(custom_url, tmdb_id, season, episode, imdb_id)
        
        # Otherwise use Vidking player
        base_url = "https://www.vidking.net/embed"
        
        if media_type == 'movie':
            url = f"{base_url}/movie/{tmdb_id}"
        elif media_type == 'tv' and season and episode:
            url = f"{base_url}/tv/{tmdb_id}/{season}/{episode}"
        else:
            return None
        
        params = []
        if self.player_color:
            # Remove # from color if present
            clean_color = self.player_color.replace('#', '')
            params.append(f"color={clean_color}")
        
        if params:
            url += f"?{'&'.join(params)}"
        
        return url

    def get_player_html(self, media_type, tmdb_id, season=None, episode=None, imdb_id=None):
        # Check if we're in Full HTML mode first
        if self.custom_iframe_mode == 'full':
            custom_html = self.custom_iframe_html
            if media_type == 'movie' and self.custom_movie_iframe_html:
                custom_html = self.custom_movie_iframe_html
            elif media_type == 'tv' and self.custom_tv_iframe_html:
                custom_html = self.custom_tv_iframe_html
            
            if custom_html:
                return self._replace_placeholders(custom_html, tmdb_id, season, episode, imdb_id)
        
        # Otherwise fall back to URL mode
        player_url = self.get_player_url(media_type, tmdb_id, season, episode, imdb_id)
        if not player_url:
            return None
        
        # Build the standard iframe
        fullscreen_attrs = ''
        if self.allowfullscreen:
            fullscreen_attrs = 'allowfullscreen webkitallowfullscreen mozallowfullscreen'
        return f'<iframe src="{player_url}" width="{self.player_width}" height="{self.player_height}" frameborder="{self.frameborder}" {fullscreen_attrs} allow="autoplay; fullscreen; picture-in-picture"></iframe>'


class ImportLog(models.Model):
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('in_progress', 'In Progress'),
        ('completed', 'Completed'),
        ('failed', 'Failed'),
    ]
    MEDIA_TYPE_CHOICES = [
        ('movie', 'Movies'),
        ('tv', 'TV Shows'),
        ('both', 'Both'),
    ]
    
    year = models.IntegerField()
    month = models.IntegerField()
    media_type = models.CharField(max_length=10, choices=MEDIA_TYPE_CHOICES, default='both')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    movies_imported = models.IntegerField(default=0)
    tv_imported = models.IntegerField(default=0)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    error_message = models.TextField(blank=True, null=True)
    
    class Meta:
        unique_together = ('year', 'month', 'media_type')
        ordering = ('-year', '-month')
        verbose_name = "Import Log"
        verbose_name_plural = "Import Logs"
    
    def __str__(self):
        return f"{self.year}-{self.month:02d} ({self.get_media_type_display()}) - {self.get_status_display()}"


class NavbarItem(models.Model):
    TYPE_CHOICES = [
        ('built_in', 'Built-in Item'),
        ('custom', 'Custom Button'),
    ]
    name = models.CharField(max_length=100, help_text="Display name in navbar")
    item_type = models.CharField(max_length=20, choices=TYPE_CHOICES, default='built_in')
    built_in_id = models.CharField(max_length=50, blank=True, null=True, help_text="ID for built-in items like 'home', 'movies', etc.")
    url = models.CharField(max_length=255, blank=True, null=True, help_text="URL for custom items")
    icon = models.CharField(max_length=100, blank=True, null=True, help_text="Font Awesome icon class (e.g., 'fas fa-home')")
    is_active = models.BooleanField(default=True, help_text="Show this item in navbar")
    order = models.IntegerField(default=0, help_text="Display order in navbar")
    dropdown_items = models.JSONField(blank=True, null=True, help_text="JSON array of dropdown items (for dropdown menus)")

    class Meta:
        ordering = ['order', 'name']
        verbose_name_plural = "Navbar Items"

    def __str__(self):
        return f"{self.name} ({self.get_item_type_display()})"


class CalendarMonthCache(models.Model):
    year = models.IntegerField()
    month = models.IntegerField()
    month_name = models.CharField(max_length=20)
    first_day = models.CharField(max_length=10)
    last_day = models.CharField(max_length=10)
    movies = models.JSONField(default=list, blank=True)
    series = models.JSONField(default=list, blank=True)
    last_synced_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('year', 'month')
        ordering = ['-year', '-month']

    def __str__(self):
        return f"{self.month_name} {self.year}"


class WatchRegion(models.Model):
    code = models.CharField(max_length=2, unique=True, help_text="ISO 3166-1 country code, e.g. US, IN, GB")
    name = models.CharField(max_length=255)
    is_enabled = models.BooleanField(default=True)
    display_order = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['display_order', 'name', 'code']
        verbose_name = 'Watch Region'
        verbose_name_plural = 'Watch Regions'

    def save(self, *args, **kwargs):
        self.code = (self.code or '').strip().upper()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.name} ({self.code})"


class ProviderItem(models.Model):
    name = models.CharField(max_length=255, unique=True)
    slug = models.SlugField(max_length=255, unique=True)
    tmdb_provider_id = models.IntegerField(blank=True, null=True, unique=True)
    logo_path = models.CharField(max_length=500, blank=True, null=True)
    display_priority = models.IntegerField(default=0)
    supports_movies = models.BooleanField(default=False)
    supports_tv = models.BooleanField(default=False)
    url = models.URLField(max_length=500, blank=True, null=True, help_text="Provider's homepage or official website")
    is_enabled = models.BooleanField(default=True)
    last_synced_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['display_priority', 'name']
        verbose_name = 'Provider Item'
        verbose_name_plural = 'Provider Items'

    def __str__(self):
        return self.name


class ProviderRegionAvailability(models.Model):
    MEDIA_TYPE_CHOICES = [('movie', 'Movies'), ('tv', 'TV Series')]

    provider = models.ForeignKey(ProviderItem, on_delete=models.CASCADE, related_name='region_availability')
    region = models.ForeignKey(WatchRegion, on_delete=models.CASCADE, related_name='provider_availability')
    media_type = models.CharField(max_length=10, choices=MEDIA_TYPE_CHOICES)
    display_priority = models.IntegerField(default=0)

    class Meta:
        ordering = ['region__code', 'media_type', 'display_priority', 'provider__name']
        constraints = [
            models.UniqueConstraint(fields=['provider', 'region', 'media_type'], name='unique_provider_region_media'),
        ]
        verbose_name = 'Provider Region Availability'
        verbose_name_plural = 'Provider Region Availability'

    def __str__(self):
        return f"{self.provider.name} - {self.region.code} - {self.media_type}"


class TMDBApiKey(models.Model):
    key = models.CharField(max_length=255, unique=True, help_text="TMDB API Key")
    is_active = models.BooleanField(default=True, help_text="Is this API key active and usable?")
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(blank=True, null=True)
    usage_count = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['-is_active', '-created_at']

    @property
    def masked(self):
        """The key with its middle removed, safe to render on an admin page."""
        key = self.key or ''
        if len(key) <= 10:
            return '•' * 8
        return f'{key[:4]}…{key[-4:]}'

    def __str__(self):
        return f"TMDB API Key: {self.masked}"


class CatalogueTitleHealth(models.Model):
    """How a title is holding up across the players that serve it.

    One row per (media_type, tmdb_id). ``consecutive_failures`` counts probe
    runs in which every provider that was tried failed; when it reaches the
    threshold the title is marked ``hidden`` and stop_sources refuses to hand out
    a stream for it, so a dead title disappears instead of showing "cannot play".
    One successful probe clears the counter and lifts an automatic hide - a
    transient provider outage must not bury a title for good.
    """

    MEDIA_TYPE_CHOICES = [('movie', 'Movie'), ('tv', 'TV show')]

    media_type = models.CharField(max_length=10, choices=MEDIA_TYPE_CHOICES, default='movie')
    tmdb_id = models.IntegerField()
    title = models.CharField(max_length=255, blank=True, default='')
    checks = models.PositiveIntegerField(default=0)
    successes = models.PositiveIntegerField(default=0)
    consecutive_failures = models.PositiveIntegerField(default=0)
    providers_checked = models.PositiveIntegerField(default=0)
    last_checked_at = models.DateTimeField(null=True, blank=True)
    last_ok_at = models.DateTimeField(null=True, blank=True)
    hidden = models.BooleanField(default=False)
    hidden_at = models.DateTimeField(null=True, blank=True)
    hidden_reason = models.CharField(max_length=300, blank=True, default='')

    class Meta:
        verbose_name = 'Catalogue title health'
        verbose_name_plural = 'Catalogue title health'
        unique_together = ('media_type', 'tmdb_id')
        indexes = [models.Index(fields=['hidden']), models.Index(fields=['-last_checked_at'])]

    def __str__(self):
        state = 'hidden' if self.hidden else ('ok' if self.consecutive_failures == 0 else '%d fail' % self.consecutive_failures)
        return '%s %s (%s)' % (self.media_type, self.tmdb_id, state)


class CatalogueLinkCheck(models.Model):
    """One probe of one title on one provider - the evidence behind a hide."""

    health = models.ForeignKey(CatalogueTitleHealth, on_delete=models.CASCADE, related_name='link_checks')
    provider = models.ForeignKey('PlayerConfiguration', null=True, blank=True, on_delete=models.SET_NULL)
    provider_name = models.CharField(max_length=150, blank=True, default='')
    url = models.TextField(blank=True, default='')
    ok = models.BooleanField(default=False)
    status_code = models.IntegerField(null=True, blank=True)
    latency_ms = models.IntegerField(default=0)
    error = models.CharField(max_length=300, blank=True, default='')
    checked_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Catalogue link check'
        verbose_name_plural = 'Catalogue link checks'
        ordering = ['-checked_at']
        indexes = [models.Index(fields=['-checked_at'])]

    def __str__(self):
        return '%s %s: %s' % (self.provider_name or 'provider', self.health_id, 'ok' if self.ok else 'fail')


class AppRemoteConfig(models.Model):
    """Server-driven settings that installed apps read from ``/api/user/sync``.

    One row for the whole install base. The payload is a JSON object the app
    merges over its own defaults::

        {"flags": {"downloads": true, "playback": true},
         "min_supported_build": 600,
         "message": "Downloads are paused for maintenance"}

    A flag set to ``false`` is a kill-switch: an app that understands the flag
    stops offering that feature without a release. An app too old to know the
    field simply never reads it, which is why this can be served long before
    every install is updated — the response only ever gains a key, never loses
    one.
    """

    payload = models.TextField(
        default='{}', blank=True,
        help_text='JSON object served to the apps. Unknown keys are ignored by old builds.')
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.CharField(max_length=150, blank=True, default='')

    class Meta:
        verbose_name = 'Remote config'
        verbose_name_plural = 'Remote config'

    def __str__(self):
        flags = self.flags()
        return 'Remote config (%d flag%s, updated %s)' % (
            len(flags), '' if len(flags) == 1 else 's', self.updated_at.strftime('%Y-%m-%d %H:%M'))

    def clean(self):
        from django.core.exceptions import ValidationError
        try:
            data = json.loads(self.payload or '{}')
        except (TypeError, ValueError) as exc:
            raise ValidationError({'payload': 'Not valid JSON: %s' % exc})
        if not isinstance(data, dict):
            raise ValidationError({'payload': 'The payload must be a JSON object.'})
        flags = data.get('flags')
        if flags is not None and not isinstance(flags, dict):
            raise ValidationError({'payload': '\"flags\" must be an object of name: true/false.'})

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        try:
            from django.core.cache import cache
            cache.delete('app:remote-config')
        except Exception:
            pass

    @classmethod
    def get_config(cls):
        """The single config row, created on first use by the admin command."""
        return cls.objects.order_by('id').first()

    def as_dict(self):
        """The payload as a dict; a broken payload never raises."""
        try:
            data = json.loads(self.payload or '{}')
        except (TypeError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def flags(self):
        flags = self.as_dict().get('flags')
        return flags if isinstance(flags, dict) else {}


class AndroidApp(models.Model):
    name = models.CharField(max_length=255, unique=True)
    slug = models.SlugField(max_length=255, unique=True, blank=True)
    access_username = models.CharField(max_length=255)
    access_password = models.CharField(max_length=255)
    allowed_endpoint = models.CharField(
        max_length=500, blank=True, default='',
        help_text="Allowed app/build identity. Supports comma-separated lists and ranges (e.g., #225, #226, #227 or #225-#250)"
    )
    allowed_build_id = models.CharField(
        max_length=255, blank=True, default='',
        help_text="Allowed build identifier. Supports comma-separated lists and ranges (e.g., 1.0.0, 1.0.1 or 1-10)"
    )
    distribution_channel = models.CharField(
        max_length=20, blank=True, default='',
        choices=[
            ('', 'Not set'),
            ('play', 'Google Play'),
            ('github', 'GitHub / sideload'),
            ('other', 'Other'),
        ],
        help_text=(
            "Where this build is distributed. Accounts created or signed in through "
            "this app are tagged with it (SyncedUser.channel), which is how the "
            "dashboard tells Google Play users from GitHub/sideload users."
        ),
    )
    apk_file = models.FileField(upload_to='android_apks/', blank=True, null=True)
    json_payload = models.JSONField(default=dict, blank=True)
    is_active = models.BooleanField(default=True)
    total_connections = models.PositiveIntegerField(default=0)
    data_retention_days = models.PositiveIntegerField(
        default=30,
        help_text="Number of days to retain analytics logs. Older data is automatically deleted."
    )
    # How hard this app is allowed to poll POST /api/user/sync. The defaults
    # match the code constants (_USER_SYNC_MIN_INTERVAL etc.); raising them here
    # slows a chatty build down without a redeploy, lowering them lets a new
    # release sync more often.
    sync_min_interval_seconds = models.PositiveIntegerField(
        default=45,
        help_text="Seconds between FULL user syncs. Closer calls get the stored cloud state instead."
    )
    sync_max_per_minute = models.PositiveIntegerField(
        default=15,
        help_text="Maximum sync requests per account per minute before the app gets a 429."
    )
    sync_ip_max_per_minute = models.PositiveIntegerField(
        default=60,
        help_text="Maximum sync requests per address per minute (shared and carrier addresses included)."
    )
    log_collection_enabled = models.BooleanField(
        default=True,
        help_text="Enable or disable log collection from this app. When disabled, the app's /log/ endpoint will reject incoming logs."
    )
    legacy_user_auth_until = models.DateField(
        null=True, blank=True,
        help_text=("Last day requests WITHOUT a per-user token (X-User-Token) are accepted from this app. "
                   "After it, users of token-less builds must update; empty means no deadline set.")
    )
    sync_min_build = models.PositiveIntegerField(
        default=0,
        help_text=("Oldest app build allowed to call POST /api/user/sync. Older builds get "
                   "HTTP 426 update_required before any sync work starts. 0 = no minimum (off).")
    )
    # --- Client (device) checks on this app's API traffic ------------------
    # These are evaluated on every API request and written to the validation
    # log, but nothing is refused until strict_client_validation is switched
    # on. That ordering is deliberate: the checks look at signals an older
    # build does not send yet, so turning them on is an operator's decision
    # made once the app in the store reports them — never something a deploy
    # switches on behind their back. See core/client_validation.py, which also
    # documents plainly that these headers are asserted by the client and are
    # therefore a bar-raiser, not cryptographic proof of the app's identity.
    strict_client_validation = models.BooleanField(
        default=False,
        help_text="Refuse API requests that fail the checks below. Off = the checks "
                  "are recorded in the validation log but nothing is blocked."
    )
    require_android_platform = models.BooleanField(
        default=True,
        help_text="Refuse requests that do not declare X-Android-Platform: android."
    )
    allowed_package_names = models.TextField(
        blank=True, default='',
        help_text="Comma or newline separated package names accepted from this app, e.g. "
                  "com.aistudio.cinestream.vqdpmr. Empty means the header is not checked."
    )
    allowed_signing_cert_sha256 = models.TextField(
        blank=True, default='',
        help_text="Comma or newline separated SHA-256 fingerprints of the APK signing "
                  "certificate (hex, colons allowed). Empty means not checked."
    )
    allowed_installers = models.TextField(
        blank=True, default='',
        help_text="Comma or newline separated installer packages accepted, e.g. "
                  "com.android.vending for Google Play. Empty means not checked."
    )
    block_emulators = models.BooleanField(
        default=True,
        help_text="Refuse devices that report themselves as emulators."
    )
    block_rooted_devices = models.BooleanField(
        default=False,
        help_text="Refuse devices that report themselves as rooted. Off by default: "
                  "plenty of ordinary users have a rooted device."
    )
    block_debug_builds = models.BooleanField(
        default=True,
        help_text="Refuse requests from a debuggable build."
    )
    require_request_signature = models.BooleanField(
        default=False,
        help_text="Require an HMAC request signature (X-Android-Signature). Needs app "
                  "support, so leave off until the shipped build signs its requests."
    )
    request_signing_secret = models.CharField(
        max_length=128, blank=True, default='',
        help_text="Shared secret used to check X-Android-Signature. Only read when "
                  "request signing is required."
    )
    log_retention_days = models.PositiveIntegerField(
        default=30,
        help_text="Number of days to retain AndroidAppLog entries. Older logs are automatically deleted by the clean_analytics command."
    )
    last_accessed_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        verbose_name = 'Android App'
        verbose_name_plural = 'Android Apps'

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            base_slug = slugify(self.name) or secrets.token_hex(4)
            slug = base_slug
            counter = 2
            while AndroidApp.objects.exclude(pk=self.pk).filter(slug=slug).exists():
                slug = f"{base_slug}-{counter}"
                counter += 1
            self.slug = slug
        super().save(*args, **kwargs)

    @staticmethod
    def _split_allow_list(raw):
        """Comma or newline separated values, trimmed, blanks dropped, de-duped."""
        values = []
        for chunk in (raw or '').replace('\r', '\n').replace(',', '\n').split('\n'):
            value = chunk.strip()
            if value and value not in values:
                values.append(value)
        return values

    @property
    def allowed_package_list(self):
        return self._split_allow_list(self.allowed_package_names)

    @property
    def allowed_installer_list(self):
        return self._split_allow_list(self.allowed_installers)

    @property
    def allowed_signature_list(self):
        """Fingerprints as bare uppercase hex, so colons and case do not matter."""
        return [
            value.replace(':', '').replace(' ', '').upper()
            for value in self._split_allow_list(self.allowed_signing_cert_sha256)
        ]

    def clean_old_analytics_data(self):
        """Delete analytics logs older than their respective retention settings."""
        from datetime import timedelta
        analytics_cutoff = timezone.localdate() - timedelta(days=self.data_retention_days)
        log_cutoff = timezone.localdate() - timedelta(days=self.log_retention_days)
        deleted_counts = {
            'access_logs': AndroidAppAccessLog.objects.filter(
                android_app=self, access_date__lt=analytics_cutoff
            ).delete()[0],
            'build_logs': AndroidAppBuildLog.objects.filter(
                android_app=self, access_date__lt=analytics_cutoff
            ).delete()[0],
            'daily_unique_visitors': AndroidAppDailyUniqueVisitor.objects.filter(
                android_app=self, access_date__lt=analytics_cutoff
            ).delete()[0],
            'device_visits': AndroidAppDeviceVisit.objects.filter(
                android_app=self, visited_at__date__lt=analytics_cutoff
            ).delete()[0],
            'failed_attempts': AndroidAppFailedAttempt.objects.filter(
                android_app=self, attempted_at__date__lt=analytics_cutoff
            ).delete()[0],
            'app_logs': AndroidAppLog.objects.filter(
                android_app=self, timestamp__date__lt=log_cutoff
            ).delete()[0],
            'client_validation_logs': AppClientValidationLog.objects.filter(
                android_app=self, created_at__date__lt=analytics_cutoff
            ).delete()[0],
        }
        return deleted_counts


class AndroidAppAccessLog(models.Model):
    android_app = models.ForeignKey(AndroidApp, on_delete=models.CASCADE, related_name='access_logs')
    access_date = models.DateField()
    connection_count = models.PositiveIntegerField(default=0)
    last_accessed_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('android_app', 'access_date')
        ordering = ['-access_date']
        verbose_name = 'Android App Access Log'
        verbose_name_plural = 'Android App Access Logs'

    def __str__(self):
        return f"{self.android_app.name} - {self.access_date}"


class AndroidAppBuildLog(models.Model):
    android_app = models.ForeignKey(AndroidApp, on_delete=models.CASCADE, related_name='build_logs')
    build_identifier = models.CharField(max_length=255)
    access_date = models.DateField()
    connection_count = models.PositiveIntegerField(default=0)
    last_accessed_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('android_app', 'build_identifier', 'access_date')
        ordering = ['-access_date', 'build_identifier']
        verbose_name = 'Android App Build Log'
        verbose_name_plural = 'Android App Build Logs'

    def __str__(self):
        return f"{self.android_app.name} - {self.build_identifier} - {self.access_date}"


class AndroidAppFailedAttempt(models.Model):
    FAILURE_REASON_CHOICES = [
        ('auth_missing', 'Missing Authorization Header'),
        ('auth_invalid_format', 'Invalid Authorization Format'),
        ('auth_invalid_creds', 'Invalid Credentials'),
        ('identity_invalid', 'Invalid Endpoint Identity'),
        ('app_inactive', 'App Not Active'),
        ('app_not_found', 'App Not Found'),
    ]
    
    android_app = models.ForeignKey(AndroidApp, on_delete=models.CASCADE, related_name='failed_attempts', blank=True, null=True)
    app_slug = models.CharField(max_length=255, blank=True, null=True)
    failure_reason = models.CharField(max_length=50, choices=FAILURE_REASON_CHOICES)
    request_identity = models.CharField(max_length=500, blank=True, default='')
    build_identifier = models.CharField(max_length=255, blank=True, default='')
    ip_address = models.GenericIPAddressField(blank=True, null=True)
    user_agent = models.TextField(blank=True, default='')
    attempted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-attempted_at']
        verbose_name = 'Android App Failed Attempt'
        verbose_name_plural = 'Android App Failed Attempts'

    def __str__(self):
        app_name = self.android_app.name if self.android_app else self.app_slug or 'Unknown'
        return f"{app_name} - {self.get_failure_reason_display()} - {self.attempted_at}"


class AppClientValidationLog(models.Model):
    """One row per client-validation decision on this app's API traffic.

    Every refusal is kept, with the exact reason code, so the operator can see
    who was turned away and why. Once an app has strict validation switched on,
    every *allow* is kept as well, so the good traffic is visible next to the
    bad instead of only the exceptions.

    The row records what the client claimed (platform, package, installer,
    signature fingerprint, build) next to what the server concluded. Those
    claims come from headers the client writes, so the table is evidence about
    the request, not proof of the app's identity — see core/client_validation.py.

    Pruned by the same retention window as the app's other analytics
    (AndroidApp.clean_old_analytics_data).
    """

    DECISION_CHOICES = [('allow', 'Allowed'), ('reject', 'Rejected')]

    android_app = models.ForeignKey(AndroidApp, on_delete=models.CASCADE,
                                    related_name='client_validation_logs',
                                    blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    decision = models.CharField(max_length=10, choices=DECISION_CHOICES)
    reason_code = models.CharField(max_length=64, blank=True, default='')
    reason = models.CharField(max_length=300, blank=True, default='')
    path = models.CharField(max_length=255, blank=True, default='')
    method = models.CharField(max_length=10, blank=True, default='')
    ip_address = models.CharField(max_length=64, blank=True, default='')
    user_agent = models.CharField(max_length=300, blank=True, default='')
    platform = models.CharField(max_length=32, blank=True, default='')
    package_name = models.CharField(max_length=255, blank=True, default='')
    installer = models.CharField(max_length=255, blank=True, default='')
    signature_sha256 = models.CharField(max_length=128, blank=True, default='')
    build_identifier = models.CharField(max_length=120, blank=True, default='')
    device_model = models.CharField(max_length=120, blank=True, default='')
    os_version = models.CharField(max_length=40, blank=True, default='')
    # True when this request would have been refused had strict validation been
    # on. In observe mode a would-be refusal is stored with decision='allow'
    # and this flag set, which is what makes a quiet trial run possible.
    would_block = models.BooleanField(default=False)
    strict = models.BooleanField(default=False)
    details = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'App Client Validation Log'
        verbose_name_plural = 'App Client Validation Logs'
        indexes = [
            models.Index(fields=['-created_at'], name='core_acvl_created_idx'),
            models.Index(fields=['decision', '-created_at'], name='core_acvl_decision_idx'),
            models.Index(fields=['reason_code', '-created_at'], name='core_acvl_reason_idx'),
        ]

    def __str__(self):
        app_name = self.android_app.name if self.android_app else 'Unknown'
        return f'{app_name} - {self.decision} - {self.reason_code or "ok"}'


class AndroidAppDevice(models.Model):
    android_app = models.ForeignKey(AndroidApp, on_delete=models.CASCADE, related_name='devices')
    user_id = models.CharField(max_length=255, db_index=True)  # Unique per device/app (Android ID or UUID)
    device_model = models.CharField(max_length=255, blank=True, default='')  # Device model (e.g. Pixel 7 Pro)
    os_version = models.CharField(max_length=50, blank=True, default='')  # Android OS version (e.g. 13, 14)
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)
    total_visits = models.PositiveIntegerField(default=0)
    # The account's own device id (SyncedUser.device_id / heartbeat deviceId)
    # when this install record is known to belong to that account. The app
    # sends different ids to the sync/heartbeat and the install endpoints, so
    # this is the join between them: set at visit time when the id matches or
    # the visit IP resolves to one account, and backfilled by
    # `manage.py link_devices`.
    account_key = models.CharField(max_length=100, blank=True, default='', db_index=True)
    # When this install became known to belong to an account. Stored rather than
    # derived from today's email links, because those links keep changing: a
    # guest who signs in tomorrow would otherwise retroactively turn every past
    # row for that device into "registered" and rewrite the history.
    registered_at = models.DateTimeField(null=True, blank=True, db_index=True)
    # Per-device access block, for installs with no account behind them: an
    # email-keyed block cannot reach a guest, which is exactly who abuses an
    # open endpoint. '' | 'app' | 'full' (same meaning as SyncedUser.block_mode).
    # db_default matters, not just default: during a deploy the migration lands
    # before the workers restart, so the still-old code inserts devices without
    # naming these columns. Without a DB-level default that insert is a NOT NULL
    # violation and the app endpoint answers 500 for every request in the gap.
    block_mode = models.CharField(max_length=10, blank=True, default='', db_default='')
    blocked_reason = models.CharField(max_length=255, blank=True, default='', db_default='')
    blocked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = ('android_app', 'user_id')
        ordering = ['-last_seen_at']
        verbose_name = 'Android App Device'
        verbose_name_plural = 'Android App Devices'

    @property
    def is_registered(self):
        """Registered means an account owned this install at some point."""
        return self.registered_at is not None
    
    def __str__(self):
        return f"{self.android_app.name} - {self.user_id}"


class AndroidAppDailyUniqueVisitor(models.Model):
    android_app = models.ForeignKey(AndroidApp, on_delete=models.CASCADE, related_name='daily_unique_visitors')
    access_date = models.DateField()
    unique_visitor_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        unique_together = ('android_app', 'access_date')
        ordering = ['-access_date']
        verbose_name = 'Android App Daily Unique Visitor'
        verbose_name_plural = 'Android App Daily Unique Visitors'
    
    def __str__(self):
        return f"{self.android_app.name} - {self.access_date}: {self.unique_visitor_count} unique visitors"


class AndroidAppDeviceVisit(models.Model):
    device = models.ForeignKey(AndroidAppDevice, on_delete=models.CASCADE, related_name='visits')
    android_app = models.ForeignKey(AndroidApp, on_delete=models.CASCADE, related_name='device_visits')
    visited_at = models.DateTimeField(auto_now_add=True)
    build_identifier = models.CharField(max_length=255, blank=True, default='')
    request_identity = models.CharField(max_length=500, blank=True, default='')
    ip_address = models.GenericIPAddressField(blank=True, null=True)
    device_model = models.CharField(max_length=255, blank=True, default='')
    os_version = models.CharField(max_length=50, blank=True, default='')
    full_request = models.TextField(blank=True, default='', help_text='Full request details (headers, params, etc.) for debugging')
    
    class Meta:
        ordering = ['-visited_at']
        verbose_name = 'Android App Device Visit'
        verbose_name_plural = 'Android App Device Visits'

    def __str__(self):
        return f"{self.device.user_id} - {self.visited_at}"


class AndroidAppLog(models.Model):
    LOG_LEVEL_CHOICES = [
        ('debug', 'Debug'),
        ('info', 'Info'),
        ('warn', 'Warning'),
        ('error', 'Error'),
        ('fatal', 'Fatal'),
    ]
    android_app = models.ForeignKey(AndroidApp, on_delete=models.CASCADE, related_name='app_logs')
    device = models.ForeignKey(AndroidAppDevice, on_delete=models.SET_NULL, null=True, blank=True, related_name='app_logs')
    user_id = models.CharField(max_length=255, blank=True, default='')
    timestamp = models.DateTimeField(auto_now_add=True)
    level = models.CharField(max_length=20, choices=LOG_LEVEL_CHOICES, default='info')
    tag = models.CharField(max_length=255, blank=True, default='', help_text='Log tag / category')
    message = models.TextField(blank=True, default='')
    data = models.TextField(blank=True, default='', help_text='JSON payload for extra context')
    build_identifier = models.CharField(max_length=255, blank=True, default='')
    device_model = models.CharField(max_length=255, blank=True, default='')
    os_version = models.CharField(max_length=50, blank=True, default='')
    ip_address = models.GenericIPAddressField(blank=True, null=True)

    class Meta:
        ordering = ['-timestamp']
        verbose_name = 'Android App Log'
        verbose_name_plural = 'Android App Logs'
        indexes = [
            models.Index(fields=['android_app', '-timestamp']),
            models.Index(fields=['level']),
        ]

    def __str__(self):
        return f"[{self.level.upper()}] {self.android_app.name} - {self.tag} - {self.timestamp}"


class WebsiteVisitor(models.Model):
    visitor_id = models.UUIDField(unique=True, db_index=True)
    user = models.ForeignKey(
        'auth.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='website_visitors',
        db_constraint=False
    )
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)
    last_path = models.CharField(max_length=500, blank=True, default='')
    total_visits = models.PositiveIntegerField(default=0)
    last_ip_address = models.GenericIPAddressField(blank=True, null=True)
    user_agent = models.TextField(blank=True, default='')
    
    class Meta:
        ordering = ['-last_seen_at']
        verbose_name = 'Website Visitor'
        verbose_name_plural = 'Website Visitors'
    
    def __str__(self):
        return str(self.visitor_id)


class WebsiteVisitorVisit(models.Model):
    visitor = models.ForeignKey(
        WebsiteVisitor,
        related_name='visits',
        on_delete=models.CASCADE
    )
    visited_at = models.DateTimeField(auto_now_add=True)
    path = models.CharField(max_length=500)
    ip_address = models.GenericIPAddressField(blank=True, null=True)
    is_bot = models.BooleanField(default=False, help_text="Whether this visit is from our bot")
    
    class Meta:
        ordering = ['-visited_at']
        verbose_name = 'Website Visitor Visit'
        verbose_name_plural = 'Website Visitor Visits'
        indexes = [
            models.Index(fields=['visited_at']),
            models.Index(fields=['path']),
        ]
    
    def __str__(self):
        return f"{self.visitor.visitor_id} - {self.path} - {self.visited_at}"


class DataSourceUsageLog(models.Model):
    SOURCE_CHOICES = [
        ('db', 'Database'),
        ('api', 'TMDB API'),
        ('api_fallback', 'TMDB API Fallback'),
    ]

    source = models.CharField(max_length=20, choices=SOURCE_CHOICES)
    entity_type = models.CharField(max_length=50)
    entity_id = models.IntegerField(blank=True, null=True)
    detail = models.CharField(max_length=255, blank=True, null=True)
    usage_count = models.PositiveIntegerField(default=0)
    last_used_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        unique_together = ('source', 'entity_type', 'entity_id', 'detail')
        ordering = ['-last_used_at']

    def __str__(self):
        return f"{self.source} - {self.entity_type} - {self.entity_id or 'n/a'}"


# Add active player references to SiteSettings
SiteSettings.add_to_class('active_movie_player', models.ForeignKey(PlayerConfiguration, on_delete=models.SET_NULL, null=True, blank=True, related_name='movie_settings'))
SiteSettings.add_to_class('active_tv_player', models.ForeignKey(PlayerConfiguration, on_delete=models.SET_NULL, null=True, blank=True, related_name='tv_settings'))
SiteSettings.add_to_class('player_ui_style', models.CharField(max_length=20, default='default', choices=[('default', 'Classic Player'), ('netflix', 'Netflix-Style Player')], help_text='Player UI style for video playback'))


class Subscriber(models.Model):
    email = models.EmailField(unique=True)
    is_active = models.BooleanField(default=True)
    unsubscribed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return self.email

    @property
    def messages_received(self):
        return self.deliveries.count()


class EmailMessage(models.Model):
    subject = models.CharField(max_length=255)
    body = models.TextField()
    sent_by = models.ForeignKey('auth.User', on_delete=models.SET_NULL, null=True, blank=True)
    recipient_count = models.PositiveIntegerField(default=0)
    sent_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-sent_at']

    def __str__(self):
        return f"{self.subject} ({self.recipient_count} recipients)"


class EmailDelivery(models.Model):
    STATUS_CHOICES = [
        ('sent', 'Sent'),
        ('failed', 'Failed'),
    ]
    message = models.ForeignKey(EmailMessage, on_delete=models.CASCADE, related_name='deliveries')
    subscriber = models.ForeignKey(Subscriber, on_delete=models.CASCADE, related_name='deliveries')
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='sent')
    sent_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-sent_at']
        unique_together = ('message', 'subscriber')

    def __str__(self):
        return f"{self.subscriber.email} <- {self.message.subject} [{self.status}]"


class SyncedUser(models.Model):
    """Android app user synced via POST /api/user/sync."""
    # Cross-DB link (external users DB vs default auth) — no DB-level constraint.
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='synced_profiles', db_constraint=False)
    email = models.EmailField(unique=True)
    display_name = models.CharField(max_length=255, blank=True, default='')
    photo_url = models.URLField(blank=True, default='')
    # Google identity. ``google_sub`` is the stable "sub" claim from the ID
    # token and the key Google sign-in looks the account up by; it is unique
    # so one Google account can never point at two profiles. ``google_id`` is
    # the older, non-unique column kept in step for compatibility with app
    # builds that still read it.
    google_sub = models.CharField(max_length=255, blank=True, default='', db_index=True)
    google_id = models.CharField(max_length=100, blank=True, default='')
    # How the account authenticates: '' / 'password' for a classic password
    # account, 'google' for one created or linked through Google sign-in.
    auth_provider = models.CharField(max_length=20, blank=True, default='')
    # Whether the address has been proven (Google token, emailed OTP, or the
    # web registration flow) rather than merely typed into a form.
    is_email_verified = models.BooleanField(default=False)
    # Which app this account signed up / signed in through. ``source_app``
    # keeps the row for the analytics view; ``channel`` is a snapshot of that
    # app's distribution_channel ('play', 'github', ...) so the split survives
    # the app row being deleted. Both are written by _tag_user_source().
    source_app = models.ForeignKey(
        'AndroidApp', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='synced_users',
        help_text="Android app the account registered or signed in through.",
    )
    channel = models.CharField(
        max_length=20, blank=True, default='', db_index=True,
        help_text="play / github / other, copied from source_app.distribution_channel.",
    )

    @property
    def channel_slug(self):
        """The channel this account belongs to, 'unset' when unknown.

        ``channel`` is a snapshot taken at sign-in. Accounts that predate the
        column have it blank, so the app they came from answers instead - the
        split covers old users rather than reporting them all as unknown.
        """
        value = (self.channel or '').strip()
        if not value and self.source_app_id:
            value = (getattr(self.source_app, 'distribution_channel', '') or '').strip()
        return value or 'unset'

    @property
    def channel_label(self):
        """channel_slug as the label the dashboard prints."""
        return {
            'play': 'Google Play',
            'github': 'GitHub / sideload',
            'other': 'Other',
        }.get(self.channel_slug, 'Not set')

    app_version = models.CharField(max_length=50, blank=True, default='')
    build_number = models.IntegerField(default=0)
    device_id = models.CharField(max_length=100, blank=True, default='')
    device_model = models.CharField(max_length=100, blank=True, default='')
    os_version = models.CharField(max_length=50, blank=True, default='')

    # Subscription
    is_subscribed = models.BooleanField(default=False)
    plan = models.CharField(max_length=100, blank=True, default='')
    valid_until = models.DateField(blank=True, null=True)
    features = models.JSONField(default=list, blank=True)

    # Access control — admin-set, enforced by the API layer (see
    # core/views.py _enforce_user_block). Modes are mutually exclusive:
    #   ''     — normal access
    #   'full' — stop access: every app API call is refused (403)
    #   'play' — playback block: streaming/source endpoints refuse, data stays
    #   'app'  — app block: data APIs answer 503 so the app's own heartbeat
    #            logic flips to isServerOffline and shows "Server is Down"
    block_mode = models.CharField(max_length=10, blank=True, default='',
                                  choices=[('', 'None'), ('full', 'Full block'),
                                           ('play', 'Play block'), ('app', 'App block')])
    blocked_at = models.DateTimeField(null=True, blank=True)
    blocked_reason = models.CharField(max_length=255, blank=True, default='')

    last_synced_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-last_synced_at']
        constraints = [
            # One Google account, one profile. Partial so the many rows that
            # never signed in with Google (empty string) stay unconstrained.
            models.UniqueConstraint(
                fields=['google_sub'],
                condition=~models.Q(google_sub=''),
                name='uniq_synceduser_google_sub',
            ),
        ]

    def __str__(self):
        return f"{self.display_name or self.email}"

    @property
    def days_remaining(self):
        if not self.valid_until:
            return 0
        delta = self.valid_until - timezone.localdate()
        return max(0, delta.days)

    def subscription_payload(self):
        return {
            'isSubscribed': self.is_subscribed,
            'plan': self.plan,
            'validUntil': self.valid_until.isoformat() if self.valid_until else None,
            'daysRemaining': self.days_remaining,
            'features': self.features or [],
        }


class AccountDevice(models.Model):
    """Every device an account has been seen on.

    ``SyncedUser.device_id`` holds one device, so signing in on a second phone
    overwrote the link and the first device vanished from every report. One row
    per account+device keeps all of them, with the app version each one runs.
    """
    email = models.EmailField(db_index=True)
    device_id = models.CharField(max_length=100, db_index=True)
    device_model = models.CharField(max_length=100, blank=True, default='')
    app_version = models.CharField(max_length=50, blank=True, default='')
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('email', 'device_id')
        ordering = ['-last_seen_at']
        verbose_name = 'Account device'
        verbose_name_plural = 'Account devices'

    def __str__(self):
        return f"{self.email} on {self.device_id}"


class SubscriptionEvent(models.Model):
    """One admin change to an account's subscription, kept for the record.

    ``SyncedUser`` only holds the current plan, so without this row there is no
    way to tell who extended a subscription, when, or what it was before. Rows
    are written by every path that edits a subscription (the profile editor, the
    account page and the one-click extend buttons).
    """
    profile_id = models.IntegerField(db_index=True, null=True, blank=True)
    email = models.EmailField(db_index=True)
    actor = models.CharField(max_length=150, blank=True, default='')
    action = models.CharField(max_length=40, blank=True, default='update')
    was_subscribed = models.BooleanField(default=False)
    is_subscribed = models.BooleanField(default=False)
    old_plan = models.CharField(max_length=100, blank=True, default='')
    new_plan = models.CharField(max_length=100, blank=True, default='')
    old_valid_until = models.DateField(null=True, blank=True)
    new_valid_until = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Subscription event'
        verbose_name_plural = 'Subscription events'

    def __str__(self):
        return f"{self.email} {self.action} by {self.actor or 'admin'}"


class UserHeartbeat(models.Model):
    """Latest 1-minute heartbeat from the Android app (POST /api/user/heartbeat).

    One row per user — each heartbeat overwrites the previous, so the admin
    panel always shows the current device + real-time activity without
    querying an event log. ``is_online`` is derived from ``last_seen_at``
    (a heartbeat every 60 s means anything under ~3 min old is online).
    """
    # Cross-DB link (external users DB) — no DB-level constraint.
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='heartbeat', null=True, blank=True, db_constraint=False)
    email = models.EmailField(unique=True, db_index=True)
    # The app's own numeric/string user id from its login response (not the
    # Django pk — named app_user_id to avoid clashing with the FK column).
    app_user_id = models.CharField(max_length=64, blank=True, default='')
    is_logged_in = models.BooleanField(default=True)
    is_email_verified = models.BooleanField(default=True)
    # Device metadata
    device_id = models.CharField(max_length=100, blank=True, default='')
    device_model = models.CharField(max_length=100, blank=True, default='')
    # 'tv' or 'phone'; older builds send nothing, so it can stay blank.
    device_type = models.CharField(max_length=10, blank=True, default='')
    os_version = models.CharField(max_length=50, blank=True, default='')
    app_version = models.CharField(max_length=50, blank=True, default='')
    # Real-time activity (flattened from the app's activity object)
    current_screen = models.CharField(max_length=100, blank=True, default='')
    is_playing = models.BooleanField(default=False)
    playback_position_ms = models.BigIntegerField(default=0)
    duration_ms = models.BigIntegerField(default=0)
    media_title = models.CharField(max_length=255, blank=True, default='')
    media_id = models.BigIntegerField(null=True, blank=True)
    media_is_tv = models.BooleanField(default=False)
    season = models.IntegerField(null=True, blank=True)
    episode = models.IntegerField(null=True, blank=True)
    player_engine = models.CharField(max_length=30, blank=True, default='')
    recent_actions = models.JSONField(default=list, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    last_seen_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    ONLINE_WINDOW_SECONDS = 180  # heartbeat every 60 s — 3 misses = offline

    class Meta:
        verbose_name = 'User Heartbeat'
        verbose_name_plural = 'User Heartbeats'
        ordering = ['-last_seen_at']

    def __str__(self):
        try:
            return f"Heartbeat: {self.email}"
        except Exception:
            return f"Heartbeat: user #{self.app_user_id}"

    @property
    def is_online(self):
        if not self.last_seen_at:
            return False
        age = (timezone.now() - self.last_seen_at).total_seconds()
        return age <= self.ONLINE_WINDOW_SECONDS

    @property
    def platform(self):
        """android when the app has heartbeated, else fall back to the most
        recent login session source (web / android / ios)."""
        if self.last_seen_at:
            return 'android'
        try:
            return UserSession.last_source(self.user) if self.user else 'web'
        except Exception:
            return 'web'

    def activity_payload(self):
        return {
            'currentScreen': self.current_screen,
            'isPlaying': self.is_playing,
            'playbackPositionMs': self.playback_position_ms,
            'durationMs': self.duration_ms,
            'mediaTitle': self.media_title,
            'mediaId': self.media_id,
            'isTv': self.media_is_tv,
            'season': self.season,
            'episode': self.episode,
            'playerEngine': self.player_engine,
            'recentActions': self.recent_actions or [],
        }


class HeartbeatActivity(models.Model):
    """What an app user was doing, one row per change the heartbeat reported.

    ``UserHeartbeat`` keeps only the newest state, so the operator could see
    what someone is watching *now* and never what they watched earlier. A row is
    appended only when the screen, title or playback state changes, and the log
    is pruned to the newest ``ACTIVITY_KEEP`` rows per account.
    """
    email = models.EmailField(db_index=True)
    device_id = models.CharField(max_length=100, blank=True, default='')
    screen = models.CharField(max_length=100, blank=True, default='')
    media_title = models.CharField(max_length=255, blank=True, default='')
    media_id = models.BigIntegerField(null=True, blank=True)
    is_tv = models.BooleanField(default=False)
    season = models.IntegerField(null=True, blank=True)
    episode = models.IntegerField(null=True, blank=True)
    is_playing = models.BooleanField(default=False)
    position_ms = models.BigIntegerField(default=0)
    duration_ms = models.BigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    ACTIVITY_KEEP = 50

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Heartbeat activity'
        verbose_name_plural = 'Heartbeat activity'

    def __str__(self):
        return f"{self.email}: {self.media_title or self.screen}"


class DeviceOnlineState(models.Model):
    """Last heartbeat of one device, used to measure how long it was online.

    ``UserHeartbeat`` is one row per account, so two phones on one account merge
    their presence there. This keeps a row per device instead, which is what the
    online/offline report and its graphs are built from.
    """
    device_id = models.CharField(max_length=100, unique=True)
    email = models.EmailField(blank=True, default='', db_index=True)
    device_type = models.CharField(max_length=10, blank=True, default='', db_index=True)
    device_model = models.CharField(max_length=100, blank=True, default='')
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(db_index=True)

    class Meta:
        ordering = ['-last_seen_at']
        verbose_name = 'Device online state'
        verbose_name_plural = 'Device online states'

    def __str__(self):
        return self.device_id


class DeviceOnlineDaily(models.Model):
    """Online seconds per device per day, accumulated from heartbeats.

    A heartbeat every 60 s adds the gap since the previous one (capped, so a
    phone that was off for hours does not count as online). Offline time for the
    day is the rest of the day, computed when the report is rendered.
    """
    device_id = models.CharField(max_length=100, db_index=True)
    email = models.EmailField(blank=True, default='', db_index=True)
    device_type = models.CharField(max_length=10, blank=True, default='', db_index=True)
    day = models.DateField(db_index=True)
    online_seconds = models.PositiveIntegerField(default=0)
    heartbeat_count = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['-day']
        unique_together = ('device_id', 'day')
        verbose_name = 'Device daily online time'
        verbose_name_plural = 'Device daily online time'
        indexes = [models.Index(fields=['day', 'device_id'])]

    def __str__(self):
        return f"{self.device_id} {self.day} {self.online_seconds}s"


class EmailVerification(models.Model):
    """Email verification token + 6-digit OTP for registration.

    The link-based token lets browser users verify by clicking the emailed
    link; the OTP lets the Android app verify without opening the browser
    (POST /api/user/verify-email/ with {email, otp}).
    """
    # Cross-DB link (external users DB) — no DB-level constraint.
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='email_verifications', db_constraint=False)
    token = models.CharField(max_length=64, unique=True)
    otp = models.CharField(max_length=6, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    verified = models.BooleanField(default=False)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        try:
            email = self.user.email
        except Exception:
            email = f'User #{self.user_id}'
        return f"{email} - {'verified' if self.verified else 'pending'}"

    @property
    def is_expired(self):
        from django.utils import timezone
        from datetime import timedelta
        return timezone.now() > self.created_at + timedelta(minutes=10)

    @staticmethod
    def generate_otp():
        import secrets
        return f"{secrets.randbelow(1000000):06d}"


class PasswordResetOTP(models.Model):
    """6-digit OTP for password reset via the Android app."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='password_reset_otps', db_constraint=False)
    otp = models.CharField(max_length=6)
    created_at = models.DateTimeField(auto_now_add=True)
    used = models.BooleanField(default=False)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        try:
            email = self.user.email
        except Exception:
            email = f'User #{self.user_id}'
        return f"{email} - {'used' if self.used else self.otp}"

    @property
    def is_expired(self):
        from datetime import timedelta
        return timezone.now() > self.created_at + timedelta(minutes=10)

    @property
    def is_valid(self):
        return not self.used and not self.is_expired

    @staticmethod
    def generate():
        import secrets
        return f"{secrets.randbelow(1000000):06d}"


class AccountDeletionOTP(models.Model):
    """6-digit code that authorises permanent account deletion.

    Step 1 of the app's delete flow (POST /api/user/delete/request-otp) mails a
    code and stores it here; step 2 (POST /api/user/delete) validates it and
    only then does the account actually go away. The code expires after 10
    minutes and, like every other OTP on the site, is only ever validated
    server-side — a modified client cannot delete an account without the
    emailed code. ``attempts`` counts failed validations so a code cannot be
    brute-forced once it is known to exist.
    """
    MAX_ATTEMPTS = 5
    TTL_MINUTES = 10

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='account_deletion_otps', db_constraint=False)
    # The 6-digit code is stored hashed (see hash_code/verify_code), so the
    # column has to fit a PBKDF2 hash rather than the six digits themselves.
    # Rows written before hashing landed hold the plain code and still verify.
    otp = models.CharField(max_length=128)
    attempts = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    used = models.BooleanField(default=False)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['user', 'used', 'created_at']),
        ]

    def __str__(self):
        try:
            email = self.user.email
        except Exception:
            email = f'User #{self.user_id}'
        return f"{email} - {'used' if self.used else 'pending'}"

    @property
    def is_expired(self):
        from datetime import timedelta
        return timezone.now() > self.created_at + timedelta(minutes=self.TTL_MINUTES)

    @property
    def too_many_attempts(self):
        return self.attempts >= self.MAX_ATTEMPTS

    @property
    def is_valid(self):
        return not self.used and not self.is_expired and not self.too_many_attempts

    @staticmethod
    def generate():
        return f"{secrets.randbelow(1000000):06d}"

    @staticmethod
    def hash_code(code):
        """Salted one-way hash of a code, for storage.

        The emailed code is short, so it is never stored as typed: a database
        read must not hand out a working deletion code. PBKDF2 (Django's own
        password hasher) is used because it is deliberately slow, which is what
        makes five attempts a real limit rather than a formality.
        """
        from django.contrib.auth.hashers import make_password
        return make_password(str(code))

    def verify_code(self, code):
        """True when ``code`` matches the stored value.

        Accepts both the hashed form written by new code and the plain value
        written by builds that predate hashing, so a code issued moments before
        a deploy still works.
        """
        stored = (self.otp or '').strip()
        code = (code or '').strip()
        if not stored or not code:
            return False
        from django.contrib.auth.hashers import check_password, identify_hasher
        try:
            identify_hasher(stored)
        except Exception:
            # Not a hash — a legacy plaintext code.
            return secrets.compare_digest(stored, code)
        try:
            return check_password(code, stored)
        except Exception:
            return False


class StaffLoginOTP(models.Model):
    """Second factor for an admin (staff / superuser) sign-in.

    The first factor is the password. Before any admin page opens, the account
    has to type back a 6-digit code mailed to its own address, so a stolen or
    guessed password alone is no longer enough to reach the dashboard.

    Like every other code on the site the value is hashed at rest (a database
    read must not hand out a working code), expires after ten minutes, and
    counts failed attempts so the six digits cannot be brute-forced.
    """
    MAX_ATTEMPTS = 5
    TTL_MINUTES = 10

    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='staff_login_otps', db_constraint=False)
    otp = models.CharField(max_length=128)
    attempts = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    used = models.BooleanField(default=False)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Staff login code'
        verbose_name_plural = 'Staff login codes'
        indexes = [
            models.Index(fields=['user', 'used', 'created_at']),
        ]

    def __str__(self):
        try:
            email = self.user.email
        except Exception:
            email = f'User #{self.user_id}'
        return f"{email} - {'used' if self.used else 'pending'}"

    @property
    def is_expired(self):
        from datetime import timedelta
        return timezone.now() > self.created_at + timedelta(minutes=self.TTL_MINUTES)

    @property
    def too_many_attempts(self):
        return self.attempts >= self.MAX_ATTEMPTS

    @property
    def is_valid(self):
        return not self.used and not self.is_expired and not self.too_many_attempts

    @staticmethod
    def generate():
        return f"{secrets.randbelow(1000000):06d}"

    @staticmethod
    def hash_code(code):
        from django.contrib.auth.hashers import make_password
        return make_password(str(code))

    def verify_code(self, code):
        stored = (self.otp or '').strip()
        code = (code or '').strip()
        if not stored or not code:
            return False
        from django.contrib.auth.hashers import check_password, identify_hasher
        try:
            identify_hasher(stored)
        except Exception:
            return secrets.compare_digest(stored, code)
        try:
            return check_password(code, stored)
        except Exception:
            return False


class PlayHistory(models.Model):
    """Track play sessions for logged-in users."""
    MEDIA_TYPE_CHOICES = [
        ('movie', 'Movie'),
        ('tv', 'TV Show'),
    ]
    # Cross-DB link (external users DB) — no DB-level constraint.
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='play_history', db_constraint=False)
    tmdb_id = models.IntegerField()
    media_type = models.CharField(max_length=10, choices=MEDIA_TYPE_CHOICES)
    title = models.CharField(max_length=255)
    poster_path = models.CharField(max_length=255, blank=True, null=True)
    season_number = models.IntegerField(null=True, blank=True)
    episode_number = models.IntegerField(null=True, blank=True)
    episode_title = models.CharField(max_length=255, blank=True, default='')
    duration_seconds = models.IntegerField(default=0)
    total_duration_seconds = models.IntegerField(default=0)
    completed = models.BooleanField(default=False)
    # NOTE: not auto_now — callers pass the real watch time (app sync uses the
    # entry's lastUpdated/lastWatchedEpoch; web plays pass timezone.now), and
    # updates must never clobber a newer recorded time.
    last_played_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('user', 'tmdb_id', 'media_type', 'season_number', 'episode_number')
        ordering = ['-last_played_at']
        indexes = [
            models.Index(fields=['user', 'last_played_at']),
        ]

    def __str__(self):
        label = self.title
        if self.season_number and self.episode_number:
            label += f" S{self.season_number}E{self.episode_number}"
        return f"{self.user.username} - {label}"

    def save(self, *args, **kwargs):
        # Last guard for the varchar(255) poster_path column: no writer can
        # pass a long value that MySQL rejects with "Data too long".
        self.poster_path = clean_poster_path(self.poster_path)
        super().save(*args, **kwargs)

    @classmethod
    def update_or_create_unique(cls, defaults=None, **lookup):
        """Duplicate-safe upsert for PlayHistory.

        The unique_together constraint cannot protect rows where
        season_number/episode_number are NULL (SQL unique checks skip NULLs),
        so duplicates can arise when two concurrent syncs race (the app
        retries on flaky mobile networks). A plain update_or_create then
        crashes with MultipleObjectsReturned on every later sync.

        This merges any duplicate group into the newest row and upserts it.
        """
        defaults = defaults or {}
        rows = list(cls.objects.filter(**lookup).order_by('-last_played_at', '-id'))
        if len(rows) > 1:
            # Self-heal: keep the newest row, delete the older duplicates.
            keeper = rows[0]
            cls.objects.filter(pk__in=[r.pk for r in rows[1:]]).delete()
            rows = [keeper]
        try:
            if rows:
                row = rows[0]
                for f, v in defaults.items():
                    setattr(row, f, v)
                row.save()
                return row, False
            row = cls.objects.create(**lookup, **defaults)
            return row, True
        except IntegrityError:
            # Lost a create race with a concurrent request — update the winner.
            row = cls.objects.filter(**lookup).order_by('-last_played_at', '-id').first()
            if row is None:
                raise
            for f, v in defaults.items():
                setattr(row, f, v)
            row.save()
            return row, False

    @property
    def progress_percent(self):
        if not self.total_duration_seconds:
            return 0
        return min(100, round((self.duration_seconds / self.total_duration_seconds) * 100))

    @property
    def formatted_duration(self):
        m, s = divmod(self.duration_seconds, 60)
        h, m = divmod(m, 60)
        return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


class TMDBBackfillMiss(models.Model):
    """A TMDB lookup that returned 404, so backfill jobs stop asking again.

    PlayHistory rows from the app can carry a tmdb_id that does not exist on
    TMDB. Without this record every backfill run asks TMDB again (and the API
    client retried 404s with sleeps). Entries expire after 30 days so an id
    that was added later is tried again.
    """
    media_type = models.CharField(max_length=10, default='movie')
    tmdb_id = models.IntegerField()
    reason = models.CharField(max_length=20, blank=True, default='404')
    last_attempt_at = models.DateTimeField(default=timezone.now)

    class Meta:
        unique_together = (('media_type', 'tmdb_id'),)
        verbose_name = 'TMDB backfill miss'
        verbose_name_plural = 'TMDB backfill misses'

    def __str__(self):
        return '%s %s (%s)' % (self.media_type, self.tmdb_id, self.reason)


TMDB_BACKFILL_MISS_TTL_DAYS = 30


def tmdb_backfill_missed_keys(pairs):
    """Set of (media_type, tmdb_id) pairs that recently returned 404."""
    wanted = set()
    for media_type, tmdb_id in pairs or ():
        try:
            wanted.add((str(media_type or 'movie'), int(tmdb_id)))
        except (TypeError, ValueError):
            continue
    if not wanted:
        return set()
    from datetime import timedelta
    cutoff = timezone.now() - timedelta(days=TMDB_BACKFILL_MISS_TTL_DAYS)
    recent = set(
        TMDBBackfillMiss.objects
        .filter(last_attempt_at__gte=cutoff,
                tmdb_id__in={tid for _, tid in wanted})
        .values_list('media_type', 'tmdb_id')
    )
    return {p for p in wanted if p in recent}


def record_tmdb_backfill_miss(media_type, tmdb_id, reason='404'):
    """Remember that TMDB had no data for this id (best effort)."""
    try:
        rid = int(tmdb_id)
    except (TypeError, ValueError):
        return
    if rid <= 0:
        return
    try:
        TMDBBackfillMiss.objects.update_or_create(
            media_type=str(media_type or 'movie'), tmdb_id=rid,
            defaults={'reason': (reason or '404')[:20],
                      'last_attempt_at': timezone.now()},
        )
    except Exception:
        pass


class UserProfile(models.Model):
    """Extended profile fields for web users (photo, phone, bio, etc.)."""
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='profile', db_constraint=False)
    phone = models.CharField(max_length=20, blank=True, default='')
    bio = models.TextField(max_length=500, blank=True, default='')
    date_of_birth = models.DateField(null=True, blank=True)
    location = models.CharField(max_length=255, blank=True, default='')
    website = models.URLField(blank=True, default='')
    photo = models.ImageField(upload_to='profile/photos/', blank=True, null=True)
    gender = models.CharField(max_length=20, blank=True, default='', choices=[
        ('', 'Prefer not to say'),
        ('male', 'Male'),
        ('female', 'Female'),
        ('other', 'Other'),
    ])
    language = models.CharField(max_length=10, blank=True, default='en')
    notifications_email = models.BooleanField(default=True)
    notifications_new_content = models.BooleanField(default=True)
    # Set once the emailed code has been confirmed. Server-side only: nothing a
    # browser sends can set it, and no account signs in while it is false (see
    # core/email_verification.py).
    email_verified = models.BooleanField(default=False)
    email_verified_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'User Profile'
        verbose_name_plural = 'User Profiles'

    def __str__(self):
        try:
            return f'Profile: {self.user.username}'
        except Exception:
            return f'Profile: User #{self.user_id}'

    @property
    def photo_url(self):
        if self.photo:
            return self.photo.url
        return ''

    @property
    def initials(self):
        name = self.user.get_full_name() or self.user.username
        parts = name.strip().split()
        if len(parts) >= 2:
            return (parts[0][0] + parts[-1][0]).upper()
        return name[:2].upper()


class UserCloudData(models.Model):
    """Cloud storage for user data synced between Android app and web.
    Stores playback progress, watch history, favorites, watchlist, and ratings."""
    # Cross-DB link (external users DB) — no DB-level constraint.
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='cloud_data', db_constraint=False)
    playback_progress = models.JSONField(default=dict, blank=True)
    seen_keys = models.JSONField(default=list, blank=True)
    watch_history = models.JSONField(default=list, blank=True)
    favorites = models.JSONField(default=list, blank=True)
    watchlist_ids = models.JSONField(default=list, blank=True)
    user_ratings = models.JSONField(default=dict, blank=True)
    app_settings = models.JSONField(default=dict, blank=True)
    downloads = models.JSONField(default=list, blank=True)
    playlists = models.JSONField(default=list, blank=True)
    # Deletion tombstones — {id: deletedAtEpochMs} maps. The app reports what
    # it deleted (via /api/user/sync or the dedicated delete endpoints) and
    # these records stop the bidirectional merge from bringing the items back.
    deleted_history = models.JSONField(default=dict, blank=True)
    deleted_watchlist = models.JSONField(default=dict, blank=True)
    deleted_playlists = models.JSONField(default=dict, blank=True)
    deleted_playlist_items = models.JSONField(default=dict, blank=True)
    data_version = models.IntegerField(default=0)
    last_synced_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'User Cloud Data'
        verbose_name_plural = 'User Cloud Data'

    def __str__(self):
        try:
            return f"CloudData: {self.user.username}"
        except Exception:
            return f"CloudData: User #{self.user_id}"

    def get_cloud_payload(self):
        return {
            'version': 1,
            'timestamp': int(self.last_synced_at.timestamp() * 1000) if self.last_synced_at else 0,
            'settings': self.app_settings or {},
            'playbackProgress': self.playback_progress or {},
            'seenKeys': self.seen_keys or [],
            'watchHistory': self.watch_history or [],
            'favorites': self.favorites or [],
            'watchlist': self.watchlist_ids or [],
            'userRatings': self.user_ratings or {},
            'downloads': self.downloads or [],
            'playlists': self.playlists or [],
            # Active deletion tombstones, so a device that missed a delete
            # notification can still purge the item when it next syncs.
            'deletedHistory': [_tid_back(k) for k in _active_keys(self.deleted_history)],
            'deletedWatchlist': [_tid_back(k) for k in _active_keys(self.deleted_watchlist)],
            'deletedPlaylists': [_tid_back(k) for k in _active_keys(self.deleted_playlists)],
            'deletedPlaylistItems': _active_keys(self.deleted_playlist_items),
        }

    def apply_deletions(self, deleted_history=(), deleted_watchlist=(),
                        deleted_playlists=(), deleted_playlist_items=()):
        """Remove the given items from every cloud collection and record
        tombstones so a later sync cannot resurrect them.

        Ids may be scalars or the dicts the app sends ({mediaId}/{id} /
        {playlistId, mediaId}); playlist items may be 'pid:iid' keys or
        {playlistId, mediaId} dicts. Returns the number of data entries
        removed (tombstones for absent items are still recorded — the item
        may exist on another device).
        """
        def _norm_ids(values):
            out = set()
            for v in values or ():
                if isinstance(v, dict):
                    v = v.get('mediaId') or v.get('id') or v.get('tmdbId')
                k = _tid(v)
                if k:
                    out.add(k)
            return out

        def _norm_item_keys(values):
            out = set()
            for v in values or ():
                if isinstance(v, dict):
                    pid = _tid(v.get('playlistId') or v.get('playlist_id'))
                    iid = _tid(v.get('mediaId') or v.get('id') or v.get('tmdbId'))
                    if pid and iid:
                        out.add('%s:%s' % (pid, iid))
                    continue
                k = _tid(v)
                if k:
                    out.add(k)
            return out

        h_ids = _norm_ids(deleted_history)
        w_ids = _norm_ids(deleted_watchlist)
        p_ids = _norm_ids(deleted_playlists)
        pi_keys = _norm_item_keys(deleted_playlist_items)
        if not (h_ids or w_ids or p_ids or pi_keys):
            return 0

        removed = 0

        if h_ids:
            before = len(self.watch_history or [])
            self.watch_history = [h for h in (self.watch_history or [])
                                  if _tid(_cloud_item_id(h)) not in h_ids]
            removed += before - len(self.watch_history)
            before = len(self.playback_progress or {})
            self.playback_progress = {
                k: v for k, v in (self.playback_progress or {}).items()
                if _tid(_cloud_item_id(v)) not in h_ids and _tid(_key_media_id(k)) not in h_ids
            }
            removed += before - len(self.playback_progress)
            self.deleted_history = _tombstone_add(self.deleted_history, h_ids)

        if w_ids:
            before = len(self.watchlist_ids or [])
            self.watchlist_ids = [w for w in (self.watchlist_ids or [])
                                  if _tid(_cloud_item_id(w)) not in w_ids]
            removed += before - len(self.watchlist_ids)
            self.deleted_watchlist = _tombstone_add(self.deleted_watchlist, w_ids)

        if p_ids or pi_keys:
            kept_playlists = []
            for pl in (self.playlists or []):
                if not isinstance(pl, dict):
                    kept_playlists.append(pl)
                    continue
                if _tid(pl.get('id') or pl.get('playlistId')) in p_ids:
                    removed += 1  # the playlist itself
                    continue
                items = pl.get('items') or []
                if pi_keys:
                    kept_items = [it for it in items
                                  if not _playlist_item_tombstoned(pl.get('id') or pl.get('playlistId'),
                                                                   it, pi_keys)]
                    removed += len(items) - len(kept_items)
                    pl['items'] = kept_items
                kept_playlists.append(pl)
            self.playlists = kept_playlists
            if p_ids:
                self.deleted_playlists = _tombstone_add(self.deleted_playlists, p_ids)
            if pi_keys:
                self.deleted_playlist_items = _tombstone_add(self.deleted_playlist_items, pi_keys)

        self.data_version += 1
        self.save()
        return removed

    def apply_incoming_tombstones(self, incoming):
        """Fold the app's deleted* lists from a sync payload into the cloud
        record: purge the items and remember the deletions. Returns True when
        anything changed."""
        if not isinstance(incoming, dict):
            return False
        before_version = self.data_version
        self.apply_deletions(
            deleted_history=incoming.get('deletedHistory') or incoming.get('deleted_history') or [],
            deleted_watchlist=incoming.get('deletedWatchlist') or incoming.get('deleted_watchlist') or [],
            deleted_playlists=incoming.get('deletedPlaylists') or incoming.get('deleted_playlists') or [],
            deleted_playlist_items=incoming.get('deletedPlaylistItems') or incoming.get('deleted_playlist_items') or [],
        )
        return self.data_version != before_version

    def merge_incoming(self, incoming):
        """Merge incoming data from Android app. App data wins on conflicts.
        Handles both old format (positionMs/mediaId) and new format (position/id)."""
        if not incoming:
            return

        def _get_id(item):
            """Get mediaId from an item. Supports dicts ('mediaId'/'id' keys) and
            plain string/number ids the app may send — never crashes on either."""
            if isinstance(item, dict):
                return item.get('mediaId') or item.get('id')
            return item

        # --- deletion tombstones -----------------------------------------
        # Deletions beat data: drop whatever the payload itself marks as
        # deleted, and whatever an earlier deletion (by this or another
        # device) left an active tombstone for. Re-adding an item therefore
        # only sticks once its tombstone expires (see _TOMBSTONE_TTL_MS).
        def _tomb_ids(values):
            out = set()
            for v in values or ():
                if isinstance(v, dict):
                    v = v.get('mediaId') or v.get('id') or v.get('tmdbId')
                k = _tid(v)
                if k:
                    out.add(k)
            return out

        active_h = (_tomb_ids(incoming.get('deletedHistory') or incoming.get('deleted_history'))
                    | set(_active_keys(self.deleted_history)))
        active_w = (_tomb_ids(incoming.get('deletedWatchlist') or incoming.get('deleted_watchlist'))
                    | set(_active_keys(self.deleted_watchlist)))
        active_p = (_tomb_ids(incoming.get('deletedPlaylists') or incoming.get('deleted_playlists'))
                    | set(_active_keys(self.deleted_playlists)))
        active_pi = (_tomb_ids(incoming.get('deletedPlaylistItems') or incoming.get('deleted_playlist_items'))
                     | set(_active_keys(self.deleted_playlist_items)))

        if active_h:
            incoming['watchHistory'] = [h for h in (incoming.get('watchHistory') or [])
                                        if _tid(_get_id(h)) not in active_h]
            prog = incoming.get('playbackProgress') or {}
            if prog:
                incoming['playbackProgress'] = {
                    k: v for k, v in prog.items()
                    if _tid((v.get('mediaId') or v.get('id')) if isinstance(v, dict) else '') not in active_h
                    and _tid(_key_media_id(k)) not in active_h
                }
        if active_w:
            incoming['watchlist'] = [w for w in (incoming.get('watchlist') or [])
                                     if _tid(_get_id(w)) not in active_w]
        if active_p or active_pi:
            kept_playlists = []
            for pl in (incoming.get('playlists') or []):
                if not isinstance(pl, dict):
                    kept_playlists.append(pl)
                    continue
                pid = pl.get('id') or pl.get('playlistId')
                if _tid(pid) in active_p:
                    continue
                if active_pi:
                    pl['items'] = [it for it in (pl.get('items') or [])
                                   if not _playlist_item_tombstoned(pid, it, active_pi)]
                kept_playlists.append(pl)
            incoming['playlists'] = kept_playlists

        # Playback progress — app data wins, normalize fields
        app_progress = incoming.get('playbackProgress', {})
        if app_progress:
            for key, entry in app_progress.items():
                if not isinstance(entry, dict):
                    continue
                # Normalize: position -> positionMs, duration -> durationMs
                if 'position' in entry and 'positionMs' not in entry:
                    entry['positionMs'] = entry.pop('position')
                if 'duration' in entry and 'durationMs' not in entry:
                    entry['durationMs'] = entry.pop('duration')
                if 'updatedAt' in entry and 'lastUpdated' not in entry:
                    entry['lastUpdated'] = entry.pop('updatedAt')
                self.playback_progress[key] = entry

        # Settings — app data wins
        app_settings = incoming.get('settings', {})
        if app_settings:
            self.app_settings = app_settings

        # Seen keys — union
        app_seen = incoming.get('seenKeys', [])
        if app_seen:
            existing = set(self.seen_keys or [])
            existing.update(app_seen)
            self.seen_keys = list(existing)

        # Watch history — prepend, deduplicate by id
        app_history = incoming.get('watchHistory', [])
        if app_history:
            existing_ids = {_get_id(h) for h in (self.watch_history or [])}
            new_items = [h for h in app_history if _get_id(h) not in existing_ids]
            self.watch_history = new_items + (self.watch_history or [])

        # Favorites — union by id
        app_favs = incoming.get('favorites', [])
        if app_favs:
            existing_ids = {_get_id(f) for f in (self.favorites or [])}
            new_favs = [f for f in app_favs if _get_id(f) not in existing_ids]
            self.favorites = (self.favorites or []) + new_favs

        # Watchlist — union by id
        app_watchlist = incoming.get('watchlist', [])
        if app_watchlist:
            existing_ids = {_get_id(w) for w in (self.watchlist_ids or [])}
            new_wl = [w for w in app_watchlist if _get_id(w) not in existing_ids]
            self.watchlist_ids = (self.watchlist_ids or []) + new_wl

        # Ratings — app data wins
        app_ratings = incoming.get('userRatings', {})
        if app_ratings:
            self.user_ratings.update(app_ratings)

        # Downloads — app data wins
        app_downloads = incoming.get('downloads', [])
        if app_downloads:
            self.downloads = app_downloads

        # Playlists — app data wins
        app_playlists = incoming.get('playlists', [])
        if app_playlists:
            self.playlists = app_playlists

        self.data_version += 1
        self.save()
        # Purge items the payload reports as deleted and remember the
        # tombstones — deletions win over the merge above, whichever device
        # sent them. No-op (no extra save) when the payload carries none.
        self.apply_incoming_tombstones(incoming)
        # After merging, push cloud data into web models
        self.sync_to_web_models()

    def sync_to_web_models(self):
        """Push cloud data into web-facing WatchList and PlayHistory models."""
        from .models import WatchList, PlayHistory
        if not self.user:
            return

        # --- Watchlist: cloud -> WatchList ---
        cloud_wl = self.watchlist_ids or []
        if cloud_wl:
            existing_wl = {
                (w.tmdb_id, w.media_type): w
                for w in WatchList.objects.filter(user=self.user)
            }
            for item in cloud_wl:
                if not isinstance(item, dict):
                    continue
                mid = item.get('mediaId') or item.get('id')
                mtype = 'tv' if item.get('isTv') else 'movie'
                if not mid:
                    continue
                title = item.get('title', '')
                # The app sends posterUrl in some payloads and posterPath in
                # others — accept both; normalize full URLs to relative paths.
                poster = normalize_poster_path(item.get('posterUrl') or item.get('posterPath') or '')
                row = existing_wl.get((mid, mtype))
                if row is None:
                    row = WatchList.objects.create(
                        user=self.user, tmdb_id=mid, media_type=mtype,
                        title=title, poster_path=poster,
                    )
                    existing_wl[(mid, mtype)] = row
                elif (not row.title or not row.poster_path) and (title or poster):
                    # Backfill metadata on rows that were created before the
                    # app sent it (e.g. web-toggle adds with empty poster).
                    if title:
                        row.title = title
                    if poster:
                        row.poster_path = poster
                    row.save()

        # --- Playback progress -> PlayHistory ---
        # Load the user's play history once and apply all changes in memory,
        # then write back with bulk_create/bulk_update. The old code ran one
        # SELECT and one save() per progress entry (thousands per sync).
        bulk_fields = [
            'media_type', 'title', 'poster_path', 'episode_title',
            'duration_seconds', 'total_duration_seconds', 'completed',
            'last_played_at',
        ]
        existing_ph = list(
            PlayHistory.objects.filter(user=self.user)
            .order_by('-last_played_at', '-id')
        )
        by_key = {}
        duplicate_pks = []
        orig_values = {}
        for row in existing_ph:
            key = (row.tmdb_id, row.media_type,
                   row.season_number, row.episode_number)
            if key in by_key:
                duplicate_pks.append(row.pk)
            else:
                by_key[key] = row
                orig_values[row.pk] = tuple(
                    getattr(row, f) for f in bulk_fields)
        if duplicate_pks:
            for start in range(0, len(duplicate_pks), 500):
                PlayHistory.objects.filter(
                    pk__in=duplicate_pks[start:start + 500]).delete()
        new_rows = []
        dirty_rows = {}

        def _apply_defaults(row, defaults):
            changed = False
            for field_name, value in defaults.items():
                if getattr(row, field_name) != value:
                    setattr(row, field_name, value)
                    changed = True
            if changed and row.pk is not None:
                dirty_rows[row.pk] = row

        def _int_id(value):
            try:
                return int(value)
            except (TypeError, ValueError):
                return None

        cloud_progress = self.playback_progress or {}
        for key, entry in cloud_progress.items():
            if not isinstance(entry, dict):
                continue
            mid = _int_id(entry.get('mediaId'))
            if mid is None:
                # Try parsing from key: movie_550, movie_550_-1_-1, tv_123_2_3
                parts = key.split('_')
                if len(parts) >= 2:
                    mid = _int_id(parts[1])
                if mid is None:
                    continue
            is_tv = entry.get('isTv', False)
            if not is_tv and key.startswith('tv_'):
                is_tv = True
            try:
                season = int(entry.get('season', -1))
            except (TypeError, ValueError):
                season = -1
            try:
                episode = int(entry.get('episode', -1))
            except (TypeError, ValueError):
                episode = -1
            # Parse season/episode from key if not in entry
            if season < 0 or episode < 0:
                parts = key.split('_')
                if len(parts) >= 4:
                    try:
                        season = int(parts[2])
                        episode = int(parts[3])
                    except (ValueError, TypeError):
                        pass
            # If season/episode are present, this is a TV episode regardless
            # of what the entry's isTv flag says (many app payloads omit it).
            if season >= 0 and episode >= 0:
                is_tv = True
            media_type = 'tv' if is_tv else 'movie'
            pos_ms = entry.get('positionMs', 0)
            dur_ms = entry.get('durationMs', 0)
            defaults = {
                'duration_seconds': pos_ms // 1000,
                'total_duration_seconds': dur_ms // 1000,
                'completed': dur_ms > 0 and (pos_ms / dur_ms) > 0.95,
            }
            # Record the real watch time from the entry (lastUpdated epoch-ms).
            # The web play-history/calendar pages show per-item times, so rows
            # must not all collapse to the sync moment.
            watched = _epoch_ms_to_dt(entry.get('lastUpdated') or entry.get('lastWatchedEpoch') or entry.get('timestamp'))
            if watched is None:
                watched = timezone.now()
            defaults['last_played_at'] = watched
            # Only set title/poster when the entry actually carries them —
            # otherwise leave the existing metadata alone so a TMDB/watch-history
            # backfill isn't clobbered by an empty value on the next sync.
            title_val = entry.get('title', '') or ''
            poster_val = normalize_poster_path(entry.get('posterPath') or entry.get('posterUrl') or '')
            if title_val:
                defaults['title'] = title_val
            if poster_val:
                defaults['poster_path'] = poster_val
            season_number = season if season >= 0 else None
            episode_number = episode if episode >= 0 else None
            lookup_key = (mid, media_type, season_number, episode_number)
            row = by_key.get(lookup_key)
            if row is None:
                row = PlayHistory(
                    user=self.user, tmdb_id=mid, media_type=media_type,
                    season_number=season_number, episode_number=episode_number,
                )
                by_key[lookup_key] = row
                new_rows.append(row)
                for field_name, value in defaults.items():
                    setattr(row, field_name, value)
            else:
                _apply_defaults(row, defaults)

        # --- Watch history -> PlayHistory metadata (title/poster/season/episode) ---
        # The app's watchHistory entries carry the display metadata (title,
        # posterUrl, last season/episode) that playbackProgress entries lack,
        # so fold them into the matching PlayHistory rows (which otherwise end
        # up with empty titles and no posters on the web play-history page).
        for h in (self.watch_history or []):
            if not isinstance(h, dict):
                continue
            h_mid = _int_id(h.get('tmdbId') or h.get('mediaId') or h.get('id'))
            if h_mid is None:
                continue
            h_is_tv = bool(h.get('isTv'))
            h_season = h.get('lastSeasonNumber', h.get('season', -1))
            h_episode = h.get('lastEpisodeNumber', h.get('episode', -1))
            try:
                h_season = int(h_season)
            except (TypeError, ValueError):
                h_season = -1
            try:
                h_episode = int(h_episode)
            except (TypeError, ValueError):
                h_episode = -1
            h_season_final = h_season if h_season >= 0 else None
            h_episode_final = h_episode if h_episode >= 0 else None
            defaults = {
                'title': h.get('title', ''),
                'episode_title': h.get('lastEpisodeName', h.get('episodeTitle', '')),
            }
            # Only set the poster when it normalizes to something usable, so an
            # empty/unusable value from the app can't clobber a good poster.
            poster_val = normalize_poster_path(h.get('posterUrl') or h.get('posterPath') or '')
            if poster_val:
                defaults['poster_path'] = poster_val
            # Real watch time: lastWatchedEpoch (app) or lastUpdated (web path).
            watched_at = _epoch_ms_to_dt(h.get('lastWatchedEpoch') or h.get('lastUpdated'))
            if watched_at is not None:
                defaults['last_played_at'] = watched_at
            # Match an existing row first (exact season/episode, then the base
            # movie/show row) in the in-memory index. The playback-progress
            # loop may have created the row with the wrong media_type (e.g.
            # 'movie' for a TV episode), so also look for rows with the
            # opposite type and fix them.
            h_type = 'tv' if h_is_tv else 'movie'
            other_type = 'movie' if h_type == 'tv' else 'tv'
            row = by_key.get((h_mid, h_type, h_season_final, h_episode_final))
            if row is None and h_season_final is not None:
                row = by_key.get((h_mid, h_type, None, None))
            # Fallback: try the opposite media_type (playback-progress may
            # have stored a TV episode as 'movie').
            if row is None and h_season_final is not None:
                row = by_key.get((h_mid, other_type, h_season_final, h_episode_final))
            if row is None and h_season_final is not None:
                row = by_key.get((h_mid, other_type, None, None))
            if row is None:
                row = PlayHistory(
                    user=self.user, tmdb_id=h_mid, media_type=h_type,
                    season_number=h_season_final, episode_number=h_episode_final,
                )
                by_key[(h_mid, h_type, h_season_final, h_episode_final)] = row
                new_rows.append(row)
                for field_name, value in defaults.items():
                    setattr(row, field_name, value)
            else:
                # Fix wrong media_type so the badge and link are correct.
                if row.media_type != h_type:
                    old_key = (row.tmdb_id, row.media_type,
                               row.season_number, row.episode_number)
                    if by_key.get(old_key) is row:
                        del by_key[old_key]
                    row.media_type = h_type
                    new_key = (row.tmdb_id, row.media_type,
                               row.season_number, row.episode_number)
                    by_key.setdefault(new_key, row)
                    if row.pk is not None:
                        dirty_rows[row.pk] = row
                _apply_defaults(row, defaults)

        # Bulk write everything whose final values differ from the rows we
        # loaded. An entry may be marked dirty mid-loop and then reset by a
        # later entry for the same key, so compare final values here.
        if dirty_rows:
            rows_to_update = []
            for row in dirty_rows.values():
                row.poster_path = clean_poster_path(row.poster_path)
                values = tuple(getattr(row, f) for f in bulk_fields)
                if values != orig_values.get(row.pk):
                    rows_to_update.append(row)
            if rows_to_update:
                PlayHistory.objects.bulk_update(
                    rows_to_update, bulk_fields, batch_size=500)
        if new_rows:
            for row in new_rows:
                row.poster_path = clean_poster_path(row.poster_path)
            db_alias = router.db_for_write(PlayHistory)
            try:
                with transaction.atomic(using=db_alias):
                    PlayHistory.objects.bulk_create(new_rows, batch_size=500)
            except IntegrityError:
                # A concurrent sync inserted one of these keys first; fall
                # back to the duplicate-safe per-row upsert.
                for row in new_rows:
                    upsert_defaults = {
                        f: getattr(row, f) for f in bulk_fields
                        if f != 'media_type'
                    }
                    PlayHistory.update_or_create_unique(
                        defaults=upsert_defaults,
                        user=self.user, tmdb_id=row.tmdb_id,
                        media_type=row.media_type,
                        season_number=row.season_number,
                        episode_number=row.episode_number,
                    )

    def sync_from_web_models(self):
        """Pull web WatchList + PlayHistory into cloud data."""
        from .models import WatchList, PlayHistory
        if not self.user:
            return

        # Items with an active deletion tombstone never flow back up — a web
        # row that predates the deletion must not undo it.
        del_h = set(_active_keys(self.deleted_history))
        del_w = set(_active_keys(self.deleted_watchlist))

        # --- WatchList -> cloud watchlist_ids ---
        web_wl = WatchList.objects.filter(user=self.user)
        cloud_existing = {w.get('mediaId'): w for w in (self.watchlist_ids or []) if isinstance(w, dict)}
        for item in web_wl:
            if del_w and _tid(item.tmdb_id) in del_w:
                continue
            if item.tmdb_id not in cloud_existing:
                cloud_item = {
                    'mediaId': item.tmdb_id,
                    'isTv': item.media_type == 'tv',
                    'title': item.title,
                    'posterPath': item.poster_path or '',
                }
                self.watchlist_ids = (self.watchlist_ids or []) + [cloud_item]
                cloud_existing[item.tmdb_id] = cloud_item

        # --- PlayHistory -> cloud playback_progress ---
        web_history = PlayHistory.objects.filter(user=self.user)
        for h in web_history:
            if del_h and _tid(h.tmdb_id) in del_h:
                continue
            season = h.season_number if h.season_number is not None else -1
            episode = h.episode_number if h.episode_number is not None else -1
            key = f"{'tv' if h.media_type == 'tv' else 'movie'}_{h.tmdb_id}_{season}_{episode}"
            if key not in self.playback_progress:
                self.playback_progress[key] = {
                    'mediaId': h.tmdb_id,
                    'isTv': h.media_type == 'tv',
                    'season': season,
                    'episode': episode,
                    'positionMs': h.duration_seconds * 1000,
                    'durationMs': h.total_duration_seconds * 1000,
                    'title': h.title,
                    'posterPath': h.poster_path or '',
                    'lastUpdated': int(h.last_played_at.timestamp() * 1000) if h.last_played_at else 0,
                }
            else:
                # Update if web has newer data
                existing = self.playback_progress[key]
                existing_pos = existing.get('positionMs', 0)
                new_pos = h.duration_seconds * 1000
                if new_pos > existing_pos:
                    existing['positionMs'] = new_pos
                    existing['durationMs'] = h.total_duration_seconds * 1000
                    existing['title'] = h.title
                    existing['lastUpdated'] = int(h.last_played_at.timestamp() * 1000) if h.last_played_at else 0

        self.data_version += 1
        self.save()


PURPOSE_CHOICES = [
    ('verification', 'Email Verification'),
    ('password_reset', 'Password Reset'),
    ('notification', 'Notifications'),
    ('newsletter', 'Newsletter'),
    ('marketing', 'Marketing'),
    ('transactional', 'Transactional'),
]


class EmailAddress(models.Model):
    """Multiple SMTP email addresses that admin can manage."""
    email = models.EmailField(unique=True)
    display_name = models.CharField(max_length=100, blank=True, default='')
    smtp_host = models.CharField(max_length=100, default='smtp.gmail.com')
    smtp_port = models.IntegerField(default=587)
    smtp_username = models.EmailField(blank=True, default='')
    smtp_password = models.CharField(max_length=200)
    smtp_use_tls = models.BooleanField(default=True)
    purpose = models.CharField(max_length=30, choices=PURPOSE_CHOICES, default='notification')
    is_active = models.BooleanField(default=True)
    is_default = models.BooleanField(default=False, help_text='Default email for its purpose')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-is_default', 'purpose', 'email']
        verbose_name = 'Email Address'
        verbose_name_plural = 'Email Addresses'

    def __str__(self):
        return f"{self.display_name or self.email} ({self.get_purpose_display()})"

    def save(self, *args, **kwargs):
        if self.is_default:
            EmailAddress.objects.filter(purpose=self.purpose, is_default=True).exclude(pk=self.pk).update(is_default=False)
        super().save(*args, **kwargs)

    def get_backend(self):
        from django.core.mail.backends.smtp import EmailBackend
        return EmailBackend(
            host=self.smtp_host,
            port=self.smtp_port,
            username=self.smtp_username or self.email,
            password=self.smtp_password,
            use_tls=self.smtp_use_tls,
            fail_silently=False,
        )


class EmailTemplate(models.Model):
    """Email templates for different email types."""
    PURPOSE_CHOICES = PURPOSE_CHOICES
    name = models.CharField(max_length=100)
    purpose = models.CharField(max_length=30, choices=PURPOSE_CHOICES)
    subject = models.CharField(max_length=255)
    body = models.TextField(help_text='Use {variable} placeholders: {name}, {email}, {link}, {code}')
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['purpose', 'name']
        verbose_name = 'Email Template'
        verbose_name_plural = 'Email Templates'

    def __str__(self):
        return f"{self.name} ({self.get_purpose_display()})"

    def render(self, **kwargs):
        subject = self.subject
        body = self.body
        for key, value in kwargs.items():
            placeholder = '{' + key + '}'
            subject = subject.replace(placeholder, str(value))
            body = body.replace(placeholder, str(value))
        return subject, body


# ---------------------------------------------------------------------------
# User Session / Login Tracker
# ---------------------------------------------------------------------------


class UserSession(models.Model):
    """Track every login with source, IP, device info, and active status."""
    SOURCE_CHOICES = [
        ('web', 'Web'),
        ('android', 'Android'),
        ('ios', 'iOS'),
    ]

    # Cross-DB link (external users DB) — no DB-level constraint.
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='sessions', db_constraint=False)
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default='web')
    ip_address = models.GenericIPAddressField(blank=True, null=True)
    user_agent = models.TextField(blank=True, default='')
    device_model = models.CharField(max_length=200, blank=True, default='')
    os_version = models.CharField(max_length=100, blank=True, default='')
    app_version = models.CharField(max_length=50, blank=True, default='')
    is_active = models.BooleanField(default=True)
    logged_in_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)
    logged_out_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        ordering = ['-logged_in_at']
        indexes = [
            models.Index(fields=['user', 'is_active']),
            models.Index(fields=['user', 'source']),
        ]

    def __str__(self):
        status = 'Active' if self.is_active else 'Offline'
        try:
            name = self.user.username
        except Exception:
            name = f'User #{self.user_id}'
        return f"{name} — {self.source} ({status})"

    def mark_logout(self):
        from django.utils import timezone
        self.is_active = False
        self.logged_out_at = timezone.now()
        self.save(update_fields=['is_active', 'logged_out_at'])

    @classmethod
    def active_count(cls, user):
        return cls.objects.filter(user=user, is_active=True).count()

    @classmethod
    def total_logins(cls, user):
        return cls.objects.filter(user=user).count()

    @classmethod
    def last_source(cls, user):
        last = cls.objects.filter(user=user).order_by('-logged_in_at').first()
        return last.source if last else ''


class UserPageView(models.Model):
    """Track individual page views with time spent per user."""
    PLATFORM_CHOICES = [
        ('web', 'Web Browser'),
        ('android', 'Android App'),
        ('ios', 'iOS App'),
        ('unknown', 'Unknown'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='page_views', null=True, blank=True)
    visitor_id = models.CharField(max_length=100, blank=True, default='', db_index=True)
    path = models.CharField(max_length=500, db_index=True)
    page_title = models.CharField(max_length=255, blank=True, default='')
    platform = models.CharField(max_length=20, choices=PLATFORM_CHOICES, default='web')
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.TextField(blank=True, default='')
    referrer = models.CharField(max_length=500, blank=True, default='')
    time_spent_seconds = models.IntegerField(default=0, help_text='Seconds spent on this page')
    scroll_depth = models.FloatField(default=0, help_text='Max scroll depth percentage (0-100)')
    is_active = models.BooleanField(default=True, help_text='Currently viewing')
    viewed_at = models.DateTimeField(auto_now_add=True, db_index=True)
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-viewed_at']
        indexes = [
            models.Index(fields=['user', 'viewed_at']),
            models.Index(fields=['path', 'viewed_at']),
            models.Index(fields=['platform', 'viewed_at']),
        ]
        verbose_name = 'Page View'
        verbose_name_plural = 'Page Views'

    def __str__(self):
        try:
            user_str = self.user.username if self.user else self.visitor_id[:8]
        except Exception:
            user_str = self.visitor_id[:8] if self.visitor_id else f'User #{self.user_id}'
        return f"{user_str} → {self.path} ({self.time_spent_seconds}s)"

    @classmethod
    def today_views(cls, user=None, platform=None):
        from django.utils import timezone
        today = timezone.localdate()
        qs = cls.objects.filter(viewed_at__date=today)
        if user:
            qs = qs.filter(user=user)
        if platform:
            qs = qs.filter(platform=platform)
        return qs

    @classmethod
    def total_time_today(cls, user=None):
        from django.utils import timezone
        today = timezone.localdate()
        from django.db.models import Sum
        qs = cls.objects.filter(viewed_at__date=today)
        if user:
            qs = qs.filter(user=user)
        result = qs.aggregate(total=Sum('time_spent_seconds'))
        return result['total'] or 0

    @classmethod
    def top_pages(cls, days=7, limit=20):
        from django.utils import timezone
        from django.db.models import Sum, Count
        since = timezone.now() - timezone.timedelta(days=days)
        return (cls.objects.filter(viewed_at__gte=since)
                .values('path', 'page_title')
                .annotate(total_views=Count('id'), total_time=Sum('time_spent_seconds'))
                .order_by('-total_views')[:limit])

    @classmethod
    def platform_stats(cls, days=7):
        from django.utils import timezone
        from django.db.models import Sum, Count
        since = timezone.now() - timezone.timedelta(days=days)
        return (cls.objects.filter(viewed_at__gte=since)
                .values('platform')
                .annotate(total_views=Count('id'), total_time=Sum('time_spent_seconds'))
                .order_by('-total_views'))


class DBRoutingConfig(models.Model):
    """Controls whether user data goes to local or external database."""
    use_external_db = models.BooleanField(
        default=False,
        help_text='Route user data (users, watchlist, play history, etc.) to the external database configured in DB Connections'
    )
    auto_migrate_on_switch = models.BooleanField(
        default=True,
        help_text='Automatically migrate existing user data when switching databases'
    )
    last_migrated_at = models.DateTimeField(null=True, blank=True)
    last_migration_status = models.CharField(max_length=20, choices=[
        ('success', 'Success'),
        ('failed', 'Failed'),
        ('pending', 'Pending'),
    ], default='pending')
    last_migration_message = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'DB Routing Config'
        verbose_name_plural = 'DB Routing Config'

    def __str__(self):
        db = 'External' if self.use_external_db else 'Local'
        return f"User data storage: {db}"

    @property
    def external_db_ready(self):
        """Check if there's an active+default DBConnectionConfig ready."""
        return DBConnectionConfig.objects.filter(is_active=True, is_default=True).exists()

    @classmethod
    def get_config(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class DBConnectionConfig(models.Model):
    """External database connection configuration managed by admin.
    The actual connection file is written to server_config.py (VM-local only)."""
    DB_TYPE_CHOICES = [
        ('mysql', 'MySQL / MariaDB'),
        ('oracle', 'Oracle'),
        ('postgresql', 'PostgreSQL'),
        ('mssql', 'MS SQL Server'),
        ('sqlite', 'SQLite'),
    ]

    name = models.CharField(max_length=100, help_text='Friendly name for this connection')
    db_type = models.CharField(max_length=20, choices=DB_TYPE_CHOICES, default='mysql')
    host = models.CharField(max_length=255, default='127.0.0.1', help_text='IP address or hostname (use 127.0.0.1 for VM-local)')
    port = models.IntegerField(default=3306, help_text='Database port')
    database_name = models.CharField(max_length=255, default='', help_text='Database name')
    username = models.CharField(max_length=255, default='', help_text='Database username')
    password = models.CharField(max_length=255, default='', help_text='Database password')
    extra_params = models.JSONField(default=dict, blank=True, help_text='Extra connection params as JSON, e.g. {"charset": "utf8mb4"}')
    is_active = models.BooleanField(default=True, help_text='Only one connection can be active at a time')
    is_default = models.BooleanField(default=False, help_text='Use as the default external DB connection')
    last_tested_at = models.DateTimeField(null=True, blank=True)
    last_test_status = models.CharField(max_length=20, choices=[
        ('success', 'Success'),
        ('failed', 'Failed'),
        ('untested', 'Untested'),
    ], default='untested')
    last_test_message = models.TextField(blank=True, default='')
    notes = models.TextField(blank=True, default='', help_text='Admin notes')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-is_default', '-is_active', 'name']
        verbose_name = 'DB Connection Config'
        verbose_name_plural = 'DB Connection Configs'

    def __str__(self):
        return f"{self.name} ({self.get_db_type_display()} @ {self.host}:{self.port})"

    def get_engine_string(self):
        engines = {
            'mysql': 'django.db.backends.mysql',
            'oracle': 'django.db.backends.oracle',
            'postgresql': 'django.db.backends.postgresql',
            'mssql': 'django.db.backends.mssql',
            'sqlite': 'django.db.backends.sqlite3',
        }
        return engines.get(self.db_type, 'django.db.backends.mysql')

    def test_connection(self):
        """Test the database connection and return (success, message)."""
        from django.utils import timezone
        try:
            if self.db_type == 'mysql':
                import MySQLdb
                conn = MySQLdb.connect(
                    host=self.host,
                    port=self.port,
                    user=self.username,
                    passwd=self.password,
                    db=self.database_name or None,
                    connect_timeout=10,
                    **self.extra_params,
                )
                cursor = conn.cursor()
                cursor.execute('SELECT 1')
                result = cursor.fetchone()
                cursor.close()
                conn.close()
                self.last_tested_at = timezone.now()
                self.last_test_status = 'success'
                self.last_test_message = f'Connected successfully. Query returned: {result[0]}'
                if self.pk:
                    self.save(update_fields=['last_tested_at', 'last_test_status', 'last_test_message'])
                return True, self.last_test_message

            elif self.db_type == 'oracle':
                import oracledb
                dsn = oracledb.makedsn(self.host, self.port, service_name=self.database_name)
                conn = oracledb.connect(user=self.username, password=self.password, dsn=dsn)
                cursor = conn.cursor()
                cursor.execute('SELECT 1 FROM DUAL')
                result = cursor.fetchone()
                cursor.close()
                conn.close()
                self.last_tested_at = timezone.now()
                self.last_test_status = 'success'
                self.last_test_message = f'Connected successfully. Query returned: {result[0]}'
                if self.pk:
                    self.save(update_fields=['last_tested_at', 'last_test_status', 'last_test_message'])
                return True, self.last_test_message

            elif self.db_type == 'postgresql':
                import psycopg2
                conn = psycopg2.connect(
                    host=self.host,
                    port=self.port,
                    user=self.username,
                    password=self.password,
                    dbname=self.database_name or 'postgres',
                    connect_timeout=10,
                )
                conn.close()
                self.last_tested_at = timezone.now()
                self.last_test_status = 'success'
                self.last_test_message = 'Connected successfully.'
                if self.pk:
                    self.save(update_fields=['last_tested_at', 'last_test_status', 'last_test_message'])
                return True, self.last_test_message

            elif self.db_type == 'sqlite':
                import sqlite3
                conn = sqlite3.connect(self.database_name or ':memory:', timeout=10)
                cursor = conn.cursor()
                cursor.execute('SELECT 1')
                result = cursor.fetchone()
                cursor.close()
                conn.close()
                self.last_tested_at = timezone.now()
                self.last_test_status = 'success'
                self.last_test_message = f'Connected successfully. Query returned: {result[0]}'
                if self.pk:
                    self.save(update_fields=['last_tested_at', 'last_test_status', 'last_test_message'])
                return True, self.last_test_message

            else:
                msg = f'Unsupported database type: {self.db_type}'
                self.last_tested_at = timezone.now()
                self.last_test_status = 'failed'
                self.last_test_message = msg
                if self.pk:
                    self.save(update_fields=['last_tested_at', 'last_test_status', 'last_test_message'])
                return False, msg

        except ImportError as e:
            msg = f'Missing driver package: {e}'
            self.last_tested_at = timezone.now()
            self.last_test_status = 'failed'
            self.last_test_message = msg
            if self.pk:
                self.save(update_fields=['last_tested_at', 'last_test_status', 'last_test_message'])
            return False, msg
        except Exception as e:
            msg = f'Connection failed: {e}'
            self.last_tested_at = timezone.now()
            self.last_test_status = 'failed'
            self.last_test_message = msg
            if self.pk:
                self.save(update_fields=['last_tested_at', 'last_test_status', 'last_test_message'])
            return False, msg

    def write_server_config(self):
        """Write connection info to a server_config.py file (VM-local only).
        This file is only accessible from the server itself."""
        import os, json
        config_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'server_config.py')
        config_data = {
            'ENGINE': self.get_engine_string(),
            'NAME': self.database_name,
            'USER': self.username,
            'PASSWORD': self.password,
            'HOST': self.host,
            'PORT': str(self.port),
        }
        if self.extra_params:
            config_data.update(self.extra_params)
        content = (
            '# Auto-generated by NewMovies Admin. DO NOT EDIT MANUALLY.\n'
            '# This file is only accessible from the VM itself.\n'
            '# Last updated: ' + str(self.updated_at) + '\n\n'
            'DB_CONFIG = ' + json.dumps(config_data, indent=4) + '\n'
        )
        with open(config_path, 'w') as f:
            f.write(content)
        os.chmod(config_path, 0o600)  # Owner read/write only
        return config_path

    def save(self, *args, **kwargs):
        if self.is_default:
            DBConnectionConfig.objects.filter(is_default=True).exclude(pk=self.pk).update(is_default=False)
        if self.is_active:
            DBConnectionConfig.objects.filter(is_active=True).exclude(pk=self.pk).update(is_active=False)
        super().save(*args, **kwargs)
        # Write server_config.py whenever saved
        if self.is_active and self.is_default:
            try:
                self.write_server_config()
            except Exception:
                pass


class EmailSendLog(models.Model):
    """One outbound mail — row per recipient, and the mail centre's outbox.

    Two shapes share this table. A transactional send (verification, password
    reset, a test) writes one row after the attempt, as it always did. A mail
    centre campaign writes every row *before* sending, all sharing a ``batch``
    key, so a recipient whose mail never left stays ``pending`` with its error
    string instead of vanishing — that is what makes a retry possible.

    ``delivered`` is only ever set for in-app messages (the app fetching one),
    and ``read`` for mail once the tracking pixel in the HTML body is hit.
    """
    STATUS_PENDING = 'pending'
    STATUS_SENT = 'sent'
    STATUS_DELIVERED = 'delivered'
    STATUS_READ = 'read'
    STATUS_FAILED = 'failed'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_SENT, 'Sent'),
        (STATUS_DELIVERED, 'Delivered'),
        (STATUS_READ, 'Read'),
        (STATUS_FAILED, 'Failed'),
    ]

    # Cross-DB link (external users DB vs default config) — no DB-level constraint.
    address = models.ForeignKey('EmailAddress', on_delete=models.SET_NULL, null=True, blank=True, help_text='SMTP address used', db_constraint=False)
    recipient = models.EmailField(help_text='Recipient email address')
    subject = models.CharField(max_length=500)
    purpose = models.CharField(max_length=30, choices=PURPOSE_CHOICES, default='notification')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING)
    error_message = models.TextField(blank=True, default='')
    # Campaign identity: rows written by one compose share it, so the detail
    # page, the retry and the CSV export all work from one key. '' means the
    # row came from a transactional send and is not part of a campaign.
    batch = models.CharField(max_length=40, blank=True, default='', db_default='', db_index=True)
    # The message itself, kept so the mail centre can show what was sent. The
    # transactional paths never fill it; only campaigns do.
    body = models.TextField(blank=True, default='', db_default='')
    audience = models.CharField(max_length=20, blank=True, default='', db_default='')
    # 1x1-pixel token, one per mail: hitting it is the only honest "read"
    # signal an SMTP box can give us.
    track_token = models.CharField(max_length=64, blank=True, default='', db_default='', db_index=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    read_at = models.DateTimeField(null=True, blank=True)
    # Cross-DB link (external users DB vs default auth) — no DB-level constraint.
    sent_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, help_text='Admin who triggered it', db_constraint=False)
    source = models.CharField(max_length=20, choices=[
        ('test_mail', 'Test Mail'),
        ('verification', 'Email Verification'),
        ('password_reset', 'Password Reset'),
        ('notification', 'Notification'),
        ('api', 'API'),
    ], default='test_mail')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Email Send Log'
        verbose_name_plural = 'Email Send Logs'

    def __str__(self):
        return f"{self.status}: {self.subject} → {self.recipient} ({self.created_at})"


class CinePlayerConfig(models.Model):
    """Global settings for the CinePlayer browser-based extractor."""
    enabled = models.BooleanField(default=True, help_text='Enable CinePlayer as a server option')
    gateway_url = models.URLField(
        default='http://127.0.0.1:8787',
        help_text='Cinevault gateway URL (port 8787)'
    )
    invite_code = models.CharField(
        max_length=50, default='209173008',
        help_text='Referral invite code for new device registrations'
    )
    share_url = models.URLField(
        default='https://c53l.1zor.com/sharex/moviein/index_fb3000.html',
        help_text='Share/invite landing URL (fired on first device visit)'
    )
    referrer_links = models.JSONField(
        default=list, blank=True,
        help_text='List of referrer URLs for the share link (cycle through these)'
    )
    description = models.TextField(
        blank=True, default='',
        help_text='Admin note describing this CinePlayer instance'
 )
    # SEO / content
    site_title = models.CharField(max_length=200, default='CinePlayer', help_text='Title shown on the CinePlayer page')
    site_subtitle = models.CharField(max_length=300, blank=True, default='', help_text='Subtitle/tagline')
    poster_url = models.URLField(blank=True, default='', help_text='Default poster for unresolved titles')
    # Playback settings
    auto_play = models.BooleanField(default=True, help_text='Auto-play on page load')
    show_next_episode = models.BooleanField(default=True, help_text='Show Next Episode button for series')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'CinePlayer Configuration'
        verbose_name_plural = 'CinePlayer Configuration'

    def __str__(self):
        return f"CinePlayer ({'Enabled' if self.enabled else 'Disabled'})"

    @classmethod
    def get_config(cls):
        """Return the singleton config, creating it if needed."""
        config, _ = cls.objects.get_or_create(
            id=1,
            defaults={
                'enabled': True,
                'gateway_url': 'http://127.0.0.1:8787',
                'invite_code': '209173008',
                'share_url': 'https://c53l.1zor.com/sharex/moviein/index_fb3000.html',
                'referrer_links': [
                    'https://moviein.ajfysu.com/',
                    'https://c53l.1zor.com/sharex/moviein/',
                ],
                'site_title': 'CinePlayer',
                'site_subtitle': 'Stream movies and series in your browser',
            }
        )
        return config


class DeviceIdentity(models.Model):
    """Link a user's email to their browser machine ID for cineplayer playback.

    When a registered user visits the cineplayer or movie detail pages,
    their browser generates a machine ID (cinevault.did in localStorage).
    This model stores the mapping so the same device identity is reused
    across sessions and the user's play history is linked to their account.
    """
    email = models.EmailField(db_index=True)
    user = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='device_identities', db_constraint=False
    )
    machine_id = models.CharField(
        max_length=100, unique=True,
        help_text='Browser alias (cinevault.did localStorage value)'
    )
    device_id = models.CharField(
        max_length=100, blank=True, default='',
        help_text='16-hex device_id mapped by the cinevault gateway'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-last_seen_at']
        indexes = [
            models.Index(fields=['email', 'last_seen_at']),
        ]

    def __str__(self):
        return f"{self.email} ↔ {self.machine_id}"

    @classmethod
    def link(cls, email, machine_id, device_id=''):
        """Link or update a machine ID to an email."""
        user = User.objects.filter(email=email).first()
        obj, created = cls.objects.update_or_create(
            machine_id=machine_id,
            defaults={
                'email': email,
                'user': user,
                'device_id': device_id,
            }
        )
        return obj


class ErrorLog(models.Model):
    """Every failed response (4xx/5xx), from the Android API and from normal pages.

    Persisted so errors survive restarts and are visible no matter which
    gunicorn worker served the request. Rows are pruned to the newest
    api_errors.MAX_ROWS so bot 404 traffic cannot grow the table without bound.

    Request bodies are deliberately never stored — they can contain passwords.
    """

    KIND_API = 'api'
    KIND_SERVER = 'server'
    KIND_CHOICES = [
        (KIND_API, 'API'),
        (KIND_SERVER, 'Server'),
    ]

    created_at = models.DateTimeField(auto_now_add=True)
    kind = models.CharField(max_length=10, choices=KIND_CHOICES, default=KIND_SERVER)
    status_code = models.PositiveIntegerField(default=500)
    view_name = models.CharField(max_length=120, blank=True, default='')
    method = models.CharField(max_length=10, blank=True, default='')
    path = models.CharField(max_length=500, blank=True, default='')
    query = models.CharField(max_length=500, blank=True, default='')
    client_ip = models.CharField(max_length=64, blank=True, default='')
    username = models.CharField(max_length=150, blank=True, default='')
    user_agent = models.CharField(max_length=300, blank=True, default='')
    error_type = models.CharField(max_length=160, blank=True, default='')
    message = models.TextField(blank=True, default='')
    traceback = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['-created_at'], name='errorlog_created_idx'),
            models.Index(fields=['kind', '-created_at'], name='errorlog_kind_idx'),
            models.Index(fields=['status_code', '-created_at'], name='errorlog_status_idx'),
        ]

    def __str__(self):
        return f'[{self.status_code}] {self.method} {self.path}'


class SuppressedRequest(models.Model):
    """Machine refusals, counted instead of logged one row each.

    A crawler POSTing to an Ajax endpoint without a CSRF token gets the 403 it
    deserves, and a scanner poking the sync endpoint with GET gets a 405 — both
    are the security working, not a fault. They used to land in ErrorLog like a
    real exception, and at ~3,900 a day they buried the eight actual 500s.

    Volume still matters (is someone hammering us?), so it is kept as one row
    per day/status/family/path with a count rather than one row per request.
    """

    day = models.DateField(db_index=True)
    status_code = models.PositiveIntegerField(default=403)
    family = models.CharField(max_length=16, default='bot', db_index=True)
    path = models.CharField(max_length=300, blank=True, default='')
    hits = models.PositiveIntegerField(default=0)
    last_seen_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('day', 'status_code', 'family', 'path')
        ordering = ['-day', '-hits']
        indexes = [models.Index(fields=['-day'], name='suppressed_day_idx')]
        verbose_name = 'Suppressed request'
        verbose_name_plural = 'Suppressed requests'

    def __str__(self):
        return '%s %s %s x%d' % (self.day, self.status_code, self.path, self.hits)


class RequestLog(models.Model):
    """Every incoming request — page views, Ajax calls and Android API hits.

    Unlike ErrorLog (which only keeps failed 4xx/5xx responses), this records
    successful traffic too so the admin can see who is hitting the site, which
    page they asked for, with which HTTP method, from what IP, and how long the
    response took. Rows are pruned to the newest request_log.MAX_ROWS so busy
    days cannot grow the table without bound.

    For API/Ajax calls the request parameters are stored in request_body with
    sensitive fields masked; page and admin traffic keeps metadata only.
    """

    CAT_PAGE = 'page'
    CAT_API = 'api'
    CAT_ADMIN = 'admin'
    CATEGORY_CHOICES = [
        (CAT_PAGE, 'Page'),
        (CAT_API, 'API / Ajax'),
        (CAT_ADMIN, 'Admin'),
    ]

    created_at = models.DateTimeField(auto_now_add=True)
    category = models.CharField(max_length=10, choices=CATEGORY_CHOICES, default=CAT_PAGE)
    method = models.CharField(max_length=10, blank=True, default='')
    path = models.CharField(max_length=500, blank=True, default='')
    query = models.CharField(max_length=500, blank=True, default='')
    status_code = models.PositiveIntegerField(default=200)
    client_ip = models.CharField(max_length=64, blank=True, default='')
    username = models.CharField(max_length=150, blank=True, default='')
    user_agent = models.CharField(max_length=300, blank=True, default='')
    referer = models.CharField(max_length=500, blank=True, default='')
    view_name = models.CharField(max_length=120, blank=True, default='')
    duration_ms = models.PositiveIntegerField(default=0)
    # API/Ajax request parameters (JSON or form), sensitive fields masked.
    request_body = models.TextField(blank=True, default='')
    # Response body size in bytes (from Content-Length when available).
    response_size = models.PositiveIntegerField(default=0)
    # Engagement for page views, reported by the browser after the visit:
    # active time spent on the page and how many clicks the visitor made.
    time_on_page_ms = models.PositiveIntegerField(default=0)
    click_count = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['-created_at'], name='reqlog_created_idx'),
            models.Index(fields=['category', '-created_at'], name='reqlog_cat_idx'),
            models.Index(fields=['method', '-created_at'], name='reqlog_method_idx'),
            models.Index(fields=['status_code', '-created_at'], name='reqlog_status_idx'),
        ]

    def __str__(self):
        return f'{self.method} {self.path} -> {self.status_code}'


class RequestLogRollup(models.Model):
    """One hour of request-log history, kept after the raw rows are pruned.

    RequestLog keeps only its newest ``request_log.MAX_ROWS`` rows — at busy
    hours that is a day of traffic at most. This table holds the hourly summary
    that outlives it: the request-log page's error trend and any future "what am
    I actually losing" question read from here once the raw rows are gone.

    A row is written by ``manage.py rollup_request_log`` for hours that have
    already finished, per category and path, so a bucket is only ever created
    once and re-running the command is safe.
    """

    bucket_start = models.DateTimeField()
    category = models.CharField(max_length=10, choices=RequestLog.CATEGORY_CHOICES,
                                default=RequestLog.CAT_PAGE)
    path = models.CharField(max_length=500, blank=True, default='')
    hits = models.PositiveIntegerField(default=0)
    # 4xx + 5xx responses in the hour.
    errors = models.PositiveIntegerField(default=0)
    avg_ms = models.PositiveIntegerField(default=0)
    p95_ms = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['-bucket_start']
        verbose_name = 'Request log rollup'
        verbose_name_plural = 'Request log rollups'
        constraints = [
            models.UniqueConstraint(fields=['bucket_start', 'category', 'path'],
                                    name='reqrollup_bucket_uniq'),
        ]
        indexes = [
            models.Index(fields=['-bucket_start'], name='reqrollup_start_idx'),
            models.Index(fields=['bucket_start', 'category'], name='reqrollup_cat_idx'),
        ]

    def __str__(self):
        return f'{self.bucket_start:%Y-%m-%d %H}:00 {self.category} {self.path} ({self.hits})'


class RequestLogPreset(models.Model):
    """A named, saved Request Log view (filters + sort) for one-click reuse.

    ``query`` is the URL query string of the view (e.g.
    ``view=table&category=api&status=5xx``), so a preset is also just a
    shareable/bookmarkable link. Seeded presets have ``is_system`` set.
    """

    name = models.CharField(max_length=120)
    query = models.CharField(max_length=1000, blank=True, default='')
    is_system = models.BooleanField(default=False)
    owner = models.CharField(max_length=150, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-is_system', 'name']

    def __str__(self):
        return self.name
class ApkDownload(models.Model):
    """One record per APK download, so the admin can see who took the app.

    The downloader's IP is kept so it can later be matched against requests
    arriving at the app's API (see AndroidApp endpoint): when the same IP shows
    up, the download is flagged ``opened_app`` — i.e. the app was launched.
    """

    android_app = models.ForeignKey(
        AndroidApp, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='apk_downloads',
    )
    app_slug = models.CharField(max_length=255, blank=True, default='')
    file_name = models.CharField(max_length=500, blank=True, default='')
    ip_address = models.GenericIPAddressField(blank=True, null=True)
    user_agent = models.CharField(max_length=500, blank=True, default='')
    referer = models.CharField(max_length=500, blank=True, default='')
    downloaded_at = models.DateTimeField(auto_now_add=True)

    # Filled in when the app is later seen calling the API from the same IP.
    opened_app = models.BooleanField(default=False)
    opened_at = models.DateTimeField(blank=True, null=True)
    device_user_id = models.CharField(max_length=255, blank=True, default='')
    device_model = models.CharField(max_length=255, blank=True, default='')
    os_version = models.CharField(max_length=50, blank=True, default='')
    build_identifier = models.CharField(max_length=255, blank=True, default='')

    class Meta:
        ordering = ['-downloaded_at']
        verbose_name = 'APK Download'
        verbose_name_plural = 'APK Downloads'
        indexes = [
            models.Index(fields=['-downloaded_at'], name='apkdl_created_idx'),
            models.Index(fields=['ip_address'], name='apkdl_ip_idx'),
            models.Index(fields=['android_app', '-downloaded_at'], name='apkdl_app_idx'),
        ]

    def __str__(self):
        return f'{self.file_name or self.app_slug} @ {self.ip_address or "unknown"}'


class AdminAuditLog(models.Model):
    """One row per admin action, so the dashboard can show a single timeline.

    Blocking a user, wiping a user's cloud data, switching the bot profile on
    and changing settings each leave a row here: who did it, what they did it
    to, when, and from which address. The page built on it (core.audit) is the
    answer to "who changed this?" — one timeline for every admin action.

    Rows live on the default (sqlite) database, like RequestLog.
    """

    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    username = models.CharField(max_length=150, blank=True, default='', db_index=True)
    action = models.CharField(max_length=40, blank=True, default='', db_index=True)
    target = models.CharField(max_length=300, blank=True, default='')
    detail = models.TextField(blank=True, default='')
    ip_address = models.CharField(max_length=64, blank=True, default='')

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Admin action'
        verbose_name_plural = 'Admin actions'
        indexes = [models.Index(fields=['-created_at'], name='audit_created_idx')]

    def __str__(self):
        return f'{self.username or "?"} {self.action} {self.target}'[:120]


class AlertRecipient(models.Model):
    """One address that receives the health alerts.

    Kept separate from the site's user accounts: an alert goes to whoever
    watches the server, not necessarily to a signed-in admin, and the operator
    can add as many addresses as they like.
    """

    email = models.EmailField(unique=True)
    name = models.CharField(max_length=100, blank=True, default='')
    # Which checks this address should hear about: a comma-separated list of
    # the check keys (5xx, disk, workers). Empty means every check — the
    # default, so an address added without thinking keeps working.
    checks = models.CharField(
        max_length=60, blank=True, default='',
        help_text="Comma-separated check keys (5xx, disk, workers). Empty = all checks.")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def check_list(self):
        """The check keys this recipient is routed to (empty = all)."""
        return [k.strip() for k in (self.checks or '').split(',') if k.strip()]

    def wants(self, keys):
        """True when this address should receive an alert for ``keys``."""
        mine = self.check_list
        if not mine:
            return True
        return bool(set(mine) & set(keys))

    class Meta:
        ordering = ['email']
        verbose_name = 'Alert recipient'
        verbose_name_plural = 'Alert recipients'

    def __str__(self):
        return self.email


class AlertSettings(models.Model):
    """Singleton: what the health watch looks at, and where it reports.

    Three checks: the 5xx rate over a short window, free disk space, and
    whether the gunicorn workers are still alive. Each can be switched off,
    and each has its own threshold. A fourth, not switchable here, watches the
    expiry date of the TLS certificate nginx serves (settings.HEALTH_CERT_PATHS)
    and reports under the check key ``cert``, which recipients can route to
    like any other. Delivery is by email (to the
    AlertRecipient rows, through the SMTP settings the site already uses) and
    optionally by Telegram, using a bot token and chat id the admin supplies.
    """

    _SINGLETON_CACHE_KEY = 'alertsettings_row_v1'

    enabled = models.BooleanField(default=True, help_text='Run the checks at all')

    check_5xx = models.BooleanField(default=True)
    five_xx_threshold = models.FloatField(
        default=2.0, help_text='Alert when more than this percentage of recent requests failed with 5xx')
    five_xx_window_minutes = models.PositiveIntegerField(
        default=15, help_text='How many minutes of traffic the 5xx rate looks at')

    check_disk = models.BooleanField(default=True)
    disk_threshold = models.PositiveIntegerField(
        default=85, help_text='Alert when the disk is this percentage full')

    check_workers = models.BooleanField(default=True)
    min_workers = models.PositiveIntegerField(
        default=2, help_text='Alert when fewer gunicorn processes than this are running')

    notify_email = models.BooleanField(default=True)
    notify_telegram = models.BooleanField(default=False)
    telegram_bot_token = models.CharField(max_length=200, blank=True, default='')
    telegram_chat_id = models.CharField(max_length=100, blank=True, default='')

    repeat_minutes = models.PositiveIntegerField(
        default=30, help_text='Do not repeat the same alert more often than this')

    # Quiet hours: no delivery inside this window (incidents are still
    # recorded, so nothing is lost — the mail simply waits until morning).
    quiet_start = models.CharField(
        max_length=5, blank=True, default='',
        help_text="Start of quiet hours, 24h HH:MM (e.g. 23:00). Empty = none.")
    quiet_end = models.CharField(
        max_length=5, blank=True, default='',
        help_text="End of quiet hours, 24h HH:MM (e.g. 07:00). Empty = none.")

    class Meta:
        verbose_name = 'Alert settings'
        verbose_name_plural = 'Alert settings'

    def __str__(self):
        return 'Alert settings'

    @classmethod
    def get_settings(cls):
        cache_key = cls._SINGLETON_CACHE_KEY
        try:
            cached = cache.get(cache_key)
        except Exception:
            cached = None
        if cached is not None:
            return cached
        row = cls.objects.first()
        if row is None:
            try:
                row, _ = cls.objects.get_or_create(pk=1)
            except Exception:
                return cls()
        try:
            cache.set(cache_key, row, 60)
        except Exception:
            pass
        return row

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)
        try:
            cache.delete(self._SINGLETON_CACHE_KEY)
        except Exception:
            pass


class AlertIncident(models.Model):
    """One health problem, from the moment it appeared until it cleared.

    Alerts are emails that can be missed or throttled; the incident is the
    record that stays. Each check key (5xx, disk, workers) has at most one
    open row: while the check keeps failing the row is updated and its
    occurrence count grows, and the first passing run closes it. An admin can
    acknowledge it so the next person looking knows someone is on it.
    """

    CHECK_CHOICES = [('5xx', 'Server errors'), ('disk', 'Disk space'),
                     ('workers', 'Gunicorn workers')]

    check_key = models.CharField(max_length=20, choices=CHECK_CHOICES)
    title = models.CharField(max_length=120)
    detail = models.TextField(blank=True, default='')
    opened_at = models.DateTimeField(default=timezone.now)
    last_seen_at = models.DateTimeField(default=timezone.now)
    resolved_at = models.DateTimeField(null=True, blank=True)
    acknowledged_at = models.DateTimeField(null=True, blank=True)
    acknowledged_by = models.CharField(max_length=150, blank=True, default='')
    occurrences = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ['-opened_at']
        verbose_name = 'Alert incident'
        verbose_name_plural = 'Alert incidents'
        indexes = [models.Index(fields=['check_key', 'resolved_at'])]

    @property
    def is_open(self):
        return self.resolved_at is None

    @property
    def duration(self):
        """How long it has been running (open or closed)."""
        end = self.resolved_at or timezone.now()
        return end - self.opened_at

    def __str__(self):
        return '%s since %s' % (self.check_key, self.opened_at.strftime('%Y-%m-%d %H:%M'))


class HealthCheckAck(models.Model):
    """A data-health check an operator has dismissed for a day.

    The check keeps reporting its own count; this only tells the sidebar badge
    that someone has already looked and does not need reminding again yet.
    """
    slug = models.CharField(max_length=32, unique=True)
    acknowledged_at = models.DateTimeField(db_index=True)
    acknowledged_by = models.CharField(max_length=150, blank=True, default='')

    class Meta:
        verbose_name = 'Health check dismissal'
        verbose_name_plural = 'Health check dismissals'

    def __str__(self):
        return f'{self.slug} until {self.acknowledged_at:%Y-%m-%d %H:%M}'


class ScheduledJob(models.Model):
    """When a cron job last ran, so a job that stopped firing is noticed.

    Every crontab line records its own run (``manage.py job_beat <name>``,
    given that command's exit status), and the health check compares the
    timestamp with the job's own interval. A heartbeat is the only way to see a
    job that *did not run at all*: nothing in the database changes when a
    command never starts, so a missing or stale stamp is the signal.
    """
    name = models.CharField(max_length=64, unique=True)
    label = models.CharField(max_length=120, blank=True, default='')
    last_run_at = models.DateTimeField(null=True, blank=True)
    last_status = models.IntegerField(default=0)
    last_ok = models.BooleanField(default=True)
    runs = models.PositiveIntegerField(default=0)
    failures = models.PositiveIntegerField(default=0)
    last_detail = models.CharField(max_length=255, blank=True, default='')

    class Meta:
        ordering = ['name']
        verbose_name = 'Scheduled job'
        verbose_name_plural = 'Scheduled jobs'

    def __str__(self):
        return '%s (%s)' % (self.name, self.last_run_at or 'never')


class AppNotification(models.Model):
    """A message (with an optional link) sent to app users.

    The audience is expanded when the message is sent and one
    ``AppNotificationRecipient`` row is written per user, so the admin page can
    report delivered/read counts per person afterwards. A notification stays
    readable in the app until it is switched off here.
    """
    AUDIENCE_ALL = 'all'
    AUDIENCE_SUBSCRIBED = 'subscribed'
    AUDIENCE_UNSUBSCRIBED = 'unsubscribed'
    AUDIENCE_SELECTED = 'selected'
    AUDIENCE_CHOICES = [
        (AUDIENCE_ALL, 'All users'),
        (AUDIENCE_SUBSCRIBED, 'Subscribed users'),
        (AUDIENCE_UNSUBSCRIBED, 'Unsubscribed users'),
        (AUDIENCE_SELECTED, 'Selected users'),
    ]

    title = models.CharField(max_length=200)
    body = models.TextField(blank=True, default='')
    link_url = models.CharField(max_length=500, blank=True, default='')
    audience = models.CharField(max_length=20, choices=AUDIENCE_CHOICES,
                                default=AUDIENCE_ALL)
    app = models.ForeignKey('AndroidApp', null=True, blank=True,
                            on_delete=models.SET_NULL, related_name='notifications')
    is_active = models.BooleanField(default=True)
    created_by = models.CharField(max_length=150, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    recipients_total = models.PositiveIntegerField(default=0)
    # A correction points at the message it fixes, so the pair reads as one
    # story instead of two unrelated sends.
    corrects = models.ForeignKey('self', null=True, blank=True,
                                 on_delete=models.SET_NULL,
                                 related_name='corrections')
    # Who last changed the text, and when. The previous wording is kept in
    # ``NotificationRevision``; this is the credit (and the blame) for the
    # current one.
    edited_at = models.DateTimeField(null=True, blank=True)
    edited_by = models.CharField(max_length=150, blank=True, default='',
                                 db_default='')
    # Deleting a notification removes it from the app without destroying the
    # record: it moves to the queue page's Deleted list with who removed it,
    # and can be put back. Nothing is ever lost here.
    deleted_at = models.DateTimeField(null=True, blank=True, db_index=True)
    deleted_by = models.CharField(max_length=150, blank=True, default='',
                                  db_default='')

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'App notification'
        verbose_name_plural = 'App notifications'

    def __str__(self):
        return self.title

    @property
    def is_deleted(self):
        return self.deleted_at is not None

    @property
    def delivered_count(self):
        return self.recipients.exclude(delivered_at=None).count()

    @property
    def read_count(self):
        return self.recipients.exclude(read_at=None).count()

    @property
    def link_name(self):
        """The link under its short name (``app.apk``, ``example.com``)."""
        from .linktext import link_label
        return link_label(self.link_url)


class AppNotificationRecipient(models.Model):
    """One user's copy of a notification, with its delivery and read state."""
    notification = models.ForeignKey(AppNotification, on_delete=models.CASCADE,
                                     related_name='recipients')
    email = models.EmailField(db_index=True)
    device_id = models.CharField(max_length=100, blank=True, default='')
    delivered_at = models.DateTimeField(null=True, blank=True)
    read_at = models.DateTimeField(null=True, blank=True)
    read_count = models.PositiveIntegerField(default=0)
    # The token behind this person's tracked link. One per recipient, so a
    # click is attributed to the reader and never to an address in the URL.
    link_token = models.CharField(max_length=64, blank=True, default='',
                                  db_default='', db_index=True)

    class Meta:
        ordering = ['email']
        unique_together = ('notification', 'email')
        verbose_name = 'Notification recipient'
        verbose_name_plural = 'Notification recipients'
        indexes = [models.Index(fields=['notification', 'read_at'])]

    def __str__(self):
        return '%s -> %s' % (self.notification_id, self.email)


class NotificationLinkClick(models.Model):
    """One tap on a notification's link, attributed to a recipient.

    Reads only prove a message was seen; the link is what the message was for.
    Each recipient row carries its own single-use token, so a click is counted
    for the person it belongs to without putting an address in the URL.
    """
    notification = models.ForeignKey('AppNotification', on_delete=models.CASCADE,
                                     related_name='link_clicks')
    email = models.EmailField(db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Notification link click'
        verbose_name_plural = 'Notification link clicks'

    def __str__(self):
        return '%s -> %s' % (self.notification_id, self.email)


class UserMessage(models.Model):
    """A message a user writes to the admin from the app inbox.

    Two shapes land here: a reply to one of the admin's notifications (``kind``
    is ``reply`` and ``notification`` is set) and a plain suggestion the user
    types from the inbox. Guests are allowed, so ``email`` is empty for a device
    that has not signed in; the app then fetches its thread by ``device_id`` and
    the admin answers the device instead of an address.

    The admin's answer is kept on the row (``reply_body``) so the app can show
    it inline, and for a signed-in user it is also delivered as a notification
    (see ``user_messages_admin``) so it arrives the same way every other message
    does.
    """
    KIND_SUGGESTION = 'suggestion'
    KIND_REPLY = 'reply'
    KIND_CHOICES = [
        (KIND_SUGGESTION, 'Suggestion'),
        (KIND_REPLY, 'Reply'),
    ]

    app = models.ForeignKey('AndroidApp', null=True, blank=True,
                            on_delete=models.SET_NULL, related_name='user_messages')
    notification = models.ForeignKey('AppNotification', null=True, blank=True,
                                     on_delete=models.SET_NULL, related_name='user_messages')
    email = models.EmailField(blank=True, default='', db_index=True)
    device_id = models.CharField(max_length=100, blank=True, default='', db_index=True)
    device_type = models.CharField(max_length=10, blank=True, default='')
    kind = models.CharField(max_length=20, choices=KIND_CHOICES,
                            default=KIND_SUGGESTION)
    body = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    is_read = models.BooleanField(default=False)
    reply_body = models.TextField(blank=True, default='')
    replied_at = models.DateTimeField(null=True, blank=True)
    replied_by = models.CharField(max_length=150, blank=True, default='')

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'User message'
        verbose_name_plural = 'User messages'
        indexes = [models.Index(fields=['app', '-created_at'], name='usermsg_app_created_idx')]

    def __str__(self):
        who = self.email or ('device %s' % self.device_id if self.device_id else 'unknown')
        return '%s: %s' % (who, self.body[:40])

    @property
    def is_registered(self):
        """Signed in on this device, so the admin can answer a person."""
        return bool(self.email)

    @property
    def is_answered(self):
        return bool(self.replied_at)

    @property
    def display_user(self):
        return self.email or 'Guest (%s)' % (self.device_id or 'unknown device')


class CannedReply(models.Model):
    """A saved answer the support desk can drop into the composer.

    The support questions repeat (how to change the plan, why a title will not
    play, how to get the app), and retyping the same explanation is how answers
    get shorter and worse over time.
    """
    title = models.CharField(max_length=120)
    body = models.TextField()
    sort_order = models.IntegerField(default=100)
    is_active = models.BooleanField(default=True)
    uses = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['sort_order', 'title']
        verbose_name = 'Canned reply'
        verbose_name_plural = 'Canned replies'

    def __str__(self):
        return self.title


class EmailSuppression(models.Model):
    """An address the mail centre must not send to again.

    Two sources write here: the public unsubscribe flow (an opt-out is a
    promise, not a suggestion) and a permanent SMTP failure such as "user
    unknown". Without it a campaign re-attempts the same dead or unwilling
    address on every send, which is how a sender's reputation is lost.
    """
    REASON_UNSUBSCRIBED = 'unsubscribed'
    REASON_BOUNCED = 'bounced'
    REASON_CHOICES = [
        (REASON_UNSUBSCRIBED, 'Unsubscribed'),
        (REASON_BOUNCED, 'Hard bounce'),
    ]

    email = models.EmailField(unique=True)
    reason = models.CharField(max_length=20, choices=REASON_CHOICES,
                              default=REASON_UNSUBSCRIBED)
    detail = models.CharField(max_length=500, blank=True, default='')
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Email suppression'
        verbose_name_plural = 'Email suppressions'

    def __str__(self):
        return '%s (%s)' % (self.email, self.reason)


class NotificationRevision(models.Model):
    """The text a notification had before an admin edited it.

    An edit that makes a message worse used to be unrecoverable: the audit row
    kept only the old title and the body length. Every saved edit writes the
    previous title, body and link here first, so the old wording can be read
    (and copied back) instead of guessed at.
    """
    notification = models.ForeignKey('AppNotification', on_delete=models.CASCADE,
                                     related_name='revisions')
    title = models.CharField(max_length=200)
    body = models.TextField(blank=True, default='')
    link_url = models.CharField(max_length=500, blank=True, default='')
    edited_by = models.CharField(max_length=150, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Notification revision'
        verbose_name_plural = 'Notification revisions'

    def __str__(self):
        return '%s @ %s' % (self.notification_id, self.created_at)


class SupportTicket(models.Model):
    """One support conversation, and what the message rows alone cannot say.

    The conversation itself is the ``UserMessage`` thread (same key the console
    groups by). This row keeps the workflow around it: whether the automatic
    acknowledgement went out, when the one-question CSAT was asked, and how it
    was answered. A rating is kept even after the messages are pruned, so the
    CSAT score does not quietly reset.
    """
    RATING_HELPFUL = 1
    RATING_NOT_HELPFUL = 0

    key = models.CharField(max_length=300, unique=True)
    app = models.ForeignKey('AndroidApp', null=True, blank=True,
                            on_delete=models.SET_NULL, related_name='support_tickets')
    email = models.EmailField(blank=True, default='', db_index=True)
    device_id = models.CharField(max_length=100, blank=True, default='', db_index=True)
    # The CSAT link is the credential: unguessable, one per conversation.
    token = models.CharField(max_length=64, unique=True)
    acked_at = models.DateTimeField(null=True, blank=True)
    csat_asked_at = models.DateTimeField(null=True, blank=True)
    rating = models.PositiveSmallIntegerField(null=True, blank=True)
    rated_at = models.DateTimeField(null=True, blank=True)
    # Desk workflow. The thread itself lives in UserMessage; these are the
    # things a message row cannot hold: who owns the answer, when it comes
    # back off the pile, and the labels it carries.
    assigned_to = models.CharField(max_length=150, blank=True, default='')
    snoozed_until = models.DateTimeField(null=True, blank=True)
    tags = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Support ticket'
        verbose_name_plural = 'Support tickets'

    def __str__(self):
        return self.email or self.device_id or self.key

    @property
    def rated(self):
        return self.rating is not None

    @property
    def helpful(self):
        return self.rating == self.RATING_HELPFUL


class GuestPlayQuota(models.Model):
    """How many titles one unregistered device has played.

    Guests get ``limit`` free titles (10 by default) per device id. The app asks
    before playback and shows the countdown; once the limit is reached the app
    asks the user to register, and playback is refused until an account with a
    verified email is passed to the play endpoint.
    """
    device_id = models.CharField(max_length=100, unique=True)
    plays_used = models.PositiveIntegerField(default=0)
    limit = models.PositiveIntegerField(default=10)
    #: Plays granted on top of the admin allowance by watching a rewarded ad.
    #: Kept apart from ``limit`` so an admin allowance change does not wipe them.
    bonus_plays = models.PositiveIntegerField(default=0)
    #: Rewarded plays already granted on ``reward_date``; the daily cap counts these.
    rewards_today = models.PositiveIntegerField(default=0)
    reward_date = models.DateField(null=True, blank=True)
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_play_at = models.DateTimeField(null=True, blank=True)
    last_email = models.EmailField(blank=True, default='')
    last_title = models.CharField(max_length=100, blank=True, default='')

    class Meta:
        ordering = ['-last_play_at']
        verbose_name = 'Guest play quota'
        verbose_name_plural = 'Guest play quotas'

    @property
    def allowance(self):
        """The admin allowance plus every rewarded play this device has earned."""
        return self.limit + self.bonus_plays

    @property
    def remaining(self):
        return max(0, self.allowance - self.plays_used)

    def __str__(self):
        return '%s %d/%d' % (self.device_id, self.plays_used, self.allowance)


class IPLocation(models.Model):
    """Cached ipwho.is answer for one address (see core/geoip.py)."""

    ip = models.CharField(max_length=64, unique=True)
    success = models.BooleanField(default=False)
    country = models.CharField(max_length=120, blank=True, default='')
    country_code = models.CharField(max_length=8, blank=True, default='')
    region = models.CharField(max_length=160, blank=True, default='')
    city = models.CharField(max_length=160, blank=True, default='')
    isp = models.CharField(max_length=200, blank=True, default='')
    payload = models.TextField(blank=True, default='')
    fetched_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-fetched_at']
        verbose_name = 'IP location'
        verbose_name_plural = 'IP locations'

    def __str__(self):
        return '%s (%s)' % (self.ip, self.country or 'unknown')


class DeviceIPHistory(models.Model):
    """One row per (device, IP) pair seen in traffic.

    A device that changes network keeps a row for each address, so the admin can
    see every address a browser or phone has used and every device and address an
    account has used. The country is joined from IPLocation, which is warmed by
    core/ip_tracking.py as the traffic arrives.
    """

    device_id = models.CharField(max_length=100, blank=True, default='', db_index=True)
    ip = models.CharField(max_length=64, db_index=True)
    user = models.ForeignKey('auth.User', on_delete=models.SET_NULL, null=True, blank=True,
                             related_name='device_ips')
    username = models.CharField(max_length=150, blank=True, default='', db_index=True)
    platform = models.CharField(max_length=12, blank=True, default='')
    user_agent = models.CharField(max_length=400, blank=True, default='')
    first_seen = models.DateTimeField(default=timezone.now, db_index=True)
    last_seen = models.DateTimeField(default=timezone.now, db_index=True)
    hits = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['-last_seen']
        unique_together = ('device_id', 'ip')
        verbose_name = 'Device IP history'
        verbose_name_plural = 'Device IP history'

    def __str__(self):
        return '%s @ %s' % (self.device_id or 'unknown device', self.ip)


class AdminTableLayout(models.Model):
    """Which columns one admin shows for one table, and in what order.

    The "All Users & Devices" page has a tab per table (accounts, registered,
    unique devices, visits...). Each admin saves their own column list per tab,
    so an operator watching heartbeats and one watching subscriptions can look
    at the same table with the columns they need. ``columns`` holds keys from
    ``core.admin_table_columns.TAB_SPECS`` in display order.

    This is admin preference, not user data, so it stays on the default
    (config) database next to the auth user instead of the users database.
    """

    user = models.ForeignKey(User, on_delete=models.CASCADE,
                             related_name='admin_table_layouts')
    tab = models.CharField(max_length=40)
    columns = models.JSONField(default=list, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('user', 'tab')
        verbose_name = 'Admin table column layout'
        verbose_name_plural = 'Admin table column layouts'

    def __str__(self):
        return '%s · %s · %s' % (self.user, self.tab,
                                  ','.join(self.columns or []))


# --- app-wide content switches (optionally per build range) ----------------
# The operator can take movies, series or live TV off the air for the whole
# app, not per device or per account, and can scope a switch to a build range
# so an old APK can be retired while a newer one keeps working. Nothing here is
# sent unless a policy actually matches the caller's build, so an install that
# never meets a policy behaves exactly as before.
class AppVersionPolicy(models.Model):
    """One row of content switches, for one build range of one app.

    ``android_app`` empty means every app. ``min_build`` 0 means "from the
    oldest build", ``max_build`` 0 means "no upper limit". A build that cannot
    be read is never matched, which is what keeps an unknown/old client working.
    """

    android_app = models.ForeignKey(
        'AndroidApp', null=True, blank=True, on_delete=models.CASCADE,
        related_name='version_policies',
        help_text='Leave empty to apply this rule to every app.')
    name = models.CharField(max_length=120)
    min_build = models.PositiveIntegerField(
        default=0, help_text='First app build this rule applies to (0 = every older build too).')
    max_build = models.PositiveIntegerField(
        default=0, help_text='Last app build this rule applies to (0 = no upper limit, so newer builds keep working).')
    allow_movies = models.BooleanField(default=True, verbose_name='Allow movies')
    allow_series = models.BooleanField(default=True, verbose_name='Allow series')
    allow_tv_channels = models.BooleanField(default=True, verbose_name='Allow live TV channels')
    message = models.CharField(
        max_length=255, blank=True, default='',
        help_text='Shown in the app when one of these switches blocks playback. Empty = built-in text.')
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['android_app__name', 'min_build', 'name']
        verbose_name = 'App content rule'
        verbose_name_plural = 'App content rules'

    def __str__(self):
        scope = self.android_app.name if self.android_app_id else 'all apps'
        upper = str(self.max_build) if self.max_build else 'any newer'
        return '%s · %s · build %s-%s' % (self.name, scope, self.min_build, upper)

    def covers(self, build):
        """True when this rule is meant for that build number.

        A missing/zero build is never covered: an install that does not say
        which build it is must never be disabled by accident.
        """
        try:
            build = int(build)
        except (TypeError, ValueError):
            return False
        if build <= 0:
            return False
        if self.min_build and build < self.min_build:
            return False
        if self.max_build and build > self.max_build:
            return False
        return True

    def feature_payload(self):
        """Exactly the keys the app reads, plus the operator's message."""
        payload = {
            'movies': bool(self.allow_movies),
            'series': bool(self.allow_series),
            'tv_channels': bool(self.allow_tv_channels),
        }
        if self.message.strip():
            payload['message'] = self.message.strip()
        return payload

    @classmethod
    def match(cls, android_app, build):
        """The most specific active rule for this app and build, or None."""
        try:
            build = int(build)
        except (TypeError, ValueError):
            return None
        if build <= 0:
            return None
        app_rules = list(cls.objects.filter(is_active=True, android_app=android_app))
        for rule in sorted(app_rules, key=lambda r: (-r.min_build, r.id)):
            if rule.covers(build):
                return rule
        global_rules = list(cls.objects.filter(is_active=True, android_app__isnull=True))
        for rule in sorted(global_rules, key=lambda r: (-r.min_build, r.id)):
            if rule.covers(build):
                return rule
        return None

    @classmethod
    def features_for(cls, android_app, build):
        """The ``features`` object to send this caller, or {} when none matches."""
        rule = cls.match(android_app, build)
        return rule.feature_payload() if rule else {}


class AppVersionDevice(models.Model):
    """Which build one device/account was last seen running.

    Written from the config endpoint every install already polls, so the
    operator can see how many devices are still on an old build before
    switching that build off. One row per app + build + device; the row's
    counters are updated in place instead of growing a log.
    """

    android_app = models.ForeignKey(
        AndroidApp, on_delete=models.CASCADE, related_name='version_devices')
    build_code = models.PositiveIntegerField(default=0, db_index=True)
    version_name = models.CharField(max_length=64, blank=True, default='')
    device_id = models.CharField(max_length=255, db_index=True)
    email = models.EmailField(blank=True, default='', db_index=True)
    first_seen = models.DateTimeField(auto_now_add=True)
    last_seen = models.DateTimeField(default=timezone.now, db_index=True)
    requests = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['-last_seen']
        unique_together = ('android_app', 'build_code', 'device_id')
        verbose_name = 'App version device'
        verbose_name_plural = 'App version devices'

    def __str__(self):
        return '%s · build %s · %s' % (
            self.android_app.name, self.build_code or '?', self.device_id or 'unknown')
