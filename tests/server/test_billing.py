"""Seat billing: subscription funding order, Stripe webhooks, overage reporting and routes."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from omnigent.errors import OmnigentError
from omnigent.server.billing import BillingConfig, BillingError, BillingPolicy
from omnigent.server.billing_store import BillingStore
from omnigent.server.billing_stripe import CheckoutState, SubscriptionState, subscription_state
from omnigent.server.funded_trial import FundedTrialConfig, FundedTrialPolicy, denial_error_code
from omnigent.server.funded_trial_store import MICROS_PER_USD, FundedTrialDenied, FundedTrialStore
from omnigent.server.routes.billing import create_billing_router

_NOW = 1_800_000_000
_PERIOD_END = _NOW + 30 * 86_400
_CONFIG = BillingConfig.from_mapping(
    {
        "plans": {
            "pro": {"price_seat": "price_seat_test", "included_credit_usd": 20},
            "team": {
                "price_seat": "price_team_test",
                "included_credit_usd": 20,
                "max_concurrent_roots": 3,
                "min_seats": 3,
            },
        },
        "price_usage": "price_usage_test",
        "portal_configuration": "bpc_test",
        "markup_percent": 20,
        "default_overage_cap_usd": 50,
        "base_url": "https://app.wakevane.test",
    }
)
_TRIAL_CONFIG = FundedTrialConfig.from_mapping(
    {
        "models": {
            "claude-test": {"input": 3, "output": 15, "cache_read": 0.3, "cache_write": 3.75}
        },
        "compute_usd_per_hour": {"cloud-test": 0.5},
    }
)
_ENVIRON = {
    "OMNIGENT_BILLING_STRIPE_WEBHOOK_SECRET": "whsec_test",
    "OMNIGENT_FUNDED_TRIAL_SIGNING_KEY": "s" * 40,
}


class _Clock:
    def __init__(self) -> None:
        self.now = _NOW

    def __call__(self) -> float:
        return self.now


class _FakeStripe:
    """Records what the policy asks of Stripe and replays canned objects."""

    def __init__(self) -> None:
        self.checkouts: list[dict[str, Any]] = []
        self.portals: list[dict[str, Any]] = []
        self.meter_events: list[dict[str, Any]] = []
        self.subscriptions: dict[str, SubscriptionState] = {}
        self.valid_signature = "sig-ok"
        self.checkout_states: dict[str, CheckoutState] = {}

    def create_checkout_session(self, **params: Any) -> CheckoutState:
        self.checkouts.append(params)
        identifier = "cs_" + params["request_key"]
        self.checkout_states.setdefault(
            identifier,
            CheckoutState(identifier, "https://checkout.stripe.test/" + identifier, "open"),
        )
        return self.checkout_states[identifier]

    def retrieve_checkout(self, session_id: str) -> CheckoutState:
        return self.checkout_states[session_id]

    def expire_checkout(self, session_id: str) -> CheckoutState:
        self.checkout_states[session_id] = CheckoutState(session_id, None, "expired")
        return self.checkout_states[session_id]

    def create_portal_session(self, **params: Any) -> str:
        self.portals.append(params)
        return "https://portal.stripe.test/bps_1"

    def construct_event(self, payload: bytes, signature: str, secret: str) -> Mapping[str, Any]:
        if signature != self.valid_signature or secret != "whsec_test":
            raise ValueError("bad signature")
        return json.loads(payload)

    def retrieve_subscription(self, subscription_id: str) -> SubscriptionState:
        return self.subscriptions[subscription_id]

    def preview_seats(self, subscription_id: str, **params: Any) -> Mapping[str, Any]:
        state = self.subscriptions[subscription_id]
        return {
            "item_id": "si_seat",
            "current_seats": state.seats,
            "amount_due": max(0, params["seats"] - state.seats) * 2500,
            "currency": "usd",
            "unit_amount": 2500,
        }

    def update_seats(self, subscription_id: str, **params: Any) -> Mapping[str, Any]:
        from dataclasses import replace

        self.subscriptions[subscription_id] = replace(
            self.subscriptions[subscription_id], seats=params["seats"]
        )
        return {
            "state": self.subscriptions[subscription_id],
            "pending": False,
            "invoice_url": None,
        }

    def create_meter_event(self, **params: Any) -> str:
        self.meter_events.append(params)
        return "me_" + str(params["identifier"])


class _HeaderAuth:
    def get_user_id(self, request: Request) -> str | None:
        return request.headers.get("x-test-user")


class _Accounts:
    def is_admin(self, user_id: str) -> bool:
        return user_id == "operator"


def _subscription(
    status: str = "active", *, seats: int = 1, period_end: int = _PERIOD_END
) -> SubscriptionState:
    return SubscriptionState(
        id="sub_1",
        customer_id="cus_1",
        status=status,
        seats=seats,
        period_start=_NOW,
        period_end=period_end,
        metadata={"wakevane_user_id": "owner", "wakevane_plan": "pro"},
    )


def _event(event_type: str, obj: dict[str, Any], event_id: str = "evt_1") -> bytes:
    return json.dumps({"id": event_id, "type": event_type, "data": {"object": obj}}).encode()


@pytest.fixture
def billing(db_uri: str) -> dict[str, Any]:
    clock = _Clock()
    ledger = FundedTrialStore(db_uri, clock=clock)
    stripe = _FakeStripe()
    stripe.subscriptions["sub_1"] = _subscription()
    policy = BillingPolicy(
        enabled=True,
        store=BillingStore(db_uri, clock=clock),
        ledger=ledger,
        config=_CONFIG,
        gateway=stripe,
        environ=_ENVIRON,
        clock=clock,
    )
    trial = FundedTrialPolicy(
        enabled=True,
        store=ledger,
        config=_TRIAL_CONFIG,
        environ=_ENVIRON,
        clock=clock,
        billing=policy,
    )
    return {"policy": policy, "trial": trial, "ledger": ledger, "stripe": stripe, "clock": clock}


def _checkout_completed(policy: BillingPolicy, event_id: str = "evt_checkout") -> dict[str, Any]:
    return policy.handle_webhook(
        _event(
            "checkout.session.completed",
            {
                "mode": "subscription",
                "client_reference_id": "owner",
                "subscription": "sub_1",
                "customer": "cus_1",
                "metadata": {"wakevane_plan": "pro"},
            },
            event_id,
        ),
        "sig-ok",
    )


def _reserve(trial: FundedTrialPolicy, key: str, usd: float, root: str = "root-1") -> Any:
    return trial.reserve(
        "owner",
        capability="inference",
        kind="inference",
        amount_micros=int(usd * MICROS_PER_USD),
        idempotency_key=key,
        root_session_id=root,
    )


# ── Config ────────────────────────────────────────────────────────────


def test_config_refuses_unpriced_plans() -> None:
    with pytest.raises(ValueError, match="price_seat"):
        BillingConfig.from_mapping(
            {"plans": {"pro": {"included_credit_usd": 20}}, "price_usage": "p"}, base_url="x"
        ).validate()
    with pytest.raises(ValueError, match="price_usage"):
        BillingConfig.from_mapping(
            {"plans": {"pro": {"price_seat": "p", "included_credit_usd": 20}}}, base_url="x"
        ).validate()
    _CONFIG.validate()


def test_subscription_state_reads_item_periods_and_seats() -> None:
    state = subscription_state(
        {
            "id": "sub_9",
            "customer": {"id": "cus_9"},
            "status": "active",
            "metadata": {"wakevane_user_id": "u"},
            "items": {
                "data": [
                    {
                        "quantity": 4,
                        "price": {"recurring": {"usage_type": "licensed"}},
                        "current_period_start": 10,
                        "current_period_end": 20,
                    },
                    {"price": {"recurring": {"usage_type": "metered"}}},
                ]
            },
        }
    )
    assert (state.customer_id, state.seats, state.period_start, state.period_end) == (
        "cus_9",
        4,
        10,
        20,
    )
    assert state.metadata == {"wakevane_user_id": "u"}


# ── Subscription lifecycle ─────────────────────────────────────────────


def test_checkout_completion_creates_the_period_credit(billing: dict[str, Any]) -> None:
    policy, ledger = billing["policy"], billing["ledger"]
    result = _checkout_completed(policy)
    assert result["handled"] is True
    account = policy.account("owner")
    assert account is not None and account.seat_status == "active"
    assert account.period_end == _PERIOD_END and not account.overage_enabled
    credit = ledger.get_grant("owner", "period_credit")
    assert credit is not None
    assert credit.allowance_micros == 20 * MICROS_PER_USD
    assert credit.expires_at == _PERIOD_END and credit.markup_percent == 20
    assert ledger.get_grant("owner", "overage") is None
    # Redelivery is a no-op: same grant, no second credit, no spend reset.
    ledger.settle(_reserve(billing["trial"], "k1", 1.0).id, 1_000_000)
    replay = _checkout_completed(policy)
    assert replay["duplicate"] is True
    again = ledger.get_grant("owner", "period_credit")
    assert again is not None and again.id == credit.id and again.spent_micros == 1_200_000


def test_webhook_rejects_bad_signatures_and_records_failures(billing: dict[str, Any]) -> None:
    policy = billing["policy"]
    with pytest.raises(ValueError):
        policy.handle_webhook(_event("invoice.paid", {}), "sig-bad")
    assert policy.account("owner") is None
    # An event whose processing fails stays unprocessed, so a redelivery retries it.
    billing["stripe"].subscriptions.pop("sub_1")
    with pytest.raises(KeyError):
        _checkout_completed(policy, "evt_retry")
    billing["stripe"].subscriptions["sub_1"] = _subscription()
    assert _checkout_completed(policy, "evt_retry")["handled"] is True


def test_new_period_resets_credit_without_touching_the_old_ledger(
    billing: dict[str, Any],
) -> None:
    policy, ledger, trial, clock = (
        billing["policy"],
        billing["ledger"],
        billing["trial"],
        billing["clock"],
    )
    _checkout_completed(policy)
    first = ledger.get_grant("owner", "period_credit")
    assert first is not None
    ledger.settle(_reserve(trial, "k1", 5.0).id, 5_000_000)
    next_end = _PERIOD_END + 30 * 86_400
    clock.now = _PERIOD_END + 10
    billing["stripe"].subscriptions["sub_1"] = _subscription(period_end=next_end)
    policy.handle_webhook(
        _event(
            "invoice.paid",
            {"parent": {"subscription_details": {"subscription": "sub_1"}}},
            "evt_invoice_2",
        ),
        "sig-ok",
    )
    second = ledger.get_grant("owner", "period_credit")
    assert second is not None and second.id != first.id
    assert second.spent_micros == 0 and second.billing_period_end == next_end
    assert ledger.get_grant_by_id(first.id).spent_micros == 6_000_000  # type: ignore[union-attr]
    assert policy.summary("owner")["credit"]["remaining_usd"] == 20.0


def test_payment_failure_and_cancellation_stop_spending(billing: dict[str, Any]) -> None:
    policy, ledger, trial = billing["policy"], billing["ledger"], billing["trial"]
    _checkout_completed(policy)
    policy.set_overage("owner", enabled=True, cap_usd=10)
    assert ledger.get_grant("owner", "overage") is not None
    billing["stripe"].subscriptions["sub_1"] = _subscription(status="past_due")
    policy.handle_webhook(
        _event("invoice.payment_failed", {"subscription": "sub_1"}, "evt_fail"), "sig-ok"
    )
    assert policy.account("owner").seat_status == "past_due"  # type: ignore[union-attr]
    # Period credit stays usable while the period lasts; overage is revoked.
    assert _reserve(trial, "k-credit", 1.0).status == "reserved"
    assert [grant.kind for grant in trial.candidate_grants("owner")] == ["period_credit"]
    policy.handle_webhook(
        _event(
            "customer.subscription.deleted",
            {"id": "sub_1", "customer": "cus_1", "status": "canceled", "items": {"data": []}},
            "evt_deleted",
        ),
        "sig-ok",
    )
    assert policy.account("owner").seat_status == "canceled"  # type: ignore[union-attr]
    with pytest.raises(FundedTrialDenied) as denied:
        _reserve(trial, "k-after", 1.0)
    assert denied.value.reason == "subscription_required"
    assert denial_error_code(denied.value.reason) == "payment_required"


# ── Funding order ─────────────────────────────────────────────────────


def test_trial_then_credit_then_overage_fund_holds_in_order(billing: dict[str, Any]) -> None:
    policy, ledger, trial = billing["policy"], billing["ledger"], billing["trial"]
    ledger.upsert_grant(
        "owner",
        allowance_micros=1 * MICROS_PER_USD,
        expires_at=_PERIOD_END,
        capabilities=["inference", "compute"],
        max_concurrent_roots=1,
        actor_id="operator",
    )
    _checkout_completed(policy)
    policy.set_overage("owner", enabled=True, cap_usd=30)
    kinds = [grant.kind for grant in trial.candidate_grants("owner")]
    assert kinds == ["trial", "period_credit", "overage"]
    # $0.50 fits the trial at list price; trial grants carry no markup.
    trial_charge = _reserve(trial, "k1", 0.5)
    assert ledger.get_grant_by_id(trial_charge.grant_id).kind == "trial"  # type: ignore[union-attr]
    assert trial_charge.reserved_micros == 500_000
    # $1 no longer fits the trial, so the whole hold moves to period credit with markup.
    credit_charge = _reserve(trial, "k2", 1.0)
    assert ledger.get_grant_by_id(credit_charge.grant_id).kind == "period_credit"  # type: ignore[union-attr]
    assert credit_charge.reserved_micros == 1_200_000
    # $18 (+20 % = $21.60) exceeds the $18.80 of remaining credit; overage takes
    # the whole hold, never a split.
    overage_charge = _reserve(trial, "k3", 18.0)
    assert ledger.get_grant_by_id(overage_charge.grant_id).kind == "overage"  # type: ignore[union-attr]
    assert overage_charge.reserved_micros == 21_600_000
    # Beyond the overage cap everything is refused with a payment reason.
    with pytest.raises(FundedTrialDenied) as denied:
        _reserve(trial, "k4", 18.0)
    assert denied.value.reason == "allowance_exhausted"
    # Replaying a key returns the charge from whichever grant holds it.
    assert _reserve(trial, "k3", 18.0).id == overage_charge.id
    # Settlement applies the same markup and reporting picks up overage only.
    ledger.settle(overage_charge.id, 1_000_000)
    ledger.settle(credit_charge.id, 1_000_000)
    assert policy.report_overage() == 1
    event = billing["stripe"].meter_events[0]
    assert event == {
        "event_name": "wakevane_overage_cents",
        "customer_id": "cus_1",
        "value": 120,
        "identifier": overage_charge.id,
    }
    assert policy.report_overage() == 0
    assert ledger.get_charge(overage_charge.id).report_ref == "me_" + overage_charge.id  # type: ignore[union-attr]


def test_concurrency_counts_roots_across_grants(billing: dict[str, Any]) -> None:
    policy, trial = billing["policy"], billing["trial"]
    _checkout_completed(policy)
    policy.set_overage("owner", enabled=True, cap_usd=50)
    _reserve(trial, "a", 19.0, root="root-a")  # credit nearly exhausted
    with pytest.raises(FundedTrialDenied) as denied:
        _reserve(trial, "b", 5.0, root="root-b")  # would land on overage
    assert denied.value.reason == "concurrency"


def test_overage_opt_in_and_cap_change(billing: dict[str, Any]) -> None:
    policy, ledger = billing["policy"], billing["ledger"]
    with pytest.raises(BillingError) as refused:
        policy.set_overage("owner", enabled=True, cap_usd=10)
    assert refused.value.reason == "subscription_required"
    _checkout_completed(policy)
    account = policy.set_overage("owner", enabled=True, cap_usd=None)
    assert account.overage_cap_micros == 50 * MICROS_PER_USD
    overage = ledger.get_grant("owner", "overage")
    assert overage is not None and overage.allowance_micros == 50 * MICROS_PER_USD
    policy.set_overage("owner", enabled=True, cap_usd=12.5)
    assert ledger.get_grant("owner", "overage").allowance_micros == 12_500_000  # type: ignore[union-attr]
    policy.set_overage("owner", enabled=False, cap_usd=None)
    assert ledger.get_grant("owner", "overage").revoked_at is not None  # type: ignore[union-attr]
    assert policy.summary("owner")["overage"]["enabled"] is False


def test_gateway_token_survives_period_rollover_but_not_cancellation(
    billing: dict[str, Any],
) -> None:
    policy, trial, clock = billing["policy"], billing["trial"], billing["clock"]
    _checkout_completed(policy)
    token = trial.mint_gateway_token("owner", root_session_id="r", session_id="s")
    assert trial.verify_gateway_token(token).user_id == "owner"
    next_end = _PERIOD_END + 30 * 86_400
    billing["stripe"].subscriptions["sub_1"] = _subscription(period_end=next_end)
    policy.handle_webhook(_event("invoice.paid", {"subscription": "sub_1"}, "evt_roll"), "sig-ok")
    assert trial.verify_gateway_token(token).user_id == "owner"
    policy.handle_webhook(
        _event(
            "customer.subscription.deleted",
            {"id": "sub_1", "customer": "cus_1", "status": "canceled", "items": {"data": []}},
            "evt_cancel",
        ),
        "sig-ok",
    )
    with pytest.raises(FundedTrialDenied):
        trial.verify_gateway_token(token)
    clock.now = _NOW  # unchanged; the denial came from the revoked grants, not expiry


# ── Routes ────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def client(billing: dict[str, Any]) -> AsyncIterator[httpx.AsyncClient]:
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _error(_: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status, content={"message": exc.message, "code": exc.code}
        )

    app.include_router(
        create_billing_router(
            policy=billing["policy"],
            auth_provider=_HeaderAuth(),  # type: ignore[arg-type]
            permission_store=_Accounts(),
        ),
        prefix="/v1",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://wakevane.test"
    ) as http:
        yield http


@pytest.mark.asyncio
async def test_routes_require_a_caller_and_drive_checkout_and_portal(
    client: httpx.AsyncClient, billing: dict[str, Any]
) -> None:
    assert (await client.get("/v1/billing")).status_code == 401
    owner = {"x-test-user": "owner"}
    summary = await client.get("/v1/billing", headers=owner)
    assert summary.status_code == 200 and summary.json()["seat_status"] == "none"
    assert [plan["key"] for plan in summary.json()["plans"]] == ["pro", "team"]
    checkout = await client.post("/v1/billing/checkout", json={"plan": "team"}, headers=owner)
    assert checkout.status_code == 200 and checkout.json()["url"].startswith("https://checkout")
    request = billing["stripe"].checkouts[0]
    assert request["price_seat"] == "price_team_test" and request["seats"] == 3
    assert request["metadata"] == {"wakevane_user_id": "owner", "wakevane_plan": "team"}
    assert (
        await client.post("/v1/billing/checkout", json={"plan": "nope"}, headers=owner)
    ).status_code == 400
    assert (await client.post("/v1/billing/portal", headers=owner)).status_code == 404
    _checkout_completed(billing["policy"])
    assert (await client.post("/v1/billing/checkout", json={}, headers=owner)).status_code == 409
    portal = await client.post("/v1/billing/portal", headers=owner)
    assert portal.status_code == 200 and billing["stripe"].portals[0]["customer_id"] == "cus_1"
    assert billing["stripe"].portals[0]["configuration_id"] == "bpc_test"
    overage = await client.put(
        "/v1/billing/overage", json={"enabled": True, "cap_usd": 25}, headers=owner
    )
    assert overage.status_code == 200 and overage.json()["overage"]["cap_usd"] == 25.0
    admin = await client.get(
        "/v1/admin/billing/accounts/owner", headers={"x-test-user": "operator"}
    )
    assert admin.status_code == 200 and admin.json()["account"]["seat_status"] == "active"
    assert (await client.get("/v1/admin/billing/accounts/owner", headers=owner)).status_code == 403


@pytest.mark.asyncio
async def test_webhook_route_answers_stripe(client: httpx.AsyncClient) -> None:
    body = _event("invoice.paid", {"subscription": "sub_1"}, "evt_route")
    bad = await client.post(
        "/v1/billing/webhooks/stripe", content=body, headers={"stripe-signature": "nope"}
    )
    assert bad.status_code == 400
    good = await client.post(
        "/v1/billing/webhooks/stripe", content=body, headers={"stripe-signature": "sig-ok"}
    )
    assert good.status_code == 200 and good.json()["handled"] is True
    again = await client.post(
        "/v1/billing/webhooks/stripe", content=body, headers={"stripe-signature": "sig-ok"}
    )
    assert again.json()["duplicate"] is True


@pytest.mark.parametrize("event_type", ["invoice.payment_failed", "customer.subscription.updated"])
def test_delayed_failure_does_not_revoke_recovered_subscription(billing, event_type):
    policy = billing["policy"]
    _checkout_completed(policy)
    policy.set_overage("owner", enabled=True, cap_usd=10)
    obj = (
        {"subscription": "sub_1"}
        if event_type.startswith("invoice")
        else {
            "id": "sub_1",
            "customer": "cus_1",
            "status": "past_due",
            "current_period_start": _NOW,
            "current_period_end": _PERIOD_END,
        }
    )
    policy.handle_webhook(_event(event_type, obj, "evt_delayed"), "sig-ok")
    assert policy.account("owner").seat_status == "active"
    assert [g.kind for g in policy.funding_grants("owner")] == ["period_credit", "overage"]


def test_payment_failure_before_checkout_creates_billing_profile(billing):
    billing["stripe"].subscriptions["sub_1"] = _subscription(status="past_due")
    policy = billing["policy"]
    policy.handle_webhook(_event("invoice.payment_failed", {"subscription": "sub_1"}), "sig-ok")
    account = policy.account("owner")
    assert account.seat_status == "past_due"
    assert account.stripe_customer_id == "cus_1"
    assert account.stripe_subscription_id == "sub_1"
    assert policy.funding_grants("owner") == []


def test_multiple_seats_receive_per_seat_credit_without_resetting_spend(billing):
    policy, ledger = billing["policy"], billing["ledger"]
    policy.apply_subscription("owner", _subscription(seats=3), plan_key="team")
    grant = ledger.get_grant("owner", "period_credit")
    assert grant.allowance_micros == 60 * MICROS_PER_USD
    ledger.settle(_reserve(billing["trial"], "team-use", 1).id, MICROS_PER_USD)
    policy.apply_subscription("owner", _subscription(seats=4), plan_key="team")
    updated = ledger.get_grant("owner", "period_credit")
    assert updated.id == grant.id
    assert updated.allowance_micros == 80 * MICROS_PER_USD
    assert updated.spent_micros == 1_200_000


def test_old_subscription_cancellation_cannot_cancel_replacement(billing):
    from dataclasses import replace

    policy = billing["policy"]
    policy.apply_subscription("owner", replace(_subscription(), id="sub_new"), plan_key="pro")
    policy.handle_webhook(
        _event(
            "customer.subscription.deleted",
            {
                "id": "sub_1",
                "customer": "cus_1",
                "status": "canceled",
                "metadata": {"wakevane_user_id": "owner", "wakevane_plan": "pro"},
            },
        ),
        "sig-ok",
    )
    assert policy.account("owner").stripe_subscription_id == "sub_new"
    assert policy.account("owner").seat_status == "active"
    assert policy.funding_grants("owner")


@pytest.mark.parametrize("configuration_id", [None, "bpc_test"])
def test_portal_gateway_uses_the_operator_configuration(configuration_id):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from omnigent.server.billing_stripe import StripeSdkGateway

    create = Mock(return_value=SimpleNamespace(url="https://portal.stripe.test/session"))
    gateway = object.__new__(StripeSdkGateway)
    gateway._client = SimpleNamespace(
        v1=SimpleNamespace(billing_portal=SimpleNamespace(sessions=SimpleNamespace(create=create)))
    )
    gateway.create_portal_session(
        customer_id="cus_test",
        return_url="https://app.test/billing",
        configuration_id=configuration_id,
    )
    expected = {"customer": "cus_test", "return_url": "https://app.test/billing"}
    if configuration_id:
        expected["configuration"] = configuration_id
    create.assert_called_once_with(expected)


@pytest.mark.parametrize(
    "missing", ["OMNIGENT_BILLING_STRIPE_SECRET_KEY", "OMNIGENT_BILLING_STRIPE_WEBHOOK_SECRET"]
)
def test_billing_startup_requires_both_secrets(missing):
    environ = {
        "OMNIGENT_BILLING_STRIPE_SECRET_KEY": "sk_test_synthetic",
        "OMNIGENT_BILLING_STRIPE_WEBHOOK_SECRET": "whsec_synthetic",
    }
    _CONFIG.validate(environ=environ)
    environ[missing] = " "
    with pytest.raises(ValueError, match=missing):
        _CONFIG.validate(environ=environ)


def test_overage_accumulates_fractional_cents_across_reports_and_retries(billing):
    policy, ledger, trial, stripe = (billing[k] for k in ("policy", "ledger", "trial", "stripe"))
    _checkout_completed(policy)
    policy.set_overage("owner", enabled=True, cap_usd=1)
    ledger.revoke_grants("owner", kinds=("period_credit",), actor_id=None)
    charges = []
    for i in range(100):
        charge = _reserve(trial, f"tiny-{i}", 0.001)
        charges.append(charge)
        ledger.settle(charge.id, 1000)
        policy.report_overage()
    # $0.10 of list-price usage plus 20% markup is $0.12, not $1.
    assert sum(event["value"] for event in stripe.meter_events) == 12
    assert ledger.get_grant("owner", "overage").spent_micros == 120_000
    assert policy.report_overage() == 0
    allocated = ledger.allocate_report_cents(charges[-1].id)
    assert ledger.allocate_report_cents(charges[-1].id) == allocated


def test_meter_retry_keeps_its_allocation_when_more_usage_arrives(billing, monkeypatch):
    policy, ledger, trial, stripe = (billing[k] for k in ("policy", "ledger", "trial", "stripe"))
    _checkout_completed(policy)
    policy.set_overage("owner", enabled=True, cap_usd=1)
    ledger.revoke_grants("owner", kinds=("period_credit",), actor_id=None)
    first = _reserve(trial, "report-retry-1", 0.014)
    ledger.settle(first.id, 14_000)
    accepted = stripe.create_meter_event

    def interrupted(**params):
        accepted(**params)
        raise ConnectionError("response lost after provider acceptance")

    monkeypatch.setattr(stripe, "create_meter_event", interrupted)
    with pytest.raises(ConnectionError):
        policy.report_overage()
    second = _reserve(trial, "report-retry-2", 0.014)
    ledger.settle(second.id, 14_000)
    monkeypatch.setattr(stripe, "create_meter_event", accepted)
    assert policy.report_overage() == 2
    attempts = [event for event in stripe.meter_events if event["identifier"] == first.id]
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    distinct = {event["identifier"]: event["value"] for event in stripe.meter_events}
    assert sum(distinct.values()) == 3


def test_concurrent_report_allocations_do_not_bill_the_same_fraction(billing):
    from concurrent.futures import ThreadPoolExecutor

    policy, ledger, trial = (billing[k] for k in ("policy", "ledger", "trial"))
    _checkout_completed(policy)
    policy.set_overage("owner", enabled=True, cap_usd=1)
    ledger.revoke_grants("owner", kinds=("period_credit",), actor_id=None)
    charges = []
    for i in range(20):
        charge = _reserve(trial, f"parallel-report-{i}", 0.001)
        ledger.settle(charge.id, 1000)
        charges.append(charge.id)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(ledger.allocate_report_cents, charges * 2))
    assert sum(ledger.allocate_report_cents(charge_id) for charge_id in charges) == 2


def test_usage_report_migration_preserves_legacy_charges(billing):
    from alembic import command

    from omnigent.db.utils import _build_alembic_config, get_or_create_engine

    policy, ledger, trial = (billing[k] for k in ("policy", "ledger", "trial"))
    _checkout_completed(policy)
    policy.set_overage("owner", enabled=True, cap_usd=1)
    ledger.revoke_grants("owner", kinds=("period_credit",), actor_id=None)
    legacy = _reserve(trial, "legacy", 0.001)
    ledger.settle(legacy.id, 1000)
    ledger.mark_reported(legacy.id, report_ref="old_provider_event")
    uri = policy.store.storage_location
    config = _build_alembic_config(uri)
    with get_or_create_engine(uri).begin() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, "c9d0e1f2a3b4")
        command.upgrade(config, "head")
    assert ledger.get_charge(legacy.id).report_ref == "old_provider_event"
    assert ledger.get_charge(legacy.id).settled_micros == 1200
    new = _reserve(trial, "new-report", 0.016)
    ledger.settle(new.id, 16000)
    assert ledger.allocate_report_cents(legacy.id) == 1
    assert ledger.allocate_report_cents(new.id) == 1


def test_checkout_reuses_pending_session_and_rejects_different_selection(billing):
    policy, stripe = billing["policy"], billing["stripe"]
    url = policy.checkout_url("owner", plan_key="pro", seats=1)
    assert policy.checkout_url("owner", plan_key="pro", seats=1) == url
    assert len(stripe.checkouts) == 1
    with pytest.raises(BillingError, match="pending"):
        policy.checkout_url("owner", plan_key="team", seats=3)
    assert len(stripe.checkouts) == 1
    first_key = stripe.checkouts[0]["request_key"]
    billing["clock"].now += 3601
    identifier = next(iter(stripe.checkout_states))
    stripe.checkout_states[identifier] = CheckoutState(identifier, None, "expired")
    policy.checkout_url("owner", plan_key="team", seats=3)
    assert stripe.checkouts[-1]["request_key"] != first_key
    assert stripe.checkouts[-1]["seats"] == 3


def test_checkout_response_loss_reuses_the_provider_idempotency_key(billing, monkeypatch):
    policy, stripe = billing["policy"], billing["stripe"]
    create = stripe.create_checkout_session

    def interrupted(**params):
        create(**params)
        raise ConnectionError("response lost")

    monkeypatch.setattr(stripe, "create_checkout_session", interrupted)
    with pytest.raises(ConnectionError):
        policy.checkout_url("owner", plan_key="pro", seats=1)
    monkeypatch.setattr(stripe, "create_checkout_session", create)
    policy.checkout_url("owner", plan_key="pro", seats=1)
    assert stripe.checkouts[0] == stripe.checkouts[1]


def test_concurrent_checkouts_use_one_provider_request(billing):
    from concurrent.futures import ThreadPoolExecutor

    policy, stripe = billing["policy"], billing["stripe"]

    def checkout(_):
        return policy.checkout_url("owner", plan_key="pro", seats=1)

    with ThreadPoolExecutor(max_workers=4) as pool:
        urls = list(pool.map(checkout, range(8)))
    assert len(set(urls)) == 1
    assert len({call["request_key"] for call in stripe.checkouts}) == 1


def test_checkout_gateway_passes_idempotency_and_expiration():
    from types import SimpleNamespace
    from unittest.mock import Mock

    from omnigent.server.billing_stripe import StripeSdkGateway

    create = Mock(
        return_value=SimpleNamespace(
            to_dict_recursive=lambda: {
                "id": "cs_test",
                "url": "https://checkout.stripe.test/session",
                "status": "open",
            }
        )
    )
    gateway = object.__new__(StripeSdkGateway)
    gateway._client = SimpleNamespace(
        v1=SimpleNamespace(checkout=SimpleNamespace(sessions=SimpleNamespace(create=create)))
    )
    gateway.create_checkout_session(
        user_id="owner",
        customer_id=None,
        price_seat="price_pro",
        price_usage="price_usage",
        seats=1,
        success_url="https://app.test/success",
        cancel_url="https://app.test/cancel",
        metadata={"wakevane_user_id": "owner"},
        request_key="checkout_synthetic",
        expires_at=_NOW + 3600,
    )
    assert create.call_args.kwargs == {"options": {"idempotency_key": "checkout_synthetic"}}
    assert create.call_args.args[0]["expires_at"] == _NOW + 3600


@pytest.fixture
def team_billing(billing):
    from omnigent.server.accounts_store import SqlAlchemyAccountStore

    accounts = SqlAlchemyAccountStore(billing["policy"].store.storage_location)
    for name in ("owner", "alice", "bob", "outsider"):
        accounts.create_user_with_password(
            name, "synthetic-hash", email=f"{name}@example.test", email_key=f"{name}@example.test"
        )
        accounts.mark_email_verified(name, _NOW)
    billing["accounts"] = accounts
    billing["stripe"].subscriptions["sub_1"] = _subscription(seats=3)
    billing["policy"].apply_subscription("owner", _subscription(seats=3), plan_key="team")
    return billing


def test_team_invitation_shared_funding_and_revocation(team_billing):
    policy, trial, ledger = (team_billing[k] for k in ("policy", "trial", "ledger"))
    token = policy.team.invite("owner", "alice@example.test")
    from omnigent.server.billing_team import TeamError

    with pytest.raises(TeamError, match="invited email"):
        policy.team.accept("outsider", token)
    policy.team.accept("alice", token)
    assert policy.summary("alice")["team"]["role"] == "member"
    assert not policy.summary("alice")["portal_available"]
    for action in (
        lambda: policy.checkout_url("alice", plan_key="pro", seats=1),
        lambda: policy.portal_url("alice"),
        lambda: policy.set_overage("alice", enabled=True, cap_usd=100),
    ):
        with pytest.raises(BillingError, match="owner"):
            action()
    charge = trial.reserve(
        "alice",
        capability="inference",
        kind="inference",
        amount_micros=1_000_000,
        idempotency_key="alice-first",
        root_session_id="alice-root",
    )
    assert ledger.get_grant_by_id(charge.grant_id).user_id == "owner"
    ledger.settle(charge.id, 1_000_000)
    assert policy.summary("owner")["credit"]["remaining_usd"] == 58.8
    assert policy.summary("owner")["recent_charges"][0]["user_id"] == "alice"
    assert policy.summary("owner")["member_usage"] == [
        {"user_id": "alice", "spent_usd": 1.2, "reserved_usd": 0}
    ]
    assert policy.summary("alice")["member_usage"] == []
    assert policy.summary("bob").get("credit") is None
    gateway_token = trial.mint_gateway_token("alice", root_session_id="a", session_id="a")
    assert trial.verify_gateway_token(gateway_token).user_id == "alice"
    policy.team.remove("owner", "alice")
    with pytest.raises(FundedTrialDenied):
        trial.verify_gateway_token(gateway_token)
    with pytest.raises(FundedTrialDenied):
        trial.reserve(
            "alice",
            capability="inference",
            kind="inference",
            amount_micros=1,
            idempotency_key="removed",
        )
    replacement = policy.team.invite("owner", "alice@example.test")
    policy.team.accept("alice", replacement)
    with pytest.raises(FundedTrialDenied):
        trial.verify_gateway_token(gateway_token)


def test_team_seat_reservations_expiry_and_capacity(team_billing):
    from omnigent.server.billing_team import TeamError

    policy, clock = team_billing["policy"], team_billing["clock"]
    first = policy.team.invite("owner", "alice@example.test")
    policy.team.invite("owner", "bob@example.test")
    with pytest.raises(TeamError, match="All paid seats"):
        policy.team.invite("owner", "outsider@example.test")
    policy.team.accept("alice", first)
    with pytest.raises(TeamError, match="invalid or expired"):
        policy.team.accept("alice", first)
    policy.apply_subscription("owner", _subscription(seats=1), plan_key="pro")
    assert policy.team.membership("alice") is None
    assert policy.team.summary("owner")["reserved"] == 0
    policy.apply_subscription("owner", _subscription(seats=3), plan_key="team")
    expired = policy.team.invite("owner", "bob@example.test")
    clock.now += 7 * 86400 + 1
    with pytest.raises(TeamError, match="invalid or expired"):
        policy.team.accept("bob", expired)


def test_team_member_password_reset_preserves_seat_but_revokes_gateway_token(team_billing):
    policy, trial, accounts = (team_billing[k] for k in ("policy", "trial", "accounts"))
    policy.team.accept("alice", policy.team.invite("owner", "alice@example.test"))
    token = trial.mint_gateway_token("alice", root_session_id="a", session_id="a")
    accounts.update_password("alice", "replacement-synthetic-hash", revoke_sessions=True)
    assert policy.team.membership("alice") is not None
    with pytest.raises(FundedTrialDenied):
        trial.verify_gateway_token(token)
    accounts.delete_user("alice")
    accounts.create_user_with_password(
        "alice", "another-synthetic-hash", email="alice@example.test"
    )
    assert policy.team.membership("alice") is None


def test_concurrent_invites_cannot_oversell_seats(team_billing):
    from concurrent.futures import ThreadPoolExecutor

    from omnigent.server.billing_team import TeamError

    team = team_billing["policy"].team

    def invite(index):
        try:
            return team.invite("owner", f"invite-{index}@example.test")
        except TeamError:
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(invite, range(8)))
    assert sum(result is not None for result in results) == 2


def test_completed_checkout_reconciles_before_replacement_after_local_expiry(billing):
    policy, stripe = billing["policy"], billing["stripe"]
    policy.checkout_url("owner", plan_key="pro", seats=1)
    identifier = next(iter(stripe.checkout_states))
    stripe.checkout_states[identifier] = CheckoutState(identifier, None, "complete", "sub_1")
    billing["clock"].now += 3601
    with pytest.raises(BillingError, match="Payment was submitted"):
        policy.checkout_url("owner", plan_key="team", seats=3)
    assert len(stripe.checkouts) == 1
    assert policy.account("owner").seat_status == "active"


def test_owner_previews_and_confirms_seats_with_prorated_credit(team_billing):
    policy, clock = team_billing["policy"], team_billing["clock"]
    clock.now += 15 * 86400
    preview = policy.preview_seats("owner", 4)
    assert preview["amount_due"] == 2500
    assert policy.account("owner").seats == 3
    result = policy.confirm_seats("owner", preview["quote"])
    assert result["summary"]["seats"] == 4
    assert result["summary"]["credit"]["allowance_usd"] == 70
    assert (
        policy.confirm_seats("owner", preview["quote"])["summary"]["credit"]["allowance_usd"] == 70
    )
    policy.apply_subscription(
        "owner", team_billing["stripe"].subscriptions["sub_1"], plan_key="team"
    )
    assert policy.summary("owner")["credit"]["allowance_usd"] == 70


def test_member_cannot_change_seats_and_quote_tampering_is_rejected(team_billing):
    policy = team_billing["policy"]
    quote = policy.preview_seats("owner", 4)["quote"]
    policy.team.accept("alice", policy.team.invite("owner", "alice@example.test"))
    with pytest.raises(BillingError, match="owner"):
        policy.preview_seats("alice", 4)
    with pytest.raises(BillingError, match="owner"):
        policy.confirm_seats("alice", quote)
    with pytest.raises(BillingError, match="invalid or expired"):
        policy.confirm_seats("owner", quote[:-1] + ("0" if quote[-1] != "0" else "1"))
    team_billing["clock"].now += 301
    with pytest.raises(BillingError, match="invalid or expired"):
        policy.confirm_seats("owner", quote)


def test_pending_seat_payment_does_not_grant_unpaid_capacity(team_billing, monkeypatch):
    policy, stripe = team_billing["policy"], team_billing["stripe"]
    quote = policy.preview_seats("owner", 5)["quote"]
    monkeypatch.setattr(
        stripe,
        "update_seats",
        lambda *args, **kwargs: {
            "state": stripe.subscriptions["sub_1"],
            "pending": True,
            "invoice_url": "https://invoice.stripe.test/test",
        },
    )
    result = policy.confirm_seats("owner", quote)
    assert result["pending"] and result["summary"]["seats"] == 3
    assert result["summary"]["credit"]["allowance_usd"] == 60


@pytest.mark.asyncio
async def test_team_routes_enforce_recipient_owner_and_revoke(client, team_billing):
    owner = {"x-test-user": "owner"}
    response = await client.post(
        "/v1/billing/team/invitations", headers=owner, json={"email": "alice@example.test"}
    )
    assert response.status_code == 200
    from urllib.parse import parse_qs, urlparse

    token = parse_qs(urlparse(response.json()["url"]).query)["team_invite"][0]
    assert (
        await client.post(
            "/v1/billing/team/accept", headers={"x-test-user": "outsider"}, json={"token": token}
        )
    ).status_code == 400
    alice = {"x-test-user": "alice"}
    accepted = await client.post("/v1/billing/team/accept", headers=alice, json={"token": token})
    assert accepted.status_code == 200 and accepted.json()["can_manage_billing"] is False
    assert (await client.post("/v1/billing/portal", headers=alice)).status_code == 403
    assert (
        await client.delete("/v1/billing/team/members/alice", headers={"x-test-user": "outsider"})
    ).status_code == 403
    assert (
        await client.delete("/v1/billing/team/members/alice", headers=owner)
    ).status_code == 200


def test_pending_checkout_must_be_reconciled_before_joining_team(team_billing):
    from omnigent.server.billing_team import TeamError

    policy = team_billing["policy"]
    token = policy.team.invite("owner", "alice@example.test")
    policy.checkout_url("alice", plan_key="pro", seats=1)
    team_billing["clock"].now += 3601
    with pytest.raises(TeamError, match="existing subscription or checkout"):
        policy.team.accept("alice", token)
    policy.cancel_checkout("alice")
    policy.team.accept("alice", token)
    assert policy.funding_owner("alice") == "owner"


def test_team_tokens_and_billing_do_not_cross_workspace_boundaries(team_billing):
    from omnigent.db.db_models import workspace_scope
    from omnigent.server.billing_team import TeamError

    policy = team_billing["policy"]
    token = policy.team.invite("owner", "alice@example.test")
    with workspace_scope(923):
        with pytest.raises(TeamError, match="invalid or expired"):
            policy.team.accept("alice", token)
        assert policy.summary("owner")["seat_status"] == "none"
    policy.team.accept("alice", token)
    assert policy.funding_owner("alice") == "owner"


def test_checkout_rechecks_membership_after_initial_authorization(team_billing, monkeypatch):
    policy = team_billing["policy"]
    token = policy.team.invite("owner", "alice@example.test")
    original = policy._require_owner

    def join_after_check(user_id):
        original(user_id)
        policy.team.accept(user_id, token)

    monkeypatch.setattr(policy, "_require_owner", join_after_check)
    with pytest.raises(BillingError, match="owner"):
        policy.checkout_url("alice", plan_key="pro", seats=1)
    assert policy.store.get_pending_checkout("alice") is None
