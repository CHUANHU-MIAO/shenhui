"""0002 customer core V1.3: columns, tables, backfill, and regular indexes.

This revision is PostgreSQL-only. Existing duplicate customer names or tax
numbers are deliberately left intact; 0003 audits them before adding partial
unique indexes.

D15: ``std_name`` / ``tax_no`` are backfilled in Python by calling the same
``domain.masterdata.name_key`` / ``tax_no_key`` helpers the ORM write path
uses.  SQL cannot reproduce those rules on PostgreSQL 15 in the C locale:
``[[:space:]]`` only matches ASCII whitespace (U+001C–U+001F, U+0085,
U+1680, U+2028, U+2029 survive), ``btrim`` only strips U+0020, and
``upper('ß')`` stays ``ß`` instead of ``SS``.  Keeping the backfill and the
session hook on one code path is what makes 0003's duplicate audit
equivalent to what ``before_update`` will recompute later.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from domain.masterdata import name_key, tax_no_key

# revision identifiers, used by Alembic.
revision: str = "0002_customer_core_v13"
down_revision: Union[str, None] = "0001_baseline_current_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# One round-trip per batch; keeps memory bounded on large legacy databases.
BACKFILL_BATCH_SIZE = 500


def _backfill_customer_keys(bind) -> None:
    """Recompute std_name / tax_no with the ORM's own normalization rules.

    Keyset pagination + executemany keeps memory flat on large legacy
    databases; the whole backfill still runs inside the revision transaction.
    """
    last_id = 0
    while True:
        rows = bind.execute(
            sa.text(
                "SELECT id, name, credit_code FROM customers"
                " WHERE id > :last_id ORDER BY id LIMIT :limit"
            ),
            {"last_id": last_id, "limit": BACKFILL_BATCH_SIZE},
        ).all()
        if not rows:
            break
        _flush_key_batch(
            bind,
            [
                {
                    "id": row.id,
                    "std_name": name_key(row.name),
                    "tax_no": tax_no_key(row.credit_code),
                }
                for row in rows
            ],
        )
        last_id = rows[-1].id


def _flush_key_batch(bind, batch) -> None:
    bind.execute(
        sa.text(
            "UPDATE customers"
            " SET std_name = :std_name, tax_no = :tax_no"
            " WHERE id = :id"
        ),
        batch,
    )


def upgrade() -> None:
    # ------------------------------------------------------------------
    # customers: V1.3 fields. std_name starts nullable so old rows can be
    # backfilled before the NOT NULL constraint is applied.
    # ------------------------------------------------------------------
    op.add_column("customers", sa.Column("std_name", sa.String(length=255)))
    op.add_column("customers", sa.Column("tax_no", sa.String(length=32)))
    op.add_column("customers", sa.Column("region_code", sa.String(length=32)))
    op.add_column(
        "customers",
        sa.Column(
            "stage", sa.String(length=16), nullable=False,
            server_default=sa.text("'线索'"),
        ),
    )
    op.add_column(
        "customers",
        sa.Column(
            "pool_status", sa.String(length=16), nullable=False,
            server_default=sa.text("'private'"),
        ),
    )
    op.add_column("customers", sa.Column("release_reason", sa.String(length=32)))
    op.add_column("customers", sa.Column("last_followup_at", sa.DateTime()))
    op.add_column("customers", sa.Column("last_deal_date", sa.Date()))
    op.add_column(
        "customers",
        sa.Column(
            "is_deleted", sa.Boolean(), nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column("customers", sa.Column("deleted_at", sa.DateTime()))

    # ------------------------------------------------------------------
    # customer_transfers: department-level transfer audit.
    # ------------------------------------------------------------------
    op.add_column(
        "customer_transfers",
        sa.Column("from_dept_id", sa.Integer(), nullable=True),
    )
    op.add_column(
        "customer_transfers",
        sa.Column("to_dept_id", sa.Integer(), nullable=True),
    )
    op.add_column("customer_transfers", sa.Column("note", sa.Text()))
    op.create_foreign_key(
        "fk_customer_transfers_from_dept_id_depts",
        "customer_transfers", "depts", ["from_dept_id"], ["id"],
    )
    op.create_foreign_key(
        "fk_customer_transfers_to_dept_id_depts",
        "customer_transfers", "depts", ["to_dept_id"], ["id"],
    )

    # ------------------------------------------------------------------
    # New V1.3 customer modules.
    # ------------------------------------------------------------------
    op.create_table(
        "customer_co_owners",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("customer_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column(
            "status", sa.String(length=16), nullable=False,
            server_default=None,
        ),
        sa.Column("added_by", sa.Integer(), nullable=True),
        sa.Column("added_at", sa.DateTime(), nullable=False),
        sa.Column("removed_by", sa.Integer(), nullable=True),
        sa.Column("removed_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["customer_id"], ["customers.id"]),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.ForeignKeyConstraint(["added_by"], ["users.id"]),
        sa.ForeignKeyConstraint(["removed_by"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_table(
        "customer_stage_history",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("customer_id", sa.Integer(), nullable=False),
        sa.Column("from_stage", sa.String(length=16), nullable=True),
        sa.Column("to_stage", sa.String(length=16), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("operator_id", sa.Integer(), nullable=True),
        sa.Column("operator_name", sa.String(length=64), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["customer_id"], ["customers.id"]),
        sa.ForeignKeyConstraint(["operator_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_table(
        "customer_recycle_candidates",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("customer_id", sa.Integer(), nullable=False),
        sa.Column("trigger_type", sa.String(length=32), nullable=False),
        sa.Column("due_at", sa.DateTime(), nullable=True),
        sa.Column("review_result", sa.String(length=16), nullable=False),
        sa.Column("reviewer_id", sa.Integer(), nullable=True),
        sa.Column("reviewer_name", sa.String(length=64), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(), nullable=True),
        sa.Column("new_deadline", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["customer_id"], ["customers.id"]),
        sa.ForeignKeyConstraint(["reviewer_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_table(
        "customer_relations",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("customer_a_id", sa.Integer(), nullable=False),
        sa.Column("customer_b_id", sa.Integer(), nullable=False),
        sa.Column("relation_desc", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("removed_by", sa.Integer(), nullable=True),
        sa.Column("removed_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint(
            "customer_a_id < customer_b_id",
            name="ck_customer_relations_order",
        ),
        sa.ForeignKeyConstraint(["customer_a_id"], ["customers.id"]),
        sa.ForeignKeyConstraint(["customer_b_id"], ["customers.id"]),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"]),
        sa.ForeignKeyConstraint(["removed_by"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_table(
        "permission_grants",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("subject_type", sa.String(length=16), nullable=False),
        sa.Column("subject_id", sa.Integer(), nullable=False),
        sa.Column("permission_code", sa.String(length=64), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("expire_at", sa.DateTime(), nullable=True),
        sa.Column("granted_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["granted_by"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "subject_type", "subject_id", "permission_code",
            name="uq_permission_grant_subject",
        ),
    )

    op.create_table(
        "export_logs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("module", sa.String(length=32), nullable=False),
        sa.Column("filter_snapshot", sa.Text(), nullable=True),
        sa.Column("field_scope", sa.Text(), nullable=True),
        sa.Column("row_count", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_table(
        "notification_logs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("channel", sa.String(length=16), nullable=False),
        sa.Column("event", sa.String(length=32), nullable=False),
        sa.Column("object_type", sa.String(length=32), nullable=True),
        sa.Column("object_id", sa.String(length=64), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("sent_at", sa.DateTime(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("retry_count", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_table(
        "health_rule_config",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("dept_id", sa.Integer(), nullable=True),
        sa.Column("dimension", sa.String(length=32), nullable=False),
        sa.Column("weight", sa.Numeric(precision=8, scale=2), nullable=False),
        sa.Column("threshold", sa.Numeric(precision=8, scale=2), nullable=True),
        sa.Column("level_boundary", sa.String(length=64), nullable=True),
        sa.Column("updated_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["dept_id"], ["depts.id"]),
        sa.ForeignKeyConstraint(["updated_by"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "dept_id", "dimension",
            name="uq_health_rule_dept_dimension",
        ),
    )

    # ------------------------------------------------------------------
    # Backfill. std_name/tax_no go through Python (see _backfill_customer_keys
    # and the D15 note in the module docstring); the remaining legacy columns
    # are plain SQL because they carry no normalization semantics.
    # ------------------------------------------------------------------
    _backfill_customer_keys(op.get_bind())
    op.get_bind().exec_driver_sql(
        """
        UPDATE customers
        SET stage = '线索',
            pool_status = CASE
                WHEN claim_status = '总经理锁定' THEN 'locked'
                WHEN pool = 'public' THEN 'public'
                ELSE 'private'
            END,
            is_deleted = false
        """
    )
    op.get_bind().exec_driver_sql(
        """
        UPDATE customers AS c
        SET last_followup_at = GREATEST(
            c.last_followup_date::timestamp,
            (
                SELECT MAX(f.follow_date)::timestamp
                FROM customer_followups AS f
                WHERE f.customer_id = c.id
                  AND COALESCE(f.status, 'active') <> 'deleted'
            )
        )
        """
    )
    op.alter_column("customers", "std_name", existing_type=sa.String(255), nullable=False)

    # ------------------------------------------------------------------
    # Customer indexes.
    # ------------------------------------------------------------------
    op.create_index("ix_customers_stage", "customers", ["stage"])
    op.create_index("ix_customers_pool_status", "customers", ["pool_status"])
    op.create_index("ix_customers_is_deleted", "customers", ["is_deleted"])
    op.create_index(
        "ix_customers_scope", "customers",
        ["pool_status", "dept_id", "owner_id", "stage"],
    )
    op.create_index(
        "ix_customers_region_stage", "customers",
        ["region_code", "stage"],
    )

    # Customer co-owner indexes. The active-pair unique index is added in 0003.
    op.create_index(
        "ix_customer_co_owners_customer_id",
        "customer_co_owners", ["customer_id"],
    )
    op.create_index(
        "ix_customer_co_owners_user_id",
        "customer_co_owners", ["user_id"],
    )
    op.create_index(
        "ix_customer_co_owners_status",
        "customer_co_owners", ["status"],
    )
    op.create_index(
        "ix_customer_co_owners_user_status",
        "customer_co_owners", ["user_id", "status"],
    )

    op.create_index(
        "ix_customer_stage_history_customer_created",
        "customer_stage_history", ["customer_id", "created_at"],
    )
    op.create_index(
        "ix_customer_recycle_candidates_customer_id",
        "customer_recycle_candidates", ["customer_id"],
    )
    op.create_index(
        "ix_customer_recycle_candidates_review_result",
        "customer_recycle_candidates", ["review_result"],
    )
    op.create_index(
        "ix_customer_recycle_candidates_customer_review_due",
        "customer_recycle_candidates",
        ["customer_id", "review_result", "due_at"],
    )
    op.create_index(
        "ix_customer_relations_status",
        "customer_relations", ["status"],
    )
    op.create_index(
        "ix_customer_relations_a_status",
        "customer_relations", ["customer_a_id", "status"],
    )
    op.create_index(
        "ix_customer_relations_b_status",
        "customer_relations", ["customer_b_id", "status"],
    )

    op.create_index(
        "ix_permission_grants_code",
        "permission_grants", ["permission_code"],
    )
    op.create_index(
        "ix_export_logs_user_created",
        "export_logs", ["user_id", "created_at"],
    )
    op.create_index(
        "ix_notification_logs_status",
        "notification_logs", ["status"],
    )
    op.create_index(
        "ix_notification_logs_user_sent",
        "notification_logs", ["user_id", "sent_at"],
    )
    op.create_index(
        "ix_health_rule_config_dept_id",
        "health_rule_config", ["dept_id"],
    )


def downgrade() -> None:
    """Rollback V1.3 customer structure.

    Data written to the new columns/tables is lost. Existing legacy customer
    columns remain untouched.
    """
    # New-table indexes are removed automatically with their tables. Drop
    # explicit indexes on retained tables first.
    op.drop_index("ix_health_rule_config_dept_id", table_name="health_rule_config")
    op.drop_index("ix_notification_logs_user_sent", table_name="notification_logs")
    op.drop_index("ix_notification_logs_status", table_name="notification_logs")
    op.drop_index("ix_export_logs_user_created", table_name="export_logs")
    op.drop_index("ix_permission_grants_code", table_name="permission_grants")
    op.drop_index("ix_customer_relations_b_status", table_name="customer_relations")
    op.drop_index("ix_customer_relations_a_status", table_name="customer_relations")
    op.drop_index("ix_customer_relations_status", table_name="customer_relations")
    op.drop_index(
        "ix_customer_recycle_candidates_customer_review_due",
        table_name="customer_recycle_candidates",
    )
    op.drop_index(
        "ix_customer_recycle_candidates_review_result",
        table_name="customer_recycle_candidates",
    )
    op.drop_index(
        "ix_customer_recycle_candidates_customer_id",
        table_name="customer_recycle_candidates",
    )
    op.drop_index(
        "ix_customer_stage_history_customer_created",
        table_name="customer_stage_history",
    )
    op.drop_index(
        "ix_customer_co_owners_user_status",
        table_name="customer_co_owners",
    )
    op.drop_index(
        "ix_customer_co_owners_status",
        table_name="customer_co_owners",
    )
    op.drop_index(
        "ix_customer_co_owners_user_id",
        table_name="customer_co_owners",
    )
    op.drop_index(
        "ix_customer_co_owners_customer_id",
        table_name="customer_co_owners",
    )

    op.drop_table("health_rule_config")
    op.drop_table("notification_logs")
    op.drop_table("export_logs")
    op.drop_table("permission_grants")
    op.drop_table("customer_relations")
    op.drop_table("customer_recycle_candidates")
    op.drop_table("customer_stage_history")
    op.drop_table("customer_co_owners")

    op.drop_constraint(
        "fk_customer_transfers_to_dept_id_depts",
        "customer_transfers", type_="foreignkey",
    )
    op.drop_constraint(
        "fk_customer_transfers_from_dept_id_depts",
        "customer_transfers", type_="foreignkey",
    )
    op.drop_column("customer_transfers", "note")
    op.drop_column("customer_transfers", "to_dept_id")
    op.drop_column("customer_transfers", "from_dept_id")

    op.drop_index("ix_customers_region_stage", table_name="customers")
    op.drop_index("ix_customers_scope", table_name="customers")
    op.drop_index("ix_customers_is_deleted", table_name="customers")
    op.drop_index("ix_customers_pool_status", table_name="customers")
    op.drop_index("ix_customers_stage", table_name="customers")

    op.drop_column("customers", "deleted_at")
    op.drop_column("customers", "is_deleted")
    op.drop_column("customers", "last_deal_date")
    op.drop_column("customers", "last_followup_at")
    op.drop_column("customers", "release_reason")
    op.drop_column("customers", "pool_status")
    op.drop_column("customers", "stage")
    op.drop_column("customers", "region_code")
    op.drop_column("customers", "tax_no")
    op.drop_column("customers", "std_name")