from django.contrib import admin
from .models import (AppRemoteConfig, CatalogueLinkCheck, CatalogueTitleHealth,
                     SiteSettings, ContentRow, WatchList, TMDBMovie, TMDBTV, TMDBGenre, NavbarItem, PlayerConfiguration, AndroidApp, AndroidAppAccessLog, AndroidAppBuildLog, AndroidAppFailedAttempt, AndroidAppDevice, AndroidAppDailyUniqueVisitor, AndroidAppDeviceVisit, AndroidAppLog, WebsiteVisitor, WebsiteVisitorVisit, AmazonAffiliateProduct,
                     EmailSuppression, NotificationRevision, NotificationLinkClick)


@admin.register(AppRemoteConfig)
class AppRemoteConfigAdmin(admin.ModelAdmin):
    list_display = ('__str__', 'updated_at', 'updated_by')
    readonly_fields = ('updated_at', 'updated_by')
    fields = ('payload', 'updated_at', 'updated_by')

    def save_model(self, request, obj, form, change):
        obj.updated_by = request.user.get_username()
        super().save_model(request, obj, form, change)


@admin.register(CatalogueTitleHealth)
class CatalogueTitleHealthAdmin(admin.ModelAdmin):
    list_display = ('media_type', 'tmdb_id', 'title', 'hidden', 'consecutive_failures',
                    'checks', 'successes', 'last_checked_at')
    list_filter = ('hidden', 'media_type')
    search_fields = ('title', 'tmdb_id')
    ordering = ('-hidden', '-consecutive_failures', '-last_checked_at')
    readonly_fields = ('last_checked_at', 'last_ok_at', 'hidden_at')
    actions = ('hide_titles', 'unhide_titles')

    @admin.action(description='Hide selected titles from the players')
    def hide_titles(self, request, queryset):
        from django.utils import timezone as tz
        updated = queryset.update(hidden=True, hidden_at=tz.now(),
                                  hidden_reason='manual: hidden from the admin')
        self.message_user(request, '%d title(s) hidden' % updated)

    @admin.action(description='Unhide selected titles')
    def unhide_titles(self, request, queryset):
        updated = queryset.update(hidden=False, hidden_at=None, hidden_reason='',
                                  consecutive_failures=0)
        self.message_user(request, '%d title(s) visible again' % updated)


@admin.register(CatalogueLinkCheck)
class CatalogueLinkCheckAdmin(admin.ModelAdmin):
    list_display = ('health', 'provider_name', 'ok', 'status_code', 'latency_ms', 'checked_at')
    list_filter = ('ok', 'provider_name')
    search_fields = ('provider_name', 'url', 'error')
    readonly_fields = ('health', 'provider', 'provider_name', 'url', 'ok', 'status_code',
                       'latency_ms', 'error', 'checked_at')

    def has_add_permission(self, request):
        return False


@admin.register(AndroidApp)
class AndroidAppAdmin(admin.ModelAdmin):
    list_display = ('name', 'slug', 'distribution_channel', 'is_active', 'legacy_user_auth_until', 'total_connections', 'data_retention_days', 'log_collection_enabled', 'log_retention_days', 'last_accessed_at', 'created_at')
    list_filter = ('distribution_channel', 'is_active', 'log_collection_enabled', 'created_at')
    search_fields = ('name', 'slug', 'access_username')
    readonly_fields = ('total_connections', 'last_accessed_at', 'created_at', 'updated_at')


@admin.register(AndroidAppAccessLog)
class AndroidAppAccessLogAdmin(admin.ModelAdmin):
    list_display = ('android_app', 'access_date', 'connection_count', 'last_accessed_at')
    list_filter = ('access_date', 'android_app')
    search_fields = ('android_app__name',)
    readonly_fields = ('created_at',)


@admin.register(AndroidAppBuildLog)
class AndroidAppBuildLogAdmin(admin.ModelAdmin):
    list_display = ('android_app', 'build_identifier', 'access_date', 'connection_count', 'last_accessed_at')
    list_filter = ('access_date', 'android_app')
    search_fields = ('android_app__name', 'build_identifier')
    readonly_fields = ('created_at',)


@admin.register(AndroidAppFailedAttempt)
class AndroidAppFailedAttemptAdmin(admin.ModelAdmin):
    list_display = ('android_app', 'app_slug', 'failure_reason', 'ip_address', 'attempted_at')
    list_filter = ('failure_reason', 'attempted_at', 'android_app')
    search_fields = ('app_slug', 'ip_address', 'request_identity', 'build_identifier')
    readonly_fields = ('attempted_at',)


@admin.register(AndroidAppDevice)
class AndroidAppDeviceAdmin(admin.ModelAdmin):
    list_display = ('android_app', 'user_id', 'device_model', 'os_version', 'total_visits', 'last_seen_at', 'first_seen_at')
    list_filter = ('android_app', 'last_seen_at', 'os_version')
    search_fields = ('android_app__name', 'user_id', 'device_model')
    readonly_fields = ('first_seen_at', 'last_seen_at')


@admin.register(AndroidAppDailyUniqueVisitor)
class AndroidAppDailyUniqueVisitorAdmin(admin.ModelAdmin):
    list_display = ('android_app', 'access_date', 'unique_visitor_count')
    list_filter = ('android_app', 'access_date')
    search_fields = ('android_app__name',)
    readonly_fields = ('created_at',)


@admin.register(AndroidAppDeviceVisit)
class AndroidAppDeviceVisitAdmin(admin.ModelAdmin):
    list_display = ('device', 'android_app', 'visited_at', 'build_identifier', 'device_model', 'os_version', 'ip_address')
    list_filter = ('android_app', 'visited_at', 'os_version')
    search_fields = ('device__user_id', 'android_app__name', 'build_identifier', 'device_model', 'ip_address')
    readonly_fields = ('visited_at',)


@admin.register(AndroidAppLog)
class AndroidAppLogAdmin(admin.ModelAdmin):
    list_display = ('android_app', 'level', 'tag', 'user_id', 'build_identifier', 'timestamp')
    list_filter = ('android_app', 'level', 'timestamp')
    search_fields = ('user_id', 'tag', 'message', 'build_identifier')
    readonly_fields = ('timestamp',)


@admin.register(ContentRow)
class ContentRowAdmin(admin.ModelAdmin):
    list_display = ('title', 'media_type', 'row_type', 'is_active', 'auto_scroll', 'order')
    list_filter = ('media_type', 'row_type', 'is_active', 'auto_scroll')
    list_editable = ('order', 'is_active', 'auto_scroll')
    search_fields = ('title',)
    ordering = ('order',)
    fieldsets = (
        (None, {
            'fields': ('title', 'media_type', 'row_type', 'is_active', 'auto_scroll', 'order')
        }),
        ('Filters (TMDB)', {
            'fields': ('genre_tmdb_id', 'region', 'language', 'sort_by', 'filter_params'),
        }),
        ('Advanced', {
            'fields': ('items_per_page',),
        }),
    )


@admin.register(SiteSettings)
class SiteSettingsAdmin(admin.ModelAdmin):
    list_display = ('data_source', 'brand_name', 'brand_color')
    fieldsets = (
        (None, {
            'fields': ('data_source',)
        }),
        ('Brand Settings', {
            'fields': ('brand_name', 'brand_tagline', 'brand_color'),
        }),
        ('UI Settings', {
            'fields': ('items_per_row', 'card_size', 'title_size', 'text_size', 'theme_style', 'font_family'),
        }),
        ('Ad Tile Settings', {
            'fields': ('tile_ad_every_n', 'enable_tile_click_gating', 'tile_ad_source', 'tile_gating_source'),
        }),
        ('Email Configuration', {
            'fields': ('email_host', 'email_port', 'email_host_user', 'email_host_password', 'email_use_tls'),
        }),
        ('TMDB Settings', {
            'fields': ('watch_region',),
        }),
        ('Bot Tracking', {
            'fields': ('bot_ips', 'bot_user_agents'),
        }),
    )


@admin.register(WatchList)
class WatchListAdmin(admin.ModelAdmin):
    list_display = ('user', 'title', 'media_type', 'tmdb_id', 'added_at')
    list_filter = ('user', 'media_type', 'added_at')
    search_fields = ('user__username', 'title', 'tmdb_id')


@admin.register(TMDBGenre)
class TMDBGenreAdmin(admin.ModelAdmin):
    list_display = ('name', 'media_type', 'id')
    list_filter = ('media_type',)
    search_fields = ('name', 'id')


@admin.register(TMDBMovie)
class TMDBMovieAdmin(admin.ModelAdmin):
    list_display = ('title', 'release_date', 'popularity', 'vote_average', 'vote_count')
    list_filter = ('adult', 'status', 'release_date')
    search_fields = ('title', 'original_title', 'id', 'imdb_id')
    readonly_fields = ('last_fetched',)


@admin.register(TMDBTV)
class TMDBTVAdmin(admin.ModelAdmin):
    list_display = ('name', 'first_air_date', 'popularity', 'vote_average', 'vote_count')
    list_filter = ('adult', 'status', 'in_production', 'first_air_date')
    search_fields = ('name', 'original_name', 'id')
    readonly_fields = ('last_fetched',)


@admin.register(NavbarItem)
class NavbarItemAdmin(admin.ModelAdmin):
    list_display = ('name', 'item_type', 'built_in_id', 'is_active', 'order')
    list_filter = ('item_type', 'is_active')
    list_editable = ('order', 'is_active')
    search_fields = ('name', 'built_in_id', 'url')
    ordering = ('order',)


@admin.register(WebsiteVisitor)
class WebsiteVisitorAdmin(admin.ModelAdmin):
    list_display = ('visitor_id', 'user', 'first_seen_at', 'last_seen_at', 'total_visits', 'last_ip_address')
    list_filter = ('first_seen_at', 'last_seen_at')
    search_fields = ('visitor_id', 'user__username', 'last_ip_address')
    readonly_fields = ('visitor_id', 'first_seen_at', 'last_seen_at')


@admin.register(WebsiteVisitorVisit)
class WebsiteVisitorVisitAdmin(admin.ModelAdmin):
    list_display = ('visitor', 'visited_at', 'path', 'ip_address', 'is_bot')
    list_filter = ('visited_at', 'is_bot')
    search_fields = ('visitor__visitor_id', 'path', 'ip_address')
    readonly_fields = ('visited_at',)


@admin.register(AmazonAffiliateProduct)
class AmazonAffiliateProductAdmin(admin.ModelAdmin):
    list_display = ('title_truncated', 'order', 'is_active', 'price_display', 'updated_at')
    list_filter = ('is_active', 'created_at', 'updated_at')
    list_editable = ('order', 'is_active')
    search_fields = ('title', 'affiliate_url', 'price')
    readonly_fields = ('created_at', 'updated_at')
    fieldsets = (
        (None, {
            'fields': ('affiliate_url', 'title', 'image_url', 'price'),
        }),
        ('Display', {
            'fields': ('is_active', 'order'),
        }),
        ('Timestamps', {
            'fields': ('created_at', 'updated_at'),
        }),
    )

    def title_truncated(self, obj):
        t = obj.title or obj.affiliate_url or ''
        return (t[:80] + 'â€¦') if len(t) > 80 else t
    title_truncated.short_description = 'Product'

    def price_display(self, obj):
        return obj.price or 'â€”'
    price_display.short_description = 'Price'


@admin.register(PlayerConfiguration)
class PlayerConfigurationAdmin(admin.ModelAdmin):
    list_display = ('name', 'media_type', 'is_active', 'order', 'use_for_android')
    list_filter = ('media_type', 'is_active', 'use_for_android')
    list_editable = ('order', 'is_active')
    search_fields = ('name',)


@admin.register(EmailSuppression)
class EmailSuppressionAdmin(admin.ModelAdmin):
    """Opt-outs and hard bounces: the addresses a campaign must skip."""

    list_display = ('email', 'reason', 'is_active', 'created_at')
    list_filter = ('reason', 'is_active')
    search_fields = ('email', 'detail')
    ordering = ('-created_at',)


@admin.register(NotificationRevision)
class NotificationRevisionAdmin(admin.ModelAdmin):
    """Earlier wording of an edited notification, read-only by design."""

    list_display = ('notification', 'title', 'edited_by', 'created_at')
    search_fields = ('title', 'body')
    readonly_fields = ('notification', 'title', 'body', 'link_url',
                       'edited_by', 'created_at')

    def has_add_permission(self, request):
        return False


@admin.register(NotificationLinkClick)
class NotificationLinkClickAdmin(admin.ModelAdmin):
    """Taps on a notification's link, one row per recipient."""

    list_display = ('notification', 'email', 'created_at')
    search_fields = ('email',)
    readonly_fields = ('notification', 'email', 'created_at')

    def has_add_permission(self, request):
        return False
