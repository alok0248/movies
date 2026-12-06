"""App notifications: compose in the admin panel, read in the app.

Two halves live here so they can never drift:

* ``notifications_admin`` / ``notification_detail`` - the admin pages. Sending a
  message expands its audience (all / subscribed / unsubscribed / selected) into
  one ``AppNotificationRecipient`` row per user, which is what the delivered and
  read numbers are reported from.
* ``api_notifications`` / ``api_notifications_read`` - the app endpoints. They
  use the same Basic auth + app-header validation as every other app API, and
  they create the delivery row for users who signed up after the message was
  sent, so an old message still reaches them.
"""

import json
import re
from collections import OrderedDict
from datetime import timedelta
from urllib.parse import quote

from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.paginator import Paginator
from django.db.models import Count, Q, Sum
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django.utils.dateparse import parse_datetime

from . import support as support_desk
from .audit import log_action
from .models import (AndroidApp, AppNotification, AppNotificationRecipient,
                     NotificationLinkClick, NotificationRevision, SyncedUser,
                     UserMessage)
from .user_auth import authenticate_user
from .views import _enforce_user_block, _validate_android_auth, is_staff_or_superuser

# One message from the app is capped at this many characters, and a device (or
# account) can only write this many per hour — the message endpoint is reachable
# by every install, so a runaway build must not flood the admin page.
MAX_USER_MESSAGE_LEN = 2000
MAX_USER_MESSAGES_PER_HOUR = 30

# The conversation list is built from a recent slice of messages rather than one
# query per thread, so the page stays a couple of queries wide. THREAD_LIMIT caps
# what a single very chatty thread can pull in.
CONVERSATION_WINDOW = 600
CONVERSATIONS_PER_PAGE = 25
THREAD_LIMIT = 300


def _notification_audience_emails(audience, selected_emails=None):
    """Emails matching an audience, read from the users DB (SyncedUser).

    'selected' keeps only addresses that exist as synced users, so a typo in the
    compose box cannot create a recipient no device can ever read.
    """
    if audience == AppNotification.AUDIENCE_SELECTED:
        wanted = {e.strip().lower() for e in (selected_emails or []) if e.strip()}
        if not wanted:
            return []
        return sorted(set(SyncedUser.objects.filter(email__in=wanted)
                          .values_list('email', flat=True)))

    qs = SyncedUser.objects.all()
    if audience == AppNotification.AUDIENCE_SUBSCRIBED:
        qs = qs.filter(is_subscribed=True)
    elif audience == AppNotification.AUDIENCE_UNSUBSCRIBED:
        qs = qs.filter(is_subscribed=False)
    return list(qs.values_list('email', flat=True))


@login_required
@user_passes_test(is_staff_or_superuser)
def notifications_admin(request):
    """Compose a notification and see everything already sent.

    Reading this page now belongs to the mailbox: the Notifications folder of
    ``mail_center`` shows the same messages with the same per-user delivery and
    read counts, so a GET is sent there. A POST still lands here, which keeps
    any form or bookmark that already pointed at this URL working.
    """
    if request.method == 'GET':
        return redirect(reverse('mail_center') + '?folder=notifications')
    if request.method == 'POST':
        title = (request.POST.get('title') or '').strip()
        body = (request.POST.get('body') or '').strip()
        link_url = (request.POST.get('link_url') or '').strip()
        audience = (request.POST.get('audience') or AppNotification.AUDIENCE_ALL).strip()
        app_id = request.POST.get('app') or ''
        selected = [e for e in re.split(r'[\s,;]+', request.POST.get('selected_emails') or '')
                    if e.strip()]

        if audience not in {a for a, _ in AppNotification.AUDIENCE_CHOICES}:
            audience = AppNotification.AUDIENCE_ALL

        if not title:
            messages.error(request, 'A title is required.')
        elif audience == AppNotification.AUDIENCE_SELECTED and not selected:
            messages.error(request, 'Pick at least one user for a selected audience.')
        else:
            app_obj = AndroidApp.objects.filter(id=app_id).first() if app_id else None
            note = AppNotification.objects.create(
                title=title[:200], body=body, link_url=link_url[:500],
                audience=audience, app=app_obj,
                created_by=getattr(request.user, 'username', '') or '',
                sent_at=timezone.now(),
            )
            emails = list(dict.fromkeys(_notification_audience_emails(audience, selected)))
            AppNotificationRecipient.objects.bulk_create(
                [AppNotificationRecipient(notification=note, email=e) for e in emails],
                ignore_conflicts=True)
            note.recipients_total = len(emails)
            note.save(update_fields=['recipients_total'])
            log_action(request, 'notification_send', title[:80],
                       'audience=%s recipients=%d' % (audience, len(emails)))
            messages.success(request, 'Sent to %d user%s.' % (
                len(emails), '' if len(emails) == 1 else 's'))
            # Come back to the same app and audience so a second message does
            # not silently fall back to "All apps" or to everyone.
            state = []
            if app_obj:
                state.append('app=%s' % app_obj.id)
            if audience:
                state.append('audience=%s' % audience)
            return redirect(reverse('notifications_admin') +
                            ('?' + '&'.join(state) if state else ''))

    notes = list(AppNotification.objects.select_related('app')[:60])
    total_users = SyncedUser.objects.count()
    subscribed = SyncedUser.objects.filter(is_subscribed=True).count()
    return render(request, 'core/admin_notifications.html', {
        'notes': notes,
        'apps': AndroidApp.objects.all().order_by('name'),
        'audiences': AppNotification.AUDIENCE_CHOICES,
        'stats': {
            'total_users': total_users,
            'subscribed': subscribed,
            'unsubscribed': total_users - subscribed,
            'sent': AppNotification.objects.count(),
            'delivered': AppNotificationRecipient.objects.exclude(delivered_at=None).count(),
            'read': AppNotificationRecipient.objects.exclude(read_at=None).count(),
        },
        'open_user_messages': UserMessage.objects.filter(replied_at=None).count(),
    })


@login_required
@user_passes_test(is_staff_or_superuser)
def notification_detail(request, notification_id):
    """Delivered/read state of one notification, per user."""
    from django.core.paginator import Paginator

    note = get_object_or_404(AppNotification, id=notification_id)
    state = (request.GET.get('state') or 'all').lower()
    q = (request.GET.get('q') or '').strip()

    rows = note.recipients.all()
    if state == 'delivered':
        rows = rows.exclude(delivered_at=None)
    elif state == 'undelivered':
        rows = rows.filter(delivered_at=None)
    elif state == 'read':
        rows = rows.exclude(read_at=None)
    elif state == 'unread':
        rows = rows.filter(read_at=None)
    if q:
        rows = rows.filter(email__icontains=q)

    if request.GET.get('export') == 'csv':
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = 'attachment; filename="notification-%s.csv"' % note.id
        response.write('email,delivered_at,read_at,read_count\n')
        for row in note.recipients.all().iterator():
            response.write('%s,%s,%s,%s\n' % (
                row.email,
                row.delivered_at.strftime('%Y-%m-%d %H:%M:%S') if row.delivered_at else '',
                row.read_at.strftime('%Y-%m-%d %H:%M:%S') if row.read_at else '',
                row.read_count))
        return response

    sent_total = note.recipients.count()
    delivered_total = note.recipients.exclude(delivered_at=None).count()
    read_total = note.recipients.exclude(read_at=None).count()
    return render(request, 'core/admin_notification_detail.html', {
        'note': note,
        'page': Paginator(rows, 100).get_page(request.GET.get('page')),
        'state': state,
        'q': q,
        'sent_total': sent_total,
        'delivered_total': delivered_total,
        'read_total': read_total,
        # Opens is the sum of every device's read count, which is not the same
        # as read_total: one account reading on two devices opens twice.
        'opens_total': note.recipients.aggregate(n=Sum('read_count'))['n'] or 0,
        'unread_total': sent_total - read_total,
        'undelivered_total': sent_total - delivered_total,
        'delivery_rate': round(100.0 * delivered_total / sent_total, 1) if sent_total else 0,
        'read_rate': round(100.0 * read_total / sent_total, 1) if sent_total else 0,
        'clicks_total': note.link_clicks.count(),
        'clickers_total': note.link_clicks.values('email').distinct().count(),
        'revisions': note.revisions.all()[:10],
    })


def _queue_pending(note):
    """Recipients a message has not reached yet."""
    total = getattr(note, 'total', 0) or note.recipients_total or 0
    delivered = getattr(note, 'delivered', 0) or 0
    return max(0, total - delivered)


def _queue_back(request):
    """Return to the queue view the admin came from, same-origin only."""
    nxt = (request.POST.get('next') or request.GET.get('next') or '').strip()
    if nxt.startswith('/') and not nxt.startswith('//'):
        return nxt
    return reverse('notification_queue')


@login_required
@user_passes_test(is_staff_or_superuser)
def notification_queue(request):
    """Every message in the app's queue, and every one taken out of it.

    One dedicated page rather than a row in a folder: a message can be stopped
    (still visible, no longer delivered), deleted from the queue, or restored.
    A deleted message is kept whole with the name of the admin who removed it,
    so the Deleted list is a record, not a bin that empties.
    """
    state = (request.GET.get('state') or 'queued').lower()
    if state not in ('queued', 'sent', 'stopped', 'deleted', 'all'):
        state = 'queued'
    q = (request.GET.get('q') or '').strip()

    recent_qs = AppNotification.objects.select_related('app').annotate(
        total=Count('recipients', distinct=True),
        delivered=Count('recipients', distinct=True,
                        filter=~Q(recipients__delivered_at=None)),
        read=Count('recipients', distinct=True,
                   filter=~Q(recipients__read_at=None)),
    ).order_by('-created_at')
    if q:
        recent_qs = recent_qs.filter(Q(title__icontains=q) | Q(body__icontains=q))
    recent = list(recent_qs[:500])
    for note in recent:
        note.total = note.total or note.recipients_total or 0
        note.pending = _queue_pending(note)

    counts = {
        'queued': sum(1 for n in recent
                      if not n.deleted_at and n.is_active and n.pending),
        'sent': sum(1 for n in recent
                    if not n.deleted_at and n.is_active and not n.pending),
        'stopped': sum(1 for n in recent if not n.deleted_at and not n.is_active),
        'deleted': sum(1 for n in recent if n.deleted_at),
        'all': len(recent),
    }

    def matches(note):
        if state == 'all':
            return True
        if state == 'deleted':
            return bool(note.deleted_at)
        if note.deleted_at:
            return False
        if state == 'queued':
            return bool(note.is_active and note.pending)
        if state == 'sent':
            return bool(note.is_active and not note.pending)
        return not note.is_active

    rows = [note for note in recent if matches(note)]
    page = Paginator(rows, 50).get_page(request.GET.get('page'))
    return render(request, 'core/admin_notification_queue.html', {
        'page': page,
        'total_rows': len(rows),
        'state': state,
        'q': q,
        'counts': counts,
    })


@require_POST
@login_required
@user_passes_test(is_staff_or_superuser)
def notification_delete(request, notification_id):
    """Take a message out of the queue, keeping it in Deleted with the reason."""
    note = get_object_or_404(AppNotification, id=notification_id)
    who = getattr(request.user, 'username', '') or ''
    note.deleted_at = timezone.now()
    note.deleted_by = who
    note.is_active = False
    note.save(update_fields=['deleted_at', 'deleted_by', 'is_active'])
    log_action(request, 'notification_delete', '%s #%d' % (note.title[:60], note.id),
               'removed from the queue')
    messages.success(request,
                     '"%s" moved to Deleted. It is off in the app and can be restored.'
                     % note.title[:60])
    return redirect(_queue_back(request))


@require_POST
@login_required
@user_passes_test(is_staff_or_superuser)
def notification_restore(request, notification_id):
    """Put a deleted message back in the queue, with its recipients intact."""
    note = get_object_or_404(AppNotification, id=notification_id)
    note.deleted_at = None
    note.deleted_by = ''
    note.is_active = True
    note.save(update_fields=['deleted_at', 'deleted_by', 'is_active'])
    log_action(request, 'notification_restore', '%s #%d' % (note.title[:60], note.id),
               'restored to the queue')
    messages.success(request, '"%s" is back in the queue.' % note.title[:60])
    return redirect(_queue_back(request))


@login_required
@user_passes_test(is_staff_or_superuser)
def notification_toggle(request, notification_id):
    """Switch one message off, or back on, for the app inbox.

    The app only returns active messages, so this is the stop switch for a
    message that went out with a mistake in it. Recipients and their read
    state are kept, so turning it back on restores the same record.
    """
    note = get_object_or_404(AppNotification, id=notification_id)
    if request.method != 'POST':
        return redirect('notifications_admin')

    note.is_active = not note.is_active
    note.save(update_fields=['is_active'])
    log_action(request, 'notification_toggle', '%s #%d' % (note.title[:60], note.id),
               'active=%s' % note.is_active)
    messages.success(request, '"%s" is now %s in the app.' % (
        note.title[:60], 'on' if note.is_active else 'off'))

    # Pages other than the dashboard (the notification detail page) ask to be
    # returned to. Relative paths only, so a crafted form cannot bounce an
    # admin off-site.
    nxt = (request.POST.get('next') or '').strip()
    if nxt.startswith('/') and not nxt.startswith('//'):
        return redirect(nxt)

    app_id = (request.POST.get('app') or '').strip()
    if app_id.isdigit() and request.POST.get('from') != 'composer':
        return redirect('android_app_dashboard_detail', app_id=int(app_id))
    # Fired from the Sent list: come back to it, keeping whatever it was
    # filtered by.
    state = ['app=%s' % app_id] if app_id.isdigit() else []
    audience = (request.POST.get('audience') or '').strip()
    if audience:
        state.append('audience=%s' % audience)
    return redirect(reverse('notifications_admin') +
                    ('?' + '&'.join(state) if state else ''))


@login_required
@user_passes_test(is_staff_or_superuser)
def notification_edit(request, notification_id):
    """Correct a message that no device has fetched yet.

    The app keeps whatever its last pull from ``api_notifications`` returned, so
    a message with no fetched recipient can still be fixed in place: the id, the
    recipient rows and their read state stay put, and the first device to sync
    gets the corrected text. Once a recipient has fetched it, that phone holds a
    copy we cannot change, so editing is refused and the message can only be
    turned off.
    """
    note = get_object_or_404(AppNotification, id=notification_id)
    fetched = note.recipients.exclude(delivered_at=None).count()
    total = note.recipients.count()

    back = (request.POST.get('next') or request.GET.get('next') or '').strip()
    if not (back.startswith('/') and not back.startswith('//')):
        back = reverse('notification_detail', args=[note.id])

    if fetched and request.method == 'POST':
        messages.error(
            request,
            '"%s" was already fetched by %d device%s, so it can no longer be '
            'edited. Turn it off instead.'
            % (note.title[:60], fetched, '' if fetched == 1 else 's'))
        return redirect(back)

    if request.method == 'POST':
        title = (request.POST.get('title') or '').strip()[:200]
        body = (request.POST.get('body') or '').strip()
        link_url = (request.POST.get('link_url') or '').strip()[:500]
        if not title:
            messages.error(request, 'A title is required.')
        elif (title, body, link_url) == (note.title, note.body, note.link_url):
            messages.info(request, 'Nothing changed.')
        else:
            previous = (note.title, note.body, note.link_url)
            note.title = title
            note.body = body
            note.link_url = link_url
            note.edited_at = timezone.now()
            note.edited_by = getattr(request.user, 'username', '') or ''
            note.save(update_fields=['title', 'body', 'link_url',
                                     'edited_at', 'edited_by'])
            # Keep the wording that was just replaced: an edit that makes a
            # message worse can then be read and copied back, not guessed at.
            NotificationRevision.objects.create(
                notification=note, title=previous[0], body=previous[1] or '',
                link_url=previous[2] or '',
                edited_by=getattr(request.user, 'username', '') or '')
            log_action(request, 'notification_edit', '%s #%d' % (title[:60], note.id),
                       'was=%s | body_len %d->%d'
                       % (previous[0][:80], len(previous[1] or ''), len(body)))
            messages.success(
                request,
                '"%s" was updated. Devices that have not fetched it yet will '
                'see the new text.' % title[:60])
        return redirect(back)

    return render(request, 'core/admin_notification_edit.html', {
        'note': note,
        'next': back,
        # The page stays reachable once a device has fetched the message, so the
        # action is never a missing button: it explains the lock and offers the
        # stop switch instead of a form that cannot save.
        'locked': bool(fetched),
        'fetched': fetched,
        'total': total,
    })


@login_required
@user_passes_test(is_staff_or_superuser)
def notification_correct(request, notification_id):
    """Send a corrected copy to exactly the people who got the original.

    Editing is refused once a device has fetched a message, and turning it off
    leaves those readers with a wrong text and no explanation. A correction is
    the third option: a new message, addressed only to the recipients of the
    original, linked back to it so the pair reads as one story.
    """
    note = get_object_or_404(AppNotification, id=notification_id)
    back = (request.POST.get('next') or '').strip()
    if not (back.startswith('/') and not back.startswith('//')):
        back = reverse('notification_detail', args=[note.id])
    if request.method != 'POST':
        return redirect(back)

    title = (request.POST.get('title') or '').strip()[:200] or note.title
    body = (request.POST.get('body') or '').strip()
    link_url = (request.POST.get('link_url') or '').strip()[:500] or note.link_url
    if not body:
        messages.error(request, 'A correction needs the corrected text.')
        return redirect(back)

    targets = list(note.recipients.exclude(delivered_at=None)
                   .values_list('email', flat=True))
    if not targets:
        messages.error(
            request,
            'No device has fetched "%s" yet, so it can still be edited instead '
            'of corrected.' % note.title[:60])
        return redirect(reverse('notification_edit', args=[note.id]))

    import uuid as _uuid
    correction = AppNotification.objects.create(
        title=title, body=body, link_url=link_url,
        audience=AppNotification.AUDIENCE_SELECTED, app=note.app,
        created_by=getattr(request.user, 'username', '') or '',
        sent_at=timezone.now(), corrects=note)
    AppNotificationRecipient.objects.bulk_create(
        [AppNotificationRecipient(notification=correction, email=email,
                                  link_token=(_uuid.uuid4().hex[:32]
                                              if link_url else ''))
         for email in targets], ignore_conflicts=True)
    correction.recipients_total = len(targets)
    correction.save(update_fields=['recipients_total'])

    if request.POST.get('stop_original') == '1':
        note.is_active = False
        note.save(update_fields=['is_active'])

    log_action(request, 'notification_correct', '%s #%d' % (title[:60], correction.id),
               'corrects=#%d recipients=%d' % (note.id, len(targets)))
    messages.success(
        request,
        'Correction sent to the %d reader%s who received "%s".'
        % (len(targets), '' if len(targets) == 1 else 's', note.title[:60]))
    return redirect(reverse('notification_detail', args=[correction.id]))


@csrf_exempt
def notification_link(request, token):
    """Count one tap on a message's link, then forward the reader to it.

    The token is per recipient and unguessable, so the click is attributed to a
    person without an address appearing anywhere in the URL.
    """
    recipient = (AppNotificationRecipient.objects
                 .select_related('notification')
                 .filter(link_token=(token or '').strip())
                 .first())
    if recipient is None:
        raise Http404('Unknown link')
    target = (recipient.notification.link_url or '').strip()
    if not target.lower().startswith(('http://', 'https://')):
        raise Http404('Unknown link')

    NotificationLinkClick.objects.create(notification=recipient.notification,
                                         email=recipient.email)
    if recipient.delivered_at is None:
        recipient.delivered_at = timezone.now()
        recipient.save(update_fields=['delivered_at'])
    response = redirect(target)
    response['Cache-Control'] = 'no-store'
    return response


@login_required
@user_passes_test(is_staff_or_superuser)
def synced_user_search(request):
    """Typeahead behind the composer's user picker.

    Staff only, matches on address or display name, and answers the ten most
    recent matches — enough for a picker, and cheap on a large SyncedUser.
    """
    q = (request.GET.get('q') or '').strip()
    users = SyncedUser.objects.all()
    if q:
        users = users.filter(Q(email__icontains=q) | Q(display_name__icontains=q))
    users = users.order_by('-last_synced_at').values(
        'email', 'display_name', 'is_subscribed', 'block_mode')[:10]
    return JsonResponse({'results': [
        {'email': u['email'], 'name': u['display_name'],
         'subscribed': u['is_subscribed'], 'blocked': bool(u['block_mode'])}
        for u in users]}, headers={'Cache-Control': 'no-store'})


def _message_payload(row):
    """One user message as the app reads it, answer included."""
    return {
        'id': row.id,
        'kind': row.kind,
        'body': row.body,
        'sentAt': row.created_at.isoformat() if row.created_at else '',
        'notificationId': row.notification_id or 0,
        'notificationTitle': row.notification.title if row.notification else '',
        'reply': row.reply_body or '',
        'repliedAt': row.replied_at.isoformat() if row.replied_at else '',
    }


def _deliver_reply(row):
    """Send the admin's answer to a signed-in user's app inbox.

    Guests have no address to deliver to, so their answer waits in the thread the
    app fetches by device id. Delivering the notification here also means the
    answer arrives on the phone the way every other message does.
    """
    if not row.email:
        return False
    note = AppNotification.objects.create(
        title='Reply from support',
        body=row.reply_body,
        audience=AppNotification.AUDIENCE_SELECTED,
        app=row.app,
        created_by=row.replied_by,
        sent_at=timezone.now(),
    )
    AppNotificationRecipient.objects.bulk_create(
        [AppNotificationRecipient(notification=note, email=row.email,
                                  device_id=row.device_id)],
        ignore_conflicts=True)
    note.recipients_total = 1
    note.save(update_fields=['recipients_total'])
    return True


_NAME_SPLIT = re.compile(r'[^0-9A-Za-z]+')


def _initials(name):
    """Two letters for the conversation avatar."""
    parts = [part for part in _NAME_SPLIT.split(name or '') if part]
    if not parts:
        return '?'
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[1][0]).upper()


def _conversation_key(row):
    """One thread per address, or per device for a guest.

    The key is what ``?thread=`` carries, so it repeats back through the form
    and the pager without another lookup.
    """
    if row.email:
        return '%s|%s' % (row.app_id or 0, row.email.strip().lower())
    return '%s|device:%s' % (row.app_id or 0, (row.device_id or '').strip())


def _group_conversations(rows):
    """Fold messages into one row per thread, in the order they arrive.

    ``rows`` is newest first, which is the order the rail wants: a thread sits
    where its latest message sits.
    """
    threads = OrderedDict()
    for row in rows:
        key = _conversation_key(row)
        thread = threads.get(key)
        if thread is None:
            thread = {
                'key': key,
                'app': row.app,
                'app_label': row.app.name if row.app else '',
                'display_user': row.display_user,
                'email': row.email,
                'device_id': row.device_id,
                'device_type': row.device_type or '',
                'is_registered': bool(row.email),
                'initials': _initials(row.display_user),
                'total': 0,
                'waiting': 0,
                'last_body': row.body,
                'last_kind': row.kind,
                'last_at': row.created_at,
                'last_id': row.id,
            }
            threads[key] = thread
        thread['total'] += 1
        if not row.replied_at:
            thread['waiting'] += 1
    return list(threads.values())


def _conversation_messages(thread):
    """Every message of one thread, oldest first (newest if it is very long)."""
    rows = UserMessage.objects.select_related('app', 'notification')
    rows = rows.filter(app=thread['app']) if thread['app'] else rows.filter(app__isnull=True)
    if thread['is_registered']:
        rows = rows.filter(email__iexact=thread['email'])
    else:
        rows = rows.filter(email='', device_id=thread['device_id'])
    recent = list(rows.order_by('-created_at', '-id')[:THREAD_LIMIT])
    recent.reverse()
    return recent


def _conversation_from_key(key):
    """Rebuild a thread named by a key, for links pointing outside the window."""
    app_part, _, identity = (key or '').partition('|')
    app_id = int(app_part) if app_part.isdigit() else 0
    rows = UserMessage.objects.select_related('app', 'notification')
    rows = rows.filter(app_id=app_id) if app_id else rows.filter(app__isnull=True)
    if identity.startswith('device:'):
        rows = rows.filter(email='', device_id=identity[len('device:'):])
    elif identity:
        rows = rows.filter(email__iexact=identity)
    else:
        return None
    recent = list(rows.order_by('-created_at', '-id')[:THREAD_LIMIT])
    if not recent:
        return None
    return _group_conversations(recent)[0]


@login_required
@user_passes_test(is_staff_or_superuser)
def user_messages_admin(request):
    """Read what users wrote from the app and answer each one.

    Messages are grouped into one conversation per user (or per guest device) so
    the page reads as a chat console: the rail lists conversations, the pane shows
    the selected thread and the composer answers either the message the admin
    pointed at or whatever is still waiting. The list filters by app, by user kind
    (registered or guest) and by state (waiting or answered), with a free-text
    search over the address, device id and both bodies. Answering stamps the reply
    on the row and, for a signed-in sender, also sends it to their app inbox.

    Reading and answering now happen in the mailbox's Inbox folder
    (``mail_center``), which uses this same grouping; a GET is redirected there
    and a POST is still handled here so older forms keep working.
    """
    if request.method == 'GET':
        return redirect(reverse('mail_center') + '?folder=inbox')
    from django.core.paginator import Paginator

    if request.method == 'POST' and (request.POST.get('canned_action') or '').strip():
        message, error = support_desk.handle_canned_post(request)
        if message:
            messages.success(request, message)
        if error:
            messages.error(request, error)
        return redirect(reverse('user_messages_admin') + _message_filters(request))

    if request.method == 'POST':
        row = get_object_or_404(UserMessage, id=request.POST.get('message_id') or 0)
        raw_reply = (request.POST.get('reply') or '').strip()
        reply = support_desk.render_canned(raw_reply, row)
        if not reply:
            messages.error(request, 'A reply cannot be empty.')
        elif len(reply) > MAX_USER_MESSAGE_LEN:
            messages.error(request, 'Keep the reply under %d characters.'
                           % MAX_USER_MESSAGE_LEN)
        else:
            # The one-question CSAT is opt-in: only a reply whose composer
            # ticked "Ask for a rating" carries the link, and at most once per
            # thread.
            if (request.POST.get('ask_rating') or '').strip() == '1':
                reply = support_desk.ask_for_rating(row, request, reply)
            row.reply_body = reply
            row.replied_at = timezone.now()
            row.replied_by = getattr(request.user, 'username', '') or ''
            row.is_read = True
            row.save(update_fields=['reply_body', 'replied_at', 'replied_by',
                                    'is_read'])
            delivered = _deliver_reply(row)
            support_desk.bump_canned_use(raw_reply)
            log_action(request, 'user_message_reply', 'message #%d' % row.id,
                       'to=%s delivered=%s' % (row.email or row.device_id, delivered))
            messages.success(request, 'Replied to %s. %s' % (
                row.display_user,
                'Delivered to the app inbox.' if delivered
                else 'The app shows it in their message thread.'))
        return redirect(reverse('user_messages_admin') + _message_filters(request))

    rows = UserMessage.objects.select_related('app', 'notification')
    app_id = (request.GET.get('app') or '').strip()
    if app_id.isdigit():
        rows = rows.filter(app_id=int(app_id))

    user_kind = (request.GET.get('user') or 'all').lower()
    if user_kind == 'registered':
        rows = rows.exclude(email='')
    elif user_kind == 'guest':
        rows = rows.filter(email='')

    state = (request.GET.get('state') or 'open').lower()
    if state == 'open':
        rows = rows.filter(replied_at=None)
    elif state == 'answered':
        rows = rows.exclude(replied_at=None)

    q = (request.GET.get('q') or '').strip()
    if q:
        rows = rows.filter(Q(body__icontains=q) | Q(reply_body__icontains=q) |
                           Q(email__icontains=q) | Q(device_id__icontains=q))

    window = list(rows.order_by('-created_at', '-id')[:CONVERSATION_WINDOW])
    conversations = _group_conversations(window)
    by_key = {conv['key']: conv for conv in conversations}

    active_key = (request.GET.get('thread') or '').strip()
    active = by_key.get(active_key) if active_key else None
    if active is None and active_key:
        active = _conversation_from_key(active_key)
        if active is not None:
            conversations.insert(0, active)
            by_key[active['key']] = active
            active_key = active['key']
    if active is None:
        # Nothing picked yet: an unanswered thread is the one worth reading.
        active = next((conv for conv in conversations if conv['waiting']), None)
    if active is None and conversations:
        active = conversations[0]

    thread_messages = []
    reply_target = None
    if active is not None:
        active_key = active['key']
        thread_messages = _conversation_messages(active)
        # The window may have missed older messages of this thread, and the count
        # on the row is read from what the pane actually shows.
        active['total'] = len(thread_messages) or active['total']
        active['waiting'] = sum(1 for row in thread_messages if not row.replied_at)
        for row in reversed(thread_messages):
            if not row.replied_at:
                reply_target = row
                break
        if reply_target is None and thread_messages:
            reply_target = thread_messages[-1]

    page = Paginator(conversations, CONVERSATIONS_PER_PAGE).get_page(
        request.GET.get('page'))
    shown = list(page.object_list)
    if active is not None and active not in shown:
        # Keep the open thread reachable from the rail on every page.
        shown.insert(0, active)
        page.object_list = shown

    filter_qs = ''.join('&%s=%s' % (key, quote(value)) for key, value in (
        ('app', app_id),
        ('user', user_kind if user_kind != 'all' else ''),
        ('q', q),
    ) if value)

    return render(request, 'core/admin_user_messages.html', {
        'page': page,
        'conversations': conversations,
        'active': active,
        'active_key': active_key,
        'thread_messages': thread_messages,
        'reply_target': reply_target,
        'filter_qs': filter_qs,
        'thread_qs': filter_qs + '&state=' + quote(state),
        'apps': AndroidApp.objects.all().order_by('name'),
        'user_kind': user_kind,
        'state': state,
        'q': q,
        'app_id': app_id,
        'stats': _stats(),
        'support_stats': support_desk.stats(),
        'canned_replies': support_desk.canned_replies(),
        'thread_rating': _thread_rating(active),
    })


def _stats():
    """What the console's own tiles show, plus the desk's waiting counters."""
    from .support import stats as support_stats
    desk = support_stats()
    return {
        'total': UserMessage.objects.count(),
        'open': UserMessage.objects.filter(replied_at=None).count(),
        'registered': UserMessage.objects.exclude(email='').count(),
        'guest': UserMessage.objects.filter(email='').count(),
        'threads': (
            UserMessage.objects.exclude(email='').values('app_id', 'email')
            .distinct().count()
            + UserMessage.objects.filter(email='').values('app_id', 'device_id')
            .distinct().count()),
        'overdue': desk['overdue'],
        'oldest_wait_hours': desk['oldest_wait_hours'],
        'median_first_reply_hours': desk['median_first_reply_hours'],
        'sla_hours': desk['sla_hours'],
    }


def _thread_rating(active):
    """The ticket behind the open thread: acked, asked, and how it was rated."""
    if not active:
        return None
    from .models import SupportTicket
    return SupportTicket.objects.filter(key=active['key']).first()


def _message_filters(request):
    """Keep the current filters on the redirect back to the list."""
    state = []
    for key in ('app', 'user', 'state', 'q', 'page', 'thread'):
        value = (request.POST.get(key) or '').strip()
        if value:
            state.append('%s=%s' % (key, quote(value)))
    return '?' + '&'.join(state) if state else ''


def _payload(note, recipient, request=None):
    """One message as the app reads it.

    The link is handed over as this recipient's own tracked URL, so a tap can be
    counted for the person it belongs to without putting an address in the URL.
    """
    link = note.link_url
    if link and recipient is not None and request is not None:
        if not recipient.link_token:
            import uuid as _uuid
            recipient.link_token = _uuid.uuid4().hex[:32]
            recipient.save(update_fields=['link_token'])
        link = request.build_absolute_uri(
            reverse('notification_link', args=[recipient.link_token]))
    return {
        'id': note.id,
        'title': note.title,
        'body': note.body,
        'link': link,
        'sentAt': note.sent_at.isoformat() if note.sent_at else '',
        'read': bool(recipient and recipient.read_at),
        'readAt': recipient.read_at.isoformat() if recipient and recipient.read_at else '',
    }


def api_notifications(request):
    """GET /api/notifications/?email=... — the caller's messages.

    Same Basic auth + app headers as every other app endpoint. Returning a
    message marks it delivered; opening it calls api_notifications_read.
    """
    app_match, err = _validate_android_auth(request)
    if err:
        return err

    email = (request.GET.get('email') or '').strip().lower()
    if not email:
        return JsonResponse({'status': 'error', 'message': 'Email is required'}, status=400)

    email, auth_err = authenticate_user(request, email, app_match, endpoint='api/notifications')
    if auth_err:
        return auth_err

    block_err = _enforce_user_block(email, app_match)
    if block_err:
        return block_err

    device_id = (request.GET.get('deviceId') or '').strip()[:100]
    since = (request.GET.get('since') or '').strip()

    profile = SyncedUser.objects.filter(email__iexact=email).first()
    subscribed = bool(profile and profile.is_subscribed)

    match = Q(audience=AppNotification.AUDIENCE_ALL)
    match |= Q(audience=(AppNotification.AUDIENCE_SUBSCRIBED if subscribed
                         else AppNotification.AUDIENCE_UNSUBSCRIBED))
    match |= Q(audience=AppNotification.AUDIENCE_SELECTED, recipients__email=email)

    notes = AppNotification.objects.filter(match, is_active=True,
                                          sent_at__isnull=False,
                                          deleted_at__isnull=True)
    if since:
        try:
            notes = notes.filter(sent_at__gt=parse_datetime(since) or timezone.now())
        except (TypeError, ValueError):
            pass
    notes = notes.distinct().order_by('-sent_at')[:50]

    now = timezone.now()
    items, unread = [], 0
    for note in notes:
        recipient, _created = AppNotificationRecipient.objects.get_or_create(
            notification=note, email=email, defaults={'device_id': device_id})
        fields = []
        if recipient.delivered_at is None:
            recipient.delivered_at = now
            fields.append('delivered_at')
        if device_id and recipient.device_id != device_id:
            recipient.device_id = device_id
            fields.append('device_id')
        if fields:
            recipient.save(update_fields=fields)
        if not recipient.read_at:
            unread += 1
        items.append(_payload(note, recipient, request))

    return JsonResponse({'status': 'ok', 'unread': unread, 'notifications': items})


@csrf_exempt
def api_notifications_read(request):
    """POST /api/notifications/read/ {email, ids: [...]} — mark as read.

    CSRF exempt: the app authenticates with Basic auth and sends no cookies,
    so the CSRF check could only ever reject it (it did — a 403 that left
    every message unread on the site).
    """
    app_match, err = _validate_android_auth(request)
    if err:
        return err
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'POST required'}, status=405)

    try:
        body = json.loads(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON body'}, status=400)

    email = (body.get('email') or '').strip().lower()
    ids = body.get('ids') or []
    if not email:
        return JsonResponse({'status': 'error', 'message': 'Email is required'}, status=400)

    email, auth_err = authenticate_user(request, email, app_match, endpoint='api/notifications/read')
    if auth_err:
        return auth_err
    if not isinstance(ids, list) or not ids:
        return JsonResponse({'status': 'error', 'message': 'ids must be a non-empty list'}, status=400)

    block_err = _enforce_user_block(email, app_match)
    if block_err:
        return block_err

    clean_ids = []
    for value in ids[:200]:
        try:
            clean_ids.append(int(value))
        except (TypeError, ValueError):
            continue

    now = timezone.now()
    updated = 0
    for row in AppNotificationRecipient.objects.filter(email=email,
                                                       notification_id__in=clean_ids):
        row.read_count += 1
        row.read_at = row.read_at or now
        row.delivered_at = row.delivered_at or now
        row.save(update_fields=['read_at', 'read_count', 'delivered_at'])
        updated += 1

    return JsonResponse({'status': 'ok', 'updated': updated, 'readAt': now.isoformat()})


@csrf_exempt
def api_user_messages(request):
    """GET/POST /api/messages/ — the app's half of the conversation.

    POST stores one message: a reply to a notification (``notificationId`` set)
    or a suggestion typed from the inbox. GET returns the caller's own messages
    with the admin's answers, so the thread survives a reinstall and a guest
    device that never signed in can still be answered. Auth is the same Basic +
    app header pair every other app endpoint uses.
    """
    app_match, err = _validate_android_auth(request)
    if err:
        return err

    if request.method == 'GET':
        email = (request.GET.get('email') or '').strip().lower()
        device_id = (request.GET.get('deviceId') or '').strip()[:100]
        if email:
            # A signed-in reading is always scoped to the credential, never to
            # the address the caller typed.
            email, auth_err = authenticate_user(request, email, app_match, endpoint='api/messages')
            if auth_err:
                return auth_err
        rows = UserMessage.objects.filter(app=app_match).select_related('notification')
        if email:
            # Messages written before signing in belong to this device too.
            rows = rows.filter(Q(email=email) | Q(email='', device_id=device_id))
        elif device_id:
            rows = rows.filter(device_id=device_id, email='')
        else:
            return JsonResponse({'status': 'error',
                                 'message': 'email or deviceId is required'}, status=400)
        return JsonResponse({'status': 'ok',
                             'messages': [_message_payload(row) for row in rows[:100]]},
                            headers={'Cache-Control': 'no-store'})

    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'GET or POST required'},
                            status=405)

    try:
        body = json.loads(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON body'}, status=400)

    text = (body.get('body') or '').strip()
    email = (body.get('email') or '').strip().lower()
    device_id = (body.get('deviceId') or '').strip()[:100]
    device_type = (body.get('deviceType') or '').strip()[:10]
    kind = (body.get('kind') or UserMessage.KIND_SUGGESTION).strip()
    if kind not in {value for value, _ in UserMessage.KIND_CHOICES}:
        kind = UserMessage.KIND_SUGGESTION

    if not text:
        return JsonResponse({'status': 'error', 'message': 'A message is required'}, status=400)
    if not email and not device_id:
        return JsonResponse({'status': 'error', 'message': 'email or deviceId is required'},
                            status=400)

    if email:
        email, auth_err = authenticate_user(request, email, app_match, endpoint='api/messages')
        if auth_err:
            return auth_err
        block_err = _enforce_user_block(email, app_match)
        if block_err:
            return block_err

    hour_ago = timezone.now() - timedelta(hours=1)
    recent = UserMessage.objects.filter(created_at__gte=hour_ago)
    recent = recent.filter(email=email) if email else recent.filter(device_id=device_id)
    if recent.count() >= MAX_USER_MESSAGES_PER_HOUR:
        return JsonResponse({'status': 'error',
                             'message': 'Too many messages, try again later'}, status=429)

    try:
        notification_id = int(body.get('notificationId') or 0)
    except (TypeError, ValueError):
        notification_id = 0
    notification = None
    if notification_id:
        notification = AppNotification.objects.filter(id=notification_id,
                                                      app=app_match).first()

    row = UserMessage.objects.create(
        app=app_match, notification=notification, email=email,
        device_id=device_id, device_type=device_type, kind=kind,
        body=text[:MAX_USER_MESSAGE_LEN],
    )
    # First message of a thread gets an immediate acknowledgement (see
    # core.support). It never raises, so a stored message is still a success.
    support_desk.auto_acknowledge(row)
    return JsonResponse({'status': 'ok', 'message': _message_payload(row)},
                        headers={'Cache-Control': 'no-store'})
