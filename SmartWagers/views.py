from django.shortcuts import render, redirect
from django.urls import reverse
from django.http import JsonResponse, HttpResponseForbidden, FileResponse, HttpResponse
from django.db import transaction as db_transaction, IntegrityError
from django.db.models import Sum, Count, Q, F
from django.db.models.deletion import ProtectedError
from django.views.decorators.http import require_GET, require_http_methods
from django.views.decorators.csrf import ensure_csrf_cookie
from . import services as services
from . import masterlock
from channels.layers import get_channel_layer
from asgiref.sync import async_to_sync
from django.contrib.auth.decorators import login_required
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from .models import (
    AdminBankTransaction, Event, Fight_Results, SessionLog, Settings,
    TellerCloseOut, TellerStatus, TellerTransaction, Wagers,
)
from django.contrib.auth.models import Group, User
from django.contrib.auth.views import LoginView
from django.contrib.auth.views import LogoutView
from django.utils.timezone import now
from django.utils.text import slugify
from django.conf import settings
import io
import logging
import math
import zipfile
from pathlib import Path

logger = logging.getLogger('SmartWagers.views')

# views.py
class LogoutViaPost(LogoutView):
    def post(self, request, *args, **kwargs):
        session = SessionLog.objects.filter(
            user=request.user,
            logout_time__isnull=True
        ).order_by('-login_time').first()

        if session:
            session.logout_time = now()
            session.save()

        logger.info("LOGOUT: user=%s ip=%s", request.user.username, _get_client_ip(request))
        return super().post(request, *args, **kwargs)


def role_home_url(user):
    """Return the landing URL for this user's primary role, or None."""
    groups = set(user.groups.values_list('name', flat=True))
    if 'admin' in groups:
        return reverse('admin-page')
    if 'teller' in groups:
        return reverse('user-page')
    if 'display' in groups:
        return reverse('index')
    return None


def unauthorized(request):
    """Shown when a user has no admin/teller/display group."""
    return render(request, '403.html', status=403)


@require_GET
def health(request):
    """Process liveness probe. Always 200 while Daphne can serve the view."""
    from .operations_status import liveness_payload

    response = JsonResponse(liveness_payload())
    response['Cache-Control'] = 'no-store'
    return response


@require_GET
def health_ready(request):
    """Readiness probe. Returns 503 when the database, Redis, or release state is not usable."""
    from .operations_status import readiness_payload

    ok, payload = readiness_payload()
    response = JsonResponse(payload, status=200 if ok else 503)
    response['Cache-Control'] = 'no-store'
    return response


@login_required
@require_GET
def operations_status(request):
    """Superuser or admin operations snapshot. Does not include secret values."""
    is_admin = request.user.is_superuser or request.user.groups.filter(name='admin').exists()
    if not is_admin:
        return JsonResponse({'ok': False, 'error': 'forbidden'}, status=403)
    from .operations_status import operations_payload

    response = JsonResponse(operations_payload())
    response['Cache-Control'] = 'no-store'
    return response


@ensure_csrf_cookie
@require_http_methods(['GET', 'POST'])
def master_lock_page(request):
    """
    Standalone activation page (accessible while locked).
    GET renders the form; POST enable/extend/disable with the master key.
    """
    client_id = _get_client_ip(request)
    status = masterlock.get_status(touch_heartbeat=False)

    if request.method == 'POST':
        action = (request.POST.get('action') or '').strip().lower()
        # Disable is only available to logged-in superusers (Settings page).
        # The locked recovery page may only enable/extend with the master key.
        if action in ('disable', 'lock_now', 'unlock'):
            if not (request.user.is_authenticated and request.user.is_superuser):
                return JsonResponse(
                    {'ok': False, 'error': 'Only superusers can change the operations lock.'},
                    status=403,
                )
        master_key = request.POST.get('master_key') or ''
        actor = request.user.username if request.user.is_authenticated else ''
        try:
            if action == 'enable':
                status = masterlock.enable_lock(
                    master_key=master_key, client_id=client_id, actor=actor,
                )
            elif action == 'extend':
                status = masterlock.extend_lock(
                    master_key=master_key, client_id=client_id, actor=actor,
                )
            elif action == 'disable':
                status = masterlock.disable_lock(
                    master_key=master_key, client_id=client_id, actor=actor,
                )
            elif action == 'lock_now':
                status = masterlock.lock_now(
                    master_key=master_key, client_id=client_id, actor=actor,
                )
            elif action == 'unlock':
                status = masterlock.unlock(
                    master_key=master_key, client_id=client_id, actor=actor,
                )
            else:
                return JsonResponse({'ok': False, 'error': masterlock.GENERIC_AUTH_ERROR}, status=400)

            logger.info(
                'MASTER LOCK UI action=%s ok=1 locked=%s manual_locked=%s actor=%s ip=%s',
                action,
                status.get('locked'),
                status.get('manual_locked'),
                actor or '?',
                client_id,
            )
            notify_lock_change()
            payload = {'ok': True, **{k: status.get(k) for k in (
                'locked', 'enabled', 'manual_locked', 'lock_reasons',
                'valid_until', 'extension_count', 'extension_days',
            )}}
            # Prefer JSON for fetch; form posts without Accept still get JSON.
            return JsonResponse(payload)
        except masterlock.MasterLockAuthError:
            logger.warning('MASTER LOCK UI action=%s rejected ip=%s', action, client_id)
            return JsonResponse({'ok': False, 'error': masterlock.GENERIC_AUTH_ERROR}, status=403)
        except masterlock.MasterLockError as exc:
            logger.warning('MASTER LOCK UI action=%s failed ip=%s err=%s', action, client_id, exc)
            return JsonResponse({'ok': False, 'error': masterlock.GENERIC_AUTH_ERROR}, status=400)
        finally:
            # Avoid retaining the submitted key in locals longer than needed.
            master_key = ''

    # If already unlocked, send operators back to login / home.
    if not status.get('locked'):
        if request.user.is_authenticated:
            home = role_home_url(request.user)
            if home:
                return redirect(home)
        return redirect('login')

    response = render(request, 'SmartWagers/master_lock.html', {
        'lock_status': status,
        'extension_days': masterlock.EXTENSION_DAYS,
    })
    response['Cache-Control'] = 'no-store'
    return response


@require_GET
def master_lock_status(request):
    """Return current master lock status (JSON)."""
    status = masterlock.get_status(touch_heartbeat=False)
    response = JsonResponse({
        'ok': True,
        'locked': bool(status.get('locked')),
        'enabled': bool(status.get('enabled')),
        'manual_locked': bool(status.get('manual_locked')),
        'lock_reasons': status.get('lock_reasons') or [],
        'valid_until': status.get('valid_until'),
        'extension_days': masterlock.EXTENSION_DAYS,
    })
    response['Cache-Control'] = 'no-store'
    return response


def teller_is_online(user):
    """Return True if the teller's admin-controlled online flag is set."""
    ts, _ = TellerStatus.objects.get_or_create(user=user, defaults={'is_online': True})
    return ts.is_online


def teller_offline_response():
    """JSON response when an offline teller attempts a restricted action."""
    return JsonResponse({'ok': False, 'error': 'teller_offline'}, status=403)


def teller_station_closed_response():
    """JSON response when a teller with a closed station attempts a restricted action."""
    return JsonResponse({'ok': False, 'error': 'station_closed'}, status=403)


def teller_action_blocked_response(user, *, action=None, transaction_id=None):
    """Return the appropriate 403 when a teller action is blocked."""
    if services.teller_station_is_closed(user):
        services.log_teller_action(
            action or 'action',
            user,
            transaction_id=transaction_id,
            outcome='station_closed',
            level='warning',
        )
        return teller_station_closed_response()
    if not teller_is_online(user):
        services.log_teller_action(
            action or 'action',
            user,
            transaction_id=transaction_id,
            outcome='teller_offline',
            level='warning',
        )
        return teller_offline_response()
    return None


def notify_teller_online_status(teller_id, is_online):
    """Broadcast a teller's online/offline change to all teller WebSocket clients."""
    channel_layer = get_channel_layer()
    if channel_layer is None:
        return
    try:
        async_to_sync(channel_layer.group_send)(
            'user',
            {
                'type': 'send_data',
                'teller_online': is_online,
                'teller_id': teller_id,
            },
        )
    except Exception:
        logger.exception(
            "notify_teller_online_status: broadcast failed for teller_id=%s is_online=%s "
            "— status was still saved",
            teller_id,
            is_online,
        )


def notify_force_logout(user_id, keep_session):
    """Kick other live websocket clients for this user (single-session tellers)."""
    channel_layer = get_channel_layer()
    if channel_layer is None:
        return
    try:
        async_to_sync(channel_layer.group_send)(
            f'user_{user_id}',
            {
                'type': 'force_logout',
                'keep_session': keep_session,
            },
        )
    except Exception:
        logger.exception(
            "notify_force_logout: broadcast failed for user_id=%s",
            user_id,
        )


def notify_payouts_held_status(held):
    """Broadcast live payout hold/resume to teller and administrator clients."""
    channel_layer = get_channel_layer()
    if channel_layer is None:
        return
    payload = {
        'type': 'send_data',
        'payouts_held': bool(held),
    }
    for group_name in ('user', 'administrator'):
        try:
            async_to_sync(channel_layer.group_send)(group_name, payload)
        except Exception:
            logger.exception(
                "notify_payouts_held_status: broadcast failed for group=%s held=%s "
                "— hold status was still saved",
                group_name,
                held,
            )


class RoleBasedLoginView(LoginView):
    # If the session cookie is still valid (browser closed without logout),
    # send the user straight to their role page instead of showing login again.
    redirect_authenticated_user = True

    def form_valid(self, form):
        response = super().form_valid(form)
        user = self.request.user
        groups = list(user.groups.values_list('name', flat=True))

        # Tellers may only keep one live session. A new login replaces any
        # previous laptop/browser session and kicks that client over websocket.
        if 'teller' in groups:
            keep_key = self.request.session.session_key
            replaced = _invalidate_user_sessions(user, exclude_key=keep_key)
            SessionLog.objects.filter(
                user=user, logout_time__isnull=True,
            ).update(logout_time=now())
            notify_force_logout(user.pk, keep_key)
            if replaced:
                logger.info(
                    "LOGIN: user=%s replaced %s previous session(s)",
                    user.username, replaced,
                )

        SessionLog.objects.create(user=user, login_time=now())
        logger.info(
            "LOGIN: user=%s groups=%s ip=%s",
            user.username, groups, _get_client_ip(self.request),
        )
        return response

    def get_success_url(self):
        # Intentionally ignore ?next= so a teller cannot be sent to /administrator
        # (or any other path) via the login redirect parameter.
        url = role_home_url(self.request.user)
        if url:
            return url
        logger.warning(
            "LOGIN: user=%s has no recognized group — redirecting to unauthorized",
            self.request.user.username,
        )
        return reverse('unauthorized')


def _get_client_ip(request):
    """Return the best-effort client IP from request headers."""
    x_forwarded = request.META.get('HTTP_X_FORWARDED_FOR')
    if x_forwarded:
        return x_forwarded.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR', '?')


def group_required(group_name):
    def decorator(view_func):
        @login_required
        def _wrapped_view(request, *args, **kwargs):
            if request.user.groups.filter(name=group_name).exists():
                return view_func(request, *args, **kwargs)

            # Wrong role: show Access Denied modal for browser navigations
            # (e.g. teller clicks Main/Admin). APIs get a JSON 403.
            logger.warning(
                "FORBIDDEN: user=%s requires group=%s method=%s path=%s",
                request.user.username, group_name, request.method, request.path,
            )
            if (
                request.headers.get('X-Requested-With') == 'XMLHttpRequest'
                or 'application/json' in request.headers.get('Accept', '')
                or request.method not in ('GET', 'HEAD')
            ):
                return JsonResponse({'ok': False, 'error': 'Forbidden'}, status=403)
            return render(request, '403.html', status=403)
        return _wrapped_view
    return decorator

def get_teller_information(request):
    user = request.user
    username = user.username
    full_name = f"{user.first_name} {user.last_name}"
    email = user.email
    logger.debug("get_teller_information: user=%s", username)

@login_required
def get_button_state_view(request):
    mstate, wstate = services.get_control_status()
    return JsonResponse({"mstate": mstate, "wstate": wstate})

@login_required
def get_fight_results_view(request):
    results = services.get_fight_results('fightnum', 'side', 'odds')
    return JsonResponse(list(results), safe=False)

@login_required
def get_fight_status_view(request):
    overall_status, meron_status, wala_status, fightnum = services.get_fight_status()
    active_event = services.get_active_event()
    readiness = services.get_event_closeout_readiness(event=active_event)
    return JsonResponse({
        "overall_status": overall_status,
        "meron_status": meron_status,
        "wala_status": wala_status,
        "fightnum": fightnum,
        "event_active": active_event is not None,
        "event_name": active_event.name if active_event else "",
        "event_setup_editable": services.event_setup_is_editable(active_event),
        "can_end_event": readiness['can_end_event'],
        "closeout": {
            "all_stations_closed": readiness['all_stations_closed'],
            "admin_cash_counted": readiness['admin_cash_counted'],
            "all_teller_cash_collected": readiness['all_teller_cash_collected'],
            "stations_total": readiness['stations_total'],
            "stations_closed": readiness['stations_closed'],
            "stations_counted": readiness['stations_counted'],
        },
    })

@login_required
def get_pot_values(request):
    m_total_pot, m_payout, w_total_pot, w_payout, total_pot, fight_num = services.get_Totals()
    return JsonResponse({"M_total_bet": m_total_pot, "M_payout": m_payout, "W_total_bet": w_total_pot, "W_payout": w_payout, "Total_pot": total_pot, "fight_num": fight_num})

# Create your views here.
@group_required('display')
def index(request):
    meron_total, meron_payout, wala_total, wala_payout, total_bet, fightnum = services.get_Totals() 

    return render( request, 'SmartWagers/index.html', {
        'M_total_bet' : format(int(meron_total), ','),
        'M_payout' : meron_payout,
        'W_total_bet' : format(int(wala_total), ','),
        'W_payout' : wala_payout
    })

def SuperUser(request):
    return None

def Reports(request):
    return None

@login_required
def reprint_wager(request):
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'method_not_allowed'}, status=405)

    transaction_id = request.POST.get('transaction_id', '').strip()
    if not transaction_id:
        return JsonResponse({'ok': False, 'error': 'missing_transaction_id'}, status=400)

    normalized_txn = services.normalize_logged_transaction_id(transaction_id)

    if request.user.groups.filter(name='teller').exists():
        blocked = teller_action_blocked_response(
            request.user,
            action='reprint',
            transaction_id=normalized_txn,
        )
        if blocked is not None:
            return blocked

    is_admin = request.user.groups.filter(name='admin').exists()
    is_teller = request.user.groups.filter(name='teller').exists()
    if not is_admin and not is_teller:
        services.log_teller_action(
            'reprint',
            request.user,
            transaction_id=normalized_txn,
            outcome='forbidden',
            level='warning',
        )
        return JsonResponse({'ok': False, 'error': 'Forbidden'}, status=403)

    # Tellers may only reprint their own tickets; admins may reprint any.
    cashier_filter = None
    remit_user_filter = None
    if is_teller and not is_admin:
        cashier_filter = request.user.username
        remit_user_filter = request.user

    print_required = services.is_wager_receipt_printing_enabled()

    if transaction_id.lower() == 'test':
        event_scope, apply_end_bound = services.get_event_scope()
        if is_admin:
            current_total = services.get_admin_fund_summary(
                event=event_scope,
                apply_end_bound=apply_end_bound,
            )['balance']
        else:
            current_total, _ = _compute_teller_balance(
                request.user,
                event=event_scope,
                apply_end_bound=apply_end_bound,
            )
        services.log_teller_action(
            'reprint',
            request.user,
            transaction_id='test',
            outcome='test_ok',
        )
        return JsonResponse({
            'ok': True,
            'receipt_type': 'test',
            'print_required': print_required,
            'receipt': {
                # Keep wager compatibility so older local print agents still
                # produce a usable test slip and barcode.
                'receipt_type': 'wager',
                'test_print': True,
                'transaction_id': 'test',
                'fightnum': 'TEST',
                'side': 'PRINTER TEST',
                'cashier': str(request.user),
                'amount': current_total,
                'date': now().strftime("%Y-%m-%d %H:%M:%S"),
            },
        })

    receipt = services.lookup_wager_for_reprint(
        transaction_id, cashier=cashier_filter,
    )
    if receipt is not None:
        services.log_teller_action(
            'reprint',
            request.user,
            transaction_id=receipt.get('transaction_id') or normalized_txn,
            outcome='wager_ok',
            receipt_type='wager',
        )
        return JsonResponse({
            'ok': True,
            'receipt_type': 'wager',
            'print_required': print_required,
            'receipt': receipt,
        })

    remit_receipt = services.lookup_remit_for_reprint(
        transaction_id, user=remit_user_filter,
    )
    if remit_receipt is not None:
        services.log_teller_action(
            'reprint',
            request.user,
            transaction_id=remit_receipt.get('transaction_id') or normalized_txn,
            outcome='remit_ok',
            receipt_type='remit',
        )
        return JsonResponse({
            'ok': True,
            'receipt_type': 'remit',
            'print_required': print_required,
            'receipt': remit_receipt,
        })

    services.log_teller_action(
        'reprint',
        request.user,
        transaction_id=normalized_txn,
        outcome='notfound',
        level='warning',
    )
    return JsonResponse({
        'ok': False,
        'error': 'notfound',
        'transaction_id': services.normalize_wager_transaction_id(transaction_id),
    })

def notify_bet_updates():
    """Broadcast current pot values to all live UI groups after a wager changes."""
    channel_layer = get_channel_layer()
    if channel_layer is None:
        logger.error("notify_bet_updates: channel layer is None — WebSocket broadcast skipped")
        return

    mtotal, mpayout, wtotal, wpayout, _total_bet, fightnum = services.get_Totals()
    payload = {
        'type': 'send_data',
        'mtotal': format(int(mtotal), ','),
        'mpayout': mpayout,
        'wtotal': format(int(wtotal), ','),
        'wpayout': wpayout,
        'fightnum': fightnum,
    }
    for group in ["index", "user", "administrator"]:
        try:
            async_to_sync(channel_layer.group_send)(group, payload)
        except Exception:
            logger.exception(
                "notify_bet_updates: broadcast to %s failed — wager was still saved",
                group,
            )


def notify_pending_bet_approval():
    """Notify admin clients that a teller bet is waiting for approval."""
    channel_layer = get_channel_layer()
    if channel_layer is None:
        return
    try:
        async_to_sync(channel_layer.group_send)(
            'administrator',
            {
                'type': 'send_data',
                'pending_bet_approval': True,
            },
        )
    except Exception:
        logger.exception("notify_pending_bet_approval: broadcast failed")

def notify_lock_change():
    """Tell open clients to show or hide the read-only operations banner."""
    status = masterlock.get_status(touch_heartbeat=False)
    channel_layer = get_channel_layer()
    if channel_layer is None:
        return
    payload = {
        'type': 'send_data',
        'app_locked': bool(status.get('locked')),
        'manual_locked': bool(status.get('manual_locked')),
        'lock_reasons': status.get('lock_reasons') or [],
    }
    for group in ('administrator', 'user', 'index'):
        try:
            async_to_sync(channel_layer.group_send)(group, payload)
        except Exception:
            logger.exception('notify_lock_change: broadcast to %s failed', group)


def notify_event_change():
    """Broadcast an event-state change to all connected clients so they re-poll get_fight_status_view."""
    channel_layer = get_channel_layer()
    if channel_layer is None:
        return
    overall_status, meron_status, wala_status, fightnum = services.get_fight_status()
    # New events start with payouts_held=False; clear any stale hold UI on
    # long-lived teller/admin sockets without requiring a page reload.
    payouts_held = services.is_payouts_held()
    for group in ["administrator", "user", "index"]:
        try:
            async_to_sync(channel_layer.group_send)(
                group,
                {
                    'type': 'send_data',
                    'fight_status': 'event_changed',
                    'overall_status': overall_status,
                    'meron_status': meron_status,
                    'wala_status': wala_status,
                    'fightnum': fightnum,
                    'payouts_held': payouts_held,
                },
            )
        except Exception:
            logger.exception(
                "notify_event_change: broadcast to %s failed",
                group,
            )

def pending_wager_ajax_response(pending, *, duplicate=False):
    """JSON payload for a teller bet waiting on admin approval (no receipt yet)."""
    return JsonResponse({
        'ok': True,
        'pending': True,
        'requires_approval': True,
        'duplicate': duplicate,
        'transaction_id': pending.transactionid,
        'print_required': False,
        'bet_limit': services.get_teller_bet_limit(),
        'amount': pending.wager,
        'side': pending.side,
        'fightnum': pending.fightnum,
    })


def wager_ajax_response(saved_wager, duplicate=False):
    meron_total, meron_payout, wala_total, wala_payout, total_bet, fightnum = services.get_Totals()
    notify_bet_updates()
    return JsonResponse({
        'ok': True,
        'pending': False,
        'duplicate': duplicate,
        'transaction_id': saved_wager.transactionid,
        'print_required': services.is_wager_receipt_printing_enabled(),
        'receipt': services.build_wager_receipt_payload(saved_wager),
        'M_total_bet': format(int(meron_total), ','),
        'M_payout': meron_payout,
        'W_total_bet': format(int(wala_total), ','),
        'W_payout': wala_payout,
        'fightnum': fightnum,
    })

@group_required('admin')
def Main_admin(request):
    #initialize
    meron_total, meron_payout, wala_total, wala_payout, total_bet, fightnum = services.get_Totals() 
    current_fn = services.get_fightnum()
    admin_fund = services.get_admin_fund_summary()

    logger.debug("Main_admin page: user=%s", request.user)

    if request.method == 'POST':
        try:
            wager = int(request.POST.get('wager_value', 0))
        except (ValueError, TypeError):
            wager = 0
        wager_id = request.POST.get('wager_id', None)

        if wager <= 0:
            return JsonResponse({'ok': False, 'error': 'invalid_amount'}, status=400)

        if services.is_discard_trailing_3_6_enabled() and services.is_wrong_punch_amount(wager):
            return JsonResponse({
                'ok': False,
                'error': 'wrong_punch',
            }, status=400)

        if not services.is_match_open():
            if request.headers.get('x-requested-with') == 'XMLHttpRequest':
                return JsonResponse({
                    'ok': False,
                    'error': 'betting_closed',
                    'blocked_betting_side': wager_id,
                }, status=409)
            return render(request, 'SmartWagers/administrator.html', {
                'M_total_bet': format(int(meron_total), ','),
                'M_payout': meron_payout,
                'W_total_bet': format(int(wala_total), ','),
                'W_payout': wala_payout,
                'blocked_betting_side': wager_id,
                'admin_fund': admin_fund,
                'discard_trailing_3_6': services.is_discard_trailing_3_6_enabled(),
                'payouts_held': services.is_payouts_held(),
            })

        if request.headers.get('x-requested-with') != 'XMLHttpRequest':
            return HttpResponseForbidden("AJAX submission is required to place a bet.")

        # Register first, then let the client print. Failed prints can be reprinted.
        # require_side_open=False: admins may bet on a per-side-closed market.
        try:
            saved_wager, created = services.add_wager(
                wager, wager_id, current_fn,
                cashier=str(request.user),
                require_side_open=False,
                client_request_id=request.POST.get('client_request_id'),
                amount_source=request.POST.get('amount_source'),
            )
        except services.BettingClosedError:
            return JsonResponse({
                'ok': False,
                'error': 'betting_closed',
                'blocked_betting_side': wager_id,
            }, status=409)
        except services.PendingWagerAwaitingApprovalError:
            # Admin bets never create pending rows; colliding client_request_id
            # with a teller's pending approval is a client bug / replay.
            return JsonResponse({
                'ok': False,
                'error': 'awaiting_approval',
            }, status=409)
        return wager_ajax_response(saved_wager, duplicate=not created)

    return render( request, 'SmartWagers/administrator.html', {
        'M_total_bet' : format(int(meron_total), ','),
        'M_payout' : meron_payout,
        'W_total_bet' : format(int(wala_total), ','),
        'W_payout' : wala_payout,
        'admin_fund': admin_fund,
        'discard_trailing_3_6': services.is_discard_trailing_3_6_enabled(),
        'payouts_held': services.is_payouts_held(),
    })


def _admin_fund_payload(event):
    summary = services.get_admin_fund_summary(event=event)
    transactions = AdminBankTransaction.objects.filter(
        event=event,
    ).select_related('admin')[:20]
    return {
        'ok': True,
        'active': True,
        'event_id': event.pk,
        'event_name': event.name,
        **summary,
        'transactions': [
            {
                'id': txn.pk,
                'transaction_id': txn.transaction_id,
                'transaction_type': txn.transaction_type,
                'amount': round(txn.amount, 2),
                'admin': (
                    f"{txn.admin.first_name} {txn.admin.last_name}".strip()
                    or txn.admin.username
                ),
                'created_at': txn.created_at.strftime('%Y-%m-%d %H:%M:%S'),
                'fightnum': txn.fightnum,
            }
            for txn in transactions
        ],
    }


@group_required('admin')
def admin_fund_status(request):
    if request.method != 'GET':
        return JsonResponse(
            {'ok': False, 'error': 'method_not_allowed'},
            status=405,
        )
    event = services.get_active_event()
    if event is None:
        return JsonResponse({
            'ok': True,
            'active': False,
            'balance': 0.0,
            'bank_borrowed': 0.0,
            'bank_remitted': 0.0,
            'net_bank_funding': 0.0,
            'transactions': [],
        })
    return JsonResponse(_admin_fund_payload(event))


@group_required('admin')
def admin_bank_transaction(request):
    if request.method != 'POST':
        return JsonResponse(
            {'ok': False, 'error': 'method_not_allowed'},
            status=405,
        )

    transaction_type = request.POST.get(
        'transaction_type', '',
    ).strip().upper()
    if transaction_type not in (
        AdminBankTransaction.BORROW,
        AdminBankTransaction.REMIT,
    ):
        return JsonResponse(
            {'ok': False, 'error': 'invalid_type'},
            status=400,
        )
    try:
        amount = round(float(request.POST.get('amount', '')), 2)
    except (ValueError, TypeError):
        return JsonResponse(
            {'ok': False, 'error': 'invalid_amount'},
            status=400,
        )
    if amount <= 0:
        return JsonResponse(
            {'ok': False, 'error': 'invalid_amount'},
            status=400,
        )

    with db_transaction.atomic():
        Event.objects.filter(is_active=True).update(
            is_active=F('is_active'),
        )
        event = Event.objects.filter(is_active=True).order_by(
            '-started_at',
        ).first()
        if event is None:
            return JsonResponse(
                {'ok': False, 'error': 'no_active_event'},
                status=409,
            )

        if transaction_type == AdminBankTransaction.REMIT:
            balance = services.get_admin_fund_summary(event=event)['balance']
            if amount > balance:
                return JsonResponse({
                    'ok': False,
                    'error': 'exceeds_admin_fund',
                    'balance': balance,
                }, status=400)

        txn = AdminBankTransaction.objects.create(
            event=event,
            admin=request.user,
            transaction_type=transaction_type,
            amount=amount,
        )

    logger.info(
        "ADMIN BANK TXN: id=%s type=%s amount=%.2f admin=%s event=%s",
        txn.pk, transaction_type, amount, request.user.username, event.pk,
    )
    payload = _admin_fund_payload(event)
    payload.update({
        'print_required': services.is_wager_receipt_printing_enabled(),
        'created_transaction': {
            'id': txn.pk,
            'transaction_id': txn.transaction_id,
            'transaction_type': txn.transaction_type,
            'amount': round(txn.amount, 2),
            'admin': (
                f"{txn.admin.first_name} {txn.admin.last_name}".strip()
                or txn.admin.username
            ),
            'created_at': txn.created_at.strftime('%Y-%m-%d %H:%M:%S'),
            'fightnum': txn.fightnum,
        },
    })
    return JsonResponse(payload)

   
@group_required('teller')
def Teller(request):
    #initialize
    meron_total, meron_payout, wala_total, wala_payout, total_bet , fightnum= services.get_Totals() 
    #comm = services.get_comm_val()
    current_fn = services.get_fightnum()
    is_online = teller_is_online(request.user)
    station_closed = services.teller_station_is_closed(request.user)
    if is_online:
        services.issue_teller_opening_fund_if_needed(request.user)

    def user_page_context(**extra):
        ctx = {
            'M_total_bet': format(int(meron_total), ','),
            'M_payout': meron_payout,
            'W_total_bet': format(int(wala_total), ','),
            'W_payout': wala_payout,
            'teller_is_online': is_online,
            'teller_station_closed': station_closed,
            'teller_id': request.user.pk,
            'discard_trailing_3_6': services.is_discard_trailing_3_6_enabled(),
            'payouts_held': services.is_payouts_held(),
        }
        ctx.update(extra)
        return ctx

    if request.method == 'POST':
        blocked = teller_action_blocked_response(request.user)
        if blocked is not None:
            return blocked

        try:
            wager = int(request.POST.get('wager_value', 0))
        except (ValueError, TypeError):
            wager = 0
        wager_id = request.POST.get('wager_id', None)

        if wager <= 0:
            return JsonResponse({'ok': False, 'error': 'invalid_amount'}, status=400)

        if services.is_discard_trailing_3_6_enabled() and services.is_wrong_punch_amount(wager):
            return JsonResponse({
                'ok': False,
                'error': 'wrong_punch',
            }, status=400)

        if not services.is_betting_open(wager_id):
            if request.headers.get('x-requested-with') == 'XMLHttpRequest':
                return JsonResponse({
                    'ok': False,
                    'error': 'betting_closed',
                    'blocked_betting_side': wager_id,
                }, status=409)
            return render(request, 'SmartWagers/user.html', user_page_context(
                blocked_betting_side=wager_id,
            ))

        if request.headers.get('x-requested-with') != 'XMLHttpRequest':
            return HttpResponseForbidden("AJAX submission is required to place a bet.")

        # Oversized teller bets wait for admin approval before registering / printing.
        if services.wager_requires_approval(wager):
            try:
                pending, created = services.create_pending_approval_wager(
                    wager, wager_id, current_fn,
                    cashier=str(request.user),
                    client_request_id=request.POST.get('client_request_id'),
                    amount_source=request.POST.get('amount_source'),
                )
            except services.BettingClosedError:
                return JsonResponse({
                    'ok': False,
                    'error': 'betting_closed',
                    'blocked_betting_side': wager_id,
                }, status=409)
            if created:
                notify_pending_bet_approval()
            return pending_wager_ajax_response(pending, duplicate=not created)

        # Register first, then let the client print. Failed prints can be reprinted.
        try:
            saved_wager, created = services.add_wager(
                wager, wager_id, current_fn,
                cashier=str(request.user),
                require_side_open=True,
                client_request_id=request.POST.get('client_request_id'),
                amount_source=request.POST.get('amount_source'),
            )
        except services.BettingClosedError:
            return JsonResponse({
                'ok': False,
                'error': 'betting_closed',
                'blocked_betting_side': wager_id,
            }, status=409)
        except services.PendingWagerAwaitingApprovalError as exc:
            return pending_wager_ajax_response(exc.wager, duplicate=True)
        return wager_ajax_response(saved_wager, duplicate=not created)

    return render(request, 'SmartWagers/user.html', user_page_context())


@group_required('teller')
def teller_report(request):
    from SmartWagers import reporting

    event_scope, apply_end_bound = services.get_event_scope()

    wager_qs = Wagers.objects.filter(cashier=str(request.user), registered=True)
    wager_qs = reporting.filter_wagers_for_teller(
        wager_qs, request.user, event_scope, apply_end_bound,
    )

    wagers = wager_qs.order_by('-created_at')
    active_wagers = wagers.filter(cancelled=False)
    total_amount = active_wagers.aggregate(total=Sum('wager'))['total'] or 0.0
    total_count = active_wagers.count()

    # Build the set of fight numbers that have a recorded result so the
    # template can disable the reprint button for completed fights.
    result_qs = Fight_Results.objects.all()
    active_event = services.get_active_event()
    if active_event is not None:
        result_qs = result_qs.filter(event=active_event)
    completed_fights = set(result_qs.values_list('fightnum', flat=True))

    # Allow reprint for the current live fight and the 2 most recently
    # completed fights so tellers can still reprint recent tickets.
    _, _, _, current_fightnum = services.get_fight_status()
    recent_completed = list(
        result_qs.order_by('-fightnum').values_list('fightnum', flat=True)[:2]
    )
    allowed_reprint = set(recent_completed) | {current_fightnum}

    close_out = services.get_teller_close_out(request.user, event=event_scope)
    balance_breakdown = services.compute_teller_balance_breakdown(
        request.user, event=event_scope, apply_end_bound=apply_end_bound,
    ) if event_scope else None

    txn_qs = TellerTransaction.objects.filter(user=request.user)
    if event_scope is not None:
        txn_qs = reporting.filter_transactions_for_teller(
            txn_qs, request.user, event_scope, apply_end_bound,
        )
    fund_transactions = txn_qs.exclude(
        transaction_type=TellerTransaction.PAYOUT,
    ).order_by('-created_at')

    return render(request, 'SmartWagers/teller_report.html', {
        'wagers': wagers,
        'total_amount': total_amount,
        'total_count': total_count,
        'teller_name': str(request.user),
        'active_event': event_scope,
        'completed_fights': completed_fights,
        'allowed_reprint': allowed_reprint,
        'station_closed': close_out is not None,
        'close_out': close_out,
        'expected_balance': balance_breakdown['balance'] if balance_breakdown else 0.0,
        'balance_breakdown': balance_breakdown,
        'current_fightnum': current_fightnum,
        'fund_transactions': fund_transactions,
    })


@group_required('teller')
def teller_close_station(request):
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'method_not_allowed'}, status=405)

    if services.teller_station_is_closed(request.user):
        return JsonResponse({'ok': False, 'error': 'already_closed'}, status=409)

    try:
        close_out = services.close_teller_station(request.user)
    except services.NoActiveEventError:
        return JsonResponse({'ok': False, 'error': 'no_active_event'}, status=409)
    except services.StationAlreadyClosedError:
        return JsonResponse({'ok': False, 'error': 'already_closed'}, status=409)

    notify_teller_online_status(request.user.pk, False)

    return JsonResponse({
        'ok': True,
        'close_out': {
            'id': close_out.pk,
            'event_name': close_out.event.name,
            'fightnum': close_out.fightnum,
            'closed_at': close_out.closed_at.isoformat(),
            'expected_cash_on_hand': close_out.expected_cash_on_hand,
            'grand_total': close_out.grand_total,
            'remit_total': close_out.remit_total,
            'collect_total': close_out.collect_total,
            'payout_total': close_out.payout_total,
        },
    })


def _compute_teller_balance(user, event=None, apply_end_bound=True, include_archived=False):
    """Return (balance, grand_total) for a teller, optionally scoped to an event.

    When *event* is supplied, only wagers and transactions created within the
    event's time window are counted.  This allows grand totals to restart with
    each new event.

    apply_end_bound controls whether the event's ended_at timestamp is used as
    an upper bound.  Pass False when the system is between events so that
    post-event settlement transactions (REMIT/COLLECT issued after ended_at)
    are still counted in the last event's totals.

    include_archived adds archived ledger rows for historical event reports.

    grand_total = raw sum of registered bets in scope.
    balance     = grand_total − received remits + collects − payouts (in scope).
    Pending (unreceived) Advances do not reduce balance until marked received.
    """
    from SmartWagers import reporting

    username = str(user)
    wager_qs = Wagers.objects.filter(cashier=username, registered=True, cancelled=False)
    archived_wager_qs = None
    txn_qs = TellerTransaction.objects.filter(user=user)
    archived_txn_qs = None

    wager_qs = reporting.filter_wagers_for_teller(
        wager_qs, user, event, apply_end_bound,
    )
    txn_qs = reporting.filter_transactions_for_teller(
        txn_qs, user, event, apply_end_bound,
    )
    if event is not None and include_archived:
        archived_wager_qs = reporting.archived_wagers_for_event(event).filter(
            cashier=username, registered=True, cancelled=False,
        )
        archived_wager_qs = reporting.filter_wagers_for_teller(
            archived_wager_qs, user, event, apply_end_bound,
        )
        archived_txn_qs = reporting.archived_teller_transactions_for_event(
            event,
        ).filter(user=user)
        archived_txn_qs = reporting.filter_transactions_for_teller(
            archived_txn_qs, user, event, apply_end_bound,
        )

    grand_total = reporting.sum_wagers(wager_qs, archived_wager_qs)
    # Only received Advances leave the teller's balance; pending remits stay
    # on-hand until an admin marks them received.
    remit_total = reporting.sum_teller_amounts(
        txn_qs.filter(
            transaction_type=TellerTransaction.REMIT,
            cancelled=False,
            received=True,
        ),
        archived_txn_qs.filter(
            transaction_type=TellerTransaction.REMIT,
            cancelled=False,
            received=True,
        ) if archived_txn_qs is not None else None,
    )
    collect_total = reporting.sum_teller_amounts(
        txn_qs.filter(transaction_type=TellerTransaction.COLLECT, cancelled=False),
        archived_txn_qs.filter(transaction_type=TellerTransaction.COLLECT, cancelled=False)
        if archived_txn_qs is not None else None,
    )
    payout_total = reporting.sum_teller_amounts(
        txn_qs.filter(transaction_type=TellerTransaction.PAYOUT, cancelled=False),
        archived_txn_qs.filter(transaction_type=TellerTransaction.PAYOUT, cancelled=False)
        if archived_txn_qs is not None else None,
    )

    balance = grand_total - remit_total + collect_total - payout_total
    return balance, grand_total


def _build_event_user_stats(
    user, event, unclaimed_by_cashier, close_out=None, *, admin_fund_mode=False,
    include_archived=False,
):
    """Aggregate bet and transaction stats for one user within an event."""
    from SmartWagers import reporting

    balance, grand_total = _compute_teller_balance(
        user, event=event, include_archived=include_archived,
    )
    username = str(user)

    wager_qs = Wagers.objects.filter(
        cashier=username, registered=True, cancelled=False,
    )
    wager_qs = reporting.filter_wagers_for_teller(
        wager_qs, user, event, apply_end_bound=True,
    )
    archived_wager_qs = None
    if include_archived:
        archived_wager_qs = reporting.archived_wagers_for_event(event).filter(
            cashier=username, registered=True, cancelled=False,
        )
        archived_wager_qs = reporting.filter_wagers_for_teller(
            archived_wager_qs, user, event, apply_end_bound=True,
        )

    bet_stats = {
        'bet_count': reporting._count_rows(wager_qs, archived_wager_qs),
        'meron_total': reporting.sum_wagers(
            wager_qs.filter(side='MERON'),
            archived_wager_qs.filter(side='MERON') if archived_wager_qs is not None else None,
        ),
        'wala_total': reporting.sum_wagers(
            wager_qs.filter(side='WALA'),
            archived_wager_qs.filter(side='WALA') if archived_wager_qs is not None else None,
        ),
        'meron_count': wager_qs.filter(side='MERON').count() + (
            archived_wager_qs.filter(side='MERON').count()
            if archived_wager_qs is not None else 0
        ),
        'wala_count': wager_qs.filter(side='WALA').count() + (
            archived_wager_qs.filter(side='WALA').count()
            if archived_wager_qs is not None else 0
        ),
    }

    txn_qs = TellerTransaction.objects.filter(user=user)
    txn_qs = reporting.filter_transactions_for_teller(
        txn_qs, user, event, apply_end_bound=True,
    )
    archived_txn_qs = None
    if include_archived:
        archived_txn_qs = reporting.archived_teller_transactions_for_event(
            event,
        ).filter(user=user)
        archived_txn_qs = reporting.filter_transactions_for_teller(
            archived_txn_qs, user, event, apply_end_bound=True,
        )

    payout_filter = {'transaction_type': TellerTransaction.PAYOUT}
    if admin_fund_mode:
        payout_filter['affects_admin_fund'] = True

    txn_stats = {
        'remit_total': reporting.sum_teller_amounts(
            txn_qs.filter(
                transaction_type=TellerTransaction.REMIT,
                cancelled=False,
                received=True,
            ),
            archived_txn_qs.filter(
                transaction_type=TellerTransaction.REMIT,
                cancelled=False,
                received=True,
            ) if archived_txn_qs is not None else None,
        ),
        'collect_total': reporting.sum_teller_amounts(
            txn_qs.filter(transaction_type=TellerTransaction.COLLECT, cancelled=False),
            archived_txn_qs.filter(transaction_type=TellerTransaction.COLLECT, cancelled=False)
            if archived_txn_qs is not None else None,
        ),
        'payout_total': reporting.sum_teller_amounts(
            txn_qs.filter(**payout_filter, cancelled=False),
            archived_txn_qs.filter(**payout_filter, cancelled=False)
            if archived_txn_qs is not None else None,
        ),
    }
    opening_fund_total = services.get_teller_opening_fund_total(
        user, event, txn_qs=txn_qs, include_archived=include_archived,
    )
    reporting_coh = None
    if close_out is not None:
        reporting_coh = close_out.expected_cash_on_hand + opening_fund_total

    unclaimed_info = unclaimed_by_cashier.get(username, {'count': 0, 'total': 0.0})
    payout_total = txn_stats['payout_total'] or 0.0
    bank_borrowed = 0.0
    if admin_fund_mode:
        balance = grand_total - payout_total
        bank_borrowed = reporting.sum_admin_bank_amounts(
            reporting.active_admin_bank_for_event(event).filter(
                admin=user,
                transaction_type=AdminBankTransaction.BORROW,
            ),
            reporting.archived_admin_bank_for_event(event).filter(
                admin=user,
                transaction_type=AdminBankTransaction.BORROW,
            ) if include_archived else None,
        )

    return {
        'user': user,
        'display_name': (f"{user.first_name} {user.last_name}".strip() or user.username),
        'bet_count': bet_stats['bet_count'] or 0,
        'meron_count': bet_stats['meron_count'] or 0,
        'wala_count': bet_stats['wala_count'] or 0,
        'grand_total': grand_total,
        'meron_total': bet_stats['meron_total'] or 0.0,
        'wala_total': bet_stats['wala_total'] or 0.0,
        'payout_total': payout_total,
        'remit_total': txn_stats['remit_total'] or 0.0,
        'collect_total': txn_stats['collect_total'] or 0.0,
        'opening_fund_total': opening_fund_total,
        'initial_fund': opening_fund_total,
        'reporting_coh': reporting_coh,
        'unclaimed_count': unclaimed_info['count'],
        'unclaimed_total': unclaimed_info['total'],
        'balance': balance,
        'close_out': close_out,
        'admin_fund_mode': admin_fund_mode,
        'bank_borrowed': bank_borrowed,
    }


def _pending_remit_total(user, event=None, apply_end_bound=True, exclude_pk=None):
    """Sum of unreceived, non-cancelled Advances still reserved against cash."""
    from SmartWagers import reporting

    txn_qs = TellerTransaction.objects.filter(
        user=user,
        transaction_type=TellerTransaction.REMIT,
        cancelled=False,
    ).exclude(received=True)
    if exclude_pk is not None:
        txn_qs = txn_qs.exclude(pk=exclude_pk)
    txn_qs = reporting.filter_transactions_for_teller(
        txn_qs, user, event, apply_end_bound,
    )
    return float(txn_qs.aggregate(total=Sum('amount'))['total'] or 0.0)


def _remit_exceeds_cash_on_hand(
    user, amount, event=None, apply_end_bound=True, exclude_pending_pk=None,
):
    """Return (exceeds, balance, grand_total) for a proposed REMIT amount.

    Balance only drops when an Advance is received, but pending Advances still
    reserve cash so the teller cannot remittance the same funds twice.
    Amounts are compared at 2 decimal places (currency precision).
    """
    balance, grand_total = _compute_teller_balance(
        user, event=event, apply_end_bound=apply_end_bound,
    )
    pending = _pending_remit_total(
        user,
        event=event,
        apply_end_bound=apply_end_bound,
        exclude_pk=exclude_pending_pk,
    )
    available = round(balance - pending, 2)
    exceeds = round(amount, 2) > available
    return exceeds, balance, grand_total


@group_required('teller')
def get_teller_balance(request):
    event_scope, apply_end_bound = services.get_event_scope()
    if request.user.groups.filter(name='admin').exists():
        summary = services.get_admin_fund_summary(
            event=event_scope,
            apply_end_bound=apply_end_bound,
        )
        return JsonResponse({
            'ok': True,
            'balance': summary['balance'],
            'grand_total': summary['admin_wagers'],
            'opening_fund': summary.get('opening_fund', 0.0),
            'shared_admin_fund': True,
        })
    balance, grand_total = _compute_teller_balance(request.user, event=event_scope, apply_end_bound=apply_end_bound)
    opening_fund = services.get_teller_opening_fund_total(request.user, event_scope)
    return JsonResponse({
        'ok': True,
        'balance': balance,
        'grand_total': grand_total,
        'opening_fund': opening_fund,
        'shared_admin_fund': False,
    })


@group_required('teller')
def get_pending_payouts(request):
    """Return the count and total amount of this teller's unclaimed winning/refund tickets."""
    from SmartWagers import reporting

    username = str(request.user)
    active_event = services.get_active_event()

    # Base: registered, uncashed, non-cancelled wagers by this teller in the active event
    pending_qs = Wagers.objects.filter(
        cashier=username, registered=True, cashed_out=False, cancelled=False,
    )
    pending_qs = reporting.filter_wagers_for_teller(
        pending_qs, request.user, active_event, apply_end_bound=True,
    )

    # Collect fight results within the event so we know which fights are decided
    results_qs = Fight_Results.objects.all()
    if active_event is not None:
        results_qs = results_qs.filter(event=active_event)

    # Build a filter that matches only payable unclaimed tickets:
    #   MERON/WALA result  → only the winning side for that fight
    #   DRAW/CANCELLED     → all bets for that fight (full refund)
    payable_q = Q()
    for r in results_qs.values('fightnum', 'side'):
        fn, side = r['fightnum'], r['side'].upper()
        if side in ('DRAW', 'CANCELLED'):
            payable_q |= Q(fightnum=fn)
        else:
            payable_q |= Q(fightnum=fn, side=side)

    if not payable_q:
        return JsonResponse({'ok': True, 'count': 0, 'total': 0})

    payable_qs = pending_qs.filter(payable_q)
    agg = payable_qs.aggregate(count=Count('id'), total=Sum('wager'))
    return JsonResponse({
        'ok': True,
        'count': agg['count'] or 0,
        'total': agg['total'] or 0,
    })


def _get_account_fight_totals(user):
    """Return one account's MERON/WALA totals for the current active fight."""
    from SmartWagers import reporting

    username = str(user)
    _, _, _, fightnum = services.get_fight_status()

    if fightnum is None:
        return {'ok': True, 'fightnum': None, 'meron_total': 0, 'wala_total': 0}

    base_qs = Wagers.objects.filter(
        cashier=username,
        fightnum=fightnum,
        registered=True,
        cancelled=False,
    )

    # Scope to the active event and this account so recycled usernames and
    # prior events with the same fight number are never counted.
    active_event = services.get_active_event()
    base_qs = reporting.filter_wagers_for_teller(
        base_qs, user, active_event, apply_end_bound=True,
    )

    meron_total = base_qs.filter(side='MERON').aggregate(total=Sum('wager'))['total'] or 0
    wala_total  = base_qs.filter(side='WALA').aggregate(total=Sum('wager'))['total'] or 0

    return {
        'ok': True,
        'fightnum': fightnum,
        'meron_total': meron_total,
        'wala_total': wala_total,
    }


@group_required('teller')
def get_teller_fight_totals(request):
    """Return this teller's totals for the current active fight."""
    return JsonResponse(_get_account_fight_totals(request.user))


@group_required('admin')
def get_admin_fight_totals(request):
    """Return this administrator's totals for the current active fight."""
    return JsonResponse(_get_account_fight_totals(request.user))


@group_required('teller')
def teller_transaction(request):
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'method_not_allowed'}, status=405)

    blocked = teller_action_blocked_response(request.user)
    if blocked is not None:
        return blocked

    transaction_type = request.POST.get('transaction_type', '').strip().upper()
    if transaction_type != TellerTransaction.REMIT:
        return JsonResponse({'ok': False, 'error': 'invalid_type'}, status=400)

    try:
        amount = float(request.POST.get('amount', 0))
    except (ValueError, TypeError):
        return JsonResponse({'ok': False, 'error': 'invalid_amount'}, status=400)

    if amount <= 0:
        return JsonResponse({'ok': False, 'error': 'invalid_amount'}, status=400)

    event_scope, apply_end_bound = services.get_event_scope()
    with db_transaction.atomic():
        # Serialize remits for this teller so concurrent requests cannot both
        # pass the cash-on-hand check and overdraw.
        User.objects.select_for_update().get(pk=request.user.pk)
        exceeds, balance, grand_total = _remit_exceeds_cash_on_hand(
            request.user, amount, event=event_scope, apply_end_bound=apply_end_bound,
        )
        if exceeds:
            logger.warning(
                "REMIT REJECTED (exceeds_cash_on_hand): amount=%.2f balance=%.2f teller=%s",
                amount, balance, request.user.username,
            )
            services.log_teller_action(
                'remit',
                request.user,
                outcome='exceeds_cash_on_hand',
                level='warning',
                amount=f"{amount:.2f}",
                balance=f"{balance:.2f}",
            )
            return JsonResponse({
                'ok': False,
                'error': 'exceeds_cash_on_hand',
                'balance': balance,
                'grand_total': grand_total,
                'opening_fund': services.get_teller_opening_fund_total(
                    request.user, event_scope,
                ),
            }, status=400)

        txn = TellerTransaction.objects.create(
            user=request.user,
            transaction_type=transaction_type,
            amount=amount,
        )
    logger.info(
        "TELLER TXN: txn_id=%s type=%s amount=%.2f teller=%s",
        txn.transaction_id, transaction_type, amount, request.user.username,
    )
    services.log_teller_action(
        'remit',
        request.user,
        transaction_id=txn.transaction_id,
        outcome='created',
        amount=f"{amount:.2f}",
    )

    balance, grand_total = _compute_teller_balance(
        request.user, event=event_scope, apply_end_bound=apply_end_bound,
    )
    opening_fund = services.get_teller_opening_fund_total(request.user, event_scope)
    return JsonResponse({
        'ok': True,
        'print_required': services.is_wager_receipt_printing_enabled(),
        'balance': balance,
        'grand_total': grand_total,
        'opening_fund': opening_fund,
        'cashier': str(request.user),
        'transaction_type': transaction_type,
        'amount': amount,
        'transaction_id': txn.transaction_id,
        'fightnum': txn.fightnum,
        'created_at': txn.created_at.strftime('%Y-%m-%d %H:%M:%S'),
    })


@group_required('admin')
def admin_tellers(request):
    """Admin view: shows all tellers with balances and TellerTransaction history."""
    from SmartWagers import reporting

    try:
        teller_group = Group.objects.get(name='teller')
        admin_ids = User.objects.filter(
            groups__name='admin',
        ).values_list('pk', flat=True)
        tellers = teller_group.user_set.exclude(
            pk__in=admin_ids,
        ).order_by('username')
    except Group.DoesNotExist:
        tellers = []

    active_event = services.get_active_event()
    event_scope, apply_end_bound = services.get_event_scope()

    teller_data = []
    for teller in tellers:
        ts, _ = TellerStatus.objects.get_or_create(user=teller)
        is_online = ts.is_online

        if active_event is not None and is_online:
            services.issue_teller_opening_fund_if_needed(teller, event=active_event)

        balance, grand_total = _compute_teller_balance(teller, event=event_scope, apply_end_bound=apply_end_bound)
        txn_qs = TellerTransaction.objects.filter(user=teller)
        if event_scope is not None:
            txn_qs = txn_qs.filter(created_at__gte=event_scope.started_at)
            if apply_end_bound and event_scope.ended_at:
                txn_qs = txn_qs.filter(created_at__lte=event_scope.ended_at)
        transactions = txn_qs.exclude(
            transaction_type=TellerTransaction.PAYOUT,
        ).order_by('-created_at')

        wager_qs = Wagers.objects.filter(cashier=str(teller), registered=True)
        wager_qs = reporting.filter_wagers_for_teller(
            wager_qs, teller, event_scope, apply_end_bound,
        )
        has_activity = not is_online and wager_qs.exists()

        close_out = services.get_teller_close_out(teller, event=event_scope)

        teller_data.append({
            'user': teller,
            'display_name': (f"{teller.first_name} {teller.last_name}".strip() or teller.username),
            'balance': balance,
            'grand_total': grand_total,
            'transactions': transactions,
            'is_online': is_online,
            'has_activity': has_activity,
            'close_out': close_out,
        })

    teller_data.sort(key=lambda td: (-td['balance'], td['user'].username.lower()))

    setting = Settings.objects.order_by('-id').first()
    teller_max_balance = setting.teller_max_balance if setting else 0.0
    teller_min_balance = setting.teller_min_balance if setting else 0.0
    teller_bet_limit = setting.teller_bet_limit if setting else 0.0
    teller_initial_fund = (
        active_event.teller_opening_fund if active_event
        else (setting.teller_initial_fund if setting else 10000.0)
    )
    admin_initial_fund = (
        active_event.admin_opening_fund if active_event
        else (setting.admin_initial_fund if setting else 100000.0)
    )
    online_teller_count = sum(1 for td in teller_data if td['is_online'])
    planned_teller_funds = online_teller_count * teller_initial_fund
    planned_bank_funds = admin_initial_fund + planned_teller_funds

    pending_wagers = services.list_pending_approval_wagers(event=active_event)
    pending_bet_approvals = []
    for wager in pending_wagers:
        pending_bet_approvals.append({
            'transaction_id': wager.transactionid,
            'cashier': wager.cashier,
            'fightnum': wager.fightnum,
            'side': wager.side,
            'amount': wager.wager,
            'created_at': wager.created_at.strftime('%Y-%m-%d %H:%M:%S'),
        })

    return render(request, 'SmartWagers/admin_tellers.html', {
        'teller_data': teller_data,
        'active_event': active_event,
        'teller_max_balance': teller_max_balance,
        'teller_min_balance': teller_min_balance,
        'teller_bet_limit': teller_bet_limit,
        'teller_initial_fund': teller_initial_fund,
        'admin_initial_fund': admin_initial_fund,
        'online_teller_count': online_teller_count,
        'planned_teller_funds': planned_teller_funds,
        'planned_bank_funds': planned_bank_funds,
        'pending_bet_approvals': pending_bet_approvals,
        'closeout_readiness': services.get_event_closeout_readiness(
            event=active_event,
        ),
    })


@group_required('admin')
def admin_teller_txn(request):
    """Admin endpoint: issue a REMIT or COLLECT transaction for any teller."""
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'method_not_allowed'}, status=405)

    transaction_type = request.POST.get('transaction_type', '').strip().upper()
    if transaction_type not in (TellerTransaction.REMIT, TellerTransaction.COLLECT):
        return JsonResponse({'ok': False, 'error': 'invalid_type'}, status=400)

    try:
        teller_id = int(request.POST.get('teller_id', 0))
        amount = float(request.POST.get('amount', 0))
    except (ValueError, TypeError):
        return JsonResponse({'ok': False, 'error': 'invalid_params'}, status=400)

    if amount <= 0:
        return JsonResponse({'ok': False, 'error': 'invalid_amount'}, status=400)

    try:
        teller_group = Group.objects.get(name='teller')
        admin_ids = User.objects.filter(
            groups__name='admin',
        ).values_list('pk', flat=True)
        teller = teller_group.user_set.exclude(
            pk__in=admin_ids,
        ).get(pk=teller_id)
    except (Group.DoesNotExist, User.DoesNotExist):
        return JsonResponse({'ok': False, 'error': 'teller_not_found'}, status=404)

    scope, apply_end_bound = services.get_event_scope()
    if transaction_type == TellerTransaction.COLLECT:
        with db_transaction.atomic():
            Event.objects.filter(is_active=True).update(
                is_active=F('is_active'),
            )
            active_event = Event.objects.filter(is_active=True).order_by(
                '-started_at',
            ).first()
            if active_event is None:
                return JsonResponse(
                    {'ok': False, 'error': 'no_active_event'},
                    status=409,
                )
            admin_balance = services.get_admin_fund_summary(
                event=active_event,
            )['balance']
            if amount > admin_balance:
                return JsonResponse({
                    'ok': False,
                    'error': 'exceeds_admin_fund',
                    'admin_fund_balance': admin_balance,
                }, status=400)
            txn = TellerTransaction.objects.create(
                user=teller,
                transaction_type=transaction_type,
                amount=amount,
                affects_admin_fund=True,
            )
    else:
        # REMIT — lock teller row so check + create cannot race.
        with db_transaction.atomic():
            User.objects.select_for_update().get(pk=teller.pk)
            exceeds, balance, grand_total = _remit_exceeds_cash_on_hand(
                teller, amount, event=scope, apply_end_bound=apply_end_bound,
            )
            if exceeds:
                logger.warning(
                    "ADMIN REMIT REJECTED (exceeds_cash_on_hand): amount=%.2f balance=%.2f teller=%s by_admin=%s",
                    amount, balance, teller.username, request.user.username,
                )
                return JsonResponse({
                    'ok': False,
                    'error': 'exceeds_cash_on_hand',
                    'balance': balance,
                    'grand_total': grand_total,
                }, status=400)
            txn = TellerTransaction.objects.create(
                user=teller,
                transaction_type=transaction_type,
                amount=amount,
                affects_admin_fund=True,
                # An admin-entered REMIT/Advance is a direct physical handoff,
                # so it is received immediately and increases the shared fund.
                received=True,
            )
    logger.info(
        "ADMIN TXN: txn_id=%s type=%s amount=%.2f teller=%s by_admin=%s",
        txn.transaction_id, transaction_type, amount, teller.username, request.user.username,
    )

    balance, grand_total = _compute_teller_balance(
        teller, event=scope, apply_end_bound=apply_end_bound,
    )
    display_name = (f"{teller.first_name} {teller.last_name}".strip() or teller.username)

    return JsonResponse({
        'ok': True,
        'transaction_id': txn.transaction_id,
        'balance': balance,
        'grand_total': grand_total,
        'cashier': str(teller),
        'teller_name': display_name,
        'teller_id': teller.pk,
        'amount': amount,
        'transaction_type': transaction_type,
        'fightnum': txn.fightnum,
        'status': txn.status_key,
        'received': bool(txn.received),
        'edited': txn.edited,
        'cancelled': txn.cancelled,
        'created_at': txn.created_at.strftime('%Y-%m-%d %H:%M:%S'),
        'admin_fund_balance': services.get_admin_fund_summary()['balance'],
    })


@group_required('admin')
def admin_mark_received(request):
    """Admin endpoint: mark a REMIT transaction as received by the admin."""
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'method_not_allowed'}, status=405)

    transaction_id = request.POST.get('transaction_id', '').strip().upper()
    if not transaction_id:
        return JsonResponse({'ok': False, 'error': 'missing_transaction_id'}, status=400)

    active_event = services.get_active_event()
    scope, apply_end_bound = services.get_event_scope()

    qs = TellerTransaction.objects.select_related('user').filter(transaction_id=transaction_id)
    if active_event:
        qs = qs.filter(created_at__gte=active_event.started_at)
    txn = qs.first()
    if txn is None:
        return JsonResponse({'ok': False, 'error': 'not_found'}, status=404)

    if txn.transaction_type != TellerTransaction.REMIT:
        return JsonResponse({'ok': False, 'error': 'not_a_remit'}, status=400)

    with db_transaction.atomic():
        # Same lock order as edit/cancel: teller row, then remit row.
        User.objects.select_for_update().get(pk=txn.user_id)
        locked = TellerTransaction.objects.select_for_update().select_related('user').get(pk=txn.pk)

        if locked.cancelled:
            return JsonResponse({
                'ok': False,
                'error': 'cancelled',
                'transaction_id': locked.transaction_id,
                'teller_id': locked.user.pk,
            }, status=409)

        if locked.received:
            return JsonResponse({
                'ok': False,
                'error': 'already_received',
                'transaction_id': locked.transaction_id,
                'teller_id': locked.user.pk,
            }, status=409)

        locked.received = True
        locked.save(update_fields=['received'])
        teller = locked.user
        amount = locked.amount
        edited = locked.edited
        txn_id = locked.transaction_id
        teller_id = teller.pk
        txn_type = locked.transaction_type

    balance, grand_total = _compute_teller_balance(
        teller, event=scope, apply_end_bound=apply_end_bound,
    )

    return JsonResponse({
        'ok': True,
        'transaction_id': txn_id,
        'teller_id': teller_id,
        'amount': amount,
        'transaction_type': txn_type,
        'status': 'received',
        'received': True,
        'edited': edited,
        'cancelled': False,
        'balance': balance,
        'grand_total': grand_total,
        'admin_fund_balance': services.get_admin_fund_summary(
            event=active_event,
        )['balance'],
    })


def _notify_teller_approved_wager_print(teller, receipt):
    """Ask the teller's open browser session to print via the local Windows agent."""
    channel_layer = get_channel_layer()
    if channel_layer is None:
        return
    try:
        async_to_sync(channel_layer.group_send)(
            'user',
            {
                'type': 'send_data',
                'approved_wager_print': True,
                'teller_id': teller.pk,
                'print_required': True,
                'receipt': receipt,
                'transaction_id': receipt.get('transaction_id'),
            },
        )
    except Exception:
        logger.exception(
            "approve wager: WS print notify failed for teller_id=%s txn=%s",
            teller.pk,
            receipt.get('transaction_id'),
        )


def _enqueue_approved_wager_print(wager):
    """Ask the teller's open session to print (local agent or mobile queue via print_client)."""
    if not services.is_wager_receipt_printing_enabled():
        return
    try:
        teller = User.objects.filter(username=wager.cashier).first()
        if teller is None:
            logger.warning(
                "approve wager: no user for cashier=%s — print skipped",
                wager.cashier,
            )
            return
        receipt = services.build_wager_receipt_payload(wager)
        # Same path as a normal bet: browser print_client → localhost agent
        # (desktop) or server queue fallback (mobile). Avoid a second server
        # enqueue here or a connected companion would double-print.
        _notify_teller_approved_wager_print(teller, receipt)
    except Exception:
        logger.exception(
            "approve wager: print notify failed for txn=%s",
            wager.transactionid,
        )


@group_required('admin')
@require_http_methods(['POST'])
def admin_approve_wager(request):
    """Admin endpoint: approve a pending oversized teller wager."""
    transaction_id = request.POST.get('transaction_id', '').strip()
    if not transaction_id:
        return JsonResponse({'ok': False, 'error': 'missing_transaction_id'}, status=400)

    try:
        wager = services.approve_pending_wager(
            transaction_id, approved_by=request.user.username,
        )
    except services.PendingWagerNotFoundError:
        return JsonResponse({'ok': False, 'error': 'not_found'}, status=404)
    except services.PendingWagerNotPendingError as exc:
        return JsonResponse({'ok': False, 'error': exc.code}, status=409)
    except services.PendingWagerStaleError as exc:
        return JsonResponse({'ok': False, 'error': exc.code}, status=409)

    notify_bet_updates()
    _enqueue_approved_wager_print(wager)

    return JsonResponse({
        'ok': True,
        'transaction_id': wager.transactionid,
        'cashier': wager.cashier,
        'fightnum': wager.fightnum,
        'side': wager.side,
        'amount': wager.wager,
        'registered': True,
    })


@group_required('admin')
@require_http_methods(['POST'])
def admin_reject_wager(request):
    """Admin endpoint: reject a pending oversized teller wager."""
    transaction_id = request.POST.get('transaction_id', '').strip()
    if not transaction_id:
        return JsonResponse({'ok': False, 'error': 'missing_transaction_id'}, status=400)

    try:
        wager = services.reject_pending_wager(
            transaction_id, rejected_by=request.user.username,
        )
    except services.PendingWagerNotFoundError:
        return JsonResponse({'ok': False, 'error': 'not_found'}, status=404)
    except services.PendingWagerNotPendingError as exc:
        return JsonResponse({'ok': False, 'error': exc.code}, status=409)

    return JsonResponse({
        'ok': True,
        'transaction_id': wager.transactionid,
        'cashier': wager.cashier,
        'cancelled': True,
    })


def _pending_remit_or_error(transaction_id, *, owner=None):
    """Load a pending (editable) REMIT or return a JsonResponse error.

    When *owner* is set, only that user's remittance may be loaded (teller self-service).
    """
    tid = (transaction_id or '').strip().upper()
    if not tid:
        return None, JsonResponse({'ok': False, 'error': 'missing_transaction_id'}, status=400)

    active_event = services.get_active_event()
    qs = TellerTransaction.objects.select_related('user').filter(transaction_id=tid)
    if owner is not None:
        qs = qs.filter(user=owner)
    if active_event:
        qs = qs.filter(created_at__gte=active_event.started_at)
    txn = qs.first()
    if txn is None:
        return None, JsonResponse({'ok': False, 'error': 'not_found'}, status=404)

    if txn.transaction_type != TellerTransaction.REMIT:
        return None, JsonResponse({'ok': False, 'error': 'not_a_remit'}, status=400)

    if txn.cancelled:
        return None, JsonResponse({
            'ok': False,
            'error': 'cancelled',
            'transaction_id': txn.transaction_id,
        }, status=409)

    if txn.received:
        return None, JsonResponse({
            'ok': False,
            'error': 'already_received',
            'transaction_id': txn.transaction_id,
        }, status=409)

    return txn, None


def _edit_pending_remit(request, txn, *, actor_label):
    """Apply amount edit on a pending REMIT; returns JsonResponse."""
    try:
        amount = float(request.POST.get('amount', 0))
    except (ValueError, TypeError):
        return JsonResponse({'ok': False, 'error': 'invalid_params'}, status=400)

    if amount <= 0:
        return JsonResponse({'ok': False, 'error': 'invalid_amount'}, status=400)

    scope, apply_end_bound = services.get_event_scope()
    teller = txn.user

    with db_transaction.atomic():
        User.objects.select_for_update().get(pk=teller.pk)
        locked = TellerTransaction.objects.select_for_update().get(pk=txn.pk)
        if not locked.is_pending_editable():
            if locked.cancelled:
                return JsonResponse({
                    'ok': False,
                    'error': 'cancelled',
                    'transaction_id': locked.transaction_id,
                }, status=409)
            return JsonResponse({
                'ok': False,
                'error': 'already_received',
                'transaction_id': locked.transaction_id,
            }, status=409)

        exceeds, balance, grand_total = _remit_exceeds_cash_on_hand(
            teller,
            amount,
            event=scope,
            apply_end_bound=apply_end_bound,
            exclude_pending_pk=locked.pk,
        )
        if exceeds:
            pending = _pending_remit_total(
                teller,
                event=scope,
                apply_end_bound=apply_end_bound,
                exclude_pk=locked.pk,
            )
            available = round(balance - pending, 2)
            return JsonResponse({
                'ok': False,
                'error': 'exceeds_cash_on_hand',
                'balance': balance,
                'grand_total': grand_total,
                'available': available,
            }, status=400)

        old_amount = locked.amount
        locked.amount = amount
        locked.edited = True
        locked.updated_at = now()
        locked.save(update_fields=['amount', 'edited', 'updated_at'])
        txn = locked

    balance, grand_total = _compute_teller_balance(
        teller, event=scope, apply_end_bound=apply_end_bound,
    )
    logger.info(
        "%s EDIT REMIT: txn_id=%s old=%.2f new=%.2f teller=%s by=%s",
        actor_label, txn.transaction_id, old_amount, amount,
        teller.username, request.user.username,
    )

    return JsonResponse({
        'ok': True,
        'transaction_id': txn.transaction_id,
        'teller_id': teller.pk,
        'amount': txn.amount,
        'transaction_type': txn.transaction_type,
        'status': txn.status_key,
        'edited': True,
        'cancelled': False,
        'received': bool(txn.received),
        'balance': balance,
        'grand_total': grand_total,
        'created_at': txn.created_at.strftime('%Y-%m-%d %H:%M:%S'),
        'updated_at': txn.updated_at.strftime('%Y-%m-%d %H:%M:%S') if txn.updated_at else None,
    })


def _cancel_pending_remit(request, txn, *, actor_label):
    """Cancel a pending REMIT; returns JsonResponse."""
    scope, apply_end_bound = services.get_event_scope()
    teller = txn.user

    with db_transaction.atomic():
        User.objects.select_for_update().get(pk=teller.pk)
        locked = TellerTransaction.objects.select_for_update().get(pk=txn.pk)
        if not locked.is_pending_editable():
            if locked.cancelled:
                return JsonResponse({
                    'ok': False,
                    'error': 'cancelled',
                    'transaction_id': locked.transaction_id,
                }, status=409)
            return JsonResponse({
                'ok': False,
                'error': 'already_received',
                'transaction_id': locked.transaction_id,
            }, status=409)

        locked.cancelled = True
        locked.updated_at = now()
        locked.save(update_fields=['cancelled', 'updated_at'])
        txn = locked

    balance, grand_total = _compute_teller_balance(
        teller, event=scope, apply_end_bound=apply_end_bound,
    )
    logger.info(
        "%s CANCEL REMIT: txn_id=%s amount=%.2f teller=%s by=%s",
        actor_label, txn.transaction_id, txn.amount,
        teller.username, request.user.username,
    )

    return JsonResponse({
        'ok': True,
        'transaction_id': txn.transaction_id,
        'teller_id': teller.pk,
        'amount': txn.amount,
        'transaction_type': txn.transaction_type,
        'status': txn.status_key,
        'edited': txn.edited,
        'cancelled': True,
        'received': False,
        'balance': balance,
        'grand_total': grand_total,
        'created_at': txn.created_at.strftime('%Y-%m-%d %H:%M:%S'),
        'updated_at': txn.updated_at.strftime('%Y-%m-%d %H:%M:%S') if txn.updated_at else None,
    })


@group_required('admin')
def admin_edit_teller_txn(request):
    """Admin endpoint: edit amount on a pending (unreceived) REMIT/Advance."""
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'method_not_allowed'}, status=405)

    txn, err = _pending_remit_or_error(request.POST.get('transaction_id', ''))
    if err is not None:
        return err
    return _edit_pending_remit(request, txn, actor_label='ADMIN')


@group_required('admin')
def admin_cancel_teller_txn(request):
    """Admin endpoint: cancel a pending (unreceived) REMIT/Advance."""
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'method_not_allowed'}, status=405)

    txn, err = _pending_remit_or_error(request.POST.get('transaction_id', ''))
    if err is not None:
        return err
    return _cancel_pending_remit(request, txn, actor_label='ADMIN')


@group_required('teller')
def teller_edit_txn(request):
    """Teller endpoint: edit own pending (unreceived) REMIT/Advance."""
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'method_not_allowed'}, status=405)

    txn, err = _pending_remit_or_error(
        request.POST.get('transaction_id', ''),
        owner=request.user,
    )
    if err is not None:
        return err
    return _edit_pending_remit(request, txn, actor_label='TELLER')


@group_required('teller')
def teller_cancel_txn(request):
    """Teller endpoint: cancel own pending (unreceived) REMIT/Advance."""
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'method_not_allowed'}, status=405)

    txn, err = _pending_remit_or_error(
        request.POST.get('transaction_id', ''),
        owner=request.user,
    )
    if err is not None:
        return err
    return _cancel_pending_remit(request, txn, actor_label='TELLER')


@group_required('admin')
def start_event_view(request):
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'method_not_allowed'}, status=405)

    event_name = request.POST.get('event_name', '').strip()
    if not event_name:
        return JsonResponse({'ok': False, 'error': 'event_name_required'}, status=400)

    if masterlock.is_app_locked(touch_heartbeat=True):
        logger.info(
            "EVENT START blocked (master lock): admin=%s",
            request.user.username,
        )
        return JsonResponse(
            {'ok': False, 'error': 'app_locked', 'locked': True},
            status=403,
        )

    setup_supplied = request.POST.get('setup_supplied') == 'true'
    try:
        admin_opening_fund = (
            _parse_currency_amount(request.POST.get('admin_opening_fund'))
            if setup_supplied else None
        )
        teller_opening_fund = (
            _parse_currency_amount(request.POST.get('teller_opening_fund'))
            if setup_supplied else None
        )
        online_teller_ids = (
            [int(pk) for pk in request.POST.getlist('online_teller_ids')]
            if setup_supplied else None
        )
        event = services.start_event(
            event_name,
            admin_opening_fund=admin_opening_fund,
            teller_opening_fund=teller_opening_fund,
            online_teller_ids=online_teller_ids,
        )
    except (ValueError, TypeError):
        return JsonResponse({'ok': False, 'error': 'invalid_event_setup'}, status=400)
    notify_event_change()
    logger.info("EVENT START (view): id=%s name=%r admin=%s", event.id, event.name, request.user.username)

    return JsonResponse({
        'ok': True,
        'event_id': event.id,
        'event_name': event.name,
        'started_at': event.started_at.strftime('%Y-%m-%d %H:%M:%S'),
    })


@group_required('admin')
def event_setup_view(request):
    """Load or correct active-event opening funds and teller participation."""
    active_event = services.get_active_event()
    setting = Settings.objects.order_by('-id').first()

    if request.method == 'GET':
        tellers = []
        for teller in services.get_non_admin_tellers():
            status, _ = TellerStatus.objects.get_or_create(user=teller)
            tellers.append({
                'id': teller.pk,
                'name': (
                    f"{teller.first_name} {teller.last_name}".strip()
                    or teller.username
                ),
                'username': teller.username,
                'is_online': status.is_online,
            })
        return JsonResponse({
            'ok': True,
            'event_active': active_event is not None,
            'editable': services.event_setup_is_editable(active_event),
            'event_name': active_event.name if active_event else '',
            'admin_opening_fund': (
                active_event.admin_opening_fund if active_event
                else (setting.admin_initial_fund if setting else 100000.0)
            ),
            'teller_opening_fund': (
                active_event.teller_opening_fund if active_event
                else (setting.teller_initial_fund if setting else 10000.0)
            ),
            'tellers': tellers,
        })

    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'method_not_allowed'}, status=405)
    if active_event is None:
        return JsonResponse({'ok': False, 'error': 'no_active_event'}, status=409)

    event_name = request.POST.get('event_name', '').strip()
    if not event_name:
        return JsonResponse({'ok': False, 'error': 'event_name_required'}, status=400)
    if len(event_name) > 200:
        return JsonResponse({'ok': False, 'error': 'event_name_too_long'}, status=400)

    try:
        admin_opening_fund = _parse_currency_amount(
            request.POST.get('admin_opening_fund')
        )
        teller_opening_fund = _parse_currency_amount(
            request.POST.get('teller_opening_fund')
        )
        online_teller_ids = [
            int(pk) for pk in request.POST.getlist('online_teller_ids')
        ]
        event = services.update_event_setup(
            active_event,
            admin_opening_fund,
            teller_opening_fund,
            online_teller_ids,
            name=event_name,
        )
    except services.EventSetupLockedError:
        return JsonResponse({'ok': False, 'error': 'match_already_started'}, status=409)
    except (ValueError, TypeError):
        return JsonResponse({'ok': False, 'error': 'invalid_event_setup'}, status=400)

    for teller in services.get_non_admin_tellers():
        status = TellerStatus.objects.filter(user=teller).first()
        notify_teller_online_status(teller.pk, bool(status and status.is_online))
    notify_event_change()
    return JsonResponse({
        'ok': True,
        'event_id': event.pk,
        'event_name': event.name,
        'admin_opening_fund': event.admin_opening_fund,
        'teller_opening_fund': event.teller_opening_fund,
        'online_teller_ids': online_teller_ids,
    })


@group_required('admin')
def end_event_view(request):
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'method_not_allowed'}, status=405)

    try:
        event = services.end_event(request.user)
    except services.AdminCashNotCountedError:
        return JsonResponse(
            {'ok': False, 'error': 'admin_cash_not_counted'},
            status=409,
        )
    except services.TellerCashNotFullyCollectedError:
        return JsonResponse(
            {'ok': False, 'error': 'teller_cash_not_collected'},
            status=409,
        )

    if event is None:
        logger.warning("END EVENT (view): no active event found — admin=%s", request.user.username)
        return JsonResponse({'ok': False, 'error': 'no_active_event'}, status=404)

    notify_event_change()
    logger.info("EVENT END (view): id=%s name=%r admin=%s", event.id, event.name, request.user.username)

    from .event_reporting import event_report_email_warning
    from .models import EventReportEmail
    report_email = EventReportEmail.objects.filter(event=event).first()

    return JsonResponse({
        'ok': True,
        'event_id': event.id,
        'event_name': event.name,
        'ended_at': event.ended_at.strftime('%Y-%m-%d %H:%M:%S'),
        'report_url': reverse('admin-event-report') + f'?event_id={event.id}',
        'report_email': {
            'status': report_email.status if report_email else None,
            'warning': event_report_email_warning(event),
        },
    })


@group_required('admin')
def admin_register_admin_cash_count(request):
    """Admin endpoint: count shared admin drawer cash before collecting tellers."""
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'method_not_allowed'}, status=405)

    try:
        actual_admin_cash = _parse_currency_amount(
            request.POST.get('actual_admin_cash'),
        )
    except (ValueError, TypeError):
        return JsonResponse(
            {'ok': False, 'error': 'invalid_actual_admin_cash'},
            status=400,
        )
    if not math.isfinite(actual_admin_cash) or actual_admin_cash < 0:
        return JsonResponse(
            {'ok': False, 'error': 'invalid_actual_admin_cash'},
            status=400,
        )

    try:
        event = services.register_admin_cash_count(actual_admin_cash, request.user)
    except services.NoActiveEventError:
        return JsonResponse({'ok': False, 'error': 'no_active_event'}, status=404)
    except services.TellerStationsNotClosedError:
        return JsonResponse(
            {'ok': False, 'error': 'tellers_not_closed'},
            status=409,
        )
    except services.AdminCashAlreadyCountedError:
        return JsonResponse(
            {'ok': False, 'error': 'already_counted'},
            status=409,
        )
    except ValueError:
        return JsonResponse(
            {'ok': False, 'error': 'invalid_actual_admin_cash'},
            status=400,
        )

    readiness = services.get_event_closeout_readiness(event=event)
    return JsonResponse({
        'ok': True,
        'expected_admin_cash': event.expected_admin_cash_on_hand,
        'actual_admin_cash': event.actual_admin_cash_counted,
        'admin_cash_variance': event.admin_cash_variance,
        'closeout': readiness,
    })


@group_required('admin')
def admin_event_report(request):
    event_id = request.GET.get('event_id')
    if event_id:
        event = Event.objects.filter(id=event_id).first()
    else:
        event = Event.objects.order_by('-started_at').first()

    all_events = Event.objects.order_by('-started_at')

    if event is None:
        return render(request, 'SmartWagers/event_report.html', {
            'event': None,
            'all_events': all_events,
            'total_opening_fund_all': 0.0,
            'total_opening_fund_recon': 0.0,
            'teller_initial_fund': 0.0,
        })

    try:
        teller_group = Group.objects.get(name='teller')
        admin_ids = User.objects.filter(
            groups__name='admin',
        ).values_list('pk', flat=True)
        tellers = teller_group.user_set.exclude(
            pk__in=admin_ids,
        ).order_by('username')
    except Group.DoesNotExist:
        tellers = []

    event_closed = not event.is_active or event.ended_at is not None
    from SmartWagers import reporting

    include_archived = reporting.include_archived_for_event(event)

    # Commission / fight results
    from .event_reporting import build_commission_report
    plasada = services.get_comm_val()
    commission_report = build_commission_report(event, plasada)
    fight_commissions = commission_report['fights']
    total_pot_all = commission_report['total_pot']
    total_commission = commission_report['total_commission']
    fight_results_qs = Fight_Results.objects.filter(event=event).order_by('fightnum')

    # Build payable outcomes for outstanding payout detection.  Winning
    # MERON/WALA tickets are payable, while every ticket from a DRAW or
    # CANCELLED fight is payable as a full refund.
    payable_results = {
        r.fightnum: r.side
        for r in fight_results_qs
    }

    # Fetch all outstanding winning and refund tickets for this event.
    # Build both an aggregate dict (for the summary table) and a full list
    # (for the detailed transaction-ID breakdown at the bottom).
    unclaimed_by_cashier: dict = {}
    unclaimed_detail_list: list = []
    outstanding_payout_count_all = 0
    outstanding_payout_total_all = 0.0
    if payable_results:
        payable_filter = Q()
        for fightnum, result_side in payable_results.items():
            if result_side in ('CANCELLED', 'DRAW'):
                payable_filter |= Q(fightnum=fightnum)
            else:
                payable_filter |= Q(fightnum=fightnum, side=result_side)

        unclaimed_qs, archived_unclaimed_qs = reporting.filter_payable_unclaimed_wagers(
            event,
            payable_filter,
            include_archived=include_archived,
        )
        unclaimed_qs = unclaimed_qs.order_by('cashier', 'fightnum', 'transactionid')

        outstanding_payout_count_all = reporting._count_rows(
            unclaimed_qs, archived_unclaimed_qs,
        )
        outstanding_payout_total_all = reporting.sum_wagers(
            unclaimed_qs, archived_unclaimed_qs,
        )

        # Aggregate totals per cashier for the summary table
        cashier_names = set(
            unclaimed_qs.values_list('cashier', flat=True),
        )
        if archived_unclaimed_qs is not None:
            cashier_names.update(
                archived_unclaimed_qs.values_list('cashier', flat=True),
            )
        for cashier in sorted(cashier_names):
            active_row = unclaimed_qs.filter(cashier=cashier).aggregate(
                count=Count('id'), total=Sum('wager'),
            )
            archived_row = {'count': 0, 'total': 0.0}
            if archived_unclaimed_qs is not None:
                archived_row = archived_unclaimed_qs.filter(cashier=cashier).aggregate(
                    count=Count('id'), total=Sum('wager'),
                )
            unclaimed_by_cashier[cashier] = {
                'count': (active_row['count'] or 0) + (archived_row['count'] or 0),
                'total': float(active_row['total'] or 0) + float(archived_row['total'] or 0),
            }

        # Full row-level detail for the transaction-ID breakdown section
        detail_rows = list(
            unclaimed_qs.values(
                'transactionid', 'fightnum', 'side', 'wager', 'cashier', 'created_at',
            ),
        )
        if archived_unclaimed_qs is not None:
            detail_rows.extend(
                archived_unclaimed_qs.values(
                    'transactionid', 'fightnum', 'side', 'wager', 'cashier', 'created_at',
                ),
            )
        for w in detail_rows:
            w['result_side'] = payable_results.get(w['fightnum'])
            unclaimed_detail_list.append(w)

    # Per-teller aggregates
    show_all_tellers = request.GET.get('show_all_tellers') == '1'
    teller_data = []
    grand_total_all = 0.0
    total_payout_all = 0.0
    total_remit_all = 0.0
    total_unclaimed_all = 0.0
    total_bets_count_all = 0
    total_opening_fund_all = 0.0
    total_reporting_coh_all = 0.0
    total_initial_fund_all = 0.0

    close_outs = {
        co.user_id: co
        for co in TellerCloseOut.objects.filter(event=event).select_related(
            'user', 'cash_count_edited_by', 'counted_by',
        )
    }

    teller_grand_total_all = 0.0
    teller_cash_on_hand_recon = 0.0
    total_opening_fund_recon = 0.0
    teller_station_count = 0
    for teller in tellers:
        stats = _build_event_user_stats(
            teller, event, unclaimed_by_cashier,
            close_out=close_outs.get(teller.pk),
            include_archived=include_archived,
        )
        stats['is_admin_account'] = False
        close_out = close_outs.get(teller.pk)
        if close_out is not None and close_out.actual_cash_counted is not None:
            teller_cash_on_hand_recon += close_out.actual_cash_counted
        else:
            teller_cash_on_hand_recon += stats['balance']
        total_opening_fund_recon += stats['opening_fund_total']
        if not show_all_tellers and stats['bet_count'] <= 0:
            continue
        teller_data.append(stats)
        teller_station_count += 1
        grand_total_all += stats['grand_total']
        teller_grand_total_all += stats['grand_total']
        total_unclaimed_all += stats['unclaimed_total']
        total_bets_count_all += stats['bet_count']
        total_opening_fund_all += stats['opening_fund_total']
        total_initial_fund_all += stats['initial_fund']
        if stats['reporting_coh'] is not None:
            total_reporting_coh_all += stats['reporting_coh']

    admin_bets_in_teller_section = 0.0
    for admin in User.objects.filter(groups__name='admin').order_by('username'):
        stats = _build_event_user_stats(
            admin, event, unclaimed_by_cashier,
            include_archived=include_archived,
        )
        if stats['bet_count'] <= 0:
            continue
        stats['is_admin_account'] = True
        teller_data.append(stats)
        grand_total_all += stats['grand_total']
        admin_bets_in_teller_section += stats['grand_total']
        total_bets_count_all += stats['bet_count']

    admin_bets_station_count = sum(
        1 for row in teller_data if row.get('is_admin_account')
    )

    total_on_hand_all = 0.0
    total_expected_all = 0.0
    total_actual_all = 0.0
    total_variance_all = 0.0
    for row in teller_data:
        total_on_hand_all += row['balance']
        if row.get('is_admin_account'):
            continue
        close_out = row.get('close_out')
        if close_out is None:
            continue
        total_expected_all += close_out.expected_cash_on_hand or 0.0
        if close_out.actual_cash_counted is not None:
            total_actual_all += close_out.actual_cash_counted
        if close_out.variance is not None:
            total_variance_all += close_out.variance

    admin_data = []
    admin_unclaimed_all = 0.0
    admin_unclaimed_count_all = 0
    admin_bets_count_all = 0
    admin_bank_borrowed_all = 0.0
    admin_fund_summary = services.get_admin_fund_summary(
        event=event, apply_end_bound=True, include_archived=include_archived,
    )
    final_reconciliation_rows = []
    final_reconciliation_totals = None

    if event_closed:
        admins = User.objects.filter(groups__name='admin').order_by('username')
        admin_bank_remits = {
            row['admin_id']: row['total'] or 0.0
            for row in AdminBankTransaction.objects.filter(
                event=event,
                transaction_type=AdminBankTransaction.REMIT,
            ).values('admin_id').annotate(total=Sum('amount'))
        }
        if include_archived:
            from SmartWagers.models import ArchivedAdminBankTransaction

            for row in ArchivedAdminBankTransaction.objects.filter(
                event=event,
                transaction_type=AdminBankTransaction.REMIT,
            ).values('admin_id').annotate(total=Sum('amount')):
                admin_bank_remits[row['admin_id']] = (
                    admin_bank_remits.get(row['admin_id'], 0.0)
                    + float(row['total'] or 0.0)
                )
        for admin in admins:
            stats = _build_event_user_stats(
                admin, event, unclaimed_by_cashier, admin_fund_mode=True,
                include_archived=include_archived,
            )
            if not (
                stats['bet_count']
                or stats['payout_total']
                or stats['unclaimed_count']
                or stats['bank_borrowed']
            ):
                continue
            admin_data.append(stats)
            admin_unclaimed_all += stats['unclaimed_total']
            admin_unclaimed_count_all += stats['unclaimed_count']
            admin_bets_count_all += stats['bet_count']
            admin_bank_borrowed_all += stats['bank_borrowed']

    total_bets_collected_all = teller_grand_total_all + admin_fund_summary['admin_wagers']
    teller_cash_on_hand_all = teller_cash_on_hand_recon

    cash_reconciliation = None
    if event_closed:
        cash_reconciliation = services.get_event_cash_reconciliation(
            event,
            teller_cash_on_hand=teller_cash_on_hand_all,
            total_bets_collected=total_bets_collected_all,
            total_opening_fund=total_opening_fund_recon,
            admin_fund_summary=admin_fund_summary,
            expected_commission=total_commission,
            close_out_variance_total=total_variance_all,
            include_archived=include_archived,
        )
        admin_fund_summary.update({
            'expected_cash_on_hand': (
                event.expected_admin_cash_on_hand
                if event.expected_admin_cash_on_hand is not None
                else admin_fund_summary['balance_before_closeouts']
            ),
            'actual_cash_counted': event.actual_admin_cash_counted,
            'variance': event.admin_cash_variance,
            'counted_by': event.admin_cash_counted_by,
            'counted_by_name': (
                event.admin_cash_counted_by.get_full_name()
                or event.admin_cash_counted_by.username
                if event.admin_cash_counted_by
                else ''
            ),
            'counted_at': event.admin_cash_counted_at,
        })

        betting_surplus_shares = services.get_event_betting_surplus_shares(
            event,
            include_archived=include_archived,
        )
        admin_usernames = set(
            User.objects.filter(groups__name='admin').values_list('username', flat=True),
        )
        admin_betting_surplus = round(sum(
            betting_surplus_shares.get(username, 0.0)
            for username in admin_usernames
        ), 2)

        final_reconciliation_rows.append({
            'name': 'Admin',
            'petty': admin_fund_summary['opening_fund'],
            'expected': admin_fund_summary['expected_cash_on_hand'],
            'actual': admin_fund_summary['actual_cash_counted'],
            'variance': admin_fund_summary['variance'],
            'betting_surplus': admin_betting_surplus,
            'advanced': admin_fund_summary['bank_remitted'],
            'borrowed': admin_fund_summary['bank_borrowed'],
        })
        for stats in teller_data:
            if stats.get('is_admin_account'):
                continue
            close_out = stats['close_out']
            username = stats['user'].username
            final_reconciliation_rows.append({
                'name': stats['display_name'],
                'petty': stats['initial_fund'],
                'expected': (
                    close_out.expected_cash_on_hand
                    if close_out is not None
                    else None
                ),
                'actual': (
                    close_out.actual_cash_counted
                    if close_out is not None
                    else None
                ),
                'variance': (
                    close_out.variance
                    if close_out is not None
                    else None
                ),
                'betting_surplus': betting_surplus_shares.get(username, 0.0),
                'advanced': stats['remit_total'],
                'borrowed': stats['collect_total'],
            })

        def total_recorded(field):
            return round(sum(
                row[field]
                for row in final_reconciliation_rows
                if row[field] not in (None, 0)
            ), 2)

        final_reconciliation_totals = {
            'petty': total_recorded('petty'),
            'expected': total_recorded('expected'),
            'actual': total_recorded('actual'),
            'variance': total_recorded('variance'),
            'betting_surplus': round(sum(
                row['betting_surplus'] for row in final_reconciliation_rows
            ), 2),
            'advanced': round(sum(
                row['advanced'] for row in final_reconciliation_rows
            ), 2),
            'borrowed': round(sum(
                row['borrowed'] for row in final_reconciliation_rows
            ), 2),
        }

    commission_20 = round(total_commission * 0.20, 2)
    commission_80 = round(total_commission * 0.80, 2)
    commission_4_of_80 = round(commission_80 * 0.04, 2)
    admin_net_activity_all = (
        admin_fund_summary['admin_wagers'] - admin_fund_summary['admin_payouts']
    )

    teller_initial_fund = event.teller_opening_fund

    return render(request, 'SmartWagers/event_report.html', {
        'event': event,
        'all_events': all_events,
        'event_closed': event_closed,
        'show_all_tellers': show_all_tellers,
        'teller_data': teller_data,
        'teller_station_count': teller_station_count,
        'admin_bets_station_count': admin_bets_station_count,
        'grand_total_all': grand_total_all,
        'teller_grand_total_all': teller_grand_total_all,
        'admin_bets_in_teller_section': admin_bets_in_teller_section,
        'total_bets_collected_all': total_bets_collected_all,
        'total_unclaimed_all': total_unclaimed_all,
        'total_bets_count_all': total_bets_count_all,
        'total_opening_fund_all': total_opening_fund_all,
        'total_opening_fund_recon': total_opening_fund_recon,
        'total_reporting_coh_all': total_reporting_coh_all,
        'total_initial_fund_all': total_initial_fund_all,
        'total_on_hand_all': total_on_hand_all,
        'total_expected_all': total_expected_all,
        'total_actual_all': total_actual_all,
        'total_variance_all': total_variance_all,
        'teller_initial_fund': teller_initial_fund,
        'admin_data': admin_data,
        'admin_unclaimed_all': admin_unclaimed_all,
        'admin_unclaimed_count_all': admin_unclaimed_count_all,
        'admin_bets_count_all': admin_bets_count_all,
        'admin_bank_borrowed_all': admin_bank_borrowed_all,
        'admin_net_activity_all': admin_net_activity_all,
        'admin_fund_summary': admin_fund_summary,
        'cash_reconciliation': cash_reconciliation,
        'final_reconciliation_rows': final_reconciliation_rows,
        'final_reconciliation_totals': final_reconciliation_totals,
        'unclaimed_detail_list': unclaimed_detail_list,
        'outstanding_payout_count_all': outstanding_payout_count_all,
        'outstanding_payout_total_all': outstanding_payout_total_all,
        'fight_commissions': fight_commissions,
        'total_pot_all': total_pot_all,
        'total_commission': total_commission,
        'commission_20': commission_20,
        'commission_80': commission_80,
        'commission_4_of_80': commission_4_of_80,
        'plasada': plasada,
        'plasada_pct': plasada * 100,
    })


@group_required('admin')
def admin_claim_old_ticket(request):
    """Admin-only: pay out a winning ticket from a specified past event and teller.

    Accepts POST with: event_id, teller_username, transaction_id.
    Returns JSON with the payout result or an error code.
    """
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'method_not_allowed'}, status=405)

    event_id       = request.POST.get('event_id', '').strip()
    teller_username = request.POST.get('teller_username', '').strip()
    transaction_id = request.POST.get('transaction_id', '').strip()

    if not event_id or not teller_username or not transaction_id:
        return JsonResponse({'ok': False, 'error': 'missing_params'}, status=400)

    event = Event.objects.filter(pk=event_id).first()
    if event is None:
        return JsonResponse({'ok': False, 'error': 'event_not_found'}, status=404)

    # Zero-pad to 6 digits to match stored format, but also allow the raw
    # value in case the admin typed it without leading zeros.
    padded_id = transaction_id.zfill(6)
    result = services.payout_old_ticket(event, teller_username, padded_id)
    if not result['ok'] and result.get('error') == 'notfound':
        # Try without padding in case the stored ID is different.
        result = services.payout_old_ticket(event, teller_username, transaction_id)

    return JsonResponse(result)


@group_required('admin')
def admin_teller_transactions(request):
    """Admin view: all teller wagers with fight number, transaction ID, amount, side."""
    active_event = services.get_active_event()

    wager_qs = Wagers.objects.filter(registered=True).exclude(cashier='System').order_by('-created_at')
    if active_event is not None:
        wager_qs = wager_qs.filter(created_at__gte=active_event.started_at)

    active_wagers = wager_qs.filter(cancelled=False)
    total_amount = active_wagers.aggregate(total=Sum('wager'))['total'] or 0.0
    total_count = active_wagers.count()

    return render(request, 'SmartWagers/admin_teller_transactions.html', {
        'wagers': wager_qs,
        'total_amount': total_amount,
        'total_count': total_count,
        'active_event': active_event,
    })


@group_required('admin')
def admin_commission(request):
    """Admin view: total commission (plasada) collected from all completed fights."""
    active_event = services.get_active_event()
    plasada = services.get_comm_val()

    from .event_reporting import build_commission_report
    commission_report = build_commission_report(active_event, plasada)
    fight_commissions = commission_report['fights']
    total_commission = commission_report['total_commission']
    total_pot_all = commission_report['total_pot']

    fight_from = request.GET.get('fight_from', '').strip()
    fight_to = request.GET.get('fight_to', '').strip()
    export_error = None
    if request.GET.get('export') == 'xlsx':
        try:
            fight_from_number = int(fight_from) if fight_from else None
            fight_to_number = int(fight_to) if fight_to else None
            if (
                (fight_from_number is not None and fight_from_number < 1)
                or (fight_to_number is not None and fight_to_number < 1)
            ):
                raise ValueError
            if (
                fight_from_number is not None
                and fight_to_number is not None
                and fight_from_number > fight_to_number
            ):
                export_error = 'The starting fight number cannot be greater than the ending fight number.'
        except ValueError:
            export_error = 'Fight numbers must be positive whole numbers.'

        if export_error is None:
            selected_fights = [
                fight for fight in fight_commissions
                if (
                    (fight_from_number is None or fight['fightnum'] >= fight_from_number)
                    and (fight_to_number is None or fight['fightnum'] <= fight_to_number)
                )
            ]
            if not selected_fights:
                export_error = 'No completed fights were found in that range.'
            else:
                return _commission_xlsx_response(
                    selected_fights, active_event, plasada,
                    fight_from_number, fight_to_number,
                )

    return render(request, 'SmartWagers/admin_commission.html', {
        'fight_commissions': fight_commissions,
        'total_commission': total_commission,
        'total_pot_all': total_pot_all,
        'plasada': plasada,
        'plasada_pct': plasada * 100,
        'active_event': active_event,
        'fight_from': fight_from,
        'fight_to': fight_to,
        'export_error': export_error,
    })


def _commission_xlsx_response(fights, event, plasada, fight_from, fight_to):
    """Build an Excel workbook for the selected inclusive fight-number range."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = 'Commission Totals'

    event_name = event.name if event is not None else 'All Time'

    sheet.append(['Commission Totals'])
    sheet.append(['Event', event_name])
    sheet.append(['Fight range', f'{fight_from or "First"} to {fight_to or "Last"}'])
    sheet.append(['Plasada rate', float(plasada or 0)])
    sheet.append([])
    sheet.append(['Fight #', 'Winner', 'Total Pot', 'Commission', 'Date'])

    for fight in fights:
        sheet.append([
            fight['fightnum'],
            fight['side'],
            float(fight['totalpot'] or 0),
            float(fight['commission'] or 0),
            fight['date'],
        ])

    title_fill = PatternFill('solid', fgColor='1F4E78')
    header_fill = PatternFill('solid', fgColor='D9EAF7')
    for cell in sheet[1]:
        cell.fill = title_fill
        cell.font = Font(color='FFFFFF', bold=True, size=14)
    sheet.merge_cells('A1:E1')
    for cell in sheet[6]:
        cell.fill = header_fill
        cell.font = Font(bold=True)
        cell.alignment = Alignment(horizontal='center')

    sheet['B4'].number_format = '0.0%'
    for row in range(7, sheet.max_row + 1):
        sheet.cell(row=row, column=3).number_format = '₱#,##0.00'
        sheet.cell(row=row, column=4).number_format = '₱#,##0.00'
        sheet.cell(row=row, column=5).number_format = 'yyyy-mm-dd'
    sheet.column_dimensions['A'].width = 14
    sheet.column_dimensions['B'].width = 20
    sheet.column_dimensions['C'].width = 18
    sheet.column_dimensions['D'].width = 18
    sheet.column_dimensions['E'].width = 16
    sheet.freeze_panes = 'A7'
    sheet.auto_filter.ref = f'A6:E{sheet.max_row}'

    output = io.BytesIO()
    workbook.save(output)
    output.seek(0)

    event_slug = slugify(event_name) or 'all-time'
    range_slug = f'{fight_from or "first"}-{fight_to or "last"}'
    filename = f'commission-{event_slug}-fights-{range_slug}.xlsx'
    response = HttpResponse(
        output.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


@group_required('admin')
def admin_teller_alerts(request):
    """Lightweight JSON endpoint: returns tellers whose balance is out of range."""
    from SmartWagers import reporting

    active_event = services.get_active_event()
    setting = Settings.objects.order_by('-id').first()
    threshold = setting.teller_max_balance if setting else 0.0
    min_balance = setting.teller_min_balance if setting else 0.0
    if active_event is None:
        return JsonResponse({
            'ok': True,
            'event_active': False,
            'threshold': threshold,
            'min_balance': min_balance,
            'alert_count': 0,
            'alerts': [],
        })

    try:
        teller_group = Group.objects.get(name='teller')
        admin_ids = User.objects.filter(
            groups__name='admin',
        ).values_list('pk', flat=True)
        tellers = teller_group.user_set.exclude(pk__in=admin_ids)
    except Group.DoesNotExist:
        tellers = []

    event_scope = active_event
    apply_end_bound = True

    alerts = []
    for teller in tellers:
        name = f"{teller.first_name} {teller.last_name}".strip() or teller.username
        ts, _ = TellerStatus.objects.get_or_create(user=teller)

        if not ts.is_online:
            # Check if this offline teller has any wager activity in the current scope
            wager_qs = Wagers.objects.filter(cashier=str(teller), registered=True)
            wager_qs = reporting.filter_wagers_for_teller(
                wager_qs, teller, event_scope, apply_end_bound,
            )
            if wager_qs.exists():
                alerts.append({
                    'name': name,
                    'teller_id': teller.pk,
                    'balance': 0,
                    'alert': 'offline_active',
                })
            continue

        balance, _ = _compute_teller_balance(
            teller, event=event_scope, apply_end_bound=apply_end_bound,
        )
        if threshold > 0 and balance > threshold:
            alerts.append({'name': name, 'teller_id': teller.pk, 'balance': round(balance, 2), 'alert': 'remit'})
        elif balance < min_balance:
            alerts.append({'name': name, 'teller_id': teller.pk, 'balance': round(balance, 2), 'alert': 'borrow'})

    return JsonResponse({
        'ok': True,
        'event_active': True,
        'threshold': threshold,
        'min_balance': min_balance,
        'alert_count': len(alerts),
        'alerts': alerts,
    })


@group_required('admin')
def toggle_teller_online(request):
    """Admin endpoint: toggle a teller's online/offline status."""
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'method_not_allowed'}, status=405)

    try:
        teller_id = int(request.POST.get('teller_id', 0))
    except (ValueError, TypeError):
        return JsonResponse({'ok': False, 'error': 'invalid_teller_id'}, status=400)

    is_online_raw = request.POST.get('is_online', 'true').strip().lower()
    is_online = is_online_raw in ('true', '1', 'yes')

    try:
        teller_group = Group.objects.get(name='teller')
        admin_ids = User.objects.filter(
            groups__name='admin',
        ).values_list('pk', flat=True)
        teller = teller_group.user_set.exclude(
            pk__in=admin_ids,
        ).get(pk=teller_id)
    except (Group.DoesNotExist, User.DoesNotExist):
        return JsonResponse({'ok': False, 'error': 'teller_not_found'}, status=404)

    close_out = services.get_teller_close_out(teller, event=services.get_active_event())
    if is_online and close_out is not None and close_out.actual_cash_counted is None:
        return JsonResponse({
            'ok': False,
            'error': 'awaiting_cash_count',
            'message': 'Cannot bring teller online until cash has been counted.',
        }, status=409)

    ts, _ = TellerStatus.objects.get_or_create(user=teller)
    ts.is_online = is_online
    ts.save(update_fields=['is_online'])

    # Issue opening float whenever an online teller lacks it for the active event.
    fund_issued = False
    if is_online:
        fund_issued = services.issue_teller_opening_fund_if_needed(teller)

    notify_teller_online_status(teller_id, is_online)

    event_scope, apply_end_bound = services.get_event_scope()
    balance, grand_total = _compute_teller_balance(
        teller, event=event_scope, apply_end_bound=apply_end_bound,
    )

    return JsonResponse({
        'ok': True,
        'teller_id': teller_id,
        'is_online': is_online,
        'fund_issued': fund_issued,
        'balance': balance,
        'grand_total': grand_total,
        'opening_fund': services.get_teller_opening_fund_total(teller, event_scope),
    })


@group_required('admin')
def toggle_payouts_held(request):
    """Hold or resume all live payouts for the active event."""
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'method_not_allowed'}, status=405)

    raw = (request.POST.get('payouts_held') or '').strip().lower()
    if raw not in ('1', '0', 'true', 'false', 'yes', 'no', 'on', 'off'):
        return JsonResponse({'ok': False, 'error': 'Invalid toggle value'}, status=400)
    held = raw in ('1', 'true', 'yes', 'on')

    event = services.set_payouts_held(held, actor=request.user)
    if event is None:
        return JsonResponse({'ok': False, 'error': 'no_active_event'}, status=409)

    logger.info(
        "PAYOUT HOLD TOGGLE: held=%s event=%s id=%s by admin=%s",
        held, event.name, event.pk, request.user.username,
    )
    services.log_teller_action(
        'payout_hold',
        request.user,
        outcome='held' if held else 'resumed',
        level='warning' if held else 'info',
        event=event.name,
        event_id=event.pk,
    )
    notify_payouts_held_status(held)
    return JsonResponse({
        'ok': True,
        'payouts_held': bool(event.payouts_held),
        'event_id': event.pk,
        'event_name': event.name,
    })


def _parse_currency_amount(raw, default=None):
    """Parse a currency string that may include comma grouping."""
    if raw is None or str(raw).strip() == '':
        if default is not None:
            return default
        raise ValueError('missing amount')
    cleaned = str(raw).strip().replace(',', '')
    return float(cleaned)


@group_required('admin')
def admin_close_teller_station(request):
    """Admin endpoint: close a teller station that was left open."""
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'method_not_allowed'}, status=405)

    try:
        teller_id = int(str(request.POST.get('teller_id', '')).strip())
        teller = services.get_non_admin_tellers().get(pk=teller_id)
    except (ValueError, TypeError):
        return JsonResponse({'ok': False, 'error': 'invalid_teller_id'}, status=400)
    except User.DoesNotExist:
        return JsonResponse({'ok': False, 'error': 'teller_not_found'}, status=404)

    try:
        close_out = services.close_teller_station(
            teller, closed_by=request.user,
        )
    except services.NoActiveEventError:
        return JsonResponse({'ok': False, 'error': 'no_active_event'}, status=409)
    except services.StationAlreadyClosedError:
        return JsonResponse({'ok': False, 'error': 'already_closed'}, status=409)

    notify_teller_online_status(teller.pk, False)
    return JsonResponse({
        'ok': True,
        'teller_id': teller.pk,
        'is_online': False,
        'close_out': {
            'id': close_out.pk,
            'fightnum': close_out.fightnum,
            'expected_cash_on_hand': close_out.expected_cash_on_hand,
        },
    })


@group_required('admin')
def admin_register_teller_cash_count(request):
    """Admin endpoint: register physically counted cash for a teller close-out."""
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'method_not_allowed'}, status=405)

    try:
        close_out_id = int(str(request.POST.get('close_out_id', '')).strip())
        actual_amount = _parse_currency_amount(request.POST.get('actual_amount'))
    except (ValueError, TypeError):
        return JsonResponse({'ok': False, 'error': 'invalid_params'}, status=400)

    if actual_amount < 0:
        return JsonResponse({'ok': False, 'error': 'invalid_amount'}, status=400)

    try:
        close_out = services.register_teller_cash_count(
            close_out_id, actual_amount, request.user,
        )
    except services.CloseOutNotFoundError:
        return JsonResponse({'ok': False, 'error': 'close_out_not_found'}, status=404)
    except services.CloseOutAlreadyCountedError:
        return JsonResponse({'ok': False, 'error': 'already_counted'}, status=409)
    except services.AdminCashNotCountedError:
        return JsonResponse({'ok': False, 'error': 'admin_cash_not_counted'}, status=409)
    except services.NoActiveEventError:
        return JsonResponse({'ok': False, 'error': 'no_active_event'}, status=409)
    except services.RolloverBlockedError as exc:
        return JsonResponse({
            'ok': False,
            'error': 'transaction_id_rollover_blocked',
            'reason': exc.reason,
            'transaction_id': exc.transaction_id,
        }, status=409)
    except ValueError as exc:
        if 'sequence is exhausted' in str(exc):
            return JsonResponse({'ok': False, 'error': 'transaction_id_exhausted'}, status=503)
        return JsonResponse({'ok': False, 'error': 'invalid_amount'}, status=400)

    return JsonResponse({
        'ok': True,
        'close_out_id': close_out.pk,
        'actual_cash_counted': close_out.actual_cash_counted,
        'expected_cash_on_hand': close_out.expected_cash_on_hand,
        'variance': close_out.variance,
        'remit_transaction_id': (
            close_out.remit_transaction.transaction_id
            if close_out.remit_transaction else None
        ),
    })


@group_required('admin')
def admin_edit_teller_cash_count(request):
    """Admin endpoint: correct a counted cash amount before the event ends."""
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'method_not_allowed'}, status=405)

    try:
        close_out_id = int(str(request.POST.get('close_out_id', '')).strip())
        actual_amount = _parse_currency_amount(request.POST.get('actual_amount'))
    except (ValueError, TypeError):
        return JsonResponse({'ok': False, 'error': 'invalid_params'}, status=400)

    if actual_amount < 0:
        return JsonResponse({'ok': False, 'error': 'invalid_amount'}, status=400)

    try:
        close_out = services.edit_teller_cash_count(
            close_out_id, actual_amount, request.user,
        )
    except services.CloseOutNotFoundError:
        return JsonResponse({'ok': False, 'error': 'close_out_not_found'}, status=404)
    except services.CloseOutNotCountedError:
        return JsonResponse({'ok': False, 'error': 'not_counted'}, status=409)
    except services.EventAlreadyEndedError:
        return JsonResponse({'ok': False, 'error': 'event_closed'}, status=409)
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'invalid_amount'}, status=400)

    return JsonResponse({
        'ok': True,
        'close_out_id': close_out.pk,
        'actual_cash_counted': close_out.actual_cash_counted,
        'previous_actual_cash_counted': close_out.previous_actual_cash_counted,
        'expected_cash_on_hand': close_out.expected_cash_on_hand,
        'variance': close_out.variance,
        'cash_count_edited': close_out.cash_count_edited,
        'remit_transaction_id': (
            close_out.remit_transaction.transaction_id
            if close_out.remit_transaction else None
        ),
    })


@group_required('admin')
def admin_reopen_teller_station(request):
    """Admin endpoint: cancel an uncounted close-out and reopen the station."""
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'method_not_allowed'}, status=405)

    try:
        close_out_id = int(str(request.POST.get('close_out_id', '')).strip())
    except (ValueError, TypeError):
        return JsonResponse({'ok': False, 'error': 'invalid_close_out_id'}, status=400)

    try:
        teller = services.reopen_teller_station(close_out_id, request.user)
    except services.CloseOutNotFoundError:
        return JsonResponse({'ok': False, 'error': 'close_out_not_found'}, status=404)
    except services.CloseOutAlreadyCountedError:
        return JsonResponse({
            'ok': False,
            'error': 'already_counted',
            'message': 'A reconciled close-out cannot be reopened.',
        }, status=409)

    notify_teller_online_status(teller.pk, True)
    return JsonResponse({
        'ok': True,
        'teller_id': teller.pk,
        'is_online': True,
    })


@group_required('admin')
def admin_settings(request):
    """Admin view: adjust plasada and change fight result winners."""
    active_event = services.get_active_event()

    if request.method == 'POST':
        action = request.POST.get('action', '')

        if action == 'update_plasada':
            try:
                new_plasada = float(request.POST.get('plasada', ''))
                if not (0 < new_plasada < 1):
                    return JsonResponse({'ok': False, 'error': 'Plasada must be between 0 and 1 (e.g. 0.05 for 5%)'}, status=400)
            except (ValueError, TypeError):
                return JsonResponse({'ok': False, 'error': 'Invalid plasada value'}, status=400)

            setting = Settings.objects.order_by('-id').first()
            if setting is None:
                setting = Settings(plasada=new_plasada)
            else:
                setting.plasada = new_plasada
            setting.save()
            logger.info("SETTINGS: plasada updated to %.4f by admin=%s", new_plasada, request.user.username)
            return JsonResponse({'ok': True, 'plasada': new_plasada, 'plasada_pct': new_plasada * 100})

        if action == 'update_teller_max_balance':
            try:
                new_max = float(request.POST.get('teller_max_balance', ''))
                if new_max < 0:
                    return JsonResponse({'ok': False, 'error': 'Threshold must be 0 or greater (0 = no limit)'}, status=400)
            except (ValueError, TypeError):
                return JsonResponse({'ok': False, 'error': 'Invalid threshold value'}, status=400)

            setting = Settings.objects.order_by('-id').first()
            if setting is None:
                setting = Settings(teller_max_balance=new_max)
            else:
                setting.teller_max_balance = new_max
            setting.save()
            return JsonResponse({'ok': True, 'teller_max_balance': new_max})

        if action == 'update_teller_initial_fund':
            try:
                new_fund = float(request.POST.get('teller_initial_fund', ''))
                if new_fund < 0:
                    return JsonResponse({'ok': False, 'error': 'Initial fund must be 0 or greater'}, status=400)
            except (ValueError, TypeError):
                return JsonResponse({'ok': False, 'error': 'Invalid initial fund value'}, status=400)

            setting = Settings.objects.order_by('-id').first()
            if setting is None:
                setting = Settings(teller_initial_fund=new_fund)
            else:
                setting.teller_initial_fund = new_fund
            setting.save()
            return JsonResponse({'ok': True, 'teller_initial_fund': new_fund})

        if action == 'update_admin_initial_fund':
            try:
                new_fund = float(request.POST.get('admin_initial_fund', ''))
                if new_fund < 0:
                    return JsonResponse({'ok': False, 'error': 'Initial fund must be 0 or greater'}, status=400)
            except (ValueError, TypeError):
                return JsonResponse({'ok': False, 'error': 'Invalid initial fund value'}, status=400)

            setting = Settings.objects.order_by('-id').first()
            if setting is None:
                setting = Settings(admin_initial_fund=new_fund)
            else:
                setting.admin_initial_fund = new_fund
            setting.save()
            logger.info(
                "SETTINGS: admin initial fund updated to %.2f by admin=%s",
                new_fund, request.user.username,
            )
            return JsonResponse({'ok': True, 'admin_initial_fund': new_fund})

        if action == 'update_teller_min_balance':
            try:
                new_min = float(request.POST.get('teller_min_balance', ''))
                if new_min < 0:
                    return JsonResponse({'ok': False, 'error': 'Min on-hand must be 0 or greater (0 = no warning)'}, status=400)
            except (ValueError, TypeError):
                return JsonResponse({'ok': False, 'error': 'Invalid min on-hand value'}, status=400)

            setting = Settings.objects.order_by('-id').first()
            if setting is None:
                setting = Settings(teller_min_balance=new_min)
            else:
                setting.teller_min_balance = new_min
            setting.save()
            return JsonResponse({'ok': True, 'teller_min_balance': new_min})

        if action == 'update_teller_bet_limit':
            try:
                new_limit = float(request.POST.get('teller_bet_limit', ''))
                if new_limit < 0:
                    return JsonResponse({
                        'ok': False,
                        'error': 'Bet limit must be 0 or greater (0 = no limit)',
                    }, status=400)
            except (ValueError, TypeError):
                return JsonResponse({'ok': False, 'error': 'Invalid bet limit value'}, status=400)

            setting = Settings.objects.order_by('-id').first()
            if setting is None:
                setting = Settings(teller_bet_limit=new_limit)
            else:
                setting.teller_bet_limit = new_limit
            setting.save()
            logger.info(
                "SETTINGS: teller_bet_limit=%.2f by admin=%s",
                new_limit, request.user.username,
            )
            return JsonResponse({'ok': True, 'teller_bet_limit': new_limit})

        if action == 'update_discard_trailing_3_6':
            raw = (request.POST.get('discard_trailing_3_6') or '').strip().lower()
            if raw not in ('1', '0', 'true', 'false', 'yes', 'no', 'on', 'off'):
                return JsonResponse({'ok': False, 'error': 'Invalid toggle value'}, status=400)
            enabled = raw in ('1', 'true', 'yes', 'on')

            setting = Settings.objects.order_by('-id').first()
            if setting is None:
                setting = Settings(discard_trailing_3_6=enabled)
            else:
                setting.discard_trailing_3_6 = enabled
            setting.save()
            logger.info(
                "SETTINGS: discard_trailing_3_6=%s by admin=%s",
                enabled, request.user.username,
            )
            return JsonResponse({'ok': True, 'discard_trailing_3_6': enabled})

        if action == 'update_fight_result':
            try:
                result_id = int(request.POST.get('result_id', 0))
                new_side = request.POST.get('side', '').strip().upper()
            except (ValueError, TypeError):
                return JsonResponse({'ok': False, 'error': 'Invalid parameters'}, status=400)

            if new_side not in ('MERON', 'WALA', 'DRAW'):
                return JsonResponse({'ok': False, 'error': 'Side must be MERON, WALA, or DRAW'}, status=400)

            try:
                result = Fight_Results.objects.get(pk=result_id)
            except Fight_Results.DoesNotExist:
                return JsonResponse({'ok': False, 'error': 'Fight result not found'}, status=404)

            old_side = result.side
            result.side = new_side
            result.save(update_fields=['side'])
            logger.info(
                "SETTINGS: fight_result id=%s fight=%s side changed %s→%s by admin=%s",
                result_id, result.fightnum, old_side, new_side, request.user.username,
            )

            channel_layer = get_channel_layer()
            if channel_layer is not None:
                for group_name in ['index', 'user', 'administrator']:
                    async_to_sync(channel_layer.group_send)(group_name, {
                        'type': 'send_data',
                        'refresh_trends': True,
                    })

            return JsonResponse({'ok': True, 'result_id': result_id, 'side': new_side})

        if action in (
            'master_lock_enable',
            'master_lock_extend',
            'master_lock_disable',
            'master_lock_lock',
            'master_lock_unlock',
        ):
            if not request.user.is_superuser:
                logger.warning(
                    'MASTER LOCK admin action=%s denied (not superuser) by=%s',
                    action, request.user.username,
                )
                return JsonResponse(
                    {'ok': False, 'error': 'Only superusers can manage the master lock.'},
                    status=403,
                )
            client_id = _get_client_ip(request)
            master_key = request.POST.get('master_key') or ''
            actor = request.user.username
            try:
                if action == 'master_lock_enable':
                    status = masterlock.enable_lock(
                        master_key=master_key, client_id=client_id, actor=actor,
                    )
                elif action == 'master_lock_extend':
                    status = masterlock.extend_lock(
                        master_key=master_key, client_id=client_id, actor=actor,
                    )
                elif action == 'master_lock_disable':
                    status = masterlock.disable_lock(
                        master_key=master_key, client_id=client_id, actor=actor,
                    )
                elif action == 'master_lock_lock':
                    status = masterlock.lock_now(
                        master_key=master_key, client_id=client_id, actor=actor,
                    )
                else:
                    status = masterlock.unlock(
                        master_key=master_key, client_id=client_id, actor=actor,
                    )
                logger.info(
                    'MASTER LOCK admin action=%s by=%s ip=%s locked=%s manual_locked=%s',
                    action,
                    actor,
                    client_id,
                    status.get('locked'),
                    status.get('manual_locked'),
                )
                notify_lock_change()
                return JsonResponse({
                    'ok': True,
                    'locked': status.get('locked'),
                    'enabled': status.get('enabled'),
                    'manual_locked': status.get('manual_locked'),
                    'lock_reasons': status.get('lock_reasons') or [],
                    'valid_until': status.get('valid_until'),
                    'extension_count': status.get('extension_count'),
                    'extension_days': masterlock.EXTENSION_DAYS,
                })
            except masterlock.MasterLockAuthError:
                logger.warning(
                    'MASTER LOCK admin action=%s rejected by=%s ip=%s',
                    action, actor, client_id,
                )
                return JsonResponse({'ok': False, 'error': masterlock.GENERIC_AUTH_ERROR}, status=403)
            except masterlock.MasterLockError:
                return JsonResponse({'ok': False, 'error': masterlock.GENERIC_AUTH_ERROR}, status=400)
            finally:
                master_key = ''

        return JsonResponse({'ok': False, 'error': 'Unknown action'}, status=400)

    plasada = services.get_comm_val()
    fight_results = Fight_Results.objects.all().order_by('-fightnum')
    if active_event is not None:
        fight_results = fight_results.filter(event=active_event)

    setting = Settings.objects.order_by('-id').first()
    admin_initial_fund  = setting.admin_initial_fund  if setting else 100000.0
    teller_max_balance  = setting.teller_max_balance  if setting else 0.0
    teller_initial_fund = setting.teller_initial_fund if setting else 10000.0
    teller_min_balance  = setting.teller_min_balance  if setting else 0.0
    teller_bet_limit    = setting.teller_bet_limit    if setting else 0.0
    discard_trailing_3_6 = setting.discard_trailing_3_6 if setting else True
    lock_status = masterlock.get_status(touch_heartbeat=False)

    return render(request, 'SmartWagers/admin_settings.html', {
        'plasada': plasada,
        'plasada_pct': plasada * 100,
        'fight_results': fight_results,
        'active_event': active_event,
        'admin_initial_fund': admin_initial_fund,
        'teller_max_balance': teller_max_balance,
        'teller_initial_fund': teller_initial_fund,
        'teller_min_balance': teller_min_balance,
        'teller_bet_limit': teller_bet_limit,
        'discard_trailing_3_6': discard_trailing_3_6,
        'lock_status': lock_status,
        'extension_days': masterlock.EXTENSION_DAYS,
    })


def _print_agent_dir() -> Path:
    return Path(settings.BASE_DIR) / 'local_print_agent'


def _mobile_print_agent_dir() -> Path:
    return Path(settings.BASE_DIR) / 'mobile_print_agent'


def _chrome_print_extension_dir() -> Path:
    return Path(settings.BASE_DIR) / 'chrome_print_extension'


def _mobile_print_agent_runtime_info():
    mobile_dir = _mobile_print_agent_dir()
    dist_dir = mobile_dir / 'dist'
    apk_candidates = [
        dist_dir / 'SmartWagers-PrintCompanion.apk',
        dist_dir / 'app-release.apk',
    ]
    apk_path = next((path for path in apk_candidates if path.is_file()), None)
    return {
        'mobile_dir': mobile_dir,
        'mobile_dir_exists': mobile_dir.is_dir(),
        'android_apk_ready': apk_path is not None,
        'android_apk_path': apk_path,
        'android_apk_name': apk_path.name if apk_path else 'SmartWagers-PrintCompanion.apk',
    }


def _chrome_print_extension_runtime_info():
    extension_dir = _chrome_print_extension_dir()
    manifest_path = extension_dir / 'manifest.json'
    return {
        'extension_dir': extension_dir,
        'extension_dir_exists': extension_dir.is_dir(),
        'chrome_extension_ready': manifest_path.is_file(),
        'chrome_extension_zip_name': 'SmartWagers-ChromePrint.zip',
    }


_CHROME_EXTENSION_ZIP_SKIP_DIR_NAMES = {
    '__pycache__',
    '.git',
    'node_modules',
}
_CHROME_EXTENSION_ZIP_SKIP_SUFFIXES = ('.swp', '.swo', '.log')


def _should_skip_chrome_extension_path(path: Path, extension_dir: Path) -> bool:
    try:
        relative = path.relative_to(extension_dir)
    except ValueError:
        return True
    if any(part in _CHROME_EXTENSION_ZIP_SKIP_DIR_NAMES for part in relative.parts):
        return True
    name = path.name
    if name.startswith('.') and name not in {'.', '..'}:
        return True
    if name.endswith(_CHROME_EXTENSION_ZIP_SKIP_SUFFIXES):
        return True
    return False


def build_chrome_print_extension_zip_bytes() -> bytes:
    extension_dir = _chrome_print_extension_dir()
    if not extension_dir.is_dir():
        raise FileNotFoundError(f'Chrome print extension folder missing: {extension_dir}')
    if not (extension_dir / 'manifest.json').is_file():
        raise FileNotFoundError('chrome_print_extension/manifest.json is missing')

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(extension_dir.rglob('*')):
            if not path.is_file():
                continue
            if _should_skip_chrome_extension_path(path, extension_dir):
                continue
            arcname = Path('SmartWagers-ChromePrint') / path.relative_to(extension_dir)
            zf.write(path, arcname.as_posix())
    return buffer.getvalue()


def _print_agent_runtime_info():
    agent_dir = _print_agent_dir()
    python_dir = agent_dir / 'python'
    python_exe = python_dir / 'python.exe'
    version_file = python_dir / 'VERSION.txt'
    version_text = ''
    if version_file.is_file():
        try:
            version_text = version_file.read_text(encoding='utf-8').strip()
        except OSError:
            version_text = ''
    return {
        'agent_dir': agent_dir,
        'agent_dir_exists': agent_dir.is_dir(),
        'python_ready': python_exe.is_file(),
        'version_text': version_text,
    }


_PRINT_AGENT_ZIP_SKIP_NAMES = {
    'config.json',
    'server.env',
    '.env',
    'print_agent_silent.log',
}
_PRINT_AGENT_ZIP_SKIP_SUFFIXES = ('.log', '.swp', '.swo')
_PRINT_AGENT_ZIP_SKIP_DIR_NAMES = {
    '__pycache__',
    '_staging',
    '.git',
}


def _should_skip_print_agent_path(path: Path, agent_dir: Path) -> bool:
    try:
        relative = path.relative_to(agent_dir)
    except ValueError:
        return True
    parts = relative.parts
    if any(part in _PRINT_AGENT_ZIP_SKIP_DIR_NAMES for part in parts):
        return True
    name = path.name
    if name in _PRINT_AGENT_ZIP_SKIP_NAMES:
        return True
    if name.startswith('.') and name.endswith('.swp'):
        return True
    if name.endswith(_PRINT_AGENT_ZIP_SKIP_SUFFIXES):
        return True
    return False


def build_print_agent_zip_bytes() -> bytes:
    agent_dir = _print_agent_dir()
    if not agent_dir.is_dir():
        raise FileNotFoundError(f'Print agent folder missing: {agent_dir}')

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(agent_dir.rglob('*')):
            if not path.is_file():
                continue
            if _should_skip_print_agent_path(path, agent_dir):
                continue
            arcname = Path('SmartWagers-PrintAgent') / path.relative_to(agent_dir)
            zf.write(path, arcname.as_posix())
    return buffer.getvalue()


_CREATE_USER_ROLES = ('teller', 'admin', 'display')
_ADMIN_USERS_FLASH_KEY = 'admin_users_flash'


def _managed_users_queryset(viewer):
    """Users visible on the management page for *viewer*.

    Superusers are hidden from everyone except other superusers.
    """
    qs = User.objects.prefetch_related('groups').order_by('username')
    if not getattr(viewer, 'is_superuser', False):
        qs = qs.filter(is_superuser=False)
    return qs


def _managed_user_rows(viewer):
    """Return users with sorted role names for the management table."""
    rows = []
    for user in _managed_users_queryset(viewer):
        roles = sorted(user.groups.values_list('name', flat=True))
        rows.append({
            'user': user,
            'roles': roles,
            'role_label': ', '.join(roles) if roles else '—',
        })
    return rows


def _get_visible_managed_user(viewer, user_id):
    """Return a managed user if *viewer* is allowed to see/act on them."""
    try:
        user = User.objects.get(pk=user_id)
    except User.DoesNotExist:
        return None
    if user.is_superuser and not getattr(viewer, 'is_superuser', False):
        return None
    return user


def _admin_users_context(request, **overrides):
    context = {
        'roles': _CREATE_USER_ROLES,
        'users': _managed_user_rows(request.user),
        'error': None,
        'success': None,
        'credentials': None,
        'form_username': '',
        'form_role': 'teller',
    }
    context.update(overrides)
    return context


def _admin_users_redirect(
    request,
    *,
    error=None,
    success=None,
    credentials=None,
    form_username='',
    form_role='teller',
):
    """PRG helper so refresh does not re-submit create/reset/delete."""
    request.session[_ADMIN_USERS_FLASH_KEY] = {
        'error': error,
        'success': success,
        'credentials': credentials,
        'form_username': form_username,
        'form_role': form_role,
    }
    return redirect('admin-users')


def _invalidate_user_sessions(user, exclude_key=None):
    """Drop active Django sessions for *user*.

    Optionally keep one session key (the newly created login session).
    Returns the number of sessions deleted.
    """
    from django.contrib.sessions.models import Session
    from django.utils.timezone import now as tz_now

    deleted = 0
    for session in Session.objects.filter(expire_date__gte=tz_now()):
        if exclude_key and session.session_key == exclude_key:
            continue
        data = session.get_decoded()
        if str(data.get('_auth_user_id')) == str(user.pk):
            session.delete()
            deleted += 1
    return deleted


def _password_validation_error(password, user=None):
    """Return a user-facing password error string, or None if valid."""
    if not password:
        return 'Select or enter a password.'
    if len(password) < 8:
        return 'Password must be at least 8 characters.'
    try:
        validate_password(password, user=user)
    except ValidationError as exc:
        return ' '.join(exc.messages)
    return None


@group_required('admin')
@require_http_methods(['GET', 'POST'])
def admin_users(request):
    """Admin page: list users, create accounts, reset passwords, delete users."""
    if request.method == 'GET':
        flash = request.session.pop(_ADMIN_USERS_FLASH_KEY, None) or {}
        return render(
            request,
            'SmartWagers/admin_users.html',
            _admin_users_context(request, **flash),
        )

    action = (request.POST.get('action') or 'create').strip().lower()

    if action == 'create':
        return _admin_users_create(request)
    if action == 'reset_password':
        return _admin_users_reset_password(request)
    if action == 'delete':
        return _admin_users_delete(request)

    return _admin_users_redirect(request, error='Unknown action.')


def _admin_users_create(request):
    username = (request.POST.get('username') or '').strip()
    password = request.POST.get('password') or ''
    role = (request.POST.get('role') or 'teller').strip().lower()
    form_role = role if role in _CREATE_USER_ROLES else 'teller'

    if not username:
        return _admin_users_redirect(
            request,
            error='Username is required.',
            form_username=username,
            form_role=form_role,
        )

    password_error = _password_validation_error(password)
    if password_error:
        return _admin_users_redirect(
            request,
            error=password_error,
            form_username=username,
            form_role=form_role,
        )

    if role not in _CREATE_USER_ROLES:
        return _admin_users_redirect(
            request,
            error='Invalid role.',
            form_username=username,
            form_role=form_role,
        )

    if User.objects.filter(username__iexact=username).exists():
        return _admin_users_redirect(
            request,
            error=f'Username "{username}" is already taken.',
            form_username=username,
            form_role=form_role,
        )

    try:
        group = Group.objects.get(name=role)
    except Group.DoesNotExist:
        return _admin_users_redirect(
            request,
            error=f'Role group "{role}" is not configured.',
            form_username=username,
            form_role=form_role,
        )

    try:
        with db_transaction.atomic():
            user = User.objects.create_user(username=username, password=password)
            user.groups.add(group)
            if role == 'teller':
                TellerStatus.objects.get_or_create(
                    user=user, defaults={'is_online': True},
                )
                services.issue_teller_opening_fund_if_needed(user)
    except IntegrityError:
        return _admin_users_redirect(
            request,
            error=f'Username "{username}" is already taken.',
            form_username=username,
            form_role=form_role,
        )
    except ValidationError as exc:
        return _admin_users_redirect(
            request,
            error=' '.join(getattr(exc, 'messages', [str(exc)])),
            form_username=username,
            form_role=form_role,
        )

    logger.info(
        "CREATE_USER: username=%s role=%s by admin=%s",
        username, role, request.user.username,
    )
    return _admin_users_redirect(
        request,
        success=f'User "{user.username}" created.',
        credentials={
            'username': user.username,
            'password': password,
            'role': role,
            'action': 'created',
        },
    )


def _admin_users_reset_password(request):
    try:
        user_id = int(request.POST.get('user_id', 0))
    except (TypeError, ValueError):
        user_id = 0
    password = request.POST.get('password') or ''

    user = _get_visible_managed_user(request.user, user_id)
    if user is None:
        return _admin_users_redirect(request, error='User not found.')

    password_error = _password_validation_error(password, user=user)
    if password_error:
        return _admin_users_redirect(request, error=password_error)

    user.set_password(password)
    user.save(update_fields=['password'])
    _invalidate_user_sessions(user)
    logger.info(
        "RESET_PASSWORD: username=%s by admin=%s",
        user.username, request.user.username,
    )
    return _admin_users_redirect(
        request,
        success=f'Password reset for "{user.username}".',
        credentials={
            'username': user.username,
            'password': password,
            'role': ', '.join(sorted(user.groups.values_list('name', flat=True))) or '—',
            'action': 'reset',
        },
    )


def _admin_users_delete(request):
    try:
        user_id = int(request.POST.get('user_id', 0))
    except (TypeError, ValueError):
        user_id = 0

    user = _get_visible_managed_user(request.user, user_id)
    if user is None:
        return _admin_users_redirect(request, error='User not found.')

    if user.pk == request.user.pk:
        return _admin_users_redirect(
            request, error='You cannot delete your own account.',
        )

    if user.groups.filter(name='admin').exists():
        other_admins = User.objects.filter(groups__name='admin').exclude(pk=user.pk)
        if not other_admins.exists():
            return _admin_users_redirect(
                request,
                error='Cannot delete the last admin account.',
            )

    if (
        TellerTransaction.objects.filter(user=user).exists()
        or AdminBankTransaction.objects.filter(admin=user).exists()
        or TellerCloseOut.objects.filter(Q(user=user) | Q(counted_by=user)).exists()
    ):
        return _admin_users_redirect(
            request,
            error=(
                f'Cannot delete "{user.username}" because they have transaction '
                'history. Reset their password instead.'
            ),
        )

    username = user.username
    try:
        user.delete()
    except ProtectedError:
        logger.warning(
            "DELETE_USER blocked (protected refs): username=%s by admin=%s",
            username, request.user.username,
        )
        return _admin_users_redirect(
            request,
            error=(
                f'Cannot delete "{username}" because they have historical '
                'transaction records. Reset their password instead.'
            ),
        )

    logger.info(
        "DELETE_USER: username=%s by admin=%s",
        username, request.user.username,
    )
    return _admin_users_redirect(
        request, success=f'User "{username}" deleted.',
    )


# Keep old view name as an alias for any remaining imports / reverse lookups.
admin_create_user = admin_users


@group_required('admin')
def admin_print_agent(request):
    """Admin page: download offline local print agent package for teller PCs."""
    info = _print_agent_runtime_info()
    mobile_info = _mobile_print_agent_runtime_info()
    chrome_info = _chrome_print_extension_runtime_info()
    return render(request, 'SmartWagers/admin_print_agent.html', {
        'python_ready': info['python_ready'],
        'version_text': info['version_text'],
        'agent_dir_exists': info['agent_dir_exists'],
        'android_apk_ready': mobile_info['android_apk_ready'],
        'android_apk_name': mobile_info['android_apk_name'],
        'mobile_dir_exists': mobile_info['mobile_dir_exists'],
        'chrome_extension_ready': chrome_info['chrome_extension_ready'],
        'chrome_extension_zip_name': chrome_info['chrome_extension_zip_name'],
        'chrome_extension_dir_exists': chrome_info['extension_dir_exists'],
    })


@group_required('admin')
@require_GET
def admin_print_agent_download(request):
    """Stream a zip of local_print_agent (including bundled python/ when present)."""
    info = _print_agent_runtime_info()
    if not info['agent_dir_exists']:
        return HttpResponse(
            'local_print_agent folder is missing on the server.',
            status=404,
            content_type='text/plain',
        )
    try:
        payload = build_print_agent_zip_bytes()
    except FileNotFoundError as exc:
        return HttpResponse(str(exc), status=404, content_type='text/plain')
    except OSError as exc:
        logger.exception('PRINT_AGENT_DOWNLOAD failed: %s', exc)
        return HttpResponse(
            'Failed to build print agent zip.',
            status=500,
            content_type='text/plain',
        )

    buffer = io.BytesIO(payload)
    response = FileResponse(
        buffer,
        as_attachment=True,
        filename='SmartWagers-PrintAgent.zip',
        content_type='application/zip',
    )
    response['Content-Length'] = len(payload)
    logger.info(
        'PRINT_AGENT_DOWNLOAD: admin=%s bytes=%s python_ready=%s',
        request.user.username,
        len(payload),
        info['python_ready'],
    )
    return response

@group_required('admin')
@require_GET
def admin_print_agent_android_download(request):
    """Stream the Android companion APK when present under mobile_print_agent/dist/."""
    info = _mobile_print_agent_runtime_info()
    apk_path = info.get('android_apk_path')
    if apk_path is None or not Path(apk_path).is_file():
        return HttpResponse(
            'Android companion APK is not available on this server. '
            'Build mobile_print_agent and copy SmartWagers-PrintCompanion.apk '
            'into mobile_print_agent/dist/.',
            status=404,
            content_type='text/plain',
        )
    apk_path = Path(apk_path)
    response = FileResponse(
        apk_path.open('rb'),
        as_attachment=True,
        filename=info['android_apk_name'],
        content_type='application/vnd.android.package-archive',
    )
    logger.info(
        'PRINT_AGENT_ANDROID_DOWNLOAD: admin=%s file=%s',
        request.user.username,
        apk_path.name,
    )
    return response


@group_required('admin')
@require_GET
def admin_print_agent_chrome_download(request):
    """Stream a zip of chrome_print_extension for Chromebook USB printing."""
    info = _chrome_print_extension_runtime_info()
    if not info['chrome_extension_ready']:
        return HttpResponse(
            'chrome_print_extension folder is missing on the server.',
            status=404,
            content_type='text/plain',
        )
    try:
        payload = build_chrome_print_extension_zip_bytes()
    except FileNotFoundError as exc:
        return HttpResponse(str(exc), status=404, content_type='text/plain')
    except OSError as exc:
        logger.exception('PRINT_AGENT_CHROME_DOWNLOAD failed: %s', exc)
        return HttpResponse(
            'Failed to build Chrome print extension zip.',
            status=500,
            content_type='text/plain',
        )

    buffer = io.BytesIO(payload)
    response = FileResponse(
        buffer,
        as_attachment=True,
        filename=info['chrome_extension_zip_name'],
        content_type='application/zip',
    )
    response['Content-Length'] = len(payload)
    logger.info(
        'PRINT_AGENT_CHROME_DOWNLOAD: admin=%s bytes=%s',
        request.user.username,
        len(payload),
    )
    return response

