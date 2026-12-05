"""0005 customer std_name: re-normalize with the table 7-1 rules.

PostgreSQL-only revision（AGENTS §6.2）。D29 修复：``name_key`` 按 V1.3 表7-1
补齐「去括号、去后缀（有限公司/集团）」后，**已入库的 ``std_name`` 全部是用旧口径
算的**，与运行期 ``before_insert``/``before_update`` 钩子不再同口径。本 revision
把全表 ``std_name`` 用同一个 Python 函数重算一遍，并在重建唯一索引前 fail-closed
审计重复（风格照 0003：不自动合并业务数据，只报错并给人工处理指引）。

为什么要重算（后果，而不是洁癖）
--------------------------------
``std_name`` 上是部分唯一索引 ``ux_customers_std_name_active``。旧口径下
「申辉有限公司」与「申辉集团」是两个不同的键，可以同时存在；新口径下两者归一到
同一个键。若不重算：

* 查重（``utils.customer_duplicate``）按新口径查不到旧行 → 漏判重复；
* 编辑旧行时 ``before_update`` 用新口径重算 → 直接 23505（D15 的同类失效）。

执行顺序与失败处理
------------------
1. 读库内 ``settings``（``crm_dup_name_suffixes`` / ``crm_dup_strip_brackets``），
   与运行期同一配置源；归一本身仍走 Python（``domain.masterdata``），
   **不在 SQL 里复刻规则**（D15 的教训）。
2. 先 DROP 唯一索引：批量重算期间不可能出现"中间态撞索引"，把"是否干净"交给
   第 4 步的审计判定，而不是靠逐行 UPDATE 时的偶然顺序。
3. 逐批（500 行/批）用 ``name_key`` 重算 ``std_name``（含已删除行：它们虽然不在
   部分索引里，但一旦被恢复/编辑同样要按新口径命中）。
4. 审计 ``is_deleted = false`` 行在**新值**上是否仍有重复（名称、税号；税号口径
   未变，但一并复核更省事）：有重复 → RAISE EXCEPTION，整个 revision 事务回滚，
   旧索引与旧数据原样保留（fail-closed）。人工处理指引：合并或逻辑删除重复客户
   （`UPDATE customers SET is_deleted = true, deleted_at = now() WHERE ...`）后重试。
5. 重建与 0003 完全一致的部分唯一索引。

downgrade 说明（AGENTS §6.6）
-----------------------------
``downgrade`` 用 pre-0005 口径（``name_key_with(name, suffixes=(), strip_brackets=False)``，
即 NFKC + 去空白 + 去边缘标点）重算 ``std_name`` 并重建索引；**数据丢失风险**：
升级期间按新口径合并过的信息（例如两行"申辉有限公司"/"申辉集团"共存的场景）在
降级后仍按旧口径各自成键，不会自动拆回——降级只保证旧代码能重新算出与库里一致
的 ``std_name``，不保证业务语义恢复。降级同样先审计后建索引。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from domain.masterdata import (NAME_STRIP_BRACKETS_SETTING, NAME_SUFFIXES_SETTING,
                               name_key_with, resolve_name_rules)

# revision identifiers, used by Alembic.
revision: str = "0005_customer_name_key"
down_revision: Union[str, None] = "0004_customer_pool_semantics"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 一批一次往返；大表上内存保持平坦（与 0002 的回填同一策略）。
BACKFILL_BATCH_SIZE = 500

STD_NAME_INDEX = "ux_customers_std_name_active"

# 审计与索引谓词必须完全一致，否则"审计通过"仍可能建不出索引（0003 的既有教训）。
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
            MESSAGE = '客户标准化名称（新归一规则）存在重复，0005 已停止且未改动任何数据。'
                   || '请人工确认并合并/逻辑删除重复客户后重试：' || duplicate_names;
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
            MESSAGE = '客户税号存在重复，0005 已停止且未改动任何数据。'
                   || '请人工确认并合并/逻辑删除重复客户后重试：' || duplicate_tax_nos;
    END IF;
END
$$;
"""


def _read_setting(bind, key):
    """读库内系统设置（与运行期同一个配置源）。

    读不到（表还没建好等极端情况）返回 None → 用模块默认值，不会因此失败。
    """
    try:
        row = bind.execute(
            sa.text("SELECT value FROM settings WHERE key = :key"),
            {"key": key},
        ).first()
    except Exception:  # noqa: BLE001 —— 配置读不到就用默认值，不让迁移失败
        return None
    return row[0] if row else None


def _recompute_std_names(bind, suffixes, strip_brackets) -> int:
    """按给定规则重算全部 ``std_name``（含已删除行），返回处理行数。"""
    last_id, total = 0, 0
    while True:
        rows = bind.execute(
            sa.text(
                "SELECT id, name FROM customers"
                " WHERE id > :last_id ORDER BY id LIMIT :limit"
            ),
            {"last_id": last_id, "limit": BACKFILL_BATCH_SIZE},
        ).all()
        if not rows:
            return total
        bind.execute(
            sa.text("UPDATE customers SET std_name = :std_name WHERE id = :id"),
            [
                {
                    "id": row.id,
                    "std_name": name_key_with(row.name, suffixes, strip_brackets),
                }
                for row in rows
            ],
        )
        total += len(rows)
        last_id = rows[-1].id


def _recreate_std_name_index() -> None:
    """重建与 0003 定义完全一致的部分唯一索引（alembic check 必须无差异）。"""
    op.create_index(
        STD_NAME_INDEX,
        "customers",
        ["std_name"],
        unique=True,
        postgresql_where=sa.text("is_deleted = false"),
    )


def upgrade() -> None:
    bind = op.get_bind()
    rules = resolve_name_rules(
        _read_setting(bind, NAME_SUFFIXES_SETTING),
        _read_setting(bind, NAME_STRIP_BRACKETS_SETTING),
    )

    # 1) 先摘掉唯一索引：重算期间的"是否干净"由审计判定，不依赖 UPDATE 顺序。
    op.drop_index(STD_NAME_INDEX, table_name="customers")

    # 2) 用运行期同一个 Python 函数重算（一致传播是 D15/D29 修法的目的）：
    #    运行期 name_key(name) == name_key_with(name, rules["suffixes"], rules["strip_brackets"])。
    _recompute_std_names(bind, rules["suffixes"], rules["strip_brackets"])

    # 3) fail-closed 审计（有重复则抛错，整个 revision 事务回滚）。
    bind.execute(sa.text(DUPLICATE_AUDIT_SQL))

    # 4) 重建索引。
    _recreate_std_name_index()


def downgrade() -> None:
    bind = op.get_bind()
    op.drop_index(STD_NAME_INDEX, table_name="customers")
    # 回到 pre-0005 口径：不 bracket、不剥后缀（name_key_with 的两个默认参数）。
    _recompute_std_names(bind, suffixes=(), strip_brackets=False)
    bind.execute(sa.text(DUPLICATE_AUDIT_SQL))
    _recreate_std_name_index()
