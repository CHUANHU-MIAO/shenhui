"""0025 archive management + dept leader backfill.

Creates the archive workbench table (file entities reuse attachments/file_shares)
and backfills ``depts.leader_id`` for departments that already have an active
"部门经理" account (部门经理 = 部门负责人, 2026-12-14 客户裁定).

All DDL uses idempotent native PostgreSQL SQL so create_all / stamped databases
can safely reach this revision. ``downgrade()`` drops the archives table and
leaves dept leader assignments untouched (data backfill rollback is not
destructive on leader_id; only the new archive table is removed).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0025_archive_management"
down_revision: Union[str, None] = "0024_user_login_lock"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


UPGRADE_SQL = """
CREATE TABLE IF NOT EXISTS archives (
    id SERIAL PRIMARY KEY,
    archive_no VARCHAR(32) NOT NULL UNIQUE,
    title VARCHAR(255) NOT NULL,
    category VARCHAR(64),
    owner_id INTEGER,
    owner_name VARCHAR(64),
    dept_id INTEGER,
    remark TEXT,
    status VARCHAR(16) DEFAULT '有效',
    created_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now(),
    updated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now()
);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint c
          JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
         WHERE c.conrelid = 'archives'::regclass
           AND c.confrelid = 'users'::regclass
           AND c.contype = 'f'
           AND a.attname = 'owner_id'
    ) THEN
        ALTER TABLE archives
            ADD CONSTRAINT fk_archives_owner_id
            FOREIGN KEY (owner_id) REFERENCES users (id);
    END IF;
END
$$;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint c
          JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
         WHERE c.conrelid = 'archives'::regclass
           AND c.confrelid = 'depts'::regclass
           AND c.contype = 'f'
           AND a.attname = 'dept_id'
    ) THEN
        ALTER TABLE archives
            ADD CONSTRAINT fk_archives_dept_id
            FOREIGN KEY (dept_id) REFERENCES depts (id);
    END IF;
END
$$;

CREATE INDEX IF NOT EXISTS ix_archives_category ON archives (category);
CREATE INDEX IF NOT EXISTS ix_archives_owner_id ON archives (owner_id);
CREATE INDEX IF NOT EXISTS ix_archives_dept_id ON archives (dept_id);
CREATE INDEX IF NOT EXISTS ix_archives_status ON archives (status);
CREATE INDEX IF NOT EXISTS ix_archives_created_at ON archives (created_at);

UPDATE depts d
   SET leader_id = m.user_id
  FROM (
        SELECT DISTINCT ON (u.dept_id) u.dept_id, u.id AS user_id
          FROM users u
          JOIN roles r ON r.id = u.role_id
         WHERE r.name = '部门经理'
           AND u.status = '启用'
           AND u.dept_id IS NOT NULL
         ORDER BY u.dept_id, u.id
       ) m
 WHERE d.id = m.dept_id
   AND d.leader_id IS NULL;
"""

DOWNGRADE_SQL = """
DROP TABLE IF EXISTS archives;
"""


def upgrade() -> None:
    op.get_bind().execute(sa.text(UPGRADE_SQL))


def downgrade() -> None:
    op.get_bind().execute(sa.text(DOWNGRADE_SQL))
