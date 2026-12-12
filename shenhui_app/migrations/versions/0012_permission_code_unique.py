"""0012 权限码治理：编码格式库级 CHECK + 唯一约束幂等复核（PK-02）。

依据
----
`docs/archive/施工包-权限与数据范围-V1.3.md` §PK-02「权限码治理」（客户清单 **B17** /
**C8**）：权限串要有**唯一性 + 格式校验**，并且"拼错就放行"必须堵死。

为什么不是 ``permissions`` 表加 ``UNIQUE(code)``
----------------------------------------------
读者若照 B17 的原文去找 ``permissions`` 表，会发现那是不可能的：

1. ``permissions``（`models.Permission`）是**部门 × 模块 × 动作矩阵**
   （``dept_id, module, action, allowed``），**没有 ``code`` 列**；
2. 即使按 ``module || '.' || action`` 派生一个 ``code``，同一个权限码按部门
   重复出现也是**合法且必需**的（每个部门都要有自己的 ``customer/view`` 行），
   ``UNIQUE(code)`` 会直接毁掉矩阵；
3. 连 ``(dept_id, module, action)`` 都不能"先去重再加唯一约束"：
   ``dept_id`` 可空，而 PG 的 ``UNIQUE`` 认为 NULL 互不相等，因此旧库里
   ``dept_id IS NULL`` + 同一 ``(module, action)`` 的**角色层**行（``role_id``
   是"仅为兼容旧库"的遗留列）可以合法地有多行，去重会删掉真实数据；
4. PK-02 的「改动范围」已明确：权限码只存在于 Python 常量时，"唯一 + 格式"
   落在**应用层校验**，**不要为此新建一张表**；客户清单 C8 也裁定一期保持
   **闭集**（`domain/context.py::PermissionCode` + 显式登记的
   ``agent.customer_agent``），不开放客户自定义新增。

因此本 revision 把「唯一 + 格式」落在**唯一真正存权限码的表**
``permission_grants`` 上：

- **唯一**：``uq_permission_grant_subject``
  = ``UNIQUE(subject_type, subject_id, permission_code)`` —— 同一主体（角色 /
  部门 / 个人）+ 同一权限码只允许一行。这条约束由 **0002** 建立（本表也归 0002
  所有，其 downgrade 会整表 drop），0012 只做**幂等复核**：先检出/清理重复行，
  再按 ``pg_constraint`` 判重后补建 —— 用于"约束被人工删掉 / 历史库漏建"的库。
- **格式**：``ck_permission_grants_code_format``
  = ``CHECK (permission_code ~ '^[a-z_]+(\\.[a-z_]+){1,2}$')`` —— 与
  `domain.context.CODE_PATTERN` 逐字同源（**段数 2～3**：现有 14 个编码里有
  8 个三段码 ``customer.view.dept`` 这类，按 PK-02 要点"以现有编码为准，
  不要重命名"，所以不能照抄两段的 ``^[a-z_]+\\.[a-z_]+$``）。

格式合法 ≠ 已登记：判定权限永远走 `domain.context.is_valid_code` 的**闭集
白名单**（白名单比正则强，PK-02 要点"保留它，不要降级成正则"）。本迁移的
``CHECK`` 只是"脏数据不许再写进来"的库级兜底。

重复数据处置（AGENTS §6.3：结构 → 数据 → 索引/约束 → 校验）
-----------------------------------------------------------
1. **盘点**：``COUNT_DUPLICATES_SQL`` 数出 ``(subject_type, subject_id,
   permission_code)`` 分组里行数 > 1 的组数；
2. **去重**：``DEDUP_SQL`` 按 ``ORDER BY enabled DESC, expire_at DESC NULLS
   FIRST, id DESC`` 保留每组**唯一一行** —— 优先级：生效行 > 已撤销行（一条已
   撤销的旧行不能挤掉正在生效的行）；长期有效（``expire_at IS NULL``）> 有到期
   时间（NULL 语义 = 永不过期，最强）；同分时 id 大者（最近一次写入）。
   **删除的重复行不可恢复**（没有任何一列保留原行的完整信息），downgrade 不会
   把它们写回来 —— 这是本 revision 唯一的数据丢失点，见文末。
3. **失效死编码**：``DISABLE_BAD_FORMAT_SQL`` 把**格式不合法**的编码行置
   ``enabled = FALSE``。这些编码永远不可能是闭集内的活编码（严格模式下
   ``has_grant`` 一律判无权限），留着 ``enabled = TRUE`` 只会在授权点页面造出
   "显示生效、实际不读"的假状态。**编码文本与行数都不改写/不删除** ——
   PK-02 验收要求"现有全部授权数据不变"。
4. **约束**：``CONSTRAINT_SQL``（唯一）与 ``CHECK_SQL``（格式）都在
   ``DO $$ ... IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE ...) THEN
   ALTER TABLE ... ADD CONSTRAINT ...`` 里执行，可重入。

格式 ``CHECK`` 为什么写成 ``NOT VALID``
--------------------------------------
``NOT VALID`` 让 PostgreSQL **不扫描存量行**就建上约束：新写入/更新的行照样被
严格拦下（防线不降级），而存量里万一有早年的脏编码，**不会让整个 upgrade 失败**、
也不会为了建成约束去删客户的审计行。盘点出来的脏行数在升级日志里直接打印，
由运维按 ``UPDATE ... SET enabled = FALSE`` 自行确认。这样 0012 在**任何**库上
都只前进不阻塞（Lead 统一升级主库时同样成立）。

downgrade 行为（AGENTS §6.6）
----------------------------
只移除**本 revision 自己建的** ``ck_permission_grants_code_format``：

- ``uq_permission_grant_subject`` 与 ``ix_permission_grants_code`` 都属于
  **0002**（0002 的 downgrade 会整表 ``DROP TABLE permission_grants``），
  0012 的 downgrade **不删**它们 —— 删掉会重新打开"同主体同编码重复行"的口子，
  且删一条自己不拥有的约束会破坏 0002 与模型的既定结构；
- **数据丢失风险（不可回滚）**：去重删掉的行、被置为 ``enabled = FALSE`` 的
  脏编码行都不会恢复。降级前如需留档：
  ``SELECT * FROM permission_grants ORDER BY subject_type, subject_id,
  permission_code, id``。

本 revision 登记进 ``versioning.STAMP_SAFE_IDEMPOTENT_REVISIONS``（锚点仍是
**0006**，锚点之后只许纯数据或幂等 DDL）：全部走原生 SQL + ``IF NOT EXISTS`` /
``pg_constraint`` 判重，**不调用任何 ``op.*`` DDL**（守卫测试
``tests/test_customer_release_dept_migration.py::TestMigrationContract.test_06``
会扫描 head 模块源码）。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0012_permission_code_unique"
down_revision: Union[str, None] = "0011_dept_leader"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: 编码格式：小写字母/下划线分段、点号连接、2～3 段。
#: 与 `domain.context.CODE_PATTERN` 逐字同源（测试会双向核对）。
FORMAT_REGEX = r"^[a-z_]+(\.[a-z_]+){1,2}$"

#: 0002 建立的唯一约束名（本 revision 只复核，不拥有）。
UNIQUE_CONSTRAINT = "uq_permission_grant_subject"
#: 本 revision 自己建立的格式约束（downgrade 负责删除）。
FORMAT_CONSTRAINT = "ck_permission_grants_code_format"
#: 0002 建立的普通索引（本 revision 只复核）。
CODE_INDEX = "ix_permission_grants_code"

# 1) 盘点：有多少组「同主体 + 同编码」出现重复行。
COUNT_DUPLICATES_SQL = """
SELECT count(*) FROM (
    SELECT subject_type, subject_id, permission_code
      FROM permission_grants
     GROUP BY subject_type, subject_id, permission_code
    HAVING count(*) > 1
) AS duplicated_groups;
"""

# 2) 去重：每组只保留一行（生效 > 已撤销；长期有效 > 有到期；最近写入 > 更早）。
#    删除的重复行不可恢复（见模块 docstring 的 downgrade 说明）。
DEDUP_SQL = """
WITH ranked AS (
    SELECT id,
           row_number() OVER (
               PARTITION BY subject_type, subject_id, permission_code
               ORDER BY enabled DESC, expire_at DESC NULLS FIRST, id DESC
           ) AS rn
      FROM permission_grants
)
DELETE FROM permission_grants
 WHERE id IN (SELECT id FROM ranked WHERE rn > 1);
"""

# 3) 失效格式不合法的死编码（只改 enabled，不改写/不删除编码文本与行）。
DISABLE_BAD_FORMAT_SQL = f"""
UPDATE permission_grants
   SET enabled = FALSE
 WHERE enabled IS TRUE
   AND permission_code !~ '{FORMAT_REGEX}';
"""

# 4a) 唯一约束：按「permission_grants 上是否已有覆盖这三列的 UNIQUE 约束」判重
#     （create_all 库上的约束可能与 0002 同名，判列比判名更稳）。
CONSTRAINT_SQL = f"""
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint c
          JOIN pg_attribute a
            ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
         WHERE c.contype = 'u'
           AND c.conrelid = 'permission_grants'::regclass
           AND a.attname IN ('subject_type', 'subject_id', 'permission_code')
         GROUP BY c.oid
        HAVING count(*) = 3
    ) THEN
        ALTER TABLE permission_grants
            ADD CONSTRAINT {UNIQUE_CONSTRAINT}
            UNIQUE (subject_type, subject_id, permission_code);
    END IF;
END $$;
"""

# 4b) 格式 CHECK：NOT VALID（存量脏编码不阻塞升级，新写入照样严格拦下）。
CHECK_SQL = f"""
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint
         WHERE contype = 'c'
           AND conrelid = 'permission_grants'::regclass
           AND conname = '{FORMAT_CONSTRAINT}'
    ) THEN
        ALTER TABLE permission_grants
            ADD CONSTRAINT {FORMAT_CONSTRAINT}
            CHECK (permission_code ~ '{FORMAT_REGEX}') NOT VALID;
    END IF;
END $$;
"""

# 5) 普通索引复核（0002 已建；幂等，HEAD_INDEXES 不变 —— 它不是唯一索引）。
INDEX_SQL = f"""
CREATE INDEX IF NOT EXISTS {CODE_INDEX} ON permission_grants (permission_code);
"""

# 6) 校验与统计：编码总量、格式违规数、生效行数。
STATS_SQL = f"""
SELECT count(*) AS total,
       count(*) FILTER (WHERE permission_code !~ '{FORMAT_REGEX}') AS bad_format,
       count(*) FILTER (WHERE enabled IS TRUE) AS enabled_rows,
       count(DISTINCT permission_code) AS distinct_codes
  FROM permission_grants;
"""

# 降级：只删本 revision 建的格式约束（唯一约束与索引归 0002，不动）。
DOWNGRADE_SQL = f"""
ALTER TABLE permission_grants DROP CONSTRAINT IF EXISTS {FORMAT_CONSTRAINT};
"""


def upgrade() -> None:
    bind = op.get_bind()

    duplicates = bind.execute(sa.text(COUNT_DUPLICATES_SQL)).scalar() or 0
    if duplicates:
        deleted = bind.execute(sa.text(DEDUP_SQL)).rowcount
        print(f"[0012] 发现 {duplicates} 组重复授权行，已去重删除 {deleted} 行"
              f"（保留规则：生效 > 已撤销 / 长期有效 > 有到期 / 最近写入；"
              f"删除不可恢复）")
    else:
        print("[0012] 无重复授权行（同主体同编码每组唯一）")

    disabled = bind.execute(sa.text(DISABLE_BAD_FORMAT_SQL)).rowcount
    if disabled:
        print(f"[0012] 已将 {disabled} 行格式不合法的死编码置为 enabled=FALSE"
              f"（编码文本与行数不变；严格模式下这些编码本就判无权限）")

    bind.execute(sa.text(CONSTRAINT_SQL))
    bind.execute(sa.text(CHECK_SQL))
    bind.execute(sa.text(INDEX_SQL))

    total, bad_format, enabled_rows, distinct_codes = bind.execute(
        sa.text(STATS_SQL)
    ).one()
    print(f"[0012] permission_grants 就绪：{total} 行（生效 {enabled_rows}）/"
          f"{distinct_codes} 个不同编码；唯一约束 {UNIQUE_CONSTRAINT} 与格式约束 "
          f"{FORMAT_CONSTRAINT}（NOT VALID）已就位"
          + (f"；仍有 {bad_format} 行格式不合法（未删，未阻塞升级）"
             if bad_format else ""))


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(DOWNGRADE_SQL))
    print("[0012] downgrade：已删除格式约束 "
          f"{FORMAT_CONSTRAINT}（唯一约束/索引归 0002，保留；去重删除的行"
          "与置为 disabled 的脏编码行不恢复）")
