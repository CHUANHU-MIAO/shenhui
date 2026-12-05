"""0003 customer integrity: audit duplicates, then add partial unique indexes.

PostgreSQL-only revision. Duplicate customer names or tax numbers are never
merged or deleted automatically; the migration stops with a diagnostic and
requires a deliberate data cleanup before retrying.

The audit must use exactly the same row predicate as the index it guards,
otherwise a "clean" audit can still fail index creation (or let dirty rows
through).  For tax_no the predicate is ``tax_no IS NOT NULL``: after 0002's
Python backfill an empty tax number is stored as NULL, and a stored ``''``
would still be a value the unique index has to police.  Do not reintroduce a
``btrim(tax_no) <> ''`` filter here — that was a second, divergent rule.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0003_customer_integrity"
down_revision: Union[str, None] = "0002_customer_core_v13"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


DUPLICATE_AUDIT_SQL = r"""
DO $$
DECLARE
    duplicate_names text;
    duplicate_tax_nos text;
BEGIN
    SELECT string_agg(
               format('%s (%s 条)', std_name, duplicate_count),
               '; ' ORDER BY std_name
           )
      INTO duplicate_names
      FROM (
          SELECT std_name, count(*) AS duplicate_count
            FROM customers
           WHERE is_deleted = false
           GROUP BY std_name
          HAVING count(*) > 1
      ) AS duplicates;

    IF duplicate_names IS NOT NULL THEN
        RAISE EXCEPTION USING
            ERRCODE = '23505',
            MESSAGE = '客户标准化名称存在重复，0003 已停止。请人工确认并合并/逻辑删除重复客户后重试：' || duplicate_names;
    END IF;

    SELECT string_agg(
               format('%s (%s 条)', tax_no, duplicate_count),
               '; ' ORDER BY tax_no
           )
      INTO duplicate_tax_nos
      FROM (
          SELECT tax_no, count(*) AS duplicate_count
            FROM customers
           WHERE is_deleted = false
             AND tax_no IS NOT NULL
           GROUP BY tax_no
          HAVING count(*) > 1
      ) AS duplicates;

    IF duplicate_tax_nos IS NOT NULL THEN
        RAISE EXCEPTION USING
            ERRCODE = '23505',
            MESSAGE = '客户税号存在重复，0003 已停止。请人工确认并合并/逻辑删除重复客户后重试：' || duplicate_tax_nos;
    END IF;
END
$$;
"""


def upgrade() -> None:
    # Fail closed on legacy duplicate master data before enforcing uniqueness.
    # Use sa.text() rather than exec_driver_sql(): psycopg3 rewrites "%s" into
    # "$1" on driver-level execution even without parameters, which would
    # garble the format() placeholders in the diagnostic message.
    op.get_bind().execute(sa.text(DUPLICATE_AUDIT_SQL))

    op.create_index(
        "ux_customers_std_name_active",
        "customers",
        ["std_name"],
        unique=True,
        postgresql_where=sa.text("is_deleted = false"),
    )
    op.create_index(
        "ux_customers_tax_no_active",
        "customers",
        ["tax_no"],
        unique=True,
        postgresql_where=sa.text(
            "is_deleted = false AND tax_no IS NOT NULL"
        ),
    )
    op.create_index(
        "ux_customer_co_owners_active",
        "customer_co_owners",
        ["customer_id", "user_id"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )
    op.create_index(
        "ux_customer_relations_active_pair",
        "customer_relations",
        ["customer_a_id", "customer_b_id"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )


def downgrade() -> None:
    op.drop_index(
        "ux_customer_relations_active_pair",
        table_name="customer_relations",
    )
    op.drop_index(
        "ux_customer_co_owners_active",
        table_name="customer_co_owners",
    )
    op.drop_index("ux_customers_tax_no_active", table_name="customers")
    op.drop_index("ux_customers_std_name_active", table_name="customers")