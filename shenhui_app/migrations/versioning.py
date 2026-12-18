"""数据库版本探测与迁移编排（启动 / init-db / 部署脚本共用）。

背景（D12）：仓库里存在两种"旧库"，结构完全不同，不能用同一个 stamp 动作：

======================  ==========================  ==========================
库的来源                真实结构                    正确动作
======================  ==========================  ==========================
真实 pre-V1.3 发布版    = 0001（无 std_name 列）    stamp 0001 → upgrade head
旧 init_db（create_all） = head（已含 V1.3 全部列）  stamp 到 STAMP_ANCHOR → upgrade head
======================  ==========================  ==========================

**为什么 create_all 库也要 upgrade 一次**（D66 补强）：``stamp head`` 只写版本号，
不执行任何 revision 的 ``upgrade()``。从 0007 起迁移链里出现**纯数据修订**
（0007 清公共池残留的 ``dept_id``），这类修订在 create_all 库上必须照样执行，
否则「结构已到 head」的库会永久跳过数据清理。因此这类库先 stamp 到
:data:`STAMP_ANCHOR_REVISION`（0006，锚点之后全是可重入的链尾修订），再
``upgrade head``。W6-A 起链尾出现了 DDL revision（0008 加 ``users`` 列与交接批次
表，0009 扩 ``sample_mails`` 并建 ``sample_express_items`` /
``sample_reconcile_logs``，0010 加 ``depts.segment`` / ``customers.segment``，
0011 加 ``depts.leader_id``，0012 给 ``permission_grants`` 加编码格式 CHECK 并
幂等复核唯一约束），它们不是纯数据修订——之所以能安全重跑，是因为**全部
写成原生 SQL + IF NOT EXISTS**（``op.*`` DDL 调用会被守卫拦下）；这类 revision
登记在 :data:`STAMP_SAFE_IDEMPOTENT_REVISIONS`。守卫测试
``tests/test_customer_release_dept_migration.py`` 会扫描 ``STAMP_ANCHOR_REVISION``
之后的 revision：纯数据修订放行，DDL revision 必须登记为幂等，否则当场变红
（提醒改写成幂等或前移锚点——但锚点不能越过 0007，否则 D85 回归）。

因此本模块先探测 ``customers.std_name`` 是否存在，再决定走哪条分支；
探测不出唯一结论时抛 :class:`SchemaStateError`，由调用方拒绝启动，
绝不静默 ``create_all`` 建表（AGENTS §6.1）。

所有函数都是幂等的：已经是 head 的库再跑一次只会执行 ``upgrade head``
（无操作），不会改数据、不会重复加列。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import inspect, text

BASELINE_REVISION = "0001_baseline_current_schema"
CUSTOMER_CORE_REVISION = "0002_customer_core_v13"
CUSTOMER_INTEGRITY_REVISION = "0003_customer_integrity"
CUSTOMER_POOL_REVISION = "0004_customer_pool_semantics"
CUSTOMER_NAME_KEY_REVISION = "0005_customer_name_key"
CUSTOMER_FOLLOWUP_REVISION = "0006_customer_followup_v13"
CUSTOMER_RELEASE_DEPT_REVISION = "0007_customer_release_dept"
USER_SESSION_HANDOVER_REVISION = "0008_user_session_handover"
SAMPLE_EXPRESS_LEDGER_REVISION = "0009_sample_express_ledger"
DEPT_CUSTOMER_SEGMENT_REVISION = "0010_dept_customer_segment"
DEPT_LEADER_REVISION = "0011_dept_leader"
PERMISSION_CODE_UNIQUE_REVISION = "0012_permission_code_unique"
CUSTOMER_CREATED_BY_REVISION = "0013_customer_created_by"
CUSTOMER_RELEASE_REQUEST_REVISION = "0014_customer_release_requests"
CUSTOMER_POOL_DEPT_CHECK_REVISION = "0015_customer_pool_dept_check"
NOTIFICATION_READ_AT_REVISION = "0016_notification_read_at"
HEALTH_DIMENSIONS_REVISION = "0017_health_dimensions"
CUSTOMER_FOLLOWUP_PLAN_REVISION = "0018_customer_followup_plans"
CUSTOMER_TRANSFER_REQUEST_REVISION = "0019_customer_transfer_requests"
CUSTOMER_SAVED_VIEWS_REVISION = "0020_customer_saved_views"
CLAIM_REASON_RELEASE_TIME_REVISION = "0021_claim_reason_release_time"
CUSTOMER_HEALTH_SCORES_REVISION = "0022_customer_health_scores"
CUSTOMER_IMPORT_JOBS_REVISION = "0023_customer_import_jobs"
USER_LOGIN_LOCK_REVISION = "0024_user_login_lock"
ARCHIVE_MANAGEMENT_REVISION = "0025_archive_management"
PHASE2_SHARED_FIELDS_REVISION = "0026_phase2_shared_fields"
ROLE_PERMISSION_MODEL_REVISION = "0027_role_permission_model"
MODULE_SET_EXPAND_REVISION = "0028_module_set_expand"
CUSTOMER_MARKET_REVISION = "0029_customer_market"
MATERIALIZE_PRIMARY_REVISION = "0030_materialize_primary_role"
USER_ROLES_CASCADE_REVISION = "0031_user_roles_fk_cascade"
REQUIREMENT_BATCH2_REVISION = "0032_requirement_batch2"
AI_CHAT_HISTORY_REVISION = "0033_ai_chat_history"
PRODUCT_CATEGORY_REVISION = "0034_product_categories"
HEAD_REVISION = PRODUCT_CATEGORY_REVISION

# create_all / 旧 init_db 库的 stamp 锚点：**最后一个只含 DDL 的 revision**。
# 这类库的结构已等于 head，但 stamp 不执行 upgrade()，链尾的纯数据修订会被跳过
# （D66 的 0007 就是纯数据修订）。所以锚点之后到 head 的 revision 必须要么是纯数据
# 修订、要么是**幂等 DDL**（可安全重跑），才能「stamp 锚点 + upgrade head」。
# 锚点**不能**前移过 0007：那会永久跳过 0007 的存量数据清理（D85 回归）。
#
# 0008 是 DDL，但全部写成 IF NOT EXISTS（ADD COLUMN / CREATE TABLE / CREATE INDEX /
# 先查 pg_constraint 的 FK），因此对「结构已含这些列/表」的 create_all 库可重入。
# 0009（W6-B 样品快递台账）同理：扩 sample_mails 列、建 sample_express_items 与
# sample_reconcile_logs，全部 IF NOT EXISTS / 先查 pg_constraint，可重入。
# 0010（C1 业务板块）：depts.segment + customers.segment 两列与两个普通索引全部
# IF NOT EXISTS，回填用 IS DISTINCT FROM 收敛（重复执行 0 行更新），同样可重入。
# 0011（PK-03 部门负责人）：depts.leader_id 一列 + 指向 users.id 的外键（先查
# pg_constraint，按「列上是否已有外键」判重，create_all 库上的 FK 是 PG 自动命名）
# + 一个普通索引，全部 IF NOT EXISTS，且**没有数据回填**（NULL = 未指派负责人），
# 因此对 create_all 库同样可重入。
# 0012（PK-02 权限码治理）：permission_grants 的格式 CHECK（DO $$ 先查
# pg_constraint 再 ADD CONSTRAINT ... CHECK (...) NOT VALID）+ 唯一约束
# uq_permission_grant_subject 的幂等复核（先去重再判重后补建）+ 普通索引
# IF NOT EXISTS；不新增唯一索引（该约束由 0002 建立），HEAD_INDEXES 不变。
# **不调用任何 op.* DDL**，因此对 create_all 库可重入。
# STAMP_SAFE_IDEMPOTENT_REVISIONS 登记这类「锚点之后的幂等 DDL」revision；
# 守卫测试要求它们既在名单里、源码里又确实出现 IF NOT EXISTS。
STAMP_ANCHOR_REVISION = CUSTOMER_FOLLOWUP_REVISION

STAMP_SAFE_IDEMPOTENT_REVISIONS = frozenset({
    "0008_user_session_handover",
    SAMPLE_EXPRESS_LEDGER_REVISION,   # 0009_sample_express_ledger
    DEPT_CUSTOMER_SEGMENT_REVISION,   # 0010_dept_customer_segment
    DEPT_LEADER_REVISION,             # 0011_dept_leader
    PERMISSION_CODE_UNIQUE_REVISION,  # 0012_permission_code_unique
    CUSTOMER_CREATED_BY_REVISION,     # 0013_customer_created_by
    CUSTOMER_RELEASE_REQUEST_REVISION,  # 0014_customer_release_requests
    CUSTOMER_POOL_DEPT_CHECK_REVISION,  # 0015_customer_pool_dept_check
    NOTIFICATION_READ_AT_REVISION,    # 0016_notification_read_at
    HEALTH_DIMENSIONS_REVISION,       # 0017_health_dimensions
    CUSTOMER_FOLLOWUP_PLAN_REVISION,  # 0018_customer_followup_plans
    CUSTOMER_TRANSFER_REQUEST_REVISION,  # 0019_customer_transfer_requests
    CUSTOMER_SAVED_VIEWS_REVISION,  # 0020_customer_saved_views
    CLAIM_REASON_RELEASE_TIME_REVISION,  # 0021_claim_reason_release_time
    CUSTOMER_HEALTH_SCORES_REVISION,  # 0022_customer_health_scores
    CUSTOMER_IMPORT_JOBS_REVISION,  # 0023_customer_import_jobs
    USER_LOGIN_LOCK_REVISION,  # 0024_user_login_lock
    ARCHIVE_MANAGEMENT_REVISION,  # 0025_archive_management
    PHASE2_SHARED_FIELDS_REVISION,  # 0026_phase2_shared_fields
    ROLE_PERMISSION_MODEL_REVISION,  # 0027_role_permission_model
    MODULE_SET_EXPAND_REVISION,  # 0028_module_set_expand
    CUSTOMER_MARKET_REVISION,  # 0029_customer_market
    MATERIALIZE_PRIMARY_REVISION,  # 0030_materialize_primary_role
    USER_ROLES_CASCADE_REVISION,  # 0031_user_roles_fk_cascade
    REQUIREMENT_BATCH2_REVISION,  # 0032_requirement_batch2
    AI_CHAT_HISTORY_REVISION,     # 0033_ai_chat_history
    PRODUCT_CATEGORY_REVISION,    # 0034_product_categories
})

# head 建立的部分唯一索引：stamp head 前必须已经存在，否则说明库的
# "真实结构"并没有到 head，不能把版本号直接标成 head。
# 0005 只重算 std_name 并重建同名索引，索引清单不变。
# 0006 只加 customer_followups 的普通索引（含 §14 的 (customer_id, created_at)
# 联合索引），**不新增唯一索引**，故这里的唯一索引清单仍与 0005 一致；
# 0007 是纯数据修订（清理公共池客户的 dept_id，D66），无 DDL、无索引，
# 清单仍不变。
# 0008 新增 users 会话纪元/冻结快照列与交接批次表，**不新增唯一索引**，
# 清单仍不变。守卫测试 test_customer_pool.TestVersioningGuard 会双向核对
# 迁移链的唯一索引集合。
# 0009（样品快递台账）扩 sample_mails 列、建 sample_express_items /
# sample_reconcile_logs 两张新表，**不新增唯一索引**（明细与对账日志都允许重复行），
# 清单仍不变。
# 0010（C1 业务板块）只加 depts.segment / customers.segment 两个**普通**索引
# （ix_depts_segment / ix_customers_segment），不新增唯一索引，清单仍不变。
# 0011（PK-03 部门负责人）只加 depts.leader_id 一个**普通**索引
# （ix_depts_leader_id）——「一个部门一个负责人」由单值列本身表达，**不是**靠
# 唯一索引（唯一索引会拦住「同一个负责人管多个部门」，那正是要允许的），清单仍不变。
# 0012（PK-02 权限码治理）只复核 permission_grants 的普通索引
# （ix_permission_grants_code，0002 已建）并新增一条格式 CHECK；唯一约束
# uq_permission_grant_subject 由 0002 建立，**不是**新的唯一索引，清单仍不变。
HEAD_INDEXES = (
    "ux_customers_std_name_active",
    "ux_customers_tax_no_active",
    "ux_customer_co_owners_active",
    "ux_customer_relations_active_pair",
    "ux_customer_claims_pending",
    "ux_release_request_pending",
    "ux_customer_transfer_requests_pending",
    "uq_customer_health_scores_customer_date",
    "uq_customer_saved_views_user_name",
    "uq_role_module_action",
    "uq_user_roles_user_role",
)

MIGRATIONS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = MIGRATIONS_DIR.parent.parent
APP_DIR = PROJECT_ROOT / "shenhui_app"


class SchemaStateError(RuntimeError):
    """数据库结构无法唯一判定，必须人工处理后才能继续。"""


@dataclass
class SchemaProbe:
    """一次只读探测的结果，用于向用户解释"为什么走这个分支"。"""

    revision: str | None
    app_tables: set[str] = field(default_factory=set)
    metadata_tables: set[str] = field(default_factory=set)
    has_customers: bool = False
    has_std_name: bool = False
    indexes: set[str] = field(default_factory=set)

    @property
    def missing_metadata_tables(self) -> list[str]:
        return sorted(self.metadata_tables - self.app_tables)

    @property
    def missing_head_indexes(self) -> list[str]:
        return [name for name in HEAD_INDEXES if name not in self.indexes]


@dataclass
class MigrationReport:
    """迁移执行结果：给 CLI / 启动日志用一句话说明。"""

    action: str
    previous_revision: str | None
    current_revision: str | None
    message: str

    @property
    def changed(self) -> bool:
        return self.previous_revision != self.current_revision


def _alembic_config():
    """不依赖 alembic.ini 的程序化配置（部署目录只复制 shenhui_app/）。"""
    from alembic.config import Config as AlembicConfig

    config = AlembicConfig()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    # Windows 路径含冒号；不加 path_separator=os 时 Alembic 会按冒号/空格
    # 旧规则切分 prepend_sys_path（并抛 DeprecationWarning）。
    config.set_main_option("path_separator", "os")
    config.set_main_option(
        "prepend_sys_path",
        os.pathsep.join((str(PROJECT_ROOT), str(APP_DIR))),
    )
    return config


def _known_revisions(script) -> set[str]:
    return {revision.revision for revision in script.walk_revisions()}


def _read_revision(connection) -> str | None:
    """读取 alembic_version；表不存在或为空都视为"未版本化"。"""
    if not inspect(connection).has_table("alembic_version"):
        return None
    rows = connection.execute(
        text("SELECT version_num FROM alembic_version")
    ).scalars().all()
    if not rows:
        return None
    if len(rows) > 1:
        raise SchemaStateError(
            "alembic_version 表出现多行（多分支版本），无法判定当前版本："
            + ", ".join(sorted(rows))
        )
    return rows[0]


def probe_database(connection) -> SchemaProbe:
    """只读探测：版本号、customers 结构、索引与应用表清单。"""
    import models  # noqa: F401  —— 确保 db.metadata 已加载全部业务表
    from extensions import db

    metadata_tables = set(db.metadata.tables)
    existing = set(inspect(connection).get_table_names())
    app_tables = existing & metadata_tables
    inspectors = inspect(connection)
    has_customers = inspectors.has_table("customers")
    columns = (
        {column["name"] for column in inspectors.get_columns("customers")}
        if has_customers
        else set()
    )
    indexes = set(
        connection.execute(
            text(
                "SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"
            )
        ).scalars().all()
    )
    return SchemaProbe(
        revision=_read_revision(connection),
        app_tables=app_tables,
        metadata_tables=metadata_tables,
        has_customers=has_customers,
        has_std_name="std_name" in columns,
        indexes=indexes,
    )


def _require_known_revision(probe: SchemaProbe, script) -> None:
    if probe.revision is None:
        return
    if probe.revision not in _known_revisions(script):
        raise SchemaStateError(
            f"alembic_version 记录的版本 {probe.revision!r} 不在本仓库迁移链中，"
            "拒绝自动迁移。请人工确认该库来源。"
        )


def _require_full_metadata(probe: SchemaProbe) -> None:
    missing = probe.missing_metadata_tables
    if missing:
        raise SchemaStateError(
            "customers 已是 V1.3 结构，但缺少以下业务表，无法直接 stamp head："
            + ", ".join(missing)
            + "。请确认是否只执行了部分建表，或改用空库 upgrade head。"
        )
    missing_indexes = probe.missing_head_indexes
    if missing_indexes:
        raise SchemaStateError(
            "customers 已有 std_name，但缺少 head 要求的唯一索引："
            + ", ".join(missing_indexes)
            + "。这通常是**旧的 create_all 库**：索引后来才加进模型的 __table_args__，"
            "而 create_all 只建缺失的表、不会给已存在的表补索引，于是结构永久落后。"
            "这类库不能直接 stamp head（会跳过后续 revision 的 DDL 与数据修订），"
            "正确做法：确认缺失索引由哪一版建立，stamp 到它的**前一版**再 upgrade head，"
            "例如 `python -m alembic stamp 0003_customer_integrity` + "
            "`python -m alembic upgrade head`（本地主库 shenhui 就是「结构停在 0003」这种）。"
            "迁移前先 pg_dump 备份，详见 docs/PostgreSQL部署.md §五。"
        )


def _baseline_tables(script) -> set[str]:
    """从 0001 revision 读取 baseline 表清单（避免在版本探测里复制一份）。"""
    revision = script.get_revision(BASELINE_REVISION)
    if revision is None or revision.module is None:
        return set()
    return set(getattr(revision.module, "BASELINE_TABLES", ()))


def plan_migration(probe: SchemaProbe, script) -> tuple[str, str]:
    """返回 (action, reason)。action 见 prepare_database 的分支说明。"""
    _require_known_revision(probe, script)

    if probe.has_customers:
        if probe.has_std_name:
            if probe.revision in (None, BASELINE_REVISION):
                # create_all 建的当前结构，或被文档误导 stamp 成 0001 的库。
                _require_full_metadata(probe)
                return (
                    "stamp_head",
                    "customers 已含 V1.3 结构：stamp 到 "
                    f"{STAMP_ANCHOR_REVISION} 后 upgrade head，只执行链尾的纯数据"
                    "修订与幂等 DDL（0008/0009/0010/0011/0012/0013/0014/0015/0016 "
                    "及 0022/0023/0024 的 IF NOT EXISTS 不会重复建列/表/约束）",
                )
            if probe.revision == CUSTOMER_CORE_REVISION:
                return (
                    "upgrade",
                    "库停在 0002，执行 0003/0004 的完整性审计、唯一索引与池状态清理",
                )
            if probe.revision == CUSTOMER_INTEGRITY_REVISION:
                return (
                    "upgrade",
                    "库停在 0003，执行 0004 的池状态语义清理与认领并发唯一索引",
                )
            if probe.revision == CUSTOMER_POOL_REVISION:
                return (
                    "upgrade",
                    "库停在 0004，执行 0005 的名称归一（表7-1 去括号/去后缀）重算与审计",
                )
            if probe.revision == CUSTOMER_NAME_KEY_REVISION:
                return (
                    "upgrade",
                    "库停在 0005，执行 0006 的进展表 V1.3 字段（user_id/next_at/"
                    "corrected_from）回填与 (customer_id, created_at) 联合索引",
                )
            if probe.revision == CUSTOMER_FOLLOWUP_REVISION:
                return (
                    "upgrade",
                    "库停在 0006，执行 0007 的非私有客户归属部门清理（D66："
                    "释放即无归属，清掉存量 public/locked 行的 dept_id）、0008 的"
                    "会话纪元/冻结快照与交接批次表，0009 的样品快递台账"
                    "（sample_mails 客户关联/起止时间扩列 + sample_express_items 明细"
                    "子表 + sample_reconcile_logs 对账日志），以及 0010 的业务板块"
                    "（depts.segment / customers.segment，C1）与 0011 的部门负责人"
                    "列（depts.leader_id，PK-03）、0012 的权限码治理（PK-02）",
                )
            if probe.revision == CUSTOMER_RELEASE_DEPT_REVISION:
                return (
                    "upgrade",
                    "库停在 0007，执行 0008 的 users 会话纪元/冻结快照列与离职交接"
                    "批次表（handover_batches / handover_batch_items）、0009 的"
                    "样品快递台账（W6-B / D78、D79）与 0010 的业务板块（C1）"
                    "、0011 的部门负责人列（depts.leader_id，PK-03）与 0012 的"
                    "权限码治理（PK-02）",
                )
            if probe.revision == USER_SESSION_HANDOVER_REVISION:
                return (
                    "upgrade",
                    "库停在 0008，执行 0009 的样品快递台账（W6-B / D78、D79）与 "
                    "0010 的业务板块（depts.segment / customers.segment，C1）"
                    "、0011 的部门负责人列（depts.leader_id，PK-03）与 0012 的"
                    "权限码治理（PK-02）",
                )
            if probe.revision == SAMPLE_EXPRESS_LEDGER_REVISION:
                return (
                    "upgrade",
                    "库停在 0009，执行 0010 的业务板块：depts.segment 与 "
                    "customers.segment 两列（国内/国外/未分类）与两个普通索引，"
                    "并按当前归属部门回填私有客户的板块（公共池/锁定保持未分类）；"
                    "以及 0011 的部门负责人列（depts.leader_id，PK-03）与 0012 的"
                    "权限码治理（PK-02）",
                )
            if probe.revision == DEPT_CUSTOMER_SEGMENT_REVISION:
                return (
                    "upgrade",
                    "库停在 0010，执行 0011 的部门负责人列：depts.leader_id 一列"
                    "（可空单值，外键 → users.id）与 ix_depts_leader_id 普通索引；"
                    "PK-03 不回填负责人——NULL = 未指派，需人工/后续入口指派；"
                    "以及 0012 的权限码治理（permission_grants 编码格式 CHECK + "
                    "唯一约束幂等复核 + 先清理重复授权行，PK-02）",
                )
            if probe.revision == DEPT_LEADER_REVISION:
                return (
                    "upgrade",
                    "库停在 0011，执行 0012 的权限码治理：permission_grants 的"
                    "编码格式 CHECK（模块.动作[.范围]）与唯一约束"
                    " uq_permission_grant_subject 的幂等复核（先检出/去重"
                    "同主体同编码的重复行，再按 pg_constraint 判重补建）——"
                    "权限码判定仍走 domain.context 的闭集白名单（PK-02）",
                )
            if probe.revision == PERMISSION_CODE_UNIQUE_REVISION:
                return (
                    "upgrade",
                    "库停在 0012，执行 0013 的 customers.created_by_id（记录手工建档/"
                    "Excel 导入的操作人，供锁定通知“上传人”使用；幂等 DDL，无数据回填）",
                )
            if probe.revision == CUSTOMER_CREATED_BY_REVISION:
                return (
                    "upgrade",
                    "库停在 0013，执行 0014 的客户释放申请表"
                    "（customer_release_requests + 单客户 pending 部分唯一索引，"
                    "支撑“主负责人申请 → 部门经理审批”的释放流程）与"
                    "0015 的非私有客户无归属部门清理及数据库 CHECK 约束",
                )
            if probe.revision == CUSTOMER_RELEASE_REQUEST_REVISION:
                return (
                    "upgrade",
                    "库停在 0014，执行 0015 的非私有客户归属部门清理"
                    "（public/locked 的 dept_id 置空）并建立 "
                    "ck_customers_pool_status_dept CHECK 约束，以及 0016 的"
                    "站内待办已读列 notification_logs.read_at 与 "
                    "ix_notification_logs_user_read 普通索引",
                )
            if probe.revision == CUSTOMER_POOL_DEPT_CHECK_REVISION:
                return (
                    "upgrade",
                    "库停在 0015，执行 0016 的站内待办已读列 "
                    "notification_logs.read_at（可空，NULL = 未读）与 "
                    "ix_notification_logs_user_read (user_id, read_at) 普通索引",
                )
            if probe.revision == NOTIFICATION_READ_AT_REVISION:
                return (
                    "upgrade",
                    "库停在 0016，执行 0017 健康度可配置维度：为 "
                    "health_rule_config 幂等补 label/metric/params/enabled/sort，"
                    "回填原四维中文名称与 metric=dimension，level 行标记 metric=level",
                )
            if probe.revision == HEALTH_DIMENSIONS_REVISION:
                return (
                    "upgrade",
                    "库停在 0017，执行 0018 客户跟进计划表 "
                    "customer_followup_plans、客户/状态索引与负责人/计划日期索引；"
                    "旧 customer_followups 保持不变",
                )
            if probe.revision == CUSTOMER_FOLLOWUP_PLAN_REVISION:
                return (
                    "upgrade",
                    "库停在 0018，执行 0019 客户移交申请表 "
                    "customer_transfer_requests、客户/状态与状态/申请时间索引，"
                    "以及每客户一条 pending 的部分唯一索引；随后执行 0020 的"
                    "客户常用筛选持久化表 customer_saved_views",
                )
            if probe.revision == CUSTOMER_TRANSFER_REQUEST_REVISION:
                return (
                    "upgrade",
                    "库停在 0019，执行 0020 的客户常用筛选持久化表 "
                    "customer_saved_views、用户内同名唯一约束与 "
                    "user_id/updated_at 索引，以及 0021 的认领理由/"
                    "预计跟进计划与公共池释放时间列",
                )
            if probe.revision == CUSTOMER_SAVED_VIEWS_REVISION:
                return (
                    "upgrade",
                    "库停在 0020，执行 0021 的认领理由、预计跟进计划与"
                    "公共池释放时间列（历史行保持 NULL）",
                )
            if probe.revision == CLAIM_REASON_RELEASE_TIME_REVISION:
                return (
                    "upgrade",
                    "库停在 0021，执行 0022 的客户健康度每日历史快照表、"
                    "客户/日期唯一约束与趋势查询索引",
                )
            if probe.revision == CUSTOMER_HEALTH_SCORES_REVISION:
                return (
                    "upgrade",
                    "库停在 0022，执行 0023 的客户导入异步任务表、用户外键及"
                    "用户/状态时间索引，以及 0024 的用户连续登录失败计数与临时"
                    "锁定截止时间（全部为可重入的原生 PostgreSQL DDL）",
                )
            if probe.revision == CUSTOMER_IMPORT_JOBS_REVISION:
                return (
                    "upgrade",
                    "库停在 0023，执行 0024 的用户连续登录失败计数与临时锁定"
                    "截止时间（原生 PostgreSQL 幂等加列）",
                )
            if probe.revision == USER_LOGIN_LOCK_REVISION:
                return (
                    "upgrade",
                    "库停在 0024，执行 0025 的档案管理工作台表 archives"
                    "（幂等建表/索引）并按启用部门经理账号回填 depts.leader_id，"
                    "以及 0026 的二阶段共享底座列（全部 IF NOT EXISTS 幂等加列）",
                )
            if probe.revision == ARCHIVE_MANAGEMENT_REVISION:
                return (
                    "upgrade",
                    "库停在 0025，执行 0026 的二阶段共享底座列："
                    "depts.function_desc / users.employee_no / attachments.short_label / "
                    "sample_mails.customer_tax_no / followup_status / followup_note / "
                    "custom_field_values.value_json（原生 PostgreSQL IF NOT EXISTS 幂等加列，"
                    "无数据回填，旧字段保留）",
                )
            if probe.revision == USER_ROLES_CASCADE_REVISION:
                return (
                    "upgrade",
                    "库停在 0031，执行 0032 的需求批次：联系人微信/其他联系方式、"
                    "客户产品大类筛分列、档案可见范围+动作权限（默认 baseline/inherit 零收窄）、"
                    "样品来源标注（存量回填钉钉同步）+测试终结标记+沟通记录表",
                )
            if probe.revision == MATERIALIZE_PRIMARY_REVISION:
                return (
                    "upgrade",
                    "库停在 0030，执行 0031 的外键级联：user_roles.user_id 外键"
                    "改为 ON DELETE CASCADE（删除账号即撤销其角色分配，幂等 DO 块）",
                )
            if probe.revision == CUSTOMER_MARKET_REVISION:
                return (
                    "upgrade",
                    "库停在 0029，执行 0030 的主角色物化：为所有缺主角色"
                    "分配行的用户补一条永久启用行（NOT EXISTS 幂等）——"
                    "role_of 生效角色化后消除临时授权覆盖主角色的中间态",
                )
            if probe.revision == MODULE_SET_EXPAND_REVISION:
                return (
                    "upgrade",
                    "库停在 0028，执行 0029 的客户市场维度：customers 加 "
                    "market（国内/国际，默认国内）/ country 列（幂等加列）"
                    "并回填存量客户为国内",
                )
            if probe.revision == ROLE_PERMISSION_MODEL_REVISION:
                return (
                    "upgrade",
                    "库停在 0027，执行 0028 的模块闭集扩展：为全部角色回填"
                    "样品/档案/智能体的绑定行（NOT EXISTS 幂等；sample 跟随"
                    " customer、archive 全 TRUE、assistant view TRUE）",
                )
            if probe.revision == PHASE2_SHARED_FIELDS_REVISION:
                return (
                    "upgrade",
                    "库停在 0026，执行 0027 的角色权限模型：建 role_permissions / "
                    "user_roles（幂等建表）并按预设角色回填权限基线、"
                    "按主角色回填成员角色分配（NOT EXISTS 幂等）",
                )
            if probe.revision == REQUIREMENT_BATCH2_REVISION:
                return (
                    "upgrade",
                    "库停在 0032，执行 0033 的智能助手手动保存历史会话："
                    "幂等建表 ai_chat_sessions / ai_chat_messages 及索引"
                    "（不改既有 ai_conversations 审计表）",
                )
            if probe.revision == AI_CHAT_HISTORY_REVISION:
                return (
                    "upgrade",
                    "库停在 0033，执行 0034 的产品大类选项目录：幂等建表 "
                    "product_categories 及索引，并把存量客户的 product_category "
                    "去重回填为「存量数据」",
                )
            if probe.revision == HEAD_REVISION:
                _require_full_metadata(probe)
                return (
                    "upgrade",
                    "库已在 head，仅做幂等校验（upgrade head 无操作）",
                )
            raise SchemaStateError(
                f"customers 已有 std_name，但版本号是 {probe.revision!r}，"
                "版本与结构不一致，拒绝自动处理。"
            )

        # 没有 std_name：真实 pre-V1.3 结构。
        if probe.revision is None:
            missing = _baseline_tables(script) - probe.app_tables
            if missing:
                raise SchemaStateError(
                    "customers 无 std_name，但缺少 baseline 表："
                    + ", ".join(sorted(missing))
                    + "。无法判定这是完整旧库还是残缺库，拒绝自动迁移。"
                )
            return (
                "stamp_baseline_then_upgrade",
                "真实旧库（无 std_name）：先 stamp 0001，再 upgrade head",
            )
        if probe.revision == BASELINE_REVISION:
            return (
                "upgrade",
                "真实旧库已 stamp 0001：upgrade head 执行 0002/0003",
            )
        raise SchemaStateError(
            f"customers 没有 std_name，但版本号是 {probe.revision!r}，"
            "结构落后于版本号，拒绝自动处理（不能反向 DDL）。"
        )

    # customers 不存在：只接受"完全空库"或"版本表残留的空库"。
    if probe.app_tables:
        raise SchemaStateError(
            "customers 表不存在，但库中已有其它业务表："
            + ", ".join(sorted(probe.app_tables))
            + "。无法判定结构，拒绝启动。"
        )
    if probe.revision is None:
        return ("upgrade", "空库：upgrade head 建全部表与视图")
    return (
        "reset_and_upgrade",
        f"空库但残留 alembic_version={probe.revision!r}（表已被清空）："
        "stamp base 后重新 upgrade head",
    )


def _run_action(config, action: str) -> None:
    from alembic import command

    if action == "stamp_head":
        # 见模块 docstring：stamp 只写版本号、不跑 upgrade()，而 anchoring 之后
        # 的 revision（当前是 0007）是纯数据修订，必须真正执行。因此先 stamp 到
        # 锚点，再 upgrade head —— 只跑纯数据修订，不重复 DDL。
        command.stamp(config, STAMP_ANCHOR_REVISION)
        command.upgrade(config, "head")
    elif action == "stamp_baseline_then_upgrade":
        command.stamp(config, BASELINE_REVISION)
        command.upgrade(config, "head")
    elif action == "reset_and_upgrade":
        command.stamp(config, "base")
        command.upgrade(config, "head")
    elif action == "upgrade":
        command.upgrade(config, "head")
    else:  # pragma: no cover - 防御式
        raise SchemaStateError(f"未知迁移动作：{action}")


def prepare_database() -> MigrationReport:
    """探测并迁移到 head；调用方必须处于 Flask 应用上下文中。

    幂等：重复调用不会重复建表/加列。结构无法判定时抛 SchemaStateError，
    调用方应拒绝启动（server.py）或返回非零退出码（CLI）。
    """
    from alembic.script import ScriptDirectory
    from extensions import db

    config = _alembic_config()
    script = ScriptDirectory.from_config(config)

    with db.engine.connect() as connection:
        probe = probe_database(connection)

    action, reason = plan_migration(probe, script)
    _run_action(config, action)

    with db.engine.connect() as connection:
        current = _read_revision(connection)

    if current != HEAD_REVISION:
        raise SchemaStateError(
            f"迁移执行后版本仍为 {current!r}，预期 {HEAD_REVISION!r}；"
            "请检查 alembic 迁移链。"
        )

    return MigrationReport(
        action=action,
        previous_revision=probe.revision,
        current_revision=current,
        message=reason,
    )
