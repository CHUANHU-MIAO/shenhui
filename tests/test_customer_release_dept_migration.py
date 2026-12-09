"""0007 迁移专项测试：非私有客户不得带归属部门（D66 的存量数据修订）。

本文件只做两件事：

1. **迁移契约**（不连库也能跑）：revision 链、alembic_version 列长度约束、
   NO_OWNER_POOL_STATUSES 与 domain.customer_pool 同值、清理/计数/校验三处谓词
   逐字同源。
2. **真实升级**：把库退到 0006，按旧口径造出「public/locked 带 dept_id」的残留行，
   再走 versioning.prepare_database() 升到 head，断言数据被收敛、私有行不受影响、
   downgrade 是显式空操作（不恢复数据）、fail-closed 校验真的会拦。

为什么单独一个库：本文件会执行 alembic downgrade，与别的测试共享库会互相影响
（D25 的隔离原则）。库名 runtime_d66_migration。
"""
import importlib.util
import os
import re
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_d66_migration")
os.environ["SHENHUI_CRM_ENABLED"] = "1"
sys.path.insert(0, str(ROOT / "shenhui_app"))

from alembic import command  # noqa: E402
from alembic.script import ScriptDirectory  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.exc import DBAPIError  # noqa: E402

from app import create_app, init_db  # noqa: E402
from domain import customer_pool as pool_rules  # noqa: E402
from extensions import db  # noqa: E402
from migrations import versioning  # noqa: E402
from models import Customer, CustomerTransfer, Dept, Role, User  # noqa: E402

NO = "D66M-"
PREVIOUS_REVISION = "0006_customer_followup_v13"
REVISION_FILE = (versioning.MIGRATIONS_DIR / "versions"
                 / "0007_customer_release_dept.py")


def _load_revision_module():
    """按文件路径加载 revision 模块（versions/ 不是 package，不走 import）。"""
    spec = importlib.util.spec_from_file_location("rev0007", REVISION_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _migration_script():
    return ScriptDirectory.from_config(versioning._alembic_config())


# ---------------------------------------------------------------- 契约（不连库）

class TestMigrationContract(unittest.TestCase):
    """迁移常量与 revision 链的守卫：改口径漏改一处就红。"""

    @classmethod
    def setUpClass(cls):
        cls.rev = _load_revision_module()
        cls.script = _migration_script()

    def test_01_no_owner_statuses_match_domain(self):
        self.assertEqual(
            set(self.rev.NO_OWNER_POOL_STATUSES),
            {pool_rules.PUBLIC, pool_rules.LOCKED},
            "0007 的「无归属」池状态集合必须与 domain.customer_pool 同值")
        self.assertNotIn(pool_rules.PRIVATE, self.rev.NO_OWNER_POOL_STATUSES,
                         "私有客户有归属部门，绝不能进清理范围")
        for status in self.rev.NO_OWNER_POOL_STATUSES:
            self.assertIn(status, pool_rules.POOL_STATUSES)

    def test_02_predicate_is_shared_verbatim(self):
        predicate = "pool_status IN ('public', 'locked') AND dept_id IS NOT NULL"
        self.assertIn(predicate, self.rev.CLEAR_STALE_DEPT_SQL)
        self.assertIn(predicate, self.rev.COUNT_STALE_DEPT_SQL)
        self.assertIn(predicate, self.rev.POST_VALIDATE_SQL,
                      "校验谓词必须与清理谓词逐字同源，否则校验形同虚设")

    def test_03_revision_chain_points_at_previous(self):
        # 0007 是链上的一个节点（不再假设它就是 head——0008 已在其后）。
        self.assertEqual(self.rev.revision, "0007_customer_release_dept")
        self.assertEqual(self.rev.down_revision, PREVIOUS_REVISION)
        heads = self.script.get_heads()
        self.assertEqual(len(heads), 1, f"迁移链出现多 head：{heads}")
        self.assertEqual(heads[0], versioning.HEAD_REVISION)
        # 0007 仍然在 head 的祖先链上（被 0008 引用）。
        chain = {r.revision for r in self.script.walk_revisions()}
        self.assertIn(self.rev.revision, chain)

    def test_04_revision_ids_fit_alembic_version_column(self):
        """alembic_version.version_num 是 VARCHAR(32)，超长会在 stamp 时炸。"""
        too_long = [rev.revision for rev in self.script.walk_revisions()
                    if len(rev.revision) > 32]
        self.assertFalse(too_long, f"revision id 超过 32 字符：{too_long}")

    def test_05_migration_adds_no_unique_index(self):
        """纯数据修订：不应出现建索引/唯一约束语句。"""
        source = REVISION_FILE.read_text(encoding="utf-8")
        for forbidden in ("unique=True", "create_index", "create_unique_constraint"):
            self.assertNotIn(forbidden, source,
                             f"0007 应是纯数据修订，不应出现 {forbidden}")

    def test_06_stamp_anchor_chain_is_data_only(self):
        """锚点之后到 head 的每个 revision 必须「stamp 安全」。

        create_all / 旧 init_db 建的库结构已等于 head，只能「stamp 锚点 +
        upgrade head」。因此锚点之后的 revision 要么是**纯数据修订**（无 DDL），
        要么是**显式登记为幂等**的 DDL revision（``STAMP_SAFE_IDEMPOTENT_REVISIONS``
        且源码里确实出现 ``IF NOT EXISTS``）。若链尾出现普通 DDL revision，这条
        路径会在已有列上重复 DDL（DuplicateColumn），必须把锚点前移——但锚点也
        不能越过 0007（否则永久跳过 0007 的数据清理，D85 回归），此时应把该 DDL
        revision 改写成幂等并登记，而不是前移锚点。
        """
        anchor = versioning.STAMP_ANCHOR_REVISION
        head = self.script.get_revision(versioning.HEAD_REVISION)

        chain, current = [], head
        while current is not None and current.revision != anchor:
            chain.append(current)
            current = self.script.get_revision(current.down_revision)
        self.assertTrue(chain, "锚点必须早于 head，否则 stamp 路径无事可做")

        ddl_call = re.compile(
            r"op\.(add_column|drop_column|alter_column|create_index|drop_index"
            r"|create_table|drop_table|create_foreign_key|create_unique_constraint"
            r"|create_check_constraint|execute)\s*\(")
        for rev in chain:
            source = Path(rev.module.__file__).read_text(encoding="utf-8")
            hits = sorted(set(ddl_call.findall(source)))
            if not hits:
                continue  # 纯数据修订，天然可重入
            self.assertIn(
                rev.revision, versioning.STAMP_SAFE_IDEMPOTENT_REVISIONS,
                f"{rev.revision} 在锚点之后含 DDL 调用 {hits}，但未登记为幂等："
                "要么改成纯数据修订，要么写成 IF NOT EXISTS 并加入 "
                "STAMP_SAFE_IDEMPOTENT_REVISIONS")
            self.assertIn(
                "IF NOT EXISTS", source,
                f"{rev.revision} 登记为幂等 DDL，但源码没写 IF NOT EXISTS")


class TestPlanMigrationDecision(unittest.TestCase):
    """``plan_migration`` / ``_require_full_metadata`` 的纯决策测试（不连库）。

    覆盖 2026-12-06 那次真实启动失败：主库是旧 create_all 库，结构停在 0003
    （缺 0004 的 ux_customer_claims_pending），却先被判「结构正常」再被
    启动自检拒绝。这里把「什么库走哪条分支」「缺索引时给什么提示」钉住。
    """

    @classmethod
    def setUpClass(cls):
        import models  # noqa: F401  —— 加载 metadata 供 full-metadata 分支使用

        cls.script = _migration_script()
        cls.all_tables = set(db.metadata.tables)

    def probe(self, *, revision, has_std_name=True, indexes=None, app_tables=None,
              metadata_tables=None):
        from migrations.versioning import SchemaProbe

        return SchemaProbe(
            revision=revision,
            app_tables=app_tables if app_tables is not None else set(self.all_tables),
            metadata_tables=(metadata_tables if metadata_tables is not None
                             else set(self.all_tables)),
            has_customers=True,
            has_std_name=has_std_name,
            indexes=set(indexes) if indexes is not None else set(),
        )

    def test_01_create_all_library_stamps_anchor_then_upgrades(self):
        from migrations import versioning

        probe = self.probe(revision=None, indexes=versioning.HEAD_INDEXES)
        action, reason = versioning.plan_migration(probe, self.script)
        self.assertEqual(action, "stamp_head")
        self.assertIn(versioning.STAMP_ANCHOR_REVISION, reason)
        self.assertIn("upgrade head", reason)

    def test_02_missing_head_index_is_rejected_with_actionable_hint(self):
        from migrations import versioning

        # 真实场景：0004 建立的唯一索引不在库上（旧 create_all 库）
        indexes = [name for name in versioning.HEAD_INDEXES
                   if name != "ux_customer_claims_pending"]
        probe = self.probe(revision=None, indexes=indexes)
        with self.assertRaises(versioning.SchemaStateError) as ctx:
            versioning.plan_migration(probe, self.script)
        message = str(ctx.exception)
        self.assertIn("ux_customer_claims_pending", message)
        self.assertIn("alembic stamp", message,
                      "提示必须给出可执行的修复命令，而不是只说“拒绝”")

    def test_03_versioned_head_with_missing_index_is_rejected(self):
        from migrations import versioning

        indexes = [name for name in versioning.HEAD_INDEXES
                   if name != "ux_customer_claims_pending"]
        probe = self.probe(revision=versioning.HEAD_REVISION, indexes=indexes)
        with self.assertRaises(versioning.SchemaStateError):
            versioning.plan_migration(probe, self.script)

    def test_04_previous_revision_upgrades_to_head(self):
        from migrations import versioning

        probe = self.probe(revision=versioning.CUSTOMER_FOLLOWUP_REVISION,
                           indexes=versioning.HEAD_INDEXES)
        action, reason = versioning.plan_migration(probe, self.script)
        self.assertEqual(action, "upgrade")
        self.assertIn("0007", reason)

    def test_05_head_without_std_name_is_refused(self):
        """没有 std_name 但有版本号 = 结构落后于版本，必须拒绝（不能反向 DDL）。"""
        from migrations import versioning

        probe = self.probe(revision=versioning.HEAD_REVISION, has_std_name=False,
                           indexes=versioning.HEAD_INDEXES)
        with self.assertRaises(versioning.SchemaStateError):
            versioning.plan_migration(probe, self.script)


# ---------------------------------------------------------------- 真实升级

class TestMigration0007Data(unittest.TestCase):
    """在真实 PostgreSQL 上退到 0006 → 造残留数据 → 升到 head。

    0015 起非私有客户带部门的组合会直接被 CHECK 拒绝，因此历史脏行必须在
    0006 旧结构上用原生 SQL 制造，不能再先在 head 用 ORM 插入。
    """

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        cls._ctx = cls.app.app_context()
        cls._ctx.push()
        try:
            init_db()
            cls._seed()
        except Exception:
            db.session.remove()
            cls._ctx.pop()
            raise

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        cls._ctx.pop()

    @classmethod
    def _seed(cls):
        cls._clean()
        role = Role.query.filter_by(name=NO + "员工").first()
        if not role:
            role = Role(name=NO + "员工")
            db.session.add(role)
            db.session.commit()
        cls.dept = Dept.query.filter_by(name=NO + "销售部").first()
        if not cls.dept:
            cls.dept = Dept(name=NO + "销售部", sort=73)
            db.session.add(cls.dept)
            db.session.commit()
        cls.user = User.query.filter_by(username="d66m_staff").first()
        if not cls.user:
            cls.user = User(username="d66m_staff", real_name=NO + "员工",
                            password_hash="x", must_change_password=False)
            db.session.add(cls.user)
        cls.user.role_id = role.id
        cls.user.dept_id = cls.dept.id
        cls.user.status = "启用"
        db.session.commit()
        # 只保留纯 ID：用例里会 db.session.remove()，ORM 对象届时会脱管，
        # 访问 self.dept.id 会抛 DetachedInstanceError（D11 的同类坑）。
        cls.role_id = role.id
        cls.dept_id = cls.dept.id
        cls.user_id = cls.user.id

    @classmethod
    def _clean(cls):
        ids = [c.id for c in Customer.query.filter(
            Customer.customer_no.like(NO + "%")).all()]
        if ids:
            CustomerTransfer.query.filter(
                CustomerTransfer.customer_id.in_(ids)).delete(synchronize_session=False)
            Customer.query.filter(Customer.id.in_(ids)).delete(synchronize_session=False)
        db.session.commit()

    def setUp(self):
        db.session.rollback()
        self._clean()
        self.at_head()

    # ------------------------------------------------------------ 助手
    def current_revision(self):
        with db.engine.connect() as connection:
            return versioning._read_revision(connection)

    def downgrade_to_previous(self):
        # 0008 的 downgrade 含真实 DDL（DROP TABLE / DROP COLUMN），需要表级排他锁。
        # 先释放本会话可能残留的读事务（idle in transaction 会持 ACCESS SHARE 锁，
        # 把 DDL 挡到锁超时），再执行 downgrade——这与文件既有的 db.session.remove()
        # 惯用法一致，只是提前到 downgrade 之前。
        db.session.rollback()
        db.session.remove()
        command.downgrade(versioning._alembic_config(), PREVIOUS_REVISION)
        db.session.remove()
        self.assertEqual(self.current_revision(), PREVIOUS_REVISION,
                         "前置：库必须停在 0006 才能造出旧口径残留行")

    def at_head(self):
        report = versioning.prepare_database()
        self.assertEqual(self.current_revision(), versioning.HEAD_REVISION)
        return report

    def make(self, no, name, *, pool_status, dept_id=None, owner_id=None,
             owner_name=None, deleted=False):
        """在 0006 旧结构上原生插入历史行，绕过当前 ORM 与 0015 约束。"""
        self.assertEqual(self.current_revision(), PREVIOUS_REVISION,
                         "历史脏行只能在 0006 结构上创建")
        with db.engine.begin() as connection:
            row_id = connection.execute(
                text("""
                    INSERT INTO customers
                        (customer_no, name, std_name, pool_status, dept_id,
                         owner_id, owner_name, is_deleted)
                    VALUES
                        (:customer_no, :name, :std_name, :pool_status, :dept_id,
                         :owner_id, :owner_name, :is_deleted)
                    RETURNING id
                """),
                {
                    "customer_no": NO + no,
                    "name": name,
                    "std_name": name,
                    "pool_status": pool_status,
                    "dept_id": dept_id,
                    "owner_id": owner_id,
                    "owner_name": owner_name,
                    "is_deleted": deleted,
                },
            ).scalar_one()
        return SimpleNamespace(id=row_id)

    def constraint_exists(self):
        with db.engine.connect() as connection:
            return connection.execute(text("""
                SELECT EXISTS (
                    SELECT 1
                      FROM pg_constraint
                     WHERE conrelid = 'customers'::regclass
                       AND conname = 'ck_customers_pool_status_dept'
                       AND contype = 'c'
                )
            """)).scalar_one()

    def fresh(self, cid):
        """按 ID 读回本类断言用到的两列（**原生 SQL**，不取整行）。

        2026-12-08 的 0010 给 ``models.Customer`` 加了 ``customers.segment``（C1 业务
        板块）。本类会把库退到 0006 重跑 0007 的存量清理，而 0006 的结构里没有
        segment 列——用 ORM 读 ``Customer`` 会 UndefinedColumn，与本类要验证的
        「非私有客户不得带归属部门」无关。这里只取 ``dept_id`` / ``owner_id``，
        让断言在任意 revision 下都成立（验证意图一字未改）。
        """
        db.session.expire_all()
        # 用短连接读：`db.session` 上的读取会留下一段 idle-in-transaction，持
        # ACCESS SHARE 锁；随后的 0010 upgrade 要 `ALTER TABLE customers`（ACCESS
        # EXCLUSIVE），会被它挡到 lock_timeout（本机实测 5s 后 LockNotAvailable）。
        with db.engine.connect() as connection:
            row = connection.execute(
                text("SELECT dept_id, owner_id FROM customers WHERE id = :cid"),
                {"cid": cid},
            ).first()
        if row is None:
            return None
        return SimpleNamespace(dept_id=row[0], owner_id=row[1])

    # ------------------------------------------------------------ 用例
    def test_10_upgrade_clears_only_non_private_dept(self):
        dept_pk, staff_pk = self.dept_id, self.user_id
        self.downgrade_to_previous()
        public_row = self.make("A001", NO + "公共池带部门",
                               pool_status=pool_rules.PUBLIC, dept_id=dept_pk)
        locked_row = self.make("A002", NO + "锁定带部门",
                               pool_status=pool_rules.LOCKED, dept_id=dept_pk)
        private_row = self.make("A003", NO + "私有带部门",
                                pool_status=pool_rules.PRIVATE, dept_id=dept_pk,
                                owner_id=staff_pk,
                                owner_name=NO + "员工")
        clean_public = self.make("A004", NO + "公共池无部门",
                                 pool_status=pool_rules.PUBLIC)
        deleted_public = self.make("A005", NO + "已删除公共池带部门",
                                   pool_status=pool_rules.PUBLIC, dept_id=dept_pk,
                                   deleted=True)
        public_pk = public_row.id
        locked_pk = locked_row.id
        private_pk = private_row.id
        clean_pk = clean_public.id
        deleted_pk = deleted_public.id
        report = self.at_head()

        self.assertEqual(report.action, "upgrade")
        self.assertIn("0007", report.message,
                      "versioning 必须把 0006 → head 的分支说清楚")
        self.assertIsNone(self.fresh(public_pk).dept_id,
                          "public 残留部门必须清空")
        self.assertIsNone(self.fresh(locked_pk).dept_id,
                          "locked 是公共池子状态，同样不得带部门")
        self.assertIsNone(self.fresh(deleted_pk).dept_id,
                          "已逻辑删除的 public 行同样清理（原值在归属流水里）")
        self.assertEqual(self.fresh(private_pk).dept_id, dept_pk,
                         "私有客户的归属部门绝不能动")
        self.assertIsNone(self.fresh(clean_pk).dept_id)
        self.assertEqual(self.fresh(private_pk).owner_id, staff_pk,
                         "清理不得改写主负责人")

    def test_11_downgrade_is_noop_and_keeps_cleared_data(self):
        self.downgrade_to_previous()
        row = self.make("B001", NO + "降级验证客户",
                        pool_status=pool_rules.PUBLIC, dept_id=self.dept_id)
        row_pk = row.id
        self.at_head()
        self.assertIsNone(self.fresh(row_pk).dept_id)

        # downgrade 是显式空操作：结构不变、数据不回填（回填等于复活缺陷）
        self.downgrade_to_previous()
        self.assertIsNone(self.fresh(row_pk).dept_id,
                          "downgrade 不得把部门写回去")
        self.at_head()

    def test_12_post_validate_fails_closed_on_violation(self):
        self.downgrade_to_previous()
        row = self.make("C001", NO + "校验拦截客户",
                        pool_status=pool_rules.PUBLIC, dept_id=self.dept_id)
        row_pk, dept_pk = row.id, self.dept_id

        rev = _load_revision_module()
        with self.assertRaises(DBAPIError) as ctx:
            with db.engine.begin() as connection:
                connection.execute(text(rev.POST_VALIDATE_SQL))
        self.assertIn("23514", str(ctx.exception),
                      "校验失败必须是 check_violation，且整事务回滚")
        self.assertEqual(self.fresh(row_pk).dept_id, dept_pk,
                         "fail-closed：宁可失败，不静默放过")
        self.at_head()

    def test_13_upgrade_is_idempotent(self):
        self.downgrade_to_previous()
        row = self.make("D001", NO + "幂等验证客户",
                        pool_status=pool_rules.PUBLIC, dept_id=self.dept_id)
        row_pk = row.id

        self.at_head()
        self.assertIsNone(self.fresh(row_pk).dept_id,
                          "第一次升级必须清掉残留部门")
        # 再跑一次（已在 head）：幂等，无副作用
        report = self.at_head()
        self.assertIn("已在 head", report.message)
        self.assertIsNone(self.fresh(row_pk).dept_id)

    def test_14_stamp_path_also_runs_data_migration(self):
        """create_all 库（无 alembic_version）走 stamp 路径时也必须执行 0007。

        这正是 D12 支持的第二种旧库：结构等于 head，但 `stamp head` 只写版本号、
        不跑 upgrade()。若 stamp 到 head，0007 的数据清理会被永久跳过（D66 补强
        的真实缺陷）。这里删掉版本表模拟该场景，断言 prepare_database() 仍清掉残留。
        """
        # 模拟 0015 之前结构已到 head 的 create_all 库：先移除新 CHECK，
        # 原生制造历史脏行，再删除 alembic_version 让启动探测走 stamp 路径。
        db.session.remove()
        with db.engine.begin() as connection:
            connection.execute(text(
                "ALTER TABLE customers DROP CONSTRAINT "
                "IF EXISTS ck_customers_pool_status_dept"
            ))
            row_pk = connection.execute(
                text("""
                    INSERT INTO customers
                        (customer_no, name, std_name, pool_status, dept_id,
                         is_deleted)
                    VALUES
                        (:customer_no, :name, :std_name, :pool_status,
                         :dept_id, false)
                    RETURNING id
                """),
                {
                    "customer_no": NO + "E001",
                    "name": NO + "create_all 残留客户",
                    "std_name": NO + "create_all 残留客户",
                    "pool_status": pool_rules.PUBLIC,
                    "dept_id": self.dept_id,
                },
            ).scalar_one()
            connection.execute(text("DROP TABLE alembic_version"))
        self.assertIsNone(self.current_revision(), "前置：库变成未版本化")

        report = versioning.prepare_database()

        self.assertEqual(report.action, "stamp_head")
        self.assertEqual(report.previous_revision, None)
        self.assertEqual(self.current_revision(), versioning.HEAD_REVISION)
        self.assertIsNone(self.fresh(row_pk).dept_id,
                          "stamp 路径不得跳过 0007 的数据清理")
        self.assertTrue(self.constraint_exists(),
                        "stamp 路径升级到 0015 后必须建立库级 CHECK")

    def test_15_check_constraint_downgrade_upgrade_lifecycle(self):
        """0015 的约束可重复降级/升级，downgrade 只删约束、不回填数据。"""
        self.at_head()
        self.assertTrue(self.constraint_exists())

        db.session.rollback()
        db.session.remove()
        command.downgrade(
            versioning._alembic_config(),
            versioning.CUSTOMER_RELEASE_REQUEST_REVISION,
        )
        self.assertEqual(
            self.current_revision(),
            versioning.CUSTOMER_RELEASE_REQUEST_REVISION,
        )
        self.assertFalse(self.constraint_exists(),
                         "downgrade -1 后 CHECK 必须消失")

        self.at_head()
        self.assertTrue(self.constraint_exists(),
                        "重新 upgrade head 后 CHECK 必须恢复")


if __name__ == "__main__":
    unittest.main(verbosity=2)
