"""Paid team assignments, email-bound invitations and member usage attribution."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "bt20261108a1"
down_revision = "d0e1f2a3b4c5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "funded_trial_charges", sa.Column("actor_user_id", sa.String(128), nullable=True)
    )
    op.create_table(
        "billing_seats",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("user_id", sa.String(128), nullable=False),
        sa.Column("owner_id", sa.String(128), nullable=False),
        sa.Column("user_generation", sa.String(32), nullable=False),
        sa.Column("owner_generation", sa.String(32), nullable=False),
        sa.Column("generation", sa.String(32), nullable=False),
        sa.Column("joined_at", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "user_id"),
    )
    op.create_index("ix_billing_seats_owner_id", "billing_seats", ["owner_id"])
    op.create_table(
        "billing_invites",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("owner_id", sa.String(128), nullable=False),
        sa.Column("owner_generation", sa.String(32), nullable=False),
        sa.Column("email", sa.String(254), nullable=False),
        sa.Column("created_at", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.Integer(), nullable=False),
        sa.Column("used_at", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("workspace_id", "token_hash"),
    )
    op.create_index("ix_billing_invites_owner_id", "billing_invites", ["owner_id"])


def downgrade() -> None:
    op.drop_table("billing_invites")
    op.drop_table("billing_seats")
    with op.batch_alter_table("funded_trial_charges") as batch:
        batch.drop_column("actor_user_id")
