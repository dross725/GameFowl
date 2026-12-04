"""
Tests for event lifecycle and teller fund service functions.

Covers: start_event, end_event, get_active_event, get_event_scope,
_get_teller_outstanding_balance, _reset_teller_balances,
_issue_initial_teller_funds.
"""

import pytest
from datetime import timedelta
from django.utils.timezone import now
from SmartWagers.models import (
    AdminBankTransaction, Event, Fight_Status, TellerStatus, TellerTransaction,
    Wagers,
)
from SmartWagers import services
from SmartWagers.tests.conftest import closeout_and_end_event


# ---------------------------------------------------------------------------
# start_event
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestStartEvent:

    def test_creates_active_event(self, default_settings):
        event = services.start_event('Night Derby 1')
        assert event.is_active is True
        assert event.name == 'Night Derby 1'

    def test_only_one_active_event_after_start(self, default_settings):
        services.start_event('Event A')
        services.start_event('Event B')
        assert Event.objects.filter(is_active=True).count() == 1

    def test_previous_event_deactivated_on_new_start(self, default_settings):
        e1 = services.start_event('Event A')
        services.start_event('Event B')
        e1.refresh_from_db()
        assert e1.is_active is False

    def test_previous_event_gets_ended_at_on_new_start(self, default_settings):
        e1 = services.start_event('Event A')
        services.start_event('Event B')
        e1.refresh_from_db()
        assert e1.ended_at is not None

    def test_fight_status_reset_to_0_on_start(self, default_settings):
        services.start_event('Night Derby')
        _, _, _, fn = services.get_fight_status()
        assert fn == 0

    def test_initial_fund_issued_for_online_tellers(
            self, default_settings, teller_user, teller_status_online):
        before = TellerTransaction.objects.filter(
            user=teller_user, transaction_type=TellerTransaction.COLLECT
        ).count()
        services.start_event('Event A')
        after = TellerTransaction.objects.filter(
            user=teller_user, transaction_type=TellerTransaction.COLLECT
        ).count()
        assert after == before + 1

    def test_no_initial_fund_for_offline_tellers(
            self, default_settings, teller_user, teller_status_offline):
        services.start_event('Event A')
        assert not TellerTransaction.objects.filter(
            user=teller_user, transaction_type=TellerTransaction.COLLECT
        ).exists()

    def test_admin_opening_fund_is_snapshotted_without_per_admin_transaction(
            self, default_settings, admin_user):
        event = services.start_event('Event A')
        assert event.admin_opening_fund == default_settings.admin_initial_fund
        assert event.teller_opening_fund == default_settings.teller_initial_fund
        assert not TellerTransaction.objects.filter(user=admin_user).exists()


@pytest.mark.django_db
class TestEventSetupCorrection:

    def test_reconciles_funds_and_online_tellers(
            self, default_settings, teller_user, teller_user2):
        TellerStatus.objects.create(user=teller_user, is_online=True)
        TellerStatus.objects.create(user=teller_user2, is_online=True)
        event = services.start_event('Event A')

        services.update_event_setup(
            event, 75000, 12500, [teller_user.pk], name='Night Derby',
        )

        event.refresh_from_db()
        assert event.name == 'Night Derby'
        assert event.admin_opening_fund == 75000
        assert event.teller_opening_fund == 12500
        assert TellerStatus.objects.get(user=teller_user).is_online is True
        assert TellerStatus.objects.get(user=teller_user2).is_online is False
        assert TellerTransaction.objects.filter(
            user=teller_user, amount=12500, cancelled=False,
            transaction_type=TellerTransaction.COLLECT,
            affects_admin_fund=False,
        ).count() == 1
        assert TellerTransaction.objects.filter(
            user=teller_user2, cancelled=True,
            transaction_type=TellerTransaction.COLLECT,
            affects_admin_fund=False,
        ).count() == 1

    def test_rejects_correction_after_match_one_starts(
            self, default_settings, teller_user, teller_status_online):
        event = services.start_event('Event A')
        Fight_Status.objects.update(fightnum=1, overall_status='OPEN')

        with pytest.raises(services.EventSetupLockedError):
            services.update_event_setup(event, 75000, 12500, [teller_user.pk])

        event.refresh_from_db()
        assert event.name == 'Event A'
        assert event.admin_opening_fund == default_settings.admin_initial_fund
        assert event.teller_opening_fund == default_settings.teller_initial_fund


# ---------------------------------------------------------------------------
# end_event
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestEndEvent:

    def test_end_event_marks_inactive(self, active_event, admin_user):
        services.register_admin_cash_count(100000, admin_user)
        services.end_event(admin_user)
        active_event.refresh_from_db()
        assert active_event.is_active is False

    def test_end_event_sets_ended_at(self, active_event, admin_user):
        services.register_admin_cash_count(100000, admin_user)
        services.end_event(admin_user)
        active_event.refresh_from_db()
        assert active_event.ended_at is not None

    def test_end_event_returns_event_object(self, active_event, admin_user):
        services.register_admin_cash_count(100000, admin_user)
        result = services.end_event(admin_user)
        assert result is not None
        assert result.pk == active_event.pk

    def test_end_event_returns_none_when_no_active_event(self, admin_user):
        result = services.end_event(admin_user)
        assert result is None

    def test_end_event_requires_admin_cash_count(self, active_event, admin_user):
        with pytest.raises(services.AdminCashNotCountedError):
            services.end_event(admin_user)
        active_event.refresh_from_db()
        assert active_event.is_active is True

    def test_end_event_preserves_prior_admin_cash_snapshot(
            self, active_event, admin_user):
        services.register_admin_cash_count(99950.25, admin_user)
        result = services.end_event(admin_user)

        result.refresh_from_db()
        assert result.expected_admin_cash_on_hand == 100000
        assert result.actual_admin_cash_counted == 99950.25
        assert result.admin_cash_variance == -49.75
        assert result.admin_cash_counted_by == admin_user
        assert result.admin_cash_counted_at is not None


@pytest.mark.django_db
class TestRegisterAdminCashCount:

    def test_snapshots_admin_cash_and_variance(self, active_event, admin_user):
        result = services.register_admin_cash_count(99950.25, admin_user)
        result.refresh_from_db()
        assert result.expected_admin_cash_on_hand == 100000
        assert result.actual_admin_cash_counted == 99950.25
        assert result.admin_cash_variance == -49.75
        assert result.admin_cash_counted_by == admin_user
        assert result.admin_cash_counted_at is not None

    def test_rejects_negative_cash(self, active_event, admin_user):
        with pytest.raises(ValueError):
            services.register_admin_cash_count(-1, admin_user)
        active_event.refresh_from_db()
        assert active_event.actual_admin_cash_counted is None

    def test_blocked_until_participating_tellers_close(
            self, active_event, admin_user, teller_user, teller_status_online,
    ):
        with pytest.raises(services.TellerStationsNotClosedError):
            services.register_admin_cash_count(100000, admin_user)


# ---------------------------------------------------------------------------
# get_active_event
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestGetActiveEvent:

    def test_returns_active_event(self, active_event):
        result = services.get_active_event()
        assert result is not None
        assert result.pk == active_event.pk

    def test_returns_none_when_no_active_event(self):
        assert services.get_active_event() is None

    def test_returns_active_event_when_newer_event_is_inactive(self):
        active = Event.objects.create(name='Active', is_active=True)
        Event.objects.create(name='Newer Inactive', is_active=False)
        result = services.get_active_event()
        assert result.pk == active.pk


# ---------------------------------------------------------------------------
# get_event_scope
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestGetEventScope:

    def test_returns_active_event_with_apply_end_bound_true(self, active_event):
        event, apply_end = services.get_event_scope()
        assert event.pk == active_event.pk
        assert apply_end is True

    def test_returns_last_event_with_apply_end_bound_false_when_no_active(self):
        past = Event.objects.create(name='Past', is_active=False)
        event, apply_end = services.get_event_scope()
        assert event.pk == past.pk
        assert apply_end is False

    def test_returns_none_event_when_no_events_exist(self):
        event, apply_end = services.get_event_scope()
        assert event is None


# ---------------------------------------------------------------------------
# _get_teller_outstanding_balance
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestGetTellerOutstandingBalance:

    def test_balance_is_bets_minus_remits_plus_collects_minus_payouts(
            self, teller_user, active_event):
        """balance = bets(500) - remit(200) + collect(100) - payout(50) = 350"""
        Wagers.objects.create(
            fightnum=1, side='MERON', wager=500,
            cashier=teller_user.username, registered=True,
        )
        TellerTransaction.objects.create(
            user=teller_user, transaction_type=TellerTransaction.REMIT, amount=200,
            received=True,
        )
        TellerTransaction.objects.create(
            user=teller_user, transaction_type=TellerTransaction.COLLECT, amount=100,
        )
        TellerTransaction.objects.create(
            user=teller_user, transaction_type=TellerTransaction.PAYOUT, amount=50,
        )
        balance = services._get_teller_outstanding_balance(teller_user, event=active_event)
        assert balance == pytest.approx(350.0)

    def test_zero_balance_when_no_activity(self, teller_user, active_event):
        balance = services._get_teller_outstanding_balance(teller_user, event=active_event)
        assert balance == 0.0

    def test_scoped_to_event_window(self, teller_user):
        """Wagers outside the event window must be excluded."""
        old_event = Event.objects.create(name='Old', is_active=False)
        old_event.ended_at = now()
        old_event.save()

        new_event = Event.objects.create(name='New', is_active=True)

        # Old wager before the new event
        Wagers.objects.create(
            fightnum=1, side='MERON', wager=999,
            cashier=teller_user.username, registered=True,
            created_at=old_event.started_at,
        )
        balance = services._get_teller_outstanding_balance(teller_user, event=new_event)
        assert balance == 0.0

    def test_multiple_bets_sum_correctly(self, teller_user, active_event):
        for _ in range(5):
            Wagers.objects.create(
                fightnum=1, side='MERON', wager=100,
                cashier=teller_user.username, registered=True,
            )
        balance = services._get_teller_outstanding_balance(teller_user, event=active_event)
        assert balance == pytest.approx(500.0)


# ---------------------------------------------------------------------------
# _issue_initial_teller_funds
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestIssueInitialTellerFunds:

    def test_issues_collect_transaction_for_online_teller(
            self, default_settings, teller_user, teller_status_online, active_event):
        services._issue_initial_teller_funds()
        txns = TellerTransaction.objects.filter(
            user=teller_user, transaction_type=TellerTransaction.COLLECT
        )
        assert txns.count() == 1
        assert txns.first().amount == default_settings.teller_initial_fund
        assert txns.first().affects_admin_fund is False
        assert txns.first().is_opening_fund is True

    def test_skips_offline_teller(
            self, default_settings, teller_user, teller_status_offline, active_event):
        services._issue_initial_teller_funds()
        assert not TellerTransaction.objects.filter(
            user=teller_user, transaction_type=TellerTransaction.COLLECT
        ).exists()

    def test_skips_when_initial_fund_is_zero(
            self, teller_user, teller_status_online, active_event):
        active_event.teller_opening_fund = 0.0
        active_event.save(update_fields=['teller_opening_fund'])
        services._issue_initial_teller_funds()
        assert not TellerTransaction.objects.filter(user=teller_user).exists()

    def test_does_not_issue_individual_fund_for_admin(
            self, default_settings, admin_user, active_event):
        services._issue_initial_teller_funds()
        assert not TellerTransaction.objects.filter(user=admin_user).exists()

    def test_dual_role_admin_does_not_receive_teller_opening_fund(
            self, default_settings, admin_user, teller_group, active_event):
        admin_user.groups.add(teller_group)
        TellerStatus.objects.create(user=admin_user, is_online=True)

        services._issue_initial_teller_funds()

        assert not TellerTransaction.objects.filter(user=admin_user).exists()


@pytest.mark.django_db
class TestIssueTellerOpeningFundIfNeeded:

    def test_issues_fund_for_new_teller_during_active_event(
            self, default_settings, teller_group):
        from django.contrib.auth.models import User

        event = services.start_event('Event A')
        new_teller = User.objects.create_user(username='newteller')
        new_teller.groups.add(teller_group)

        issued = services.issue_teller_opening_fund_if_needed(new_teller, event=event)

        assert issued is True
        assert TellerTransaction.objects.filter(
            user=new_teller,
            transaction_type=TellerTransaction.COLLECT,
            amount=default_settings.teller_initial_fund,
            affects_admin_fund=False,
        ).count() == 1
        balance = services._get_teller_outstanding_balance(new_teller, event=event)
        assert balance == pytest.approx(default_settings.teller_initial_fund)

    def test_skips_when_no_active_event(self, default_settings, teller_user):
        assert services.issue_teller_opening_fund_if_needed(teller_user) is False
        assert not TellerTransaction.objects.filter(user=teller_user).exists()

    def test_skips_offline_teller(
            self, default_settings, teller_user, teller_status_offline, active_event):
        assert services.issue_teller_opening_fund_if_needed(
            teller_user, event=active_event,
        ) is False
        assert not TellerTransaction.objects.filter(user=teller_user).exists()

    def test_is_idempotent(
            self, default_settings, teller_user, teller_status_online, active_event):
        assert services.issue_teller_opening_fund_if_needed(
            teller_user, event=active_event,
        ) is True
        assert services.issue_teller_opening_fund_if_needed(
            teller_user, event=active_event,
        ) is False
        assert TellerTransaction.objects.filter(
            user=teller_user, transaction_type=TellerTransaction.COLLECT,
        ).count() == 1

    def test_marker_prevents_equal_settlement_from_counting_as_opening_fund(
            self, teller_user, teller_status_online, active_event):
        TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.COLLECT,
            amount=active_event.teller_opening_fund,
            affects_admin_fund=False,
            is_opening_fund=True,
        )
        TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.COLLECT,
            amount=active_event.teller_opening_fund,
            affects_admin_fund=False,
            is_opening_fund=False,
        )

        assert services.get_teller_opening_fund_total(
            teller_user, active_event,
        ) == pytest.approx(active_event.teller_opening_fund)


@pytest.mark.django_db
class TestTellerActivityScope:

    def test_recycled_username_does_not_inherit_prior_event_wagers(
            self, default_settings, teller_group, admin_user):
        from django.contrib.auth.models import User

        services.start_event('Event A')
        Wagers.objects.create(
            fightnum=1, side='MERON', wager=8000,
            cashier='cashier1', registered=True,
        )
        closeout_and_end_event(admin_user)

        new_teller = User.objects.create_user(username='cashier1')
        new_teller.groups.add(teller_group)
        TellerStatus.objects.create(user=new_teller, is_online=True)

        event_b = services.start_event('Event B')
        balance = services._get_teller_outstanding_balance(new_teller, event=event_b)
        breakdown = services.compute_teller_balance_breakdown(new_teller, event=event_b)

        assert breakdown['grand_total'] == 0.0
        assert balance == pytest.approx(default_settings.teller_initial_fund)

    def test_recycled_username_excluded_between_events(
            self, default_settings, teller_group, admin_user):
        from django.contrib.auth.models import User
        from SmartWagers import views

        event_a = services.start_event('Event A')
        Wagers.objects.create(
            fightnum=1, side='MERON', wager=5000,
            cashier='cashier2', registered=True,
        )
        closeout_and_end_event(admin_user)

        new_teller = User.objects.create_user(username='cashier2')
        new_teller.groups.add(teller_group)

        _, grand_total = views._compute_teller_balance(
            new_teller, event=event_a, apply_end_bound=False,
        )
        assert grand_total == 0.0


# ---------------------------------------------------------------------------
# shared admin fund
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestSharedAdminFund:

    def test_opening_fund_is_shared_once_across_admins(
            self, active_event, admin_user, admin_group):
        from django.contrib.auth.models import User
        second_admin = User.objects.create_user(username='admin2')
        second_admin.groups.add(admin_group)

        summary = services.get_admin_fund_summary(event=active_event)

        assert summary['balance'] == active_event.admin_opening_fund
        assert summary['bank_borrowed'] == active_event.admin_opening_fund

    def test_bank_borrow_and_remit_change_shared_balance(
            self, active_event, admin_user):
        AdminBankTransaction.objects.create(
            event=active_event,
            admin=admin_user,
            transaction_type=AdminBankTransaction.BORROW,
            amount=25000,
        )
        AdminBankTransaction.objects.create(
            event=active_event,
            admin=admin_user,
            transaction_type=AdminBankTransaction.REMIT,
            amount=5000,
        )

        summary = services.get_admin_fund_summary(event=active_event)

        assert summary['bank_borrowed'] == 125000
        assert summary['additional_bank_borrowed'] == 25000
        assert summary['bank_remitted'] == 5000
        assert summary['net_bank_funding'] == 120000
        assert summary['balance'] == 120000

    def test_teller_remit_counts_only_after_received(
            self, active_event, admin_user, teller_user):
        txn = TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.REMIT,
            amount=7000,
            received=False,
        )
        assert services.get_admin_fund_summary(
            event=active_event,
        )['balance'] == 100000

        txn.received = True
        txn.save(update_fields=['received'])
        assert services.get_admin_fund_summary(
            event=active_event,
        )['balance'] == 107000

    def test_teller_borrow_reduces_fund_but_opening_float_does_not(
            self, active_event, admin_user, teller_user):
        TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.COLLECT,
            amount=10000,
            affects_admin_fund=False,
        )
        TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.COLLECT,
            amount=3000,
            affects_admin_fund=True,
        )

        summary = services.get_admin_fund_summary(event=active_event)
        assert summary['teller_borrows'] == 3000
        assert summary['balance'] == 97000

    def test_admin_wagers_and_payouts_are_pooled(
            self, active_event, admin_user):
        Wagers.objects.create(
            fightnum=1,
            side='MERON',
            wager=8000,
            cashier=admin_user.username,
            registered=True,
        )
        TellerTransaction.objects.create(
            user=admin_user,
            transaction_type=TellerTransaction.PAYOUT,
            amount=2500,
        )

        summary = services.get_admin_fund_summary(event=active_event)
        assert summary['admin_wagers'] == 8000
        assert summary['admin_payouts'] == 2500
        assert summary['balance'] == 105500

    def test_legacy_admin_payout_does_not_change_shared_fund(
            self, active_event, admin_user):
        TellerTransaction.objects.create(
            user=admin_user,
            transaction_type=TellerTransaction.PAYOUT,
            amount=2500,
            affects_admin_fund=False,
        )
        summary = services.get_admin_fund_summary(event=active_event)
        assert summary['admin_payouts'] == 0
        assert summary['balance'] == 100000

    def test_admin_payout_limit_uses_shared_fund(
            self, active_event, admin_user):
        assert services._payout_exceeds_cash_on_hand(
            admin_user.username, 100000, 'TEST001',
        ) is None
        rejected = services._payout_exceeds_cash_on_hand(
            admin_user.username, 100001, 'TEST002',
        )
        assert rejected['error'] == 'exceeds_cash_on_hand'
        assert rejected['balance'] == 100000


# ---------------------------------------------------------------------------
# _reset_teller_balances
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestResetTellerBalances:

    def test_positive_balance_creates_remit(
            self, default_settings, active_event, teller_user, teller_group):
        """Teller owes house (balance > 0) → auto-REMIT to zero."""
        Wagers.objects.create(
            fightnum=1, side='MERON', wager=1000,
            cashier=teller_user.username, registered=True,
        )
        services._reset_teller_balances()
        settlement = TellerTransaction.objects.get(
            user=teller_user, transaction_type=TellerTransaction.REMIT
        )
        assert settlement.affects_admin_fund is False

    def test_zero_balance_no_transaction_created(
            self, default_settings, active_event, teller_user):
        services._reset_teller_balances()
        assert TellerTransaction.objects.filter(user=teller_user).count() == 0

    def test_negative_balance_settlement_does_not_debit_admin_fund(
            self, default_settings, active_event, teller_user):
        TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.PAYOUT,
            amount=500,
        )

        services._reset_teller_balances()

        settlement = TellerTransaction.objects.filter(
            user=teller_user,
            transaction_type=TellerTransaction.COLLECT,
        ).latest('id')
        assert settlement.amount == 500
        assert settlement.affects_admin_fund is False

    def test_settles_last_ended_event_when_no_active_event(
            self, default_settings, teller_user):
        """End → Start workflow must settle the ended event, not lifetime history."""
        event = Event.objects.create(name='Ended Event', is_active=False)
        Wagers.objects.create(
            fightnum=1, side='MERON', wager=2500,
            cashier=teller_user.username, registered=True,
        )
        TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.COLLECT,
            amount=default_settings.teller_initial_fund,
            affects_admin_fund=False,
        )
        event.ended_at = now()
        event.save(update_fields=['ended_at'])

        services._reset_teller_balances()

        settlement = TellerTransaction.objects.get(
            user=teller_user, transaction_type=TellerTransaction.REMIT,
        )
        expected_balance = (
            2500 - 0 + default_settings.teller_initial_fund - 0
        )
        assert settlement.amount == pytest.approx(expected_balance)
        assert settlement.affects_admin_fund is False

    def test_end_then_start_settlement_included_in_ended_event_balance(
            self, default_settings, teller_user, teller_status_online, admin_user):
        """Rollover txns after ended_at must zero the closed event's report balance."""
        event = services.start_event('Event A')
        Wagers.objects.create(
            fightnum=1, side='MERON', wager=2500,
            cashier=teller_user.username, registered=True,
        )
        ended = closeout_and_end_event(admin_user)
        Event.objects.filter(pk=ended.pk).update(
            ended_at=now() - timedelta(hours=1),
        )
        ended.refresh_from_db()

        services.start_event('Event B')

        balance = services._get_teller_outstanding_balance(
            teller_user, event=ended, apply_end_bound=True,
        )
        assert balance == pytest.approx(0)


@pytest.mark.django_db
class TestOnlineTellerFreshBalanceOnEventStart:

    def test_online_teller_balance_resets_to_initial_fund(
            self, default_settings, teller_user, teller_status_online):
        services.start_event('Event A')
        Wagers.objects.create(
            fightnum=1, side='MERON', wager=5000,
            cashier=teller_user.username, registered=True,
        )
        event_b = services.start_event('Event B')
        balance = services._get_teller_outstanding_balance(
            teller_user, event=event_b,
        )
        assert balance == pytest.approx(default_settings.teller_initial_fund)

    def test_new_event_grand_total_resets_after_prior_activity(
            self, default_settings, teller_user, teller_status_online):
        """Bet totals and settlement rows must not carry into the next event."""
        from SmartWagers import views

        services.start_event('Event A')
        Wagers.objects.create(
            fightnum=1, side='MERON', wager=5000,
            cashier=teller_user.username, registered=True,
        )
        event_b = services.start_event('Event B')

        balance, grand_total = views._compute_teller_balance(
            teller_user, event=event_b,
        )
        breakdown = services.compute_teller_balance_breakdown(
            teller_user, event=event_b,
        )

        assert grand_total == pytest.approx(0.0)
        assert breakdown['grand_total'] == pytest.approx(0.0)
        assert breakdown['remit_total'] == pytest.approx(0.0)
        assert balance == pytest.approx(default_settings.teller_initial_fund)

    def test_new_teller_mid_prior_event_starts_clean(
            self, default_settings, teller_group, teller_status_online):
        """A teller created during a prior event must not inherit old bet totals."""
        from django.contrib.auth.models import User
        from SmartWagers import views

        services.start_event('Event A')
        new_teller = User.objects.create_user(username='freshcashier')
        new_teller.groups.add(teller_group)
        TellerStatus.objects.create(user=new_teller, is_online=True)

        event_b = services.start_event('Event B')
        services.issue_teller_opening_fund_if_needed(new_teller, event=event_b)

        balance, grand_total = views._compute_teller_balance(
            new_teller, event=event_b,
        )
        assert grand_total == pytest.approx(0.0)
        assert balance == pytest.approx(default_settings.teller_initial_fund)

    def test_online_teller_balance_after_end_then_start(
            self, default_settings, teller_user, teller_status_online, admin_user):
        services.start_event('Event A')
        Wagers.objects.create(
            fightnum=1, side='MERON', wager=5000,
            cashier=teller_user.username, registered=True,
        )
        closeout_and_end_event(admin_user)
        # Closeout marks the teller offline; bring them back online for the next event.
        TellerStatus.objects.filter(user=teller_user).update(is_online=True)
        event_c = services.start_event('Event C')
        balance = services._get_teller_outstanding_balance(
            teller_user, event=event_c,
        )
        assert balance == pytest.approx(default_settings.teller_initial_fund)

    def test_toggle_online_does_not_double_issue_opening_fund(
            self, default_settings, teller_user, teller_status_online):
        event = services.start_event('Event A')
        opening_count = TellerTransaction.objects.filter(
            user=teller_user,
            transaction_type=TellerTransaction.COLLECT,
            affects_admin_fund=False,
            created_at__gte=event.started_at,
        ).count()
        assert opening_count == 1

        status = TellerStatus.objects.get(user=teller_user)
        status.is_online = False
        status.save(update_fields=['is_online'])
        status.is_online = True
        status.save(update_fields=['is_online'])

        if not services.teller_has_opening_fund_for_event(teller_user, event):
            services._issue_initial_teller_funds()

        opening_count = TellerTransaction.objects.filter(
            user=teller_user,
            transaction_type=TellerTransaction.COLLECT,
            affects_admin_fund=False,
            created_at__gte=event.started_at,
        ).count()
        assert opening_count == 1
        balance = services._get_teller_outstanding_balance(
            teller_user, event=event,
        )
        assert balance == pytest.approx(default_settings.teller_initial_fund)


@pytest.mark.django_db
class TestEventCashReconciliation:

    def test_cash_reconciliation_matches_betting_surplus(
            self, active_event, admin_user, teller_user, default_settings):
        active_event.admin_opening_fund = 50000.0
        active_event.save(update_fields=['admin_opening_fund'])

        Wagers.objects.create(
            fightnum=1, side='MERON', wager=5000.0,
            cashier=teller_user.username, registered=True,
        )
        TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.COLLECT,
            amount=default_settings.teller_initial_fund,
            affects_admin_fund=False,
        )
        TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.PAYOUT,
            amount=2000.0,
        )
        TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.REMIT,
            amount=1500.0,
            received=True,
            affects_admin_fund=False,
        )

        active_event.is_active = False
        active_event.ended_at = now()
        active_event.save(update_fields=['is_active', 'ended_at'])

        teller_balance = services._get_teller_outstanding_balance(
            teller_user, event=active_event,
        )
        admin_summary = services.get_admin_fund_summary(event=active_event)
        recon = services.get_event_cash_reconciliation(
            active_event,
            teller_cash_on_hand=teller_balance,
            total_bets_collected=5000.0,
            total_opening_fund=default_settings.teller_initial_fund,
            admin_fund_summary=admin_summary,
            expected_commission=350.0,
        )

        assert recon['total_cash_on_hand'] == pytest.approx(
            teller_balance + admin_summary['balance'],
        )
        assert recon['bank_borrowed'] == pytest.approx(admin_summary['bank_borrowed'])
        assert recon['admin_opening_fund'] == pytest.approx(admin_summary['opening_fund'])
        assert recon['additional_bank_borrowed'] == pytest.approx(
            admin_summary['additional_bank_borrowed'],
        )
        assert recon['bank_remitted'] == pytest.approx(admin_summary['bank_remitted'])
        assert recon['net_earnings'] == pytest.approx(
            recon['total_cash_on_hand']
            - recon['opening_fund_total']
            - recon['admin_opening_fund']
            - recon['additional_bank_borrowed']
            + recon['bank_remitted']
            + recon['remits_not_in_admin'],
        )
        assert recon['net_earnings'] == pytest.approx(recon['betting_surplus'])
        assert recon['betting_surplus'] == pytest.approx(3000.0)
        assert recon['surplus_vs_commission'] == pytest.approx(3000.0 - 350.0)


@pytest.mark.django_db
class TestEventCommissionShares:

    def test_commission_shares_allocated_by_wager_share_per_fight(
            self, active_event, teller_user, teller_user2, default_settings):
        from SmartWagers.models import Fight_Results

        Fight_Results.objects.create(
            fightnum=1,
            side='MERON',
            mtotal=6000.0,
            wtotal=4000.0,
            mpayout=95.0,
            wpayout=142.5,
            totalpot=10000.0,
            odds='Llamado',
            event=active_event,
        )
        Wagers.objects.create(
            fightnum=1, side='MERON', wager=6000.0,
            cashier=teller_user.username, registered=True,
        )
        Wagers.objects.create(
            fightnum=1, side='WALA', wager=4000.0,
            cashier=teller_user2.username, registered=True,
        )

        active_event.is_active = False
        active_event.ended_at = now()
        active_event.save(update_fields=['is_active', 'ended_at'])

        plasada = services.get_comm_val()
        fight_commissions = [{
            'fightnum': 1,
            'side': 'MERON',
            'totalpot': 10000.0,
            'commission': 10000.0 * plasada,
        }]
        shares = services.get_event_commission_shares(
            active_event,
            fight_commissions=fight_commissions,
        )

        assert shares[teller_user.username] == pytest.approx(6000.0 / 10000.0 * 500.0)
        assert shares[teller_user2.username] == pytest.approx(4000.0 / 10000.0 * 500.0)
        assert sum(shares.values()) == pytest.approx(500.0)

    def test_cancelled_fights_excluded_from_commission_shares(
            self, active_event, teller_user, default_settings):
        from SmartWagers.models import Fight_Results

        Fight_Results.objects.create(
            fightnum=1,
            side='CANCELLED',
            totalpot=5000.0,
            odds='REFUND',
            event=active_event,
        )
        Wagers.objects.create(
            fightnum=1, side='MERON', wager=5000.0,
            cashier=teller_user.username, registered=True,
        )

        active_event.is_active = False
        active_event.ended_at = now()
        active_event.save(update_fields=['is_active', 'ended_at'])

        fight_commissions = [{
            'fightnum': 1,
            'side': 'CANCELLED',
            'totalpot': 5000.0,
            'commission': 0.0,
        }]
        shares = services.get_event_commission_shares(
            active_event,
            fight_commissions=fight_commissions,
        )

        assert shares == {}


@pytest.mark.django_db
class TestEventBettingSurplusShares:

    def test_betting_surplus_is_wagers_minus_payouts_per_cashier(
            self, active_event, teller_user, teller_user2, default_settings):
        Wagers.objects.create(
            fightnum=1, side='MERON', wager=6000.0,
            cashier=teller_user.username, registered=True,
        )
        Wagers.objects.create(
            fightnum=1, side='WALA', wager=4000.0,
            cashier=teller_user2.username, registered=True,
        )
        TellerTransaction.objects.create(
            user=teller_user,
            transaction_type=TellerTransaction.PAYOUT,
            amount=1000.0,
        )
        TellerTransaction.objects.create(
            user=teller_user2,
            transaction_type=TellerTransaction.PAYOUT,
            amount=5000.0,
        )

        active_event.is_active = False
        active_event.ended_at = now()
        active_event.save(update_fields=['is_active', 'ended_at'])

        shares = services.get_event_betting_surplus_shares(active_event)

        assert shares[teller_user.username] == pytest.approx(5000.0)
        assert shares[teller_user2.username] == pytest.approx(-1000.0)
        assert sum(shares.values()) == pytest.approx(4000.0)


# ---------------------------------------------------------------------------
# End-of-event commission email
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestEventCommissionEmail:

    def _close(self, admin_user):
        services.register_admin_cash_count(0, admin_user)

    def test_snapshots_recipients_and_sends_on_commit(
            self, active_event, admin_user, default_settings, monkeypatch, settings):
        from django.contrib.auth.models import User
        from django.core import mail
        from SmartWagers.models import EventReportEmail, Fight_Results

        settings.EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
        settings.EMAIL_HOST = 'smtp.example.com'
        settings.EMAIL_HOST_USER = 'sender@example.com'
        settings.DEFAULT_FROM_EMAIL = 'reports@example.com'
        settings.LOCATION = 'Tuba, Benguet'

        User.objects.create_superuser('boss', 'boss@example.com', 'pw')
        User.objects.create_superuser(
            'sender-admin',
            'sender@example.com',
            'pw',
        )
        User.objects.create_user('tellerbox', 'tellerbox@example.com', 'pw')
        inactive = User.objects.create_superuser('retired', 'retired@example.com', 'pw')
        inactive.is_active = False
        inactive.save()
        missing = User.objects.create_superuser('noemail', 'temp@example.com', 'pw')
        missing.email = ''
        missing.save()
        Fight_Results.objects.create(
            fightnum=1, side='MERON', mtotal=600, wtotal=400,
            mpayout=1, wpayout=1, totalpot=1000, odds='1', event=active_event,
        )
        Fight_Results.objects.create(
            fightnum=2, side='DRAW', mtotal=100, wtotal=100,
            mpayout=0, wpayout=0, totalpot=200, odds='0', event=active_event,
        )

        callbacks = []

        def capture(callback, using=None, robust=False):
            callbacks.append(callback)

        monkeypatch.setattr(
            'SmartWagers.event_reporting.db_transaction.on_commit',
            capture,
        )
        self._close(admin_user)
        event = services.end_event(admin_user)

        row = EventReportEmail.objects.get(event=event)
        assert row.status == EventReportEmail.STATUS_PENDING
        assert row.recipients == ['sender@example.com', 'boss@example.com']
        assert row.missing_superusers == ['noemail']
        assert row.payload['total_commission'] == pytest.approx(50.0)
        assert row.payload['fights'][1]['commission'] == 0
        assert mail.outbox == []
        assert len(callbacks) == 1

        callbacks[0]()
        assert len(mail.outbox) == 1
        message = mail.outbox[0]
        assert message.to == []
        assert message.bcc == ['sender@example.com', 'boss@example.com']
        assert message.subject == (
            'SmartWagers commission report — Tuba, Benguet — '
            + event.name
        )
        assert 'MERON' in message.body
        assert 'DRAW' in message.body
        assert 'Sent from: Tuba, Benguet' in message.body
        assert 'Plasada: 5.00%' in message.body
        assert '₱1,000.00' in message.body
        assert '₱50.00' in message.body
        assert message.alternatives[0][1] == 'text/html'
        assert 'Sent from: Tuba, Benguet' in message.alternatives[0][0]
        assert 'Plasada: 5.00%' in message.alternatives[0][0]
        assert '₱1,000.00' in message.alternatives[0][0]
        assert '₱50.00' in message.alternatives[0][0]
        row.refresh_from_db()
        assert row.status == EventReportEmail.STATUS_SENT

        callbacks[0]()
        assert len(mail.outbox) == 1
        assert EventReportEmail.objects.filter(event=event).count() == 1

    def test_smtp_failure_keeps_event_and_retries_once(
            self, active_event, admin_user, default_settings, monkeypatch, settings):
        from django.contrib.auth.models import User
        from django.core import mail
        from django.core.mail import EmailMultiAlternatives
        from django.core.management import call_command
        from SmartWagers.models import EventReportEmail

        settings.EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
        settings.EMAIL_HOST = 'smtp.example.com'
        settings.EMAIL_HOST_USER = 'sender@example.com'
        settings.DEFAULT_FROM_EMAIL = 'reports@example.com'
        User.objects.create_superuser('boss', 'boss@example.com', 'pw')

        state = {'fail': True}
        real_send = EmailMultiAlternatives.send

        def maybe_send(message, fail_silently=False):
            if state['fail']:
                raise RuntimeError('smtp down')
            return real_send(message, fail_silently=fail_silently)

        monkeypatch.setattr(EmailMultiAlternatives, 'send', maybe_send)
        monkeypatch.setattr(
            'SmartWagers.event_reporting.db_transaction.on_commit',
            lambda callback, using=None, robust=False: callback(),
        )
        self._close(admin_user)
        event = services.end_event(admin_user)
        event.refresh_from_db()
        assert event.is_active is False
        row = EventReportEmail.objects.get(event=event)
        assert row.status == EventReportEmail.STATUS_FAILED
        assert 'smtp down' in row.last_error
        assert mail.outbox == []

        state['fail'] = False
        call_command('send_pending_event_reports')
        row.refresh_from_db()
        assert row.status == EventReportEmail.STATUS_SENT
        assert len(mail.outbox) == 1
        call_command('send_pending_event_reports')
        assert len(mail.outbox) == 1

        from io import StringIO
        listed = StringIO()
        call_command('list_events', stdout=listed)
        assert str(event.pk) in listed.getvalue()
        assert event.name in listed.getvalue()

        call_command('resend_event_report', event.pk)
        assert len(mail.outbox) == 2
        row.refresh_from_db()
        assert row.status == EventReportEmail.STATUS_SENT

    def test_no_recipients_does_not_send(
            self, active_event, admin_user, default_settings, settings):
        from SmartWagers.event_reporting import event_report_email_warning
        from SmartWagers.models import EventReportEmail

        settings.EMAIL_HOST = 'smtp.example.com'
        settings.EMAIL_HOST_USER = ''
        self._close(admin_user)
        event = services.end_event(admin_user)
        row = EventReportEmail.objects.get(event=event)
        assert row.status == EventReportEmail.STATUS_NO_RECIPIENTS
        assert row.recipients == []
        assert 'email address' in event_report_email_warning(event)

    def test_rollback_removes_queued_email(
            self, active_event, admin_user, default_settings):
        from django.contrib.auth.models import User
        from django.db import transaction
        from SmartWagers.models import EventReportEmail

        User.objects.create_superuser('boss', 'boss@example.com', 'pw')
        self._close(admin_user)
        with pytest.raises(RuntimeError):
            with transaction.atomic():
                services.end_event(admin_user)
                raise RuntimeError('boom')
        active_event.refresh_from_db()
        assert active_event.is_active is True
        assert EventReportEmail.objects.filter(event=active_event).count() == 0
