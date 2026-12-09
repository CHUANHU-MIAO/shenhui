"""0016 notification read state: ``notification_logs.read_at`` + user read index.

一期站内待办从“只读列表”升级为“可标记已读”：

1. ``read_at``：可空时间戳，``NULL`` 表示未读；邮件副本不使用该列。
2. ``ix_notification_logs_user_read (user_id, read_at)``：支撑「本人未读」角标
   与 ``unread=1`` 筛选（``channel = 'inapp' AND read_at IS NULL``）。
3. 幂等补一条系统设置 ``notification_email_enabled = '0'``：一期邮件默认关闭。
   已存在同键时不覆盖（管理员显式开过的话保持原值）。

PostgreSQL-only。列与索引全部写成 ``IF NOT EXISTS``，因此对「结构已由
``db.create_all()`` 建出该列/索引」的库也可安全重跑（见
``migrations/versioning.py`` 的 STAMP_SAFE 约定）。

``downgrade()`` 删除索引与列；已写入的已读时间会随之丢失。开关设置行不删除
（配置数据，非结构；回滚后由 ``get_setting`` 的默认值继续按关闭处理）。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0016_notification_read_at"
down_revision: Union[str, None] = "0015_customer_pool_dept_check"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


COLUMN_SQL = """
ALTER TABLE notification_logs
    ADD COLUMN IF NOT EXISTS read_at TIMESTAMP WITHOUT TIME ZONE;
"""

INDEX_SQL = """
CREATE INDEX IF NOT EXISTS ix_notification_logs_user_read
    ON notification_logs (user_id, read_at);
"""

SETTING_SQL = """
INSERT INTO settings (key, value, updated_at)
VALUES ('notification_email_enabled', '0', now())
ON CONFLICT (key) DO NOTHING;
"""

DOWNGRADE_SQL = """
DROP INDEX IF EXISTS ix_notification_logs_user_read;
ALTER TABLE notification_logs
    DROP COLUMN IF EXISTS read_at;
"""


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(COLUMN_SQL))
    bind.execute(sa.text(INDEX_SQL))
    bind.execute(sa.text(SETTING_SQL))


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(DOWNGRADE_SQL))
