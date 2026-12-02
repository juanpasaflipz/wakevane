"""Seat billing routes: caller summary, Checkout, portal, overage cap and the Stripe webhook.

All routes mount only when the ``billing`` release feature is on. The
webhook is unauthenticated by design and trusts nothing but the verified
Stripe signature; every other route acts for the signed-in caller.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import AuthProvider
from omnigent.server.billing import BillingError, BillingPolicy
from omnigent.server.billing_team import TeamError
from omnigent.server.routes._auth_helpers import require_admin, require_user
from omnigent.server.signup_email import normalize_email

_logger = logging.getLogger(__name__)

_ERROR_CODES = {
    "disabled": ErrorCode.FORBIDDEN,
    "unconfigured": ErrorCode.INTERNAL_ERROR,
    "unknown_plan": ErrorCode.INVALID_INPUT,
    "invalid_cap": ErrorCode.INVALID_INPUT,
    "invalid_seats": ErrorCode.INVALID_INPUT,
    "already_subscribed": ErrorCode.CONFLICT,
    "checkout_pending": ErrorCode.CONFLICT,
    "owner_required": ErrorCode.FORBIDDEN,
    "no_customer": ErrorCode.NOT_FOUND,
    "subscription_required": ErrorCode.PAYMENT_REQUIRED,
    "malformed_event": ErrorCode.INVALID_INPUT,
}


class CheckoutRequest(BaseModel):
    """Body of ``POST /v1/billing/checkout``."""

    plan: str | None = Field(default=None, max_length=32)
    seats: int | None = Field(default=None, ge=1, le=500)


class SeatPreviewRequest(BaseModel):
    seats: int = Field(ge=1, le=500)


class SeatConfirmRequest(BaseModel):
    quote: str = Field(min_length=20, max_length=4096)


class TeamInviteRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)


class TeamAcceptRequest(BaseModel):
    token: str = Field(min_length=16, max_length=128)


class OverageRequest(BaseModel):
    """Body of ``PUT /v1/billing/overage``."""

    enabled: bool
    cap_usd: float | None = Field(default=None, ge=0, le=100_000)


def _error(error: BillingError) -> OmnigentError:
    return OmnigentError(error.message, code=_ERROR_CODES.get(error.reason, ErrorCode.FORBIDDEN))


def create_billing_router(
    *,
    policy: BillingPolicy,
    auth_provider: AuthProvider | None,
    permission_store: Any,
) -> APIRouter:
    """Build the billing routes around one shared policy."""
    router = APIRouter()

    def _caller(request: Request) -> str:
        if auth_provider is None:
            raise OmnigentError(
                "Seat billing requires multi-user authentication", code=ErrorCode.FORBIDDEN
            )
        user_id = require_user(request, auth_provider)
        assert user_id is not None
        return user_id

    @router.get("/billing")
    async def my_billing(request: Request, response: Response) -> dict[str, Any]:
        user_id = _caller(request)
        response.headers["Cache-Control"] = "private, no-store"
        return await asyncio.to_thread(policy.summary, user_id)

    @router.post("/billing/checkout")
    async def checkout(request: Request, body: CheckoutRequest) -> dict[str, Any]:
        user_id = _caller(request)
        try:
            url = await asyncio.to_thread(
                policy.checkout_url, user_id, plan_key=body.plan, seats=body.seats
            )
        except BillingError as error:
            raise _error(error) from None
        return {"url": url}

    @router.post("/billing/checkout/cancel")
    async def cancel_checkout(request: Request) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(policy.cancel_checkout, _caller(request))
        except BillingError as error:
            raise _error(error) from None

    @router.post("/billing/portal")
    async def portal(request: Request) -> dict[str, Any]:
        user_id = _caller(request)
        try:
            url = await asyncio.to_thread(policy.portal_url, user_id)
        except BillingError as error:
            raise _error(error) from None
        return {"url": url}

    @router.put("/billing/overage")
    async def overage(request: Request, body: OverageRequest) -> dict[str, Any]:
        user_id = _caller(request)
        try:
            await asyncio.to_thread(
                policy.set_overage, user_id, enabled=body.enabled, cap_usd=body.cap_usd
            )
        except BillingError as error:
            raise _error(error) from None
        return await asyncio.to_thread(policy.summary, user_id)

    @router.post("/billing/seats/preview")
    async def preview_seats(request: Request, body: SeatPreviewRequest) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(policy.preview_seats, _caller(request), body.seats)
        except BillingError as error:
            raise _error(error) from None

    @router.post("/billing/seats/confirm")
    async def confirm_seats(request: Request, body: SeatConfirmRequest) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(policy.confirm_seats, _caller(request), body.quote)
        except BillingError as error:
            raise _error(error) from None

    def team_store():
        if policy.team is None:
            raise OmnigentError("Team billing is unavailable", code=ErrorCode.FORBIDDEN)
        return policy.team

    @router.post("/billing/team/invitations")
    async def invite_member(request: Request, body: TeamInviteRequest) -> dict[str, Any]:
        caller = _caller(request)
        email, _, error = normalize_email(body.email)
        if error or not email:
            raise OmnigentError(error or "Email is required", code=ErrorCode.INVALID_INPUT)
        try:
            policy._require_owner(caller)
            token = await asyncio.to_thread(team_store().invite, caller, email)
        except (TeamError, BillingError) as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from None
        return {"url": f"{policy.config.base_url}/settings/billing?team_invite={token}"}

    @router.post("/billing/team/accept")
    async def accept_member(request: Request, body: TeamAcceptRequest) -> dict[str, Any]:
        caller = _caller(request)
        try:
            await asyncio.to_thread(team_store().accept, caller, body.token)
        except TeamError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from None
        return await asyncio.to_thread(policy.summary, caller)

    @router.delete("/billing/team/members/{user_id}")
    async def remove_member(request: Request, user_id: str) -> dict[str, bool]:
        try:
            await asyncio.to_thread(team_store().remove, _caller(request), user_id)
        except TeamError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.FORBIDDEN) from None
        return {"removed": True}

    @router.delete("/billing/team/invitations/{invitation_id}")
    async def revoke_invitation(request: Request, invitation_id: str) -> dict[str, bool]:
        try:
            await asyncio.to_thread(team_store().revoke_invite, _caller(request), invitation_id)
        except TeamError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.FORBIDDEN) from None
        return {"revoked": True}

    @router.post("/billing/webhooks/stripe")
    async def stripe_webhook(request: Request) -> Response:
        payload = await request.body()
        signature = request.headers.get("stripe-signature", "")
        try:
            result = await asyncio.to_thread(policy.handle_webhook, payload, signature)
        except BillingError as error:
            status = 503 if error.reason in {"disabled", "unconfigured"} else 400
            return JSONResponse(status_code=status, content={"error": error.message})
        except Exception as exc:  # noqa: BLE001 - any failure must be a non-2xx for Stripe
            # A failed signature check or a provider error must not look like success,
            # or Stripe would stop redelivering the event.
            _logger.warning("Stripe webhook rejected: %s", exc)
            return JSONResponse(status_code=400, content={"error": "webhook rejected"})
        return JSONResponse(status_code=200, content=result)

    @router.get("/admin/billing/accounts/{user_id}")
    async def admin_account(request: Request, user_id: str) -> dict[str, Any]:
        if auth_provider is None:
            raise OmnigentError(
                "Seat billing requires multi-user authentication", code=ErrorCode.FORBIDDEN
            )
        await require_admin(request, auth_provider, permission_store, action="read billing")
        summary = await asyncio.to_thread(policy.summary, user_id)
        account = await asyncio.to_thread(policy.account, user_id)
        if account is None:
            raise OmnigentError("No billing account for this user", code=ErrorCode.NOT_FOUND)
        return {"account": account.__dict__, "summary": summary}

    return router
