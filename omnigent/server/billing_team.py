"""Paid team seats and email-bound invitations; membership does not grant server admin."""

from __future__ import annotations

import hashlib
import secrets
import time
import uuid
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, aliased

from omnigent.db.db_models import (
    SqlBillingAccount,
    SqlBillingCheckout,
    SqlBillingInvite,
    SqlBillingSeat,
    SqlUser,
    current_workspace_id,
)
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
)


class TeamError(ValueError):
    """A team operation was refused without changing membership."""


def _valid_seats():
    owner = aliased(SqlUser)
    return (
        select(SqlBillingSeat)
        .join(
            SqlUser,
            (SqlUser.workspace_id == SqlBillingSeat.workspace_id)
            & (SqlUser.id == SqlBillingSeat.user_id),
        )
        .join(
            owner,
            (owner.workspace_id == SqlBillingSeat.workspace_id)
            & (owner.id == SqlBillingSeat.owner_id),
        )
        .where(
            SqlBillingSeat.workspace_id == current_workspace_id(),
            SqlUser.deleted_at.is_(None),
            owner.deleted_at.is_(None),
            SqlUser.account_generation == SqlBillingSeat.user_generation,
            owner.account_generation == SqlBillingSeat.owner_generation,
        )
    )


def seat_for_user(session: Session, user_id: str) -> SqlBillingSeat | None:
    """Resolve only seats bound to the current, undeleted account identities."""
    return session.scalars(_valid_seats().where(SqlBillingSeat.user_id == user_id)).first()


class BillingTeamStore:
    def __init__(self, uri: str, *, clock: Any = time.time) -> None:
        self._clock = clock
        engine = get_or_create_engine(uri)
        self._session = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.billing_team"
        )
        self._write = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.billing_team", immediate=True
        )

    def membership(self, user_id: str) -> dict[str, Any] | None:
        with self._session("resolve_membership") as session:
            seat = seat_for_user(session, user_id)
            return {"owner_id": seat.owner_id, "generation": seat.generation} if seat else None

    @staticmethod
    def _owner(session: Session, owner_id: str) -> SqlBillingAccount:
        account = session.scalars(
            select(SqlBillingAccount)
            .where(
                SqlBillingAccount.workspace_id == current_workspace_id(),
                SqlBillingAccount.user_id == owner_id,
            )
            .with_for_update()
        ).first()
        if account is None:
            raise TeamError("Subscribe before managing a team.")
        if seat_for_user(session, owner_id):
            raise TeamError("Only the team owner can manage seats.")
        return account

    @staticmethod
    def _members(session: Session, owner_id: str) -> list[SqlBillingSeat]:
        return list(
            session.scalars(
                _valid_seats()
                .where(SqlBillingSeat.owner_id == owner_id)
                .order_by(SqlBillingSeat.joined_at, SqlBillingSeat.user_id)
            )
        )

    def _invites(self, session: Session, owner_id: str) -> list[SqlBillingInvite]:
        return list(
            session.scalars(
                select(SqlBillingInvite)
                .where(
                    SqlBillingInvite.workspace_id == current_workspace_id(),
                    SqlBillingInvite.owner_id == owner_id,
                    SqlBillingInvite.used_at.is_(None),
                    SqlBillingInvite.expires_at > int(self._clock()),
                )
                .order_by(SqlBillingInvite.created_at, SqlBillingInvite.token_hash)
            )
        )

    def summary(self, user_id: str) -> dict[str, Any]:
        with self._session("read_team") as session:
            membership = seat_for_user(session, user_id)
            owner_id = membership.owner_id if membership else user_id
            account = session.get(SqlBillingAccount, (current_workspace_id(), owner_id))
            members = self._members(session, owner_id)
            invites = self._invites(session, owner_id)
            result: dict[str, Any] = {
                "owner_id": owner_id,
                "role": "member" if membership else "owner",
                "seats": account.seats if account else 0,
                "assigned": 1 + len(members) if account else 0,
                "reserved": len(invites),
            }
            if membership is None:
                result["members"] = [
                    {"user_id": row.user_id, "joined_at": row.joined_at} for row in members
                ]
                result["invitations"] = [
                    {"id": row.token_hash, "email": row.email, "expires_at": row.expires_at}
                    for row in invites
                ]
            return result

    def invite(self, owner_id: str, email: str) -> str:
        token = secrets.token_urlsafe(32)
        now = int(self._clock())

        def write(session: Session) -> str:
            account = self._owner(session, owner_id)
            owner = session.get(SqlUser, (current_workspace_id(), owner_id))
            if owner is None or owner.deleted_at is not None or not owner.account_generation:
                raise TeamError("The owner account is unavailable.")
            if (
                account.seat_status != "active"
                or not account.period_end
                or account.period_end <= now
            ):
                raise TeamError("An active paid subscription is required.")
            invites = self._invites(session, owner_id)
            if any(row.email == email for row in invites):
                raise TeamError("An invitation for this email is already pending.")
            if 1 + len(self._members(session, owner_id)) + len(invites) >= account.seats:
                raise TeamError(
                    "All paid seats are assigned or reserved. Add seats before inviting."
                )
            session.add(
                SqlBillingInvite(
                    token_hash=hashlib.sha256(token.encode()).hexdigest(),
                    owner_id=owner_id,
                    owner_generation=owner.account_generation,
                    email=email,
                    created_at=now,
                    expires_at=now + 7 * 86400,
                    used_at=None,
                )
            )
            return token

        return run_write_transaction(self._write, "invite_member", write)

    def accept(self, user_id: str, token: str) -> str:
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        now = int(self._clock())

        def write(session: Session) -> str:
            invitation = session.get(SqlBillingInvite, (current_workspace_id(), token_hash))
            if invitation is None:
                raise TeamError("This invitation is invalid or expired.")
            account = self._owner(session, invitation.owner_id)
            session.refresh(invitation)
            user = session.scalars(
                select(SqlUser)
                .where(SqlUser.workspace_id == current_workspace_id(), SqlUser.id == user_id)
                .with_for_update()
            ).first()
            owner = session.get(SqlUser, (current_workspace_id(), invitation.owner_id))
            if (
                invitation.used_at is not None
                or invitation.expires_at <= now
                or owner is None
                or owner.deleted_at is not None
                or owner.account_generation != invitation.owner_generation
            ):
                raise TeamError("This invitation is invalid or expired.")
            if (
                user is None
                or user.deleted_at is not None
                or not user.email_verified_at
                or user.email != invitation.email
            ):
                raise TeamError("Sign in with the invited email and verify it before joining.")
            if user_id == invitation.owner_id or seat_for_user(session, user_id):
                raise TeamError("This account already belongs to a paid team.")
            own = session.get(SqlBillingAccount, (current_workspace_id(), user_id))
            pending = session.get(SqlBillingCheckout, (current_workspace_id(), user_id))
            if (own and own.seat_status in {"active", "past_due"}) or pending is not None:
                raise TeamError(
                    "Resolve your existing subscription or checkout before joining a team."
                )
            if (
                account.seat_status != "active"
                or not account.period_end
                or account.period_end <= now
            ):
                raise TeamError("This team's subscription is not active.")
            if 1 + len(self._members(session, invitation.owner_id)) >= account.seats:
                raise TeamError("This team has no available paid seats.")
            stale = session.get(SqlBillingSeat, (current_workspace_id(), user_id))
            if stale is not None:
                session.delete(stale)
                session.flush()
            session.add(
                SqlBillingSeat(
                    user_id=user_id,
                    user_generation=user.account_generation,
                    owner_id=invitation.owner_id,
                    owner_generation=owner.account_generation,
                    generation=uuid.uuid4().hex,
                    joined_at=now,
                )
            )
            invitation.used_at = now
            return invitation.owner_id

        return run_write_transaction(self._write, "accept_invitation", write)

    def remove(self, caller: str, user_id: str) -> None:
        def write(session: Session) -> None:
            seat = session.get(SqlBillingSeat, (current_workspace_id(), user_id))
            if seat is None:
                raise TeamError("Team member not found.")
            self._owner(session, seat.owner_id)
            if caller not in {seat.owner_id, user_id}:
                raise TeamError("Only the owner or the member can remove this seat.")
            result = session.execute(
                delete(SqlBillingSeat).where(
                    SqlBillingSeat.workspace_id == current_workspace_id(),
                    SqlBillingSeat.user_id == user_id,
                    SqlBillingSeat.owner_id == seat.owner_id,
                    SqlBillingSeat.generation == seat.generation,
                )
            )
            if getattr(result, "rowcount", 0) != 1:
                raise TeamError("Membership changed. Refresh the team and retry.")

        run_write_transaction(self._write, "remove_member", write)

    def revoke_invite(self, owner_id: str, invitation_id: str) -> None:
        def write(session: Session) -> None:
            self._owner(session, owner_id)
            invitation = session.get(SqlBillingInvite, (current_workspace_id(), invitation_id))
            if invitation is None or invitation.owner_id != owner_id:
                raise TeamError("Invitation not found.")
            invitation.used_at = int(self._clock())

        run_write_transaction(self._write, "revoke_invitation", write)

    def reconcile_capacity(self, owner_id: str) -> None:
        """External seat reductions revoke newest assignments and excess invitations."""

        def write(session: Session) -> None:
            account = self._owner(session, owner_id)
            members = self._members(session, owner_id)
            keep = max(0, account.seats - 1)
            for member in members[keep:]:
                session.delete(member)
            remaining = max(0, keep - len(members))
            for invitation in self._invites(session, owner_id)[remaining:]:
                invitation.used_at = int(self._clock())

        run_write_transaction(self._write, "reconcile_seat_capacity", write)
