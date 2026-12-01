"""
Tests for SmartWagers HTTP views.

Covers: RoleBasedLoginView redirects, group guards, JSON API responses,
admin action POST guards, and teller transaction view.
"""

import json
import pytest
from django.test import Client
from SmartWagers import services
from SmartWagers.models import (
    Event, Fight_Results, Fight_Status, SessionLog, Settings, TellerStatus,
    TellerTransaction, Totals, Wagers,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _open_fight(fightnum=1):
    Fight_Status.objects.all().delete()
    Fight_Status.objects.create(
        fightnum=fightnum, overall_status='OPEN',
        meron_status='OPEN', wala_status='OPEN',
    )
    Totals.objects.create(fightnum=fightnum, mtotal=0, wtotal=0, mpayout=0, wpayout=0, totalpot=0)
    Wagers.objects.create(fightnum=fightnum, side='START', wager=0, cashier='System', registered=True)


@pytest.mark.django_db
class TestCommissionExcelExport:

    @staticmethod
    def _create_fight(event, fightnum, totalpot=1000):
        return Fight_Results.objects.create(
            event=event,
            fightnum=fightnum,
            side='MERON',
            mtotal=totalpot,
            wtotal=0,
            mpayout=1,
            wpayout=0,
            totalpot=totalpot,
            odds='1',
        )

    def test_exports_only_inclusive_selected_range(
            self, admin_user, active_event, default_settings):
        from io import BytesIO
        from openpyxl import load_workbook

        for fightnum in (4, 5, 7, 10, 11):
            self._create_fight(active_event, fightnum, totalpot=fightnum * 100)

        client = Client()
        client.force_login(admin_user)
        response = client.get(
            '/administrator/commission/',
            {'export': 'xlsx', 'fight_from': '5', 'fight_to': '10'},
        )

        assert response.status_code == 200
        assert response['Content-Type'] == (
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        workbook = load_workbook(BytesIO(response.content), data_only=True)
        sheet = workbook['Commission Totals']
        assert [sheet.cell(row=row, column=1).value for row in range(7, 10)] == [5, 7, 10]
        assert sheet.max_row == 9
        assert all(sheet.cell(row=row, column=1).value != 'TOTAL' for row in range(1, 10))

    def test_reversed_range_shows_validation_error(
            self, admin_user, active_event, default_settings):
        self._create_fight(active_event, 5)
        client = Client()
        client.force_login(admin_user)

        response = client.get(
            '/administrator/commission/',
            {'export': 'xlsx', 'fight_from': '10', 'fight_to': '5'},
        )

        assert response.status_code == 200
        assert b'starting fight number cannot be greater' in response.content
        assert response['Content-Type'].startswith('text/html')


# ---------------------------------------------------------------------------
# Authentication / login redirects
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestRoleBasedLoginView:

    def test_admin_redirected_to_administrator(self, admin_user):
        client = Client()
        response = client.post('/login', {
            'username': admin_user.username,
            'password': 'adminpass123',
        })
        assert response.status_code in (301, 302)
        assert '/administrator' in response['Location']

    def test_teller_redirected_to_user(self, teller_user):
        client = Client()
        response = client.post('/login', {
            'username': teller_user.username,
            'password': 'tellerpass123',
        })
        assert response.status_code in (301, 302)
        assert '/user' in response['Location']

    def test_display_redirected_to_index(self, display_user):
        client = Client()
        response = client.post('/login', {
            'username': display_user.username,
            'password': 'displaypass123',
        })
        assert response.status_code in (301, 302)
        assert 'index' in response['Location'] or response['Location'] == '/'

    def test_wrong_password_returns_200_with_error(self):
        client = Client()
        response = client.post('/login', {
            'username': 'nobody',
            'password': 'wrongpassword',
        })
        assert response.status_code == 200

    def test_unauthenticated_get_returns_login_form(self):
        client = Client()
        response = client.get('/login')
        assert response.status_code == 200

    def test_authenticated_teller_visiting_login_goes_to_user(self, teller_user):
        client = Client()
        client.force_login(teller_user)
        response = client.get('/login')
        assert response.status_code in (301, 302)
        assert '/user' in response['Location']

    def test_teller_login_ignores_next_admin(self, teller_user):
        client = Client()
        response = client.post('/login?next=/administrator', {
            'username': teller_user.username,
            'password': 'tellerpass123',
        })
        assert response.status_code in (301, 302)
        assert '/user' in response['Location']
        assert '/administrator' not in response['Location']

    def test_teller_second_login_invalidates_first_session(
            self, teller_user, default_settings, settings):
        settings.CHANNEL_LAYERS = {
            'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'},
        }
        client_a = Client()
        response_a = client_a.post('/login', {
            'username': teller_user.username,
            'password': 'tellerpass123',
        })
        assert response_a.status_code in (301, 302)
        assert client_a.get('/user').status_code == 200

        client_b = Client()
        response_b = client_b.post('/login', {
            'username': teller_user.username,
            'password': 'tellerpass123',
        })
        assert response_b.status_code in (301, 302)

        kicked = client_a.get('/user')
        assert kicked.status_code in (301, 302)
        assert 'login' in kicked['Location'].lower()
        assert client_b.get('/user').status_code == 200

        open_logs = SessionLog.objects.filter(
            user=teller_user, logout_time__isnull=True,
        )
        assert open_logs.count() == 1
        assert SessionLog.objects.filter(
            user=teller_user, logout_time__isnull=False,
        ).exists()

    def test_admin_second_login_keeps_both_sessions(
            self, admin_user, default_settings, settings):
        settings.CHANNEL_LAYERS = {
            'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'},
        }
        client_a = Client()
        response_a = client_a.post('/login', {
            'username': admin_user.username,
            'password': 'adminpass123',
        })
        assert response_a.status_code in (301, 302)
        assert client_a.get('/administrator').status_code == 200

        client_b = Client()
        response_b = client_b.post('/login', {
            'username': admin_user.username,
            'password': 'adminpass123',
        })
        assert response_b.status_code in (301, 302)

        assert client_a.get('/administrator').status_code == 200
        assert client_b.get('/administrator').status_code == 200

    def test_other_device_reason_shows_message(self):
        client = Client()
        response = client.get('/login?reason=other_device')
        assert response.status_code == 200
        assert b'signed in on another device' in response.content

    def test_teller_page_shows_welcome_label(
            self, teller_user, default_settings):
        client = Client()
        client.force_login(teller_user)
        response = client.get('/user')
        assert response.status_code == 200
        assert b'Welcome, Test Teller' in response.content


# ---------------------------------------------------------------------------
# Group guards
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestGroupGuards:

    def test_unauthenticated_admin_page_redirects_to_login(self):
        client = Client()
        response = client.get('/administrator')
        assert response.status_code in (301, 302)
        assert 'login' in response['Location'].lower()

    def test_teller_accessing_admin_page_gets_403(self, teller_user):
        client = Client()
        client.force_login(teller_user)
        response = client.get('/administrator')
        assert response.status_code == 403
        assert b'Access Denied' in response.content

    def test_teller_accessing_index_gets_403(self, teller_user):
        client = Client()
        client.force_login(teller_user)
        response = client.get('/')
        assert response.status_code == 403
        assert b'Access Denied' in response.content

    def test_admin_accessing_teller_page_gets_403(self, admin_user):
        client = Client()
        client.force_login(admin_user)
        response = client.get('/user')
        assert response.status_code == 403
        assert b'Access Denied' in response.content

    def test_unauthenticated_teller_page_redirects_to_login(self):
        client = Client()
        response = client.get('/user')
        assert response.status_code in (301, 302)
        assert 'login' in response['Location'].lower()

    def test_admin_can_access_admin_page(self, admin_user, default_settings):
        _open_fight()
        client = Client()
        client.force_login(admin_user)
        response = client.get('/administrator')
        assert response.status_code == 200

    def test_teller_can_access_teller_page(self, teller_user, default_settings):
        _open_fight()
        client = Client()
        client.force_login(teller_user)
        response = client.get('/user')
        assert response.status_code == 200


# ---------------------------------------------------------------------------
# JSON API endpoints
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestJsonApiEndpoints:

    def test_get_fight_status_returns_json(self, teller_user):
        _open_fight()
        client = Client()
        client.force_login(teller_user)
        response = client.get('/get_fight_status_view/')
        assert response.status_code == 200
        data = json.loads(response.content)
        assert 'overall_status' in data
        assert 'meron_status' in data
        assert 'wala_status' in data
        assert 'fightnum' in data

    def test_get_pot_values_returns_json(self, default_settings, teller_user):
        Totals.objects.create(fightnum=1, mtotal=500, wtotal=300, mpayout=90, wpayout=150, totalpot=800)
        client = Client()
        client.force_login(teller_user)
        response = client.get('/get_pot_values/')
        assert response.status_code == 200
        data = json.loads(response.content)
        assert 'M_total_bet' in data
        assert 'W_total_bet' in data
        assert data['M_total_bet'] == 500

    def test_get_button_state_returns_mstate_and_wstate(self, default_settings, teller_user):
        client = Client()
        client.force_login(teller_user)
        response = client.get('/get_button_state_view/')
        assert response.status_code == 200
        data = json.loads(response.content)
        assert 'mstate' in data
        assert 'wstate' in data

    def test_get_fight_results_returns_list(self, teller_user):
        client = Client()
        client.force_login(teller_user)
        response = client.get('/get_fight_results_view/')
        assert response.status_code == 200
        data = json.loads(response.content)
        assert isinstance(data, list)

    def test_get_teller_balance_requires_auth(self):
        client = Client()
        response = client.get('/get_teller_balance/')
        assert response.status_code in (301, 302)

    def test_get_teller_balance_returns_balance_for_teller(
            self, teller_user, default_settings, active_event):
        client = Client()
        client.force_login(teller_user)
        response = client.get('/get_teller_balance/')
        assert response.status_code == 200
        data = json.loads(response.content)
        assert 'balance' in data
        assert data['ok'] is True

    def test_get_admin_fight_totals_returns_only_admin_bets(
            self, admin_user, teller_user, active_event):
        _open_fight()
        Wagers.objects.create(
            fightnum=1, side='MERON', wager=300,
            cashier=admin_user.username, registered=True,
        )
        Wagers.objects.create(
            fightnum=1, side='WALA', wager=200,
            cashier=admin_user.username, registered=True,
        )
        Wagers.objects.create(
            fightnum=1, side='MERON', wager=500,
            cashier=teller_user.username, registered=True,
        )

        client = Client()
        client.force_login(admin_user)
        response = client.get('/get_admin_fight_totals/')

        assert response.status_code == 200
        data = response.json()
        assert data['ok'] is True
        assert data['fightnum'] == 1
        assert data['meron_total'] == 300
        assert data['wala_total'] == 200

    def test_dual_role_admin_sees_shared_admin_balance_on_teller_page(
            self, admin_user, teller_group, default_settings, active_event):
        admin_user.groups.add(teller_group)
        client = Client()
        client.force_login(admin_user)

        response = client.get('/get_teller_balance/')

        assert response.status_code == 200
        data = response.json()
        assert data['balance'] == 100000
        assert data['shared_admin_fund'] is True


# ---------------------------------------------------------------------------
# Admin action POST guards
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestAdminActionGuards:

    def test_start_event_get_returns_405(self, admin_user):
        client = Client()
        client.force_login(admin_user)
        response = client.get('/administrator/start-event/')
        assert response.status_code == 405

    def test_end_event_get_returns_405(self, admin_user):
        client = Client()
        client.force_login(admin_user)
        response = client.get('/administrator/end-event/')
        assert response.status_code == 405

    def test_start_event_requires_admin_group(self, teller_user):
        client = Client()
        client.force_login(teller_user)
        response = client.post('/administrator/start-event/', {'name': 'Test'})
        assert response.status_code == 403
        assert Event.objects.count() == 0

    def test_start_event_post_creates_event(self, admin_user, default_settings):
        client = Client()
        client.force_login(admin_user)
        response = client.post('/administrator/start-event/', {'event_name': 'Night Derby'})
        assert response.status_code == 200
        data = json.loads(response.content)
        assert data.get('ok') is True
        assert Event.objects.filter(is_active=True).exists()

    def test_admin_can_update_admin_initial_fund(
            self, admin_user, default_settings):
        client = Client()
        client.force_login(admin_user)
        response = client.post('/administrator/settings/', {
            'action': 'update_admin_initial_fund',
            'admin_initial_fund': '125000',
        })
        assert response.status_code == 200
        assert response.json() == {
            'ok': True,
            'admin_initial_fund': 125000.0,
        }
        default_settings.refresh_from_db()
        assert default_settings.admin_initial_fund == 125000.0

    def test_admin_can_toggle_discard_trailing_3_6(
            self, admin_user, default_settings):
        client = Client()
        client.force_login(admin_user)
        response = client.post('/administrator/settings/', {
            'action': 'update_discard_trailing_3_6',
            'discard_trailing_3_6': 'false',
        })
        assert response.status_code == 200
        assert response.json() == {
            'ok': True,
            'discard_trailing_3_6': False,
        }
        default_settings.refresh_from_db()
        assert default_settings.discard_trailing_3_6 is False

        response = client.post('/administrator/settings/', {
            'action': 'update_discard_trailing_3_6',
            'discard_trailing_3_6': 'true',
        })
        assert response.status_code == 200
        assert response.json()['discard_trailing_3_6'] is True
        default_settings.refresh_from_db()
        assert default_settings.discard_trailing_3_6 is True

    def test_end_event_post_ends_active_event(self, admin_user, active_event):
        client = Client()
        client.force_login(admin_user)
        services.register_admin_cash_count(99950.25, admin_user)
        response = client.post('/administrator/end-event/')
        assert response.status_code == 200
        data = json.loads(response.content)
        assert data.get('ok') is True
        assert 'wrong_punch' not in data
        active_event.refresh_from_db()
        assert active_event.is_active is False
        assert active_event.actual_admin_cash_counted == 99950.25
        assert active_event.admin_cash_counted_by == admin_user

    def test_end_event_requires_admin_cash_count(self, admin_user, active_event):
        client = Client()
        client.force_login(admin_user)

        response = client.post('/administrator/end-event/')

        assert response.status_code == 409
        assert response.json()['error'] == 'admin_cash_not_counted'
        active_event.refresh_from_db()
        assert active_event.is_active is True


# ---------------------------------------------------------------------------
# reprint_wager
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestReprintWager:

    def test_get_returns_405(self, teller_user):
        client = Client()
        client.force_login(teller_user)
        response = client.get('/reprint_wager/')
        assert response.status_code == 405

    def test_display_user_cannot_reprint(self, display_user, active_event):
        w = Wagers.objects.create(
            fightnum=1, side='MERON', wager=300,
            cashier='testteller', registered=True,
        )
        client = Client()
        client.force_login(display_user)
        response = client.post('/reprint_wager/', {'transaction_id': w.transactionid})
        assert response.status_code == 403
        data = json.loads(response.content)
        assert data['ok'] is False
        assert data['error'] == 'Forbidden'

    def test_missing_transaction_id_returns_400(self, teller_user):
        client = Client()
        client.force_login(teller_user)
        response = client.post('/reprint_wager/', {})
        assert response.status_code == 400

    def test_nonexistent_transaction_returns_not_found(self, teller_user, active_event):
        client = Client()
        client.force_login(teller_user)
        response = client.post('/reprint_wager/', {'transaction_id': '999999'})
        assert response.status_code == 200
        data = json.loads(response.content)
        assert data['ok'] is False

    def test_test_keyword_returns_printer_test_receipt(self, teller_user, active_event):
        Wagers.objects.create(
            fightnum=1, side='MERON', wager=250,
            cashier=teller_user.username, registered=True,
        )
        client = Client()
        client.force_login(teller_user)

        response = client.post('/reprint_wager/', {'transaction_id': 'TEST'})

        assert response.status_code == 200
        data = response.json()
        assert data['ok'] is True
        assert data['receipt_type'] == 'test'
        assert data['receipt']['receipt_type'] == 'wager'
        assert data['receipt']['test_print'] is True
        assert data['receipt']['transaction_id'] == 'test'
        assert data['receipt']['cashier'] == teller_user.username
        assert data['receipt']['amount'] == 250

    def test_valid_transaction_returns_receipt(self, teller_user, active_event):
        w = Wagers.objects.create(
            fightnum=1, side='MERON', wager=300,
            cashier=teller_user.username, registered=True,
        )
        client = Client()
        client.force_login(teller_user)
        response = client.post('/reprint_wager/', {'transaction_id': w.transactionid})
        assert response.status_code == 200
        data = json.loads(response.content)
        assert data['ok'] is True
        assert 'receipt' in data

    def test_unpadded_transaction_id_still_finds_ticket(self, teller_user, active_event):
        w = Wagers.objects.create(
            fightnum=1, side='MERON', wager=300,
            cashier=teller_user.username, registered=True,
        )
        assert w.transactionid.startswith('0')
        client = Client()
        client.force_login(teller_user)
        response = client.post(
            '/reprint_wager/',
            {'transaction_id': str(int(w.transactionid))},
        )
        assert response.status_code == 200
        data = json.loads(response.content)
        assert data['ok'] is True
        assert data['receipt']['transaction_id'] == w.transactionid

    def test_teller_cannot_reprint_other_cashiers_ticket(
        self, teller_user, teller_user2, active_event,
    ):
        w = Wagers.objects.create(
            fightnum=1, side='MERON', wager=300,
            cashier=teller_user.username, registered=True,
        )
        client = Client()
        client.force_login(teller_user2)
        response = client.post('/reprint_wager/', {'transaction_id': w.transactionid})
        assert response.status_code == 200
        data = json.loads(response.content)
        assert data['ok'] is False
        assert data['error'] == 'notfound'

    def test_admin_can_reprint_any_ticket(
        self, admin_user, teller_user, active_event,
    ):
        w = Wagers.objects.create(
            fightnum=1, side='WALA', wager=200,
            cashier=teller_user.username, registered=True,
        )
        client = Client()
        client.force_login(admin_user)
        response = client.post('/reprint_wager/', {'transaction_id': w.transactionid})
        assert response.status_code == 200
        data = json.loads(response.content)
        assert data['ok'] is True

    def test_remit_transaction_returns_remit_receipt(
        self, teller_user, active_event,
    ):
        TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.COLLECT,
            amount=5000,
        )
        remit = TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.REMIT,
            amount=500,
        )
        client = Client()
        client.force_login(teller_user)
        response = client.post('/reprint_wager/', {'transaction_id': remit.transaction_id})
        assert response.status_code == 200
        data = json.loads(response.content)
        assert data['ok'] is True
        assert data['receipt_type'] == 'remit'
        assert data['receipt']['transaction_id'] == remit.transaction_id
        assert data['receipt']['transaction_type'] == 'REMIT'
        assert data['receipt']['amount'] == 500
        assert data['receipt']['fightnum'] == remit.fightnum

    def test_unpadded_remit_id_still_finds_receipt(
        self, teller_user, active_event,
    ):
        TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.COLLECT,
            amount=5000,
        )
        remit = TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.REMIT,
            amount=250,
        )
        # Strip leading zeros after R, e.g. R000007 -> R7
        short_id = 'R' + str(int(remit.transaction_id[1:]))
        client = Client()
        client.force_login(teller_user)
        response = client.post('/reprint_wager/', {'transaction_id': short_id})
        assert response.status_code == 200
        data = json.loads(response.content)
        assert data['ok'] is True
        assert data['receipt_type'] == 'remit'
        assert data['receipt']['transaction_id'] == remit.transaction_id

    def test_teller_cannot_reprint_other_tellers_remit(
        self, teller_user, teller_user2, active_event,
    ):
        TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.COLLECT,
            amount=5000,
        )
        remit = TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.REMIT,
            amount=100,
        )
        client = Client()
        client.force_login(teller_user2)
        response = client.post('/reprint_wager/', {'transaction_id': remit.transaction_id})
        assert response.status_code == 200
        data = json.loads(response.content)
        assert data['ok'] is False
        assert data['error'] == 'notfound'

    def test_collect_transaction_is_not_reprintable(
        self, teller_user, active_event,
    ):
        collect = TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.COLLECT,
            amount=1000,
        )
        client = Client()
        client.force_login(teller_user)
        response = client.post('/reprint_wager/', {'transaction_id': collect.transaction_id})
        assert response.status_code == 200
        data = json.loads(response.content)
        assert data['ok'] is False
        assert data['error'] == 'notfound'


@pytest.mark.django_db
class TestTellerTransactionView:

    def _seed_cash_on_hand(self, teller_user, amount=5000):
        """Give the teller cash on hand via a COLLECT (borrow) so remits can succeed."""
        return TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.COLLECT,
            amount=amount,
        )

    def test_get_returns_405(self, teller_user):
        client = Client()
        client.force_login(teller_user)
        response = client.get('/teller_transaction/')
        assert response.status_code == 405

    def test_non_remit_type_returns_400(self, teller_user):
        client = Client()
        client.force_login(teller_user)
        response = client.post('/teller_transaction/', {
            'transaction_type': 'COLLECT', 'amount': '500',
        })
        assert response.status_code == 400

    def test_invalid_amount_returns_400(self, teller_user):
        client = Client()
        client.force_login(teller_user)
        response = client.post('/teller_transaction/', {
            'transaction_type': 'REMIT', 'amount': 'notanumber',
        })
        assert response.status_code == 400

    def test_zero_amount_returns_400(self, teller_user):
        client = Client()
        client.force_login(teller_user)
        response = client.post('/teller_transaction/', {
            'transaction_type': 'REMIT', 'amount': '0',
        })
        assert response.status_code == 400

    def test_remit_exceeding_cash_on_hand_returns_400(self, teller_user, default_settings):
        self._seed_cash_on_hand(teller_user, amount=1000)
        client = Client()
        client.force_login(teller_user)
        response = client.post('/teller_transaction/', {
            'transaction_type': 'REMIT', 'amount': '1000.01',
        })
        assert response.status_code == 400
        data = json.loads(response.content)
        assert data['ok'] is False
        assert data['error'] == 'exceeds_cash_on_hand'
        assert data['balance'] == 1000
        assert not TellerTransaction.objects.filter(
            user=teller_user, transaction_type='REMIT'
        ).exists()

    def test_remit_with_zero_cash_on_hand_returns_400(self, teller_user, default_settings):
        client = Client()
        client.force_login(teller_user)
        response = client.post('/teller_transaction/', {
            'transaction_type': 'REMIT', 'amount': '100',
        })
        assert response.status_code == 400
        data = json.loads(response.content)
        assert data['error'] == 'exceeds_cash_on_hand'
        assert not TellerTransaction.objects.filter(
            user=teller_user, transaction_type='REMIT'
        ).exists()

    def test_valid_remit_creates_transaction(self, teller_user, default_settings):
        self._seed_cash_on_hand(teller_user, amount=5000)
        client = Client()
        client.force_login(teller_user)
        response = client.post('/teller_transaction/', {
            'transaction_type': 'REMIT', 'amount': '1000',
        })
        assert response.status_code == 200
        data = json.loads(response.content)
        assert data['ok'] is True
        assert data['fightnum'] == 1
        assert TellerTransaction.objects.filter(
            user=teller_user, transaction_type='REMIT', amount=1000
        ).exists()
        # Pending Advances stay on the teller balance until received.
        assert data['balance'] == 5000

    def test_remit_equal_to_cash_on_hand_succeeds(self, teller_user, default_settings):
        self._seed_cash_on_hand(teller_user, amount=1500)
        client = Client()
        client.force_login(teller_user)
        response = client.post('/teller_transaction/', {
            'transaction_type': 'REMIT', 'amount': '1500',
        })
        assert response.status_code == 200
        data = json.loads(response.content)
        assert data['ok'] is True
        assert data['balance'] == 1500

    def test_remit_response_contains_updated_balance(self, teller_user, default_settings):
        self._seed_cash_on_hand(teller_user, amount=5000)
        client = Client()
        client.force_login(teller_user)
        response = client.post('/teller_transaction/', {
            'transaction_type': 'REMIT', 'amount': '500',
        })
        data = json.loads(response.content)
        assert 'balance' in data
        assert 'transaction_id' in data
        assert data['balance'] == 5000

    def test_remit_stamps_current_fight_number(self, teller_user, default_settings):
        _open_fight(fightnum=12)
        self._seed_cash_on_hand(teller_user, amount=5000)
        client = Client()
        client.force_login(teller_user)
        response = client.post('/teller_transaction/', {
            'transaction_type': 'REMIT', 'amount': '200',
        })
        data = response.json()
        assert data['fightnum'] == 12
        assert TellerTransaction.objects.get(
            transaction_id=data['transaction_id'],
        ).fightnum == 12

    def test_sequential_remits_second_fails_when_cash_exhausted(
        self, teller_user, default_settings,
    ):
        """Pending remits reserve cash even though balance is unchanged."""
        self._seed_cash_on_hand(teller_user, amount=1000)
        client = Client()
        client.force_login(teller_user)
        first = client.post('/teller_transaction/', {
            'transaction_type': 'REMIT', 'amount': '1000',
        })
        assert first.status_code == 200
        assert first.json()['balance'] == 1000
        second = client.post('/teller_transaction/', {
            'transaction_type': 'REMIT', 'amount': '1',
        })
        assert second.status_code == 400
        data = json.loads(second.content)
        assert data['error'] == 'exceeds_cash_on_hand'
        assert TellerTransaction.objects.filter(
            user=teller_user, transaction_type='REMIT',
        ).count() == 1

    def test_mark_received_deducts_teller_balance(
        self, admin_user, teller_user, default_settings, active_event,
    ):
        self._seed_cash_on_hand(teller_user, amount=5000)
        client = Client()
        client.force_login(teller_user)
        created = client.post('/teller_transaction/', {
            'transaction_type': 'REMIT', 'amount': '500',
        }).json()
        assert created['balance'] == 5000

        client.force_login(admin_user)
        received = client.post('/administrator/mark-received/', {
            'transaction_id': created['transaction_id'],
        })
        assert received.status_code == 200
        data = received.json()
        assert data['balance'] == 4500
        assert data['status'] == 'received'

# ---------------------------------------------------------------------------
# admin_teller_txn (REMIT / COLLECT)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestAdminTellerTxnView:

    def _seed_cash_on_hand(self, teller_user, amount=5000):
        return TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.COLLECT,
            amount=amount,
        )

    def test_admin_remit_exceeding_cash_on_hand_returns_400(
        self, admin_user, teller_user, default_settings,
    ):
        self._seed_cash_on_hand(teller_user, amount=800)
        client = Client()
        client.force_login(admin_user)
        response = client.post('/administrator/teller-txn/', {
            'teller_id': teller_user.pk,
            'transaction_type': 'REMIT',
            'amount': '801',
        })
        assert response.status_code == 400
        data = json.loads(response.content)
        assert data['error'] == 'exceeds_cash_on_hand'
        assert not TellerTransaction.objects.filter(
            user=teller_user, transaction_type='REMIT'
        ).exists()

    def test_admin_remit_within_cash_on_hand_succeeds(
        self, admin_user, teller_user, default_settings, active_event,
    ):
        self._seed_cash_on_hand(teller_user, amount=800)
        client = Client()
        client.force_login(admin_user)
        response = client.post('/administrator/teller-txn/', {
            'teller_id': teller_user.pk,
            'transaction_type': 'REMIT',
            'amount': '800',
        })
        assert response.status_code == 200
        data = json.loads(response.content)
        assert data['ok'] is True
        assert data['balance'] == 0
        assert data['admin_fund_balance'] == 100000
        remit = TellerTransaction.objects.get(
            user=teller_user,
            transaction_type=TellerTransaction.REMIT,
        )
        assert remit.received is True

    def test_admin_advance_and_borrow_stamp_current_fight(
        self, admin_user, teller_user, default_settings, active_event,
    ):
        _open_fight(fightnum=9)
        self._seed_cash_on_hand(teller_user, amount=800)
        client = Client()
        client.force_login(admin_user)

        borrow = client.post('/administrator/teller-txn/', {
            'teller_id': teller_user.pk,
            'transaction_type': 'COLLECT',
            'amount': '100',
        })
        advance = client.post('/administrator/teller-txn/', {
            'teller_id': teller_user.pk,
            'transaction_type': 'REMIT',
            'amount': '100',
        })

        assert borrow.status_code == 200
        assert advance.status_code == 200
        assert borrow.json()['fightnum'] == 9
        assert advance.json()['fightnum'] == 9

    def test_admin_collect_uses_shared_admin_fund(
        self, admin_user, teller_user, default_settings, active_event,
    ):
        client = Client()
        client.force_login(admin_user)
        response = client.post('/administrator/teller-txn/', {
            'teller_id': teller_user.pk,
            'transaction_type': 'COLLECT',
            'amount': '5000',
        })
        assert response.status_code == 200
        data = json.loads(response.content)
        assert data['ok'] is True
        assert data['balance'] == 5000
        assert data['admin_fund_balance'] == 95000
        assert data['fightnum'] == 1

    def test_admin_collect_rejected_when_shared_fund_is_insufficient(
        self, admin_user, teller_user, default_settings, active_event,
    ):
        active_event.admin_opening_fund = 1000
        active_event.save(update_fields=['admin_opening_fund'])
        client = Client()
        client.force_login(admin_user)
        response = client.post('/administrator/teller-txn/', {
            'teller_id': teller_user.pk,
            'transaction_type': 'COLLECT',
            'amount': '1001',
        })
        assert response.status_code == 400
        assert response.json()['error'] == 'exceeds_admin_fund'
        assert not TellerTransaction.objects.filter(
            user=teller_user,
            transaction_type=TellerTransaction.COLLECT,
        ).exists()

    def test_admin_cannot_issue_teller_borrow_to_dual_role_user(
            self, admin_user, teller_user, admin_group, active_event):
        teller_user.groups.add(admin_group)
        client = Client()
        client.force_login(admin_user)

        response = client.post('/administrator/teller-txn/', {
            'teller_id': teller_user.pk,
            'transaction_type': 'COLLECT',
            'amount': '5000',
        })

        assert response.status_code == 404
        assert response.json()['error'] == 'teller_not_found'
        assert not TellerTransaction.objects.filter(user=teller_user).exists()


# ---------------------------------------------------------------------------
# shared admin fund / bank
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestAdminFundViews:

    def test_status_returns_shared_event_balance(
            self, admin_user, active_event):
        client = Client()
        client.force_login(admin_user)
        response = client.get('/administrator/fund/')
        assert response.status_code == 200
        data = response.json()
        assert data['active'] is True
        assert data['balance'] == 100000
        assert data['bank_borrowed'] == 100000

    def test_admin_can_borrow_from_and_remit_to_bank(
            self, admin_user, active_event):
        client = Client()
        client.force_login(admin_user)

        borrow = client.post('/administrator/fund/bank-transaction/', {
            'transaction_type': 'BORROW',
            'amount': '25000',
        })
        assert borrow.status_code == 200
        borrow_data = borrow.json()
        assert borrow_data['balance'] == 125000
        assert borrow_data['created_transaction']['transaction_type'] == 'BORROW'
        assert borrow_data['created_transaction']['transaction_id'].startswith('B')
        assert borrow_data['created_transaction']['amount'] == 25000
        assert borrow_data['print_required'] is True
        assert borrow_data['created_transaction']['fightnum'] == 1

        remit = client.post('/administrator/fund/bank-transaction/', {
            'transaction_type': 'REMIT',
            'amount': '5000',
        })
        assert remit.status_code == 200
        remit_data = remit.json()
        assert remit_data['balance'] == 120000
        assert remit_data['bank_borrowed'] == 125000
        assert remit_data['bank_remitted'] == 5000
        assert remit_data['net_bank_funding'] == 120000
        assert remit_data['created_transaction']['transaction_type'] == 'REMIT'
        assert remit_data['created_transaction']['amount'] == 5000
        assert remit_data['created_transaction']['fightnum'] == 1

    def test_bank_advance_and_borrow_stamp_current_fight(
            self, admin_user, active_event):
        _open_fight(fightnum=5)
        client = Client()
        client.force_login(admin_user)
        borrow = client.post('/administrator/fund/bank-transaction/', {
            'transaction_type': 'BORROW',
            'amount': '1000',
        })
        remit = client.post('/administrator/fund/bank-transaction/', {
            'transaction_type': 'REMIT',
            'amount': '200',
        })
        assert borrow.status_code == 200
        assert remit.status_code == 200
        assert borrow.json()['created_transaction']['fightnum'] == 5
        assert remit.json()['created_transaction']['fightnum'] == 5

    def test_bank_remit_cannot_exceed_shared_balance(
            self, admin_user, active_event):
        client = Client()
        client.force_login(admin_user)
        response = client.post(
            '/administrator/fund/bank-transaction/',
            {'transaction_type': 'REMIT', 'amount': '100001'},
        )
        assert response.status_code == 400
        assert response.json()['error'] == 'exceeds_admin_fund'

    def test_bank_transaction_requires_active_event(self, admin_user):
        client = Client()
        client.force_login(admin_user)
        response = client.post(
            '/administrator/fund/bank-transaction/',
            {'transaction_type': 'BORROW', 'amount': '1000'},
        )
        assert response.status_code == 409
        assert response.json()['error'] == 'no_active_event'

    def test_teller_cannot_use_bank_endpoint(
            self, teller_user, active_event):
        client = Client()
        client.force_login(teller_user)
        response = client.post(
            '/administrator/fund/bank-transaction/',
            {'transaction_type': 'BORROW', 'amount': '1000'},
        )
        assert response.status_code == 403

    def test_remit_increases_pool_only_when_marked_received(
            self, admin_user, teller_user, active_event):
        txn = TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.REMIT,
            amount=500,
        )
        client = Client()
        client.force_login(admin_user)

        before = client.get('/administrator/fund/').json()
        assert before['balance'] == 100000

        response = client.post('/administrator/mark-received/', {
            'transaction_id': txn.transaction_id,
        })
        assert response.status_code == 200
        assert response.json()['admin_fund_balance'] == 100500


# ---------------------------------------------------------------------------
# admin edit / cancel pending remits
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestAdminEditCancelRemit:

    def _pending_remit(self, teller_user, amount=500):
        return TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.REMIT,
            amount=amount,
            received=None,
        )

    def test_edit_pending_remit_updates_amount_and_balance(
            self, admin_user, teller_user, default_settings, active_event):
        TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.COLLECT,
            amount=2000,
        )
        txn = self._pending_remit(teller_user, amount=500)
        client = Client()
        client.force_login(admin_user)

        response = client.post('/administrator/teller-txn/edit/', {
            'transaction_id': txn.transaction_id,
            'amount': '800',
        })
        assert response.status_code == 200
        data = response.json()
        assert data['ok'] is True
        assert data['amount'] == 800
        assert data['status'] == 'edited'
        # Pending remits do not change balance until received.
        assert data['balance'] == 2000

        txn.refresh_from_db()
        assert txn.amount == 800
        assert txn.edited is True
        assert txn.cancelled is False
        assert txn.received is None

    def test_cancel_pending_remit_restores_balance(
            self, admin_user, teller_user, default_settings, active_event):
        TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.COLLECT,
            amount=2000,
        )
        txn = self._pending_remit(teller_user, amount=500)
        client = Client()
        client.force_login(admin_user)

        response = client.post('/administrator/teller-txn/cancel/', {
            'transaction_id': txn.transaction_id,
        })
        assert response.status_code == 200
        data = response.json()
        assert data['ok'] is True
        assert data['status'] == 'cancelled'
        assert data['balance'] == 2000

        txn.refresh_from_db()
        assert txn.cancelled is True
        assert txn.received is None

    def test_cannot_edit_or_cancel_received_remit(
            self, admin_user, teller_user, default_settings, active_event):
        TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.COLLECT,
            amount=2000,
        )
        txn = TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.REMIT,
            amount=500,
            received=True,
        )
        client = Client()
        client.force_login(admin_user)

        edit = client.post('/administrator/teller-txn/edit/', {
            'transaction_id': txn.transaction_id,
            'amount': '100',
        })
        assert edit.status_code == 409
        assert edit.json()['error'] == 'already_received'

        cancel = client.post('/administrator/teller-txn/cancel/', {
            'transaction_id': txn.transaction_id,
        })
        assert cancel.status_code == 409
        assert cancel.json()['error'] == 'already_received'

    def test_cannot_mark_cancelled_remit_received(
            self, admin_user, teller_user, active_event):
        txn = self._pending_remit(teller_user, amount=500)
        txn.cancelled = True
        txn.save(update_fields=['cancelled'])

        client = Client()
        client.force_login(admin_user)
        response = client.post('/administrator/mark-received/', {
            'transaction_id': txn.transaction_id,
        })
        assert response.status_code == 409
        assert response.json()['error'] == 'cancelled'

    def test_tellers_page_shows_status_and_actions(
            self, admin_user, teller_user, default_settings, active_event):
        TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.COLLECT,
            amount=2000,
        )
        pending = self._pending_remit(teller_user, amount=300)
        edited = self._pending_remit(teller_user, amount=200)
        edited.edited = True
        edited.save(update_fields=['edited'])
        cancelled = self._pending_remit(teller_user, amount=100)
        cancelled.cancelled = True
        cancelled.save(update_fields=['cancelled'])
        received = TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.REMIT,
            amount=50,
            received=True,
        )

        client = Client()
        client.force_login(admin_user)
        response = client.get('/administrator/tellers/')
        assert response.status_code == 200
        content = response.content.decode()
        assert 'Pending' in content
        assert 'Edited' in content
        assert 'Cancelled' in content
        assert 'Received' in content
        assert f"openEditRemitModal(event, '{pending.transaction_id}'" in content
        assert f"cancelRemit(event, '{pending.transaction_id}'" in content
        assert f"receiveRemit(event, '{pending.transaction_id}'" in content
        assert f"openEditRemitModal(event, '{received.transaction_id}'" not in content
        assert f"receiveRemit(event, '{received.transaction_id}'" not in content


@pytest.mark.django_db
class TestTellerReportFundTransactions:

    def test_report_shows_only_own_fund_transactions(
            self, teller_user, teller_user2, default_settings, active_event):
        own = TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.REMIT,
            amount=300,
        )
        other = TellerTransaction.objects.create(
            user=teller_user2,
            transaction_type=TellerTransaction.REMIT,
            amount=900,
        )
        TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.COLLECT,
            amount=1000,
        )

        client = Client()
        client.force_login(teller_user)
        response = client.get('/reports/')
        assert response.status_code == 200
        content = response.content.decode()
        assert 'Advance &amp; Borrow' in content
        assert own.transaction_id in content
        assert other.transaction_id not in content
        assert 'BORROW' in content
        assert f"openEditRemitModal('{own.transaction_id}'" in content

    def test_teller_can_edit_and_cancel_own_pending_remit(
            self, teller_user, default_settings, active_event):
        TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.COLLECT,
            amount=2000,
        )
        txn = TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.REMIT,
            amount=400,
        )
        client = Client()
        client.force_login(teller_user)

        edit = client.post('/teller_transaction/edit/', {
            'transaction_id': txn.transaction_id,
            'amount': '600',
        })
        assert edit.status_code == 200
        assert edit.json()['status'] == 'edited'
        txn.refresh_from_db()
        assert txn.amount == 600
        assert txn.edited is True

        cancel = client.post('/teller_transaction/cancel/', {
            'transaction_id': txn.transaction_id,
        })
        assert cancel.status_code == 200
        assert cancel.json()['status'] == 'cancelled'
        txn.refresh_from_db()
        assert txn.cancelled is True

    def test_teller_cannot_edit_another_tellers_remit(
            self, teller_user, teller_user2, default_settings, active_event):
        txn = TellerTransaction.objects.create(
            user=teller_user2,
            transaction_type=TellerTransaction.REMIT,
            amount=400,
        )
        client = Client()
        client.force_login(teller_user)
        response = client.post('/teller_transaction/edit/', {
            'transaction_id': txn.transaction_id,
            'amount': '100',
        })
        assert response.status_code == 404
        assert response.json()['error'] == 'not_found'
        txn.refresh_from_db()
        assert txn.amount == 400


# ---------------------------------------------------------------------------
# pre-event teller preparation
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestPreEventTellerPreparation:

    def test_tellers_page_excludes_users_who_are_also_admins(
            self, admin_user, teller_user, teller_user2, admin_group):
        teller_user.groups.add(admin_group)
        client = Client()
        client.force_login(admin_user)

        response = client.get('/administrator/tellers/')

        visible_ids = {
            item['user'].pk for item in response.context['teller_data']
        }
        assert teller_user.pk not in visible_ids
        assert teller_user2.pk in visible_ids

    def test_tellers_page_available_without_active_event(
            self, admin_user, teller_user, default_settings):
        TellerStatus.objects.create(user=teller_user, is_online=True)
        client = Client()
        client.force_login(admin_user)

        response = client.get('/administrator/tellers/')

        assert response.status_code == 200
        assert response.context['active_event'] is None
        assert response.context['online_teller_count'] == 1
        assert response.context['planned_teller_funds'] == 10000
        assert response.context['planned_bank_funds'] == 110000
        assert b'pre-event-funding' in response.content

    def test_teller_alerts_are_empty_without_active_event(
            self, admin_user, teller_user, default_settings):
        TellerStatus.objects.create(user=teller_user, is_online=True)
        client = Client()
        client.force_login(admin_user)

        response = client.get('/administrator/teller-alerts/')

        assert response.status_code == 200
        assert response.json()['event_active'] is False
        assert response.json()['alert_count'] == 0
        assert response.json()['alerts'] == []

    def test_online_status_can_be_set_without_issuing_funds(
            self, admin_user, teller_user, default_settings):
        status = TellerStatus.objects.create(
            user=teller_user,
            is_online=False,
        )
        client = Client()
        client.force_login(admin_user)

        response = client.post(
            '/administrator/teller-online-toggle/',
            {'teller_id': teller_user.pk, 'is_online': 'true'},
        )

        assert response.status_code == 200
        assert response.json()['fund_issued'] is False
        status.refresh_from_db()
        assert status.is_online is True
        assert not TellerTransaction.objects.filter(user=teller_user).exists()

    def test_toggle_online_issues_fund_during_active_event(
            self, admin_user, teller_user, default_settings, active_event):
        TellerStatus.objects.create(user=teller_user, is_online=False)
        client = Client()
        client.force_login(admin_user)

        response = client.post(
            '/administrator/teller-online-toggle/',
            {'teller_id': teller_user.pk, 'is_online': 'true'},
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload['fund_issued'] is True
        assert payload['balance'] == pytest.approx(default_settings.teller_initial_fund)
        assert payload['grand_total'] == pytest.approx(0.0)
        assert payload['opening_fund'] == pytest.approx(default_settings.teller_initial_fund)
        assert TellerTransaction.objects.filter(
            user=teller_user,
            transaction_type=TellerTransaction.COLLECT,
            amount=default_settings.teller_initial_fund,
        ).exists()

        teller_client = Client()
        teller_client.force_login(teller_user)
        balance_response = teller_client.get('/get_teller_balance/')
        assert balance_response.status_code == 200
        balance_payload = balance_response.json()
        assert balance_payload['ok'] is True
        assert balance_payload['balance'] == pytest.approx(default_settings.teller_initial_fund)
        assert balance_payload['grand_total'] == pytest.approx(0.0)
        assert balance_payload['opening_fund'] == pytest.approx(
            default_settings.teller_initial_fund,
        )

    def test_settlement_collect_does_not_block_mid_event_opening_fund(
            self, admin_user, teller_user, default_settings, active_event):
        """Rollover COLLECTs must not be treated as opening float."""
        TellerStatus.objects.create(user=teller_user, is_online=False)
        TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.COLLECT,
            amount=17.24,
            affects_admin_fund=False,
        )
        client = Client()
        client.force_login(admin_user)

        response = client.post(
            '/administrator/teller-online-toggle/',
            {'teller_id': teller_user.pk, 'is_online': 'true'},
        )

        assert response.status_code == 200
        assert response.json()['fund_issued'] is True
        assert TellerTransaction.objects.filter(
            user=teller_user,
            transaction_type=TellerTransaction.COLLECT,
            amount=default_settings.teller_initial_fund,
            affects_admin_fund=False,
        ).count() == 1
        assert response.json()['balance'] == pytest.approx(
            default_settings.teller_initial_fund + 17.24,
        )

    def test_admin_tellers_page_issues_fund_for_new_teller_mid_event(
            self, admin_user, teller_group, default_settings):
        from django.contrib.auth.models import User

        services.start_event('Event A')
        new_teller = User.objects.create_user(username='newteller')
        new_teller.groups.add(teller_group)
        client = Client()
        client.force_login(admin_user)

        response = client.get('/administrator/tellers/')

        assert response.status_code == 200
        assert TellerTransaction.objects.filter(
            user=new_teller,
            transaction_type=TellerTransaction.COLLECT,
            amount=default_settings.teller_initial_fund,
        ).exists()
        teller_row = next(
            item for item in response.context['teller_data']
            if item['user'].pk == new_teller.pk
        )
        assert teller_row['balance'] == pytest.approx(default_settings.teller_initial_fund)


@pytest.mark.django_db
class TestAdminEventSetup:

    def test_admin_can_correct_setup_before_first_match(
            self, admin_user, teller_user, default_settings, active_event):
        TellerStatus.objects.create(user=teller_user, is_online=True)
        TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.COLLECT,
            amount=active_event.teller_opening_fund,
            affects_admin_fund=False,
        )
        client = Client()
        client.force_login(admin_user)

        response = client.post('/administrator/event-setup/', {
            'event_name': 'Night Derby',
            'admin_opening_fund': '75000',
            'teller_opening_fund': '12500',
            'online_teller_ids': [str(teller_user.pk)],
        })

        assert response.status_code == 200
        active_event.refresh_from_db()
        assert active_event.name == 'Night Derby'
        assert response.json()['event_name'] == 'Night Derby'
        assert active_event.admin_opening_fund == 75000
        assert active_event.teller_opening_fund == 12500
        assert TellerTransaction.objects.filter(
            user=teller_user, amount=12500, cancelled=False,
        ).exists()

    def test_setup_is_locked_after_first_match(
            self, admin_user, teller_user, default_settings, active_event):
        _open_fight()
        client = Client()
        client.force_login(admin_user)

        response = client.post('/administrator/event-setup/', {
            'event_name': 'Renamed After Lock',
            'admin_opening_fund': '75000',
            'teller_opening_fund': '12500',
            'online_teller_ids': [str(teller_user.pk)],
        })

        assert response.status_code == 409
        assert response.json()['error'] == 'match_already_started'
        active_event.refresh_from_db()
        assert active_event.name != 'Renamed After Lock'

    def test_setup_requires_event_name(
            self, admin_user, teller_user, default_settings, active_event):
        client = Client()
        client.force_login(admin_user)

        response = client.post('/administrator/event-setup/', {
            'event_name': '   ',
            'admin_opening_fund': '75000',
            'teller_opening_fund': '12500',
            'online_teller_ids': [str(teller_user.pk)],
        })

        assert response.status_code == 400
        assert response.json()['error'] == 'event_name_required'
        active_event.refresh_from_db()
        assert active_event.name != ''

    def test_teller_cannot_edit_event_setup(self, teller_user, active_event):
        client = Client()
        client.force_login(teller_user)
        response = client.post('/administrator/event-setup/', {
            'admin_opening_fund': '1',
            'teller_opening_fund': '1',
        })
        assert response.status_code == 403


@pytest.mark.django_db
class TestAdminCloseTellerStation:

    def test_admin_can_close_open_teller(
            self, admin_user, teller_user, active_event, teller_status_online):
        client = Client()
        client.force_login(admin_user)

        response = client.post('/administrator/teller-closeout/close/', {
            'teller_id': teller_user.pk,
        })

        assert response.status_code == 200
        close_out = services.get_teller_close_out(teller_user, active_event)
        assert close_out is not None
        assert close_out.expected_cash_on_hand == 0
        teller_status_online.refresh_from_db()
        assert teller_status_online.is_online is False

    def test_rejects_already_closed_teller(
            self, admin_user, teller_user, active_event, teller_status_online):
        services.close_teller_station(teller_user)
        client = Client()
        client.force_login(admin_user)

        response = client.post('/administrator/teller-closeout/close/', {
            'teller_id': teller_user.pk,
        })

        assert response.status_code == 409
        assert response.json()['error'] == 'already_closed'

    def test_teller_cannot_close_another_teller(
            self, teller_user, teller_user2, active_event):
        client = Client()
        client.force_login(teller_user)
        response = client.post('/administrator/teller-closeout/close/', {
            'teller_id': teller_user2.pk,
        })
        assert response.status_code == 403


# ---------------------------------------------------------------------------
# Admin user management
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestAdminUsers:

    def test_page_requires_admin(self, teller_user):
        client = Client()
        client.force_login(teller_user)
        response = client.get('/administrator/users/')
        assert response.status_code == 403

    def test_admin_can_open_page(self, admin_user):
        client = Client()
        client.force_login(admin_user)
        response = client.get('/administrator/users/')
        assert response.status_code == 200
        assert b'User Management' in response.content
        assert any(row['user'].pk == admin_user.pk for row in response.context['users'])

    def test_legacy_create_user_url_redirects(self, admin_user):
        client = Client()
        client.force_login(admin_user)
        response = client.get('/administrator/create-user/')
        assert response.status_code in (301, 302)
        assert '/administrator/users/' in response['Location']

    def test_create_teller_user(self, admin_user, teller_group):
        from django.contrib.auth.models import User
        from SmartWagers.models import TellerStatus

        client = Client()
        client.force_login(admin_user)
        response = client.post('/administrator/users/', {
            'action': 'create',
            'username': 'cashier99',
            'password': 'Ab12Cd34',
            'role': 'teller',
        }, follow=True)

        assert response.status_code == 200
        assert response.context['credentials']['username'] == 'cashier99'
        user = User.objects.get(username='cashier99')
        assert user.check_password('Ab12Cd34')
        assert user.groups.filter(name='teller').exists()
        assert TellerStatus.objects.filter(user=user, is_online=True).exists()

    def test_create_teller_during_active_event_issues_opening_fund(
            self, admin_user, teller_group, default_settings, active_event):
        from django.contrib.auth.models import User
        from SmartWagers.models import TellerTransaction

        client = Client()
        client.force_login(admin_user)
        response = client.post('/administrator/users/', {
            'action': 'create',
            'username': 'midEventTeller',
            'password': 'Ab12Cd34',
            'role': 'teller',
        }, follow=True)

        assert response.status_code == 200
        user = User.objects.get(username='midEventTeller')
        assert TellerTransaction.objects.filter(
            user=user,
            transaction_type=TellerTransaction.COLLECT,
            amount=default_settings.teller_initial_fund,
            affects_admin_fund=False,
        ).exists()

    def test_duplicate_username_rejected(self, admin_user, teller_user, teller_group):
        client = Client()
        client.force_login(admin_user)
        response = client.post('/administrator/users/', {
            'action': 'create',
            'username': teller_user.username,
            'password': 'Ab12Cd34',
            'role': 'teller',
        }, follow=True)

        assert response.status_code == 200
        assert response.context['credentials'] is None
        assert 'already taken' in response.context['error']

    def test_short_password_rejected(self, admin_user, teller_group):
        from django.contrib.auth.models import User

        client = Client()
        client.force_login(admin_user)
        response = client.post('/administrator/users/', {
            'action': 'create',
            'username': 'shortpass',
            'password': 'Ab12',
            'role': 'teller',
        }, follow=True)

        assert response.status_code == 200
        assert response.context['credentials'] is None
        assert not User.objects.filter(username='shortpass').exists()

    def test_reset_password(self, admin_user, teller_user):
        client = Client()
        client.force_login(admin_user)
        response = client.post('/administrator/users/', {
            'action': 'reset_password',
            'user_id': teller_user.pk,
            'password': 'NewPass99',
        }, follow=True)

        assert response.status_code == 200
        assert response.context['credentials']['password'] == 'NewPass99'
        teller_user.refresh_from_db()
        assert teller_user.check_password('NewPass99')

    def test_delete_user(self, admin_user, teller_user):
        from django.contrib.auth.models import User

        teller_id = teller_user.pk
        client = Client()
        client.force_login(admin_user)
        response = client.post('/administrator/users/', {
            'action': 'delete',
            'user_id': teller_id,
        }, follow=True)

        assert response.status_code == 200
        assert 'deleted' in response.context['success']
        assert not User.objects.filter(pk=teller_id).exists()

    def test_cannot_delete_self(self, admin_user):
        client = Client()
        client.force_login(admin_user)
        response = client.post('/administrator/users/', {
            'action': 'delete',
            'user_id': admin_user.pk,
        }, follow=True)

        assert response.status_code == 200
        assert 'cannot delete your own' in response.context['error'].lower()
        assert admin_user.__class__.objects.filter(pk=admin_user.pk).exists()

    def test_can_delete_other_admin_when_multiple_exist(self, admin_user, admin_group):
        from django.contrib.auth.models import User

        other = User.objects.create_user(username='admin2', password='Ab12Cd34')
        other.groups.add(admin_group)
        client = Client()
        client.force_login(admin_user)
        response = client.post('/administrator/users/', {
            'action': 'delete',
            'user_id': other.pk,
        }, follow=True)

        assert response.status_code == 200
        assert 'deleted' in response.context['success']
        assert not User.objects.filter(pk=other.pk).exists()
        assert User.objects.filter(pk=admin_user.pk).exists()

    def test_non_superuser_admin_does_not_see_superusers(self, admin_user):
        from django.contrib.auth.models import User

        superuser = User.objects.create_superuser(
            username='rootadmin', password='Ab12Cd34',
        )
        client = Client()
        client.force_login(admin_user)
        response = client.get('/administrator/users/')

        assert response.status_code == 200
        listed_ids = {row['user'].pk for row in response.context['users']}
        assert admin_user.pk in listed_ids
        assert superuser.pk not in listed_ids
        assert b'rootadmin' not in response.content

    def test_superuser_can_see_other_superusers(self, admin_user, admin_group):
        from django.contrib.auth.models import User

        viewer = User.objects.create_superuser(
            username='rootviewer', password='Ab12Cd34',
        )
        viewer.groups.add(admin_group)
        other = User.objects.create_superuser(
            username='rootother', password='Ab12Cd34',
        )
        client = Client()
        client.force_login(viewer)
        response = client.get('/administrator/users/')

        assert response.status_code == 200
        listed_ids = {row['user'].pk for row in response.context['users']}
        assert viewer.pk in listed_ids
        assert other.pk in listed_ids
        assert admin_user.pk in listed_ids

    def test_non_superuser_cannot_reset_superuser_password(self, admin_user):
        from django.contrib.auth.models import User

        superuser = User.objects.create_superuser(
            username='rootadmin', password='Ab12Cd34',
        )
        client = Client()
        client.force_login(admin_user)
        response = client.post('/administrator/users/', {
            'action': 'reset_password',
            'user_id': superuser.pk,
            'password': 'NewPass99',
        }, follow=True)

        assert response.status_code == 200
        assert 'not found' in response.context['error'].lower()
        superuser.refresh_from_db()
        assert superuser.check_password('Ab12Cd34')

    def test_non_superuser_cannot_delete_superuser(self, admin_user):
        from django.contrib.auth.models import User

        superuser = User.objects.create_superuser(
            username='rootadmin', password='Ab12Cd34',
        )
        client = Client()
        client.force_login(admin_user)
        response = client.post('/administrator/users/', {
            'action': 'delete',
            'user_id': superuser.pk,
        }, follow=True)

        assert response.status_code == 200
        assert 'not found' in response.context['error'].lower()
        assert User.objects.filter(pk=superuser.pk).exists()

    def test_cannot_delete_user_with_transactions(
            self, admin_user, teller_user, active_event):
        TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.COLLECT,
            amount=100,
        )
        client = Client()
        client.force_login(admin_user)
        response = client.post('/administrator/users/', {
            'action': 'delete',
            'user_id': teller_user.pk,
        }, follow=True)

        assert response.status_code == 200
        assert 'transaction history' in response.context['error'].lower()
        assert teller_user.__class__.objects.filter(pk=teller_user.pk).exists()


# ---------------------------------------------------------------------------
# Wrong-punch bet rejection (trailing 3 / 6)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestWrongPunchBetRejection:

    def test_teller_rejects_amount_ending_in_3(
            self, teller_user, default_settings, teller_status_online, active_event):
        _open_fight()
        client = Client()
        client.force_login(teller_user)
        response = client.post(
            '/user',
            {'wager_value': '2003', 'wager_id': 'MERON'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        assert response.status_code == 400
        assert response.json()['error'] == 'wrong_punch'
        assert not Wagers.objects.filter(cashier=str(teller_user), wager=2003).exists()

    def test_teller_rejects_amount_ending_in_6(
            self, teller_user, default_settings, teller_status_online, active_event):
        _open_fight()
        client = Client()
        client.force_login(teller_user)
        response = client.post(
            '/user',
            {'wager_value': '2006', 'wager_id': 'WALA'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        assert response.status_code == 400
        assert response.json()['error'] == 'wrong_punch'

    def test_teller_allows_trailing_3_when_disabled(
            self, teller_user, default_settings, teller_status_online, active_event):
        default_settings.discard_trailing_3_6 = False
        default_settings.save()
        _open_fight()
        client = Client()
        client.force_login(teller_user)
        response = client.post(
            '/user',
            {'wager_value': '2003', 'wager_id': 'MERON'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        assert response.status_code == 200
        assert response.json()['ok'] is True
        assert Wagers.objects.filter(cashier=str(teller_user), wager=2003).exists()

    def test_admin_rejects_amount_ending_in_3(
            self, admin_user, default_settings, active_event):
        _open_fight()
        client = Client()
        client.force_login(admin_user)
        response = client.post(
            '/administrator',
            {'wager_value': '1003', 'wager_id': 'MERON'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        assert response.status_code == 400
        assert response.json()['error'] == 'wrong_punch'


# ---------------------------------------------------------------------------
# Teller bet limit / admin approval
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestTellerBetLimitApproval:

    def test_admin_can_update_teller_bet_limit(self, admin_user, default_settings):
        client = Client()
        client.force_login(admin_user)
        response = client.post('/administrator/settings/', {
            'action': 'update_teller_bet_limit',
            'teller_bet_limit': '10000',
        })
        assert response.status_code == 200
        assert response.json() == {'ok': True, 'teller_bet_limit': 10000.0}
        default_settings.refresh_from_db()
        assert default_settings.teller_bet_limit == 10000.0

    def test_teller_bet_over_limit_is_pending(
            self, teller_user, default_settings, teller_status_online, active_event):
        default_settings.teller_bet_limit = 5000
        default_settings.discard_trailing_3_6 = False
        default_settings.save()
        _open_fight()
        client = Client()
        client.force_login(teller_user)
        response = client.post(
            '/user',
            {
                'wager_value': '10000',
                'wager_id': 'MERON',
                'client_request_id': '11111111-1111-4111-8111-111111111111',
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        assert response.status_code == 200
        data = response.json()
        assert data['ok'] is True
        assert data['pending'] is True
        assert data['requires_approval'] is True
        assert data['print_required'] is False
        wager = Wagers.objects.get(transactionid=data['transaction_id'])
        assert wager.registered is False
        assert wager.cancelled is False
        assert wager.wager == 10000
        totals = Totals.objects.order_by('-id').first()
        assert totals.mtotal == 0

    def test_teller_bet_at_limit_registers_immediately(
            self, teller_user, default_settings, teller_status_online, active_event):
        default_settings.teller_bet_limit = 5000
        default_settings.discard_trailing_3_6 = False
        default_settings.save()
        _open_fight()
        client = Client()
        client.force_login(teller_user)
        response = client.post(
            '/user',
            {'wager_value': '5000', 'wager_id': 'WALA'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        assert response.status_code == 200
        data = response.json()
        assert data['ok'] is True
        assert data.get('pending') is False
        wager = Wagers.objects.get(transactionid=data['transaction_id'])
        assert wager.registered is True
        totals = Totals.objects.order_by('-id').first()
        assert totals.wtotal == 5000

    def test_admin_approve_registers_and_updates_pot(
            self, admin_user, teller_user, default_settings,
            teller_status_online, active_event):
        default_settings.teller_bet_limit = 1000
        default_settings.discard_trailing_3_6 = False
        default_settings.save()
        _open_fight()
        teller_client = Client()
        teller_client.force_login(teller_user)
        pending = teller_client.post(
            '/user',
            {'wager_value': '2500', 'wager_id': 'MERON'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        ).json()
        txn_id = pending['transaction_id']

        admin_client = Client()
        admin_client.force_login(admin_user)
        response = admin_client.post('/administrator/approve-wager/', {
            'transaction_id': txn_id,
        })
        assert response.status_code == 200
        assert response.json()['ok'] is True
        wager = Wagers.objects.get(transactionid=txn_id)
        assert wager.registered is True
        assert wager.cancelled is False
        totals = Totals.objects.order_by('-id').first()
        assert totals.mtotal == 2500

    def test_admin_reject_cancels_without_pot_change(
            self, admin_user, teller_user, default_settings,
            teller_status_online, active_event):
        default_settings.teller_bet_limit = 1000
        default_settings.discard_trailing_3_6 = False
        default_settings.save()
        _open_fight()
        teller_client = Client()
        teller_client.force_login(teller_user)
        pending = teller_client.post(
            '/user',
            {'wager_value': '2500', 'wager_id': 'WALA'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        ).json()
        txn_id = pending['transaction_id']

        admin_client = Client()
        admin_client.force_login(admin_user)
        response = admin_client.post('/administrator/reject-wager/', {
            'transaction_id': txn_id,
        })
        assert response.status_code == 200
        assert response.json()['ok'] is True
        wager = Wagers.objects.get(transactionid=txn_id)
        assert wager.registered is False
        assert wager.cancelled is True
        totals = Totals.objects.order_by('-id').first()
        assert totals.wtotal == 0

    def test_admin_tellers_page_lists_pending_bets(
            self, admin_user, teller_user, default_settings,
            teller_status_online, active_event):
        default_settings.teller_bet_limit = 1000
        default_settings.discard_trailing_3_6 = False
        default_settings.save()
        _open_fight()
        teller_client = Client()
        teller_client.force_login(teller_user)
        pending = teller_client.post(
            '/user',
            {'wager_value': '3000', 'wager_id': 'MERON'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        ).json()

        admin_client = Client()
        admin_client.force_login(admin_user)
        response = admin_client.get('/administrator/tellers/')
        assert response.status_code == 200
        approvals = response.context['pending_bet_approvals']
        assert len(approvals) == 1
        assert approvals[0]['transaction_id'] == pending['transaction_id']
        assert approvals[0]['amount'] == 3000
        assert b'awaiting approval' in response.content
        assert pending['transaction_id'].encode() in response.content

    def test_admin_bets_bypass_teller_limit(
            self, admin_user, default_settings, active_event):
        default_settings.teller_bet_limit = 1000
        default_settings.discard_trailing_3_6 = False
        default_settings.save()
        _open_fight()
        client = Client()
        client.force_login(admin_user)
        response = client.post(
            '/administrator',
            {'wager_value': '5000', 'wager_id': 'MERON'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        assert response.status_code == 200
        data = response.json()
        assert data['ok'] is True
        assert data.get('pending') is False
        wager = Wagers.objects.get(transactionid=data['transaction_id'])
        assert wager.registered is True

    def test_add_wager_does_not_treat_pending_as_registered(
            self, teller_user, default_settings, teller_status_online, active_event):
        """Idempotent retry via add_wager must not print/register a pending bet."""
        default_settings.teller_bet_limit = 1000
        default_settings.discard_trailing_3_6 = False
        default_settings.save()
        _open_fight()
        client_request_id = '22222222-2222-4222-8222-222222222222'
        teller_client = Client()
        teller_client.force_login(teller_user)
        pending = teller_client.post(
            '/user',
            {
                'wager_value': '2500',
                'wager_id': 'MERON',
                'client_request_id': client_request_id,
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        ).json()
        assert pending['pending'] is True

        # Limit disabled — next path would be add_wager, but same request id
        # must still surface as pending approval, not a registered success.
        default_settings.teller_bet_limit = 0
        default_settings.save()
        response = teller_client.post(
            '/user',
            {
                'wager_value': '2500',
                'wager_id': 'MERON',
                'client_request_id': client_request_id,
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        assert response.status_code == 200
        data = response.json()
        assert data['ok'] is True
        assert data['pending'] is True
        assert data['print_required'] is False
        wager = Wagers.objects.get(transactionid=pending['transaction_id'])
        assert wager.registered is False
        totals = Totals.objects.order_by('-id').first()
        assert totals.mtotal == 0

    def test_pending_retry_does_not_require_fresh_admin_reload(
            self, teller_user, default_settings, teller_status_online, active_event):
        default_settings.teller_bet_limit = 1000
        default_settings.discard_trailing_3_6 = False
        default_settings.save()
        _open_fight()
        client_request_id = '33333333-3333-4333-8333-333333333333'
        teller_client = Client()
        teller_client.force_login(teller_user)
        first = teller_client.post(
            '/user',
            {
                'wager_value': '2500',
                'wager_id': 'WALA',
                'client_request_id': client_request_id,
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        ).json()
        second = teller_client.post(
            '/user',
            {
                'wager_value': '2500',
                'wager_id': 'WALA',
                'client_request_id': client_request_id,
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        ).json()
        assert first['pending'] is True
        assert second['pending'] is True
        assert second['duplicate'] is True
        assert first['transaction_id'] == second['transaction_id']
        assert Wagers.objects.filter(
            client_request_id=client_request_id, cancelled=False,
        ).count() == 1


# ---------------------------------------------------------------------------
# Live payout hold toggle
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestPayoutHoldToggle:

    def test_admin_can_hold_and_resume_payouts(self, admin_user, active_event, settings):
        settings.CHANNEL_LAYERS = {
            'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'},
        }
        client = Client()
        client.force_login(admin_user)

        response = client.post('/administrator/payouts-hold/', {
            'payouts_held': 'true',
        })
        assert response.status_code == 200
        data = response.json()
        assert data['ok'] is True
        assert data['payouts_held'] is True
        active_event.refresh_from_db()
        assert active_event.payouts_held is True

        response = client.post('/administrator/payouts-hold/', {
            'payouts_held': 'false',
        })
        assert response.status_code == 200
        data = response.json()
        assert data['ok'] is True
        assert data['payouts_held'] is False
        active_event.refresh_from_db()
        assert active_event.payouts_held is False

    def test_hold_without_active_event_returns_409(self, admin_user):
        client = Client()
        client.force_login(admin_user)
        response = client.post('/administrator/payouts-hold/', {
            'payouts_held': 'true',
        })
        assert response.status_code == 409
        assert response.json()['error'] == 'no_active_event'

    def test_teller_cannot_toggle_payout_hold(self, teller_user, active_event):
        client = Client()
        client.force_login(teller_user)
        response = client.post('/administrator/payouts-hold/', {
            'payouts_held': 'true',
        })
        assert response.status_code == 403
        active_event.refresh_from_db()
        assert active_event.payouts_held is False

    def test_get_method_not_allowed(self, admin_user, active_event):
        client = Client()
        client.force_login(admin_user)
        response = client.get('/administrator/payouts-hold/')
        assert response.status_code == 405

    def test_admin_page_includes_payouts_held_context(
            self, admin_user, active_event, default_settings):
        services.set_payouts_held(True)
        client = Client()
        client.force_login(admin_user)
        response = client.get('/administrator')
        assert response.status_code == 200
        assert response.context['payouts_held'] is True
        assert b'PAYOUTS_HELD = true' in response.content
        assert b'payout_hold_button' in response.content

    def test_teller_page_includes_payouts_held_context(
            self, teller_user, active_event, default_settings):
        TellerStatus.objects.update_or_create(
            user=teller_user, defaults={'is_online': True},
        )
        services.set_payouts_held(True)
        client = Client()
        client.force_login(teller_user)
        response = client.get('/user')
        assert response.status_code == 200
        assert response.context['payouts_held'] is True
        assert b'PAYOUTS_HELD = true' in response.content
        assert b'payout-hold-banner' in response.content

    def test_notify_event_change_includes_payouts_held(
            self, active_event, settings):
        from unittest.mock import patch, MagicMock

        settings.CHANNEL_LAYERS = {
            'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'},
        }
        services.set_payouts_held(True)
        captured = []

        def _capture_group_send(group, message):
            captured.append((group, message))

        fake_layer = MagicMock()
        with patch('SmartWagers.views.get_channel_layer', return_value=fake_layer), \
             patch('SmartWagers.views.async_to_sync', side_effect=lambda fn: fn):
            fake_layer.group_send = _capture_group_send
            from SmartWagers.views import notify_event_change
            notify_event_change()

        assert captured
        assert all(msg.get('fight_status') == 'event_changed' for _, msg in captured)
        assert all(msg.get('payouts_held') is True for _, msg in captured)
        assert {group for group, _ in captured} >= {'user', 'administrator', 'index'}


@pytest.mark.django_db
def test_end_event_response_warns_when_email_has_no_recipients(
        admin_user, active_event, settings):
    settings.EMAIL_HOST_USER = ''
    client = Client()
    client.force_login(admin_user)
    services.register_admin_cash_count(100000, admin_user)
    response = client.post('/administrator/end-event/')
    assert response.status_code == 200
    report_email = response.json()['report_email']
    assert report_email['status'] == 'no_recipients'
    assert 'email address' in report_email['warning']
