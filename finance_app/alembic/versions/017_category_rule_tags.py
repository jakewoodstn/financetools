"""Category rule tags and one-rule-per-payee uniqueness.

Revision ID: 017_category_rule_tags
Revises: 016_import_stale_settings
Create Date: 2026-11-29
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "017_category_rule_tags"
down_revision: Union[str, None] = "016_import_stale_settings"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "category_rule_tags",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("category_rule_id", sa.Integer(), nullable=False),
        sa.Column("tagged_event_id", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["category_rule_id"], ["category_rules.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["tagged_event_id"], ["tagged_events.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "category_rule_id",
            "tagged_event_id",
            name="uq_category_rule_tags_rule_tag",
        ),
    )
    op.create_index(
        "ix_category_rules_payee_id",
        "category_rules",
        ["payee_id"],
        unique=True,
    )
    # Seed rule tags from approved history (most-used tags per payee, top 3).
    op.execute(
        sa.text(
            """
            INSERT INTO category_rule_tags (category_rule_id, tagged_event_id)
            SELECT cr.id, ranked.tagged_event_id
            FROM category_rules cr
            JOIN LATERAL (
                SELECT tte.tagged_event_id, count(*) AS uses
                FROM bank_transactions bt
                JOIN transaction_tagged_events tte
                  ON tte.bank_transaction_id = bt.id
                 AND tte.category_split_detail_id IS NULL
                WHERE bt.payee_id = cr.payee_id
                  AND bt.category_status = -1
                  AND bt.spending_category_id = cr.spending_category_id
                GROUP BY tte.tagged_event_id
                ORDER BY uses DESC, tte.tagged_event_id
                LIMIT 3
            ) ranked ON true
            ON CONFLICT DO NOTHING
            """
        )
    )


def downgrade() -> None:
    op.drop_index("ix_category_rules_payee_id", table_name="category_rules")
    op.drop_table("category_rule_tags")
