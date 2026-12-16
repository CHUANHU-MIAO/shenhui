"""PK-02 权限码治理（施工包-权限与数据范围-V1.3 §PK-02 / 客户清单 B17、C8）。

覆盖五组：

1. **闭集**（不连库）：`PermissionCode` 的 14 个常量 + 显式登记的
   ``agent.customer_agent`` 构成闭集；`domain.context` 与
   `permission_grant_service` 两份名单**逐字同源**（防漂移）；不开放自由字符串。
2. **格式**（不连库）：``模块.动作[.范围]``（2～3 段），现有 15 个编码全部合规；
   正则与 0012 迁移的 ``FORMAT_REGEX`` 同源（改一处漏改另一处就红）。
3. **严格模式**（纯域 + 连库 + HTTP）：拼错/未登记的编码**查不到即无权限**，
   对超管也一样；库里遗留的死编码既不进 `ctx.grants`、也不打开导出路由；
   服务层拒收非法编码且**零写库**。
4. **库级防线**（连库）：唯一约束拦"同主体同编码重复行"；格式 ``CHECK`` 拦
   非法编码文本（新写入照样严格）。
5. **迁移三态 + 重复数据处置**（真实 alembic）：空库 `upgrade head`；
   create_all 库走 `prepare_database()` 的 stamp 路径且不重复建约束；
   `downgrade -1` → 再 `upgrade head`；**库里已有重复 code 时先去重再建唯一约束
   （不炸）**，并验证保留规则（生效 > 已撤销；长期有效 > 有到期；最近写入 > 更早）。

库名固定 ``runtime_perm_code_governance``（D25：本文件会 drop schema 与
downgrade，与别的测试共享库会互相影响）。
建库：``python scripts\\create_test_dbs.py``（幂等；本文件不使用 setdefault）。
"""
import importlib.util
import re
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_perm_code_governance")  # 硬赋值，禁止 setdefault（D25）
sys.path.insert(0, str(ROOT / "shenhui_app"))

from alembic import command  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402

from app import create_app, init_db  # noqa: E402
from domain import context as ctx_domain  # noqa: E402
from domain.context import (  # noqa: E402
    GM, MANAGER, STAFF, SUPER, PermissionCode, PermissionContext,
)
from extensions import db  # noqa: E402
from migrations import versioning  # noqa: E402
from models import (  # noqa: E402
    Customer, Dept, OpLog, Permission, PermissionGrant, Role, User,
)
from services import permission_grant_service as svc  # noqa: E402
from utils.context_factory import build_permission_context  # noqa: E402

PREVIOUS_REVISION = "0011_dept_leader"
REVISION_FILE = (versioning.MIGRATIONS_DIR / "versions"
                 / "0012_permission_code_unique.py")

FORMAT_CONSTRAINT = "ck_permission_grants_code_format"
UNIQUE_CONSTRAINT = "uq_permission_grant_subject"
CODE_INDEX = "ix_permission_grants_code"

#: 「DDL revision」判定：``op.*`` DDL 调用，或原生 SQL 的 CREATE/ALTER/DROP。
#: 用于**动态**判断「当前 head 是否需要登记为 stamp 幂等」，不把 head 写死。
_DDL_CALL = re.compile(
    r"\bop\.(?:add_column|drop_column|alter_column|create_index|drop_index"
    r"|create_table|drop_table|create_foreign_key|drop_foreign_key"
    r"|create_unique_constraint|create_check_constraint|execute)\s*\("
    r"|\b(?:CREATE|ALTER|DROP)\s+(?:UNIQUE\s+)?(?:TABLE|INDEX|COLUMN|CONSTRAINT)\b",
    re.IGNORECASE)

#: 格式合法但**未登记**的编码 —— 「拼错即放行」的回归样本（真实场景：编码改名后
#: 库里遗留的旧行）。
DEAD_CODE = "customer.exportt"
#: 格式**不合法**的编码文本（库级 CHECK 该拦下）。
MALFORMED_CODE = "Customer Export!"
AGENT_CODE = "agent.customer_agent"

NO = "PK02-"
DEPT_NAME = NO + "治理部"
STAFF_NAME = "pk02_staff"
SUPER_NAME = "pk02_super"
GM_NAME = "pk02_gm"


def _load_revision_module():
    """按文件路径加载 revision 模块（versions/ 不是 package，不走 import）。"""
    spec = importlib.util.spec_from_file_location("rev0012", REVISION_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _migration_script():
    from alembic.script import ScriptDirectory

    return ScriptDirectory.from_config(versioning._alembic_config())


# ---------------------------------------------------------------- 1. 闭集（不连库）


class TestPermissionCodeClosedSet(unittest.TestCase):
    """一期闭集：常量 + 显式登记，没有第三条来源。"""

    def test_01_domain_and_service_share_one_closed_set(self):
        domain_codes = [value for name, value in vars(PermissionCode).items()
                        if not name.startswith("_") and isinstance(value, str)]
        self.assertEqual(len(domain_codes), 14, "V1.3 定义 14 个授权点")
        self.assertEqual(
            set(ctx_domain.KNOWN_PERMISSION_CODES), set(svc.known_codes()),
            "domain.context 的闭集与 permission_grant_service 的名单必须逐字一致"
            "（改一处漏改另一处就是「两套真源」）")
        self.assertEqual(len(ctx_domain.KNOWN_PERMISSION_CODES), 15,
                         "闭集 = 14 个 PermissionCode + agent.customer_agent")
        self.assertEqual(ctx_domain.EXTRA_PERMISSION_CODES, (AGENT_CODE,),
                         "显式登记的扩展编码只有智能体一个（一期闭集，C8）")
        self.assertIn(AGENT_CODE, ctx_domain.KNOWN_PERMISSION_CODES)
        # 顺序 = 界面展示顺序：常量在前、扩展在后
        self.assertEqual(
            ctx_domain.KNOWN_PERMISSION_CODES[:14], tuple(domain_codes))

    def test_02_is_valid_code_is_whitelist_not_regex(self):
        """不可降级成正则：格式合法但未登记的编码必须被拒（PK-02 要点）。"""
        for code in ctx_domain.KNOWN_PERMISSION_CODES:
            self.assertTrue(ctx_domain.is_valid_code(code), code)
            self.assertEqual(ctx_domain.normalize_code(code), code)
        for bad in (DEAD_CODE, "customer.hack", "CUSTOMER.EXPORT", "admin",
                    "customer", "customer.", ".view", "a.b.c.d",
                    "customer.view; drop table", "任意中文", "",
                    " customer._view ", None, 12345, b"customer.view"):
            self.assertFalse(ctx_domain.is_valid_code(bad), repr(bad))
            self.assertIsNone(ctx_domain.normalize_code(bad), repr(bad))
        # 首尾空白归一（与 service 的 .strip() 同口径）：等价编码仍算已登记
        self.assertTrue(ctx_domain.is_valid_code("  customer.view  "))
        self.assertEqual(ctx_domain.normalize_code(" customer.view "), "customer.view")

    def test_03_format_regex_matches_migration(self):
        """格式正则与 0012 迁移的库级 CHECK 同源（2～3 段，现有编码全过）。"""
        rev = _load_revision_module()
        self.assertEqual(rev.FORMAT_REGEX, ctx_domain.CODE_PATTERN.pattern)
        for code in ctx_domain.KNOWN_PERMISSION_CODES:
            self.assertTrue(ctx_domain.is_valid_format(code), code)
        for bad in ("customer", "a.b.c.d", "Customer.View", "customer..view",
                    "customer view", "", DEAD_CODE.replace("t", "T")):
            self.assertFalse(ctx_domain.is_valid_format(bad), repr(bad))
        # 三段码必须放行（PK-02：以现有编码为准，不能按两段卡死）
        self.assertTrue(ctx_domain.is_valid_format("customer.transfer.cross_dept"))

    def test_04_migration_id_and_chain(self):
        """0012 自身的契约（id / down_revision）与**动态** head 校验。

        原断言 ``versioning.HEAD_REVISION == 0012 的 revision`` 编码的是
        「本 revision 即 head」的假设，新增迁移会误红，故改为动态校验：
        head 是哪个 revision 一律从 ``versioning.HEAD_REVISION`` 读取；
        0012 只要求仍在迁移链上，head 则要求存在于链上、模块文件存在，
        且当它是 DDL revision 时必须登记为 stamp 幂等。
        """
        rev = _load_revision_module()
        # 0012 的**内容契约**：它永远是这支 revision，但不要求它永远是 head。
        self.assertEqual(rev.revision, "0012_permission_code_unique")
        self.assertEqual(rev.down_revision, PREVIOUS_REVISION)
        self.assertLessEqual(len(rev.revision), 32,
                             "alembic_version.version_num 是 VARCHAR(32)")

        script = _migration_script()
        heads = script.get_heads()
        self.assertEqual(len(heads), 1, f"迁移链出现多 head：{heads}")
        self.assertEqual(heads[0], versioning.HEAD_REVISION,
                         "versioning.HEAD_REVISION 与实际 alembic head 不一致")

        # 0012 仍是链上节点（后续迁移会接在它后面，不再假设它是链尾）。
        self.assertIsNotNone(script.get_revision(rev.revision),
                             f"{rev.revision} 不在迁移链上")

        # head 必须是链上真实存在的 revision，且 versions/ 下确有对应模块文件。
        self.assertIsNotNone(script.get_revision(versioning.HEAD_REVISION),
                             f"HEAD_REVISION={versioning.HEAD_REVISION} 不是链上 revision")
        head_source_path = (versioning.MIGRATIONS_DIR / "versions"
                            / f"{versioning.HEAD_REVISION}.py")
        self.assertTrue(head_source_path.is_file(),
                        f"head 模块文件不存在：{head_source_path}")

        # head 是 DDL revision 时必须登记为 stamp 幂等：create_all 库走
        # 「stamp 锚点 + upgrade head」会重跑它，未登记的重复 DDL 会炸。
        # 纯数据修订（如 0007）天然可重入，不需要登记。
        head_source = head_source_path.read_text(encoding="utf-8")
        if _DDL_CALL.search(head_source):
            self.assertIn(
                versioning.HEAD_REVISION,
                versioning.STAMP_SAFE_IDEMPOTENT_REVISIONS,
                f"{versioning.HEAD_REVISION} 含 DDL，必须登记进 "
                "STAMP_SAFE_IDEMPOTENT_REVISIONS")

    def test_05_models_declare_same_constraints(self):
        names = {c.name for c in PermissionGrant.__table__.constraints}
        self.assertIn(FORMAT_CONSTRAINT, names,
                      "模型必须声明格式 CHECK，否则 create_all 库与迁移链不一致")
        self.assertIn(UNIQUE_CONSTRAINT, names)
        index_names = {i.name for i in PermissionGrant.__table__.indexes}
        self.assertIn(CODE_INDEX, index_names)


# ---------------------------------------------------------------- 2. 严格模式（纯域）


class TestStrictModeDomain(unittest.TestCase):
    """查不到编码 → 判无权限（不得放行），含超管；死编码不进上下文。"""

    def test_01_unregistered_code_denied_for_every_role(self):
        for role in (SUPER, GM, MANAGER, STAFF, "anon"):
            ctx = PermissionContext.build(
                user_id=1, dept_id=1, role=role,
                grants=set(ctx_domain.KNOWN_PERMISSION_CODES) | {DEAD_CODE})
            self.assertFalse(ctx.has_grant(DEAD_CODE),
                             f"{role} 不得因为一串拼错的编码而获得权限")
            self.assertFalse(ctx.has_grant(None))
            self.assertFalse(ctx.has_grant(123))
            self.assertFalse(ctx.has_grant(""))
            self.assertTrue(ctx.has_grant(PermissionCode.CUSTOMER_DELETE),
                            f"{role} 对**已登记**编码的原有口径不得改变")

    def test_02_build_and_with_grants_drop_dead_codes(self):
        ctx = PermissionContext.build(
            user_id=1, dept_id=1, role=STAFF,
            grants={PermissionCode.CUSTOMER_EXPORT, DEAD_CODE, MALFORMED_CODE})
        self.assertEqual(ctx.grants, frozenset({PermissionCode.CUSTOMER_EXPORT}))
        merged = ctx.with_grants({DEAD_CODE, PermissionCode.CUSTOMER_LOCK})
        self.assertEqual(merged.grants,
                         frozenset({PermissionCode.CUSTOMER_EXPORT,
                                    PermissionCode.CUSTOMER_LOCK}))
        self.assertFalse(merged.has_grant(DEAD_CODE))

    def test_03_super_still_has_every_registered_code(self):
        """严格模式不改变超管口径：已登记编码对 super 仍恒 True（2026-12-08 裁定）。"""
        ctx = PermissionContext.build(user_id=1, dept_id=None, role=SUPER)
        self.assertEqual(ctx.grants, frozenset())
        for code in ctx_domain.KNOWN_PERMISSION_CODES:
            self.assertTrue(ctx.has_grant(code), code)


# ---------------------------------------------------------------- 3/4. 连库 + HTTP


class GovernanceBase(unittest.TestCase):
    """一个部门 + 员工账号 + 超管账号 + 部门矩阵（customer:view/edit）。

    HTTP 夹具**不**常驻 app context（`tests/test_dept_leader_tree.py` 同一口径：
    flask_login 把当前用户缓存在 `g`，而 `g` 属于 app context）。需要查库时逐处
    `with self.app.app_context()`。
    """

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        with cls.app.app_context():
            init_db()
            cls._seed()

    @classmethod
    def _seed(cls):
        roles = {}
        for name in (NO + "员工", "超级管理员", "总经理"):
            role = Role.query.filter_by(name=name).first()
            if role is None:
                role = Role(name=name)
                db.session.add(role)
                db.session.flush()
            roles[name] = role
        dept = Dept.query.filter_by(name=DEPT_NAME).first()
        if dept is None:
            dept = Dept(name=DEPT_NAME, dept_type="sales", sort=196)
            db.session.add(dept)
            db.session.flush()
        for module in ("customer", "dept"):
            for action in ("view", "edit"):
                if Permission.query.filter_by(
                        dept_id=dept.id, module=module, action=action).first() is None:
                    db.session.add(Permission(dept_id=dept.id, module=module,
                                              action=action, allowed=True))

        def user(username, real_name, role_name):
            row = User.query.filter_by(username=username).first()
            if row is None:
                row = User(username=username, real_name=real_name,
                           password_hash="x", status="启用")
                db.session.add(row)
            row.dept_id = dept.id
            row.role_id = roles[role_name].id
            row.must_change_password = False
            db.session.commit()
            return row

        staff = user(STAFF_NAME, NO + "员工", NO + "员工")
        super_admin = user(SUPER_NAME, NO + "超管", "超级管理员")
        gm = user(GM_NAME, NO + "总经理", "总经理")
        cls.dept_id = dept.id
        cls.user_id = staff.id
        cls.super_id = super_admin.id
        cls.gm_id = gm.id

    def setUp(self):
        with self.app.app_context():
            self._clean()

    def tearDown(self):
        with self.app.app_context():
            self._clean()

    def _clean(self):
        """每个用例从"零授权点、零授权审计"出发（授权点跨用例不残留）。"""
        PermissionGrant.query.filter(
            PermissionGrant.subject_type == "user",
            PermissionGrant.subject_id.in_([self.user_id, self.super_id]),
        ).delete(synchronize_session=False)
        OpLog.query.filter(
            OpLog.object_type == svc.OBJECT_TYPE,
            OpLog.object_id.in_([str(self.user_id), str(self.super_id)]),
        ).delete(synchronize_session=False)
        db.session.commit()

    def _client(self, uid=None):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(self.user_id if uid is None else uid)
            sess["_fresh"] = True
        return client

    def _insert_grant(self, code, *, enabled=True, expire_at=None, subject="user",
                      subject_id=None):
        """绕过服务层直写一行（模拟**历史遗留**的脏编码行 / 并发重复行）。"""
        with self.app.app_context():
            with db.engine.begin() as conn:
                return conn.execute(text(
                    "INSERT INTO permission_grants "
                    "(subject_type, subject_id, permission_code, enabled, expire_at, "
                    " created_at) VALUES (:st, :sid, :code, :en, :exp, :now) "
                    "RETURNING id"
                ), {"st": subject,
                    "sid": self.user_id if subject_id is None else subject_id,
                    "code": code, "en": enabled, "exp": expire_at,
                    "now": datetime.now()}).scalar()

    def _grant_rows(self, subject_id=None):
        with self.app.app_context():
            rows = PermissionGrant.query.filter_by(
                subject_type="user",
                subject_id=self.user_id if subject_id is None else subject_id,
            ).all()
            return [(row.id, row.permission_code) for row in rows]


class TestStrictModeDatabase(GovernanceBase):
    """库里有死编码也不放行；服务层拒收非法编码且零写库。"""

    def test_01_dead_code_in_db_grants_nothing(self):
        self._insert_grant(DEAD_CODE)
        with self.app.app_context():
            ctx = build_permission_context(db.session.get(User, self.user_id))
            self.assertFalse(ctx.has_grant(DEAD_CODE),
                             "库里有一行拼错的编码，不得让任何人拿到权限")
            self.assertEqual(ctx.grants, frozenset(),
                             "死编码不得进入上下文（严格模式在域层过滤）")
        # 端到端：入口仍是 403（没有可见客户，死编码不会打开它）
        self.assertEqual(self._client().get("/customers/export").status_code, 403)

        # 对照组（D98）：导出随“可见性”而非授权点——给该员工一条本人主负责客户，
        # 无需任何授权点即可导出；同时证明夹具本身可用。
        with self.app.app_context():
            self._clean()
            Customer.query.filter_by(customer_no="D4GOV-EXPORT-001").delete()
            db.session.add(Customer(
                customer_no="D4GOV-EXPORT-001",
                name="D4 治理导出客户",
                std_name="D4 治理导出客户",
                owner_id=self.user_id,
                status="合作中",
                stage="线索",
                pool_status="private",
            ))
            db.session.commit()
        self.assertEqual(self._client().get("/customers/export").status_code, 200)
        with self.app.app_context():
            ctx = build_permission_context(db.session.get(User, self.user_id))
            self.assertEqual(ctx.grants, frozenset(), "导出成功不是因为死编码生效")

    def test_02_service_rejects_unregistered_and_malformed_codes(self):
        with self.app.app_context():
            actor = db.session.get(User, self.super_id)
            before_rows = PermissionGrant.query.count()
            before_logs = OpLog.query.count()
            for bad in (DEAD_CODE, "customer.hack", MALFORMED_CODE,
                        "CUSTOMER.EXPORT", "admin", "", None, 12345):
                with self.assertRaises(svc.ValidationError, msg=repr(bad)):
                    svc.grant(self.user_id, bad, actor=actor)
            self.assertEqual(PermissionGrant.query.count(), before_rows,
                             "非法编码不得写库")
            self.assertEqual(OpLog.query.count(), before_logs,
                             "非法编码不得留痕（参数都没通过校验）")
            self.assertEqual(self._grant_rows(), [])

    def test_03_db_check_rejects_malformed_code_text(self):
        for bad in (MALFORMED_CODE, "customer", "Customer.View", "a.b.c.d"):
            with self.assertRaises(IntegrityError, msg=repr(bad)) as caught:
                self._insert_grant(bad)
            self.assertEqual(getattr(caught.exception.orig, "sqlstate", ""), "23514",
                             f"{bad!r} 必须是 check_violation（库级格式 CHECK）")
        self.assertEqual(self._grant_rows(), [])

    def test_04_unique_constraint_blocks_duplicate_row(self):
        self._insert_grant(DEAD_CODE)
        with self.assertRaises(IntegrityError) as caught:
            self._insert_grant(DEAD_CODE)
        self.assertEqual(getattr(caught.exception.orig, "sqlstate", ""), "23505",
                         "唯一约束冲突必须是 unique_violation")
        self.assertEqual(len(self._grant_rows()), 1, "同主体同编码只能有一行")
        # 同一编码发给另一个主体是允许的（role/dept/user 三层授权点的正常用法）
        self._insert_grant(DEAD_CODE, subject="dept", subject_id=self.dept_id)
        self.assertEqual(len(self._grant_rows()), 1)


# ---------------------------------------------------------------- 附：总经理入口


class TestDeptLeaderNav(GovernanceBase):
    """PK-03 部门负责人页的**导航入口**（本次小任务）：总经理进不了 /admin，
    只能靠 `templates/base.html` 的独立入口；入口只对总经理与超管渲染，
    但**真正的闸门仍是服务端**（员工直达一律 403）。"""

    def _page(self, uid, path="/workbench"):
        resp = self._client(uid).get(path)
        self.assertEqual(resp.status_code, 200, f"{path} 必须能打开")
        return resp.get_data(as_text=True)

    def test_01_nav_entry_visible_only_for_gm(self):
        # 超管在 /admin 页内已有「部门负责人」区块，导航不再重复给入口；
        # 总经理进不了 /admin，才需要独立导航入口。
        self.assertIn("/admin/dept-leaders", self._page(self.gm_id),
                      "总经理必须在导航里看到部门负责人入口")
        self.assertNotIn("/admin/dept-leaders", self._page(self.super_id),
                         "超管不应看到重复入口，改从 /admin 页内区块进入")
        self.assertIn("部门负责人", self._page(self.super_id, "/admin"),
                      "超管必须在 /admin 页内看到部门负责人区块")
        self.assertNotIn("/admin/dept-leaders", self._page(self.user_id),
                         "员工不该看到入口（且直达 403）")

    def test_02_entry_reachable_but_gate_stays_server_side(self):
        self.assertEqual(
            self._client(self.gm_id).get("/admin/dept-leaders").status_code, 200)
        self.assertEqual(
            self._client(self.super_id).get("/admin/dept-leaders").status_code, 200)
        self.assertEqual(
            self._client(self.user_id).get("/admin/dept-leaders").status_code, 403,
            "隐藏按钮不是权限控制：员工直达必须 403")


# ---------------------------------------------------------------- 5. 迁移三态


class TestPermissionCodeMigration(unittest.TestCase):
    """真实 alembic：空库 / create_all 库 stamp / 回滚往返 / 重复数据处置。"""

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        cls._ctx = cls.app.app_context()
        cls._ctx.push()
        try:
            init_db()
        except Exception:
            db.session.remove()
            cls._ctx.pop()
            raise

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        cls._ctx.pop()

    # ---------------------------------------------------------- 助手

    def current_revision(self):
        with db.engine.connect() as connection:
            return versioning._read_revision(connection)

    def at_head(self):
        report = versioning.prepare_database()
        self.assertEqual(self.current_revision(), versioning.HEAD_REVISION)
        return report

    def downgrade(self, target=PREVIOUS_REVISION):
        # 残留读事务（idle in transaction）持 ACCESS SHARE 锁会挡住 DDL。
        db.session.rollback()
        db.session.remove()
        command.downgrade(versioning._alembic_config(), target)
        db.session.remove()
        self.assertEqual(self.current_revision(), target)

    def drop_everything(self):
        """模拟空库：整 schema 重建（2026-12-16 同 test_dept_leader_tree 修复）。

        A1 删除合同模块后 models 已无 invoices 等旧表，按 metadata 删表会留下
        残留导致 0001 baseline 撞表；改为 DROP SCHEMA 级联后重建，彻底清残留。
        """
        db.session.remove()
        with db.engine.begin() as conn:
            conn.execute(text("DROP SCHEMA public CASCADE"))
            conn.execute(text("CREATE SCHEMA public"))
        db.session.remove()

    def constraints(self):
        """(格式约束数量, 是否已校验), 唯一约束数量, 普通索引数量。"""
        with db.engine.connect() as conn:
            fmt = conn.execute(text(
                "SELECT count(*), coalesce(bool_and(convalidated), false) "
                "FROM pg_constraint WHERE contype = 'c' "
                "AND conrelid = 'permission_grants'::regclass AND conname = :n"
            ), {"n": FORMAT_CONSTRAINT}).one()
            uniq = conn.execute(text(
                "SELECT count(*) FROM pg_constraint c "
                "JOIN pg_attribute a ON a.attrelid = c.conrelid "
                "AND a.attnum = ANY (c.conkey) "
                "WHERE c.contype = 'u' AND c.conrelid = 'permission_grants'::regclass "
                "AND a.attname IN ('subject_type','subject_id','permission_code') "
                "GROUP BY c.oid HAVING count(*) = 3"
            )).fetchall()
            idx = conn.execute(text(
                "SELECT count(*) FROM pg_indexes WHERE tablename = 'permission_grants' "
                "AND indexname = :n"
            ), {"n": CODE_INDEX}).scalar()
        return (fmt[0], fmt[1]), len(uniq), idx

    def code_stats(self):
        """授权数据快照：编码 → 行数（PK-02 验收：现有授权数据不变）。"""
        with db.engine.connect() as conn:
            rows = conn.execute(text(
                "SELECT permission_code, count(*) FROM permission_grants "
                "GROUP BY 1 ORDER BY 1"
            )).fetchall()
        return {code: count for code, count in rows}

    def ensure_subject(self):
        """造一个可用主体（user），重复调用幂等。"""
        with db.engine.begin() as conn:
            uid = conn.execute(text(
                "SELECT id FROM users WHERE username = 'pk02_mig'")).scalar()
            if uid is None:
                uid = conn.execute(text(
                    "INSERT INTO users (username, real_name, password_hash, status, "
                    "session_epoch) VALUES ('pk02_mig', 'PK02迁移主体', 'x', '启用', 0) "
                    "RETURNING id")).scalar()
        return uid

    # ---------------------------------------------------------- 用例

    def test_01_empty_database_upgrade_head(self):
        """路径一：空库 `upgrade head`（0001 → 0012 全链）。"""
        self.drop_everything()
        report = versioning.prepare_database()
        self.assertEqual(report.action, "upgrade")
        self.assertEqual(report.previous_revision, None)
        self.assertEqual(self.current_revision(), versioning.HEAD_REVISION)
        (fmt_count, fmt_valid), uniq_count, idx_count = self.constraints()
        self.assertEqual(fmt_count, 1, "空库升级后必须有编码格式 CHECK")
        self.assertFalse(fmt_valid,
                         "格式 CHECK 写成 NOT VALID（存量脏编码不阻塞升级）")
        self.assertEqual(uniq_count, 1, "唯一约束必须存在，且只有一条")
        self.assertEqual(idx_count, 1)

    def test_02_head_is_idempotent(self):
        self.at_head()
        report = versioning.prepare_database()
        self.assertIn("已在 head", report.message)
        (fmt_count, _), uniq_count, idx_count = self.constraints()
        self.assertEqual((fmt_count, uniq_count, idx_count), (1, 1, 1),
                         "重复 upgrade 不得重复建约束/索引")

    def test_03_create_all_library_stamp_path(self):
        """路径二：create_all 库（结构已到 head，但没有 0012 的约束、无版本表）。

        这正是 0012 要写成幂等 DDL 的原因：create_all 只建缺失的表，不会给已存在
        的表补约束。`prepare_database()` 必须走 stamp 锚点 + upgrade head，
        由 0012 把格式 CHECK 补上，且不能重复挂唯一约束。
        """
        self.at_head()
        db.session.remove()
        with db.engine.begin() as conn:
            conn.execute(text(
                "ALTER TABLE permission_grants DROP CONSTRAINT IF EXISTS "
                f"{FORMAT_CONSTRAINT}"))
            conn.execute(text("DROP TABLE alembic_version"))
        self.assertIsNone(self.current_revision(), "前置：库变成未版本化")
        self.assertEqual(self.constraints()[0][0], 0, "前置：格式约束确实不在")

        report = versioning.prepare_database()

        self.assertEqual(report.action, "stamp_head")
        self.assertEqual(report.previous_revision, None)
        self.assertEqual(self.current_revision(), versioning.HEAD_REVISION)
        (fmt_count, _), uniq_count, idx_count = self.constraints()
        self.assertEqual(fmt_count, 1, "stamp 路径必须补上 0012 的格式 CHECK")
        self.assertEqual(uniq_count, 1, "唯一约束不得被重复挂第二条")
        self.assertEqual(idx_count, 1)

    def test_04_downgrade_then_upgrade_roundtrip(self):
        """路径三：`downgrade -1` → 再 `upgrade head`；授权数据不变。"""
        self.at_head()
        uid = self.ensure_subject()
        with db.engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO permission_grants (subject_type, subject_id, "
                "permission_code, enabled, created_at) "
                "VALUES ('user', :uid, 'customer.export', TRUE, now()) "
                "ON CONFLICT (subject_type, subject_id, permission_code) "
                "DO UPDATE SET enabled = TRUE"), {"uid": uid})
        before = self.code_stats()
        self.assertTrue(before, "前置：库里要有授权数据")

        self.downgrade()
        (fmt_count, _), uniq_count, idx_count = self.constraints()
        self.assertEqual(fmt_count, 0, "downgrade 必须删掉 0012 的格式 CHECK")
        self.assertEqual(uniq_count, 1, "唯一约束归 0002，downgrade 不得删它")
        self.assertEqual(idx_count, 1)
        self.assertEqual(self.code_stats(), before,
                         "downgrade 不得改写授权数据（编码与行数不变）")

        report = versioning.prepare_database()
        self.assertEqual(report.action, "upgrade")
        self.assertIn("0012", report.message)
        self.assertEqual(self.current_revision(), versioning.HEAD_REVISION)
        (fmt_count, _), uniq_count, _ = self.constraints()
        self.assertEqual((fmt_count, uniq_count), (1, 1), "重新升级必须把约束加回来")
        self.assertEqual(self.code_stats(), before, "迁移不得改写授权数据")

    def test_05_duplicate_rows_are_deduped_before_constraint(self):
        """库里已有重复 code：先 UPDATE/去重，再建唯一约束（不炸）。

        真实场景：唯一约束被人工删掉过（或历史库漏建），期间产生了重复行。
        步骤：退到 0011（0012 的 downgrade 只删格式约束）→ 造两组重复行 →
        `prepare_database()` 跑 0012 → 断言去重后再建约束、保留「最强」的那一行。
        """
        self.at_head()
        uid = self.ensure_subject()
        later = (datetime.now() + timedelta(days=30)).replace(microsecond=0)
        sooner = later - timedelta(days=10)
        db.session.remove()
        with db.engine.begin() as conn:
            conn.execute(text(
                "ALTER TABLE permission_grants DROP CONSTRAINT IF EXISTS "
                f"{UNIQUE_CONSTRAINT}"))
            # 组一：已撤销的旧行 + 生效行 + 更晚到期的生效行 → 保留最晚到期的那行
            conn.execute(text(
                "INSERT INTO permission_grants (subject_type, subject_id, "
                "permission_code, enabled, expire_at, created_at) VALUES "
                "('user', :uid, 'customer.view', FALSE, :later, now()), "
                "('user', :uid, 'customer.view', TRUE, :sooner, now()), "
                "('user', :uid, 'customer.view', TRUE, :later, now())"
            ), {"uid": uid, "later": later, "sooner": sooner})
            # 组二：长期有效（NULL）必须是首选，不能被有到期时间的行挤掉
            conn.execute(text(
                "INSERT INTO permission_grants (subject_type, subject_id, "
                "permission_code, enabled, expire_at, created_at) VALUES "
                "('user', :uid, 'customer.lock', TRUE, :later, now()), "
                "('user', :uid, 'customer.lock', TRUE, NULL, now())"
            ), {"uid": uid, "later": later})
        with db.engine.connect() as conn:
            grouped = dict(conn.execute(text(
                "SELECT permission_code, count(*) FROM permission_grants "
                "GROUP BY 1")).fetchall())
        self.assertEqual(grouped.get("customer.view"), 3,
                         "前置：customer.view 有 3 行重复 code")
        self.assertEqual(grouped.get("customer.lock"), 2,
                         "前置：customer.lock 有 2 行重复 code")

        # 退到 0011：0012 的 downgrade 只删格式约束，重复行原样保留
        self.downgrade()
        report = versioning.prepare_database()

        self.assertEqual(report.action, "upgrade")
        self.assertIn("0012", report.message)
        with db.engine.connect() as conn:
            grouped = dict(conn.execute(text(
                "SELECT permission_code, count(*) FROM permission_grants "
                "GROUP BY 1")).fetchall())
            kept = conn.execute(text(
                "SELECT permission_code, enabled, expire_at FROM permission_grants "
                "WHERE permission_code IN ('customer.view', 'customer.lock') "
                "ORDER BY permission_code")).fetchall()
        self.assertEqual(grouped.get("customer.view"), 1,
                         "去重后 customer.view 只剩一行（先 UPDATE/去重，再建约束，不炸）")
        self.assertEqual(grouped.get("customer.lock"), 1,
                         "去重后 customer.lock 只剩一行")
        by_code = {row[0]: (row[1], row[2]) for row in kept}
        self.assertTrue(by_code["customer.view"][0], "组一保留生效行（不是已撤销行）")
        self.assertEqual(by_code["customer.view"][1], later,
                         "组一保留到期更晚的行")
        self.assertIsNone(by_code["customer.lock"][1],
                          "组二保留长期有效（NULL）的行")
        (fmt_count, _), uniq_count, _ = self.constraints()
        self.assertEqual((fmt_count, uniq_count), (1, 1), "去重之后唯一约束已建回")

    def test_06_upgrade_sql_is_reentrant(self):
        """0012 的 SQL 本身可重跑：重复执行去重/建约束/建 CHECK 都无副作用。"""
        self.at_head()
        rev = _load_revision_module()
        with db.engine.begin() as conn:
            # 先确保约束齐备（本用例不依赖前一个用例的收尾状态）
            conn.execute(text(rev.CONSTRAINT_SQL))
            conn.execute(text(rev.CHECK_SQL))
            before = self.constraints()
            for sql in (rev.COUNT_DUPLICATES_SQL, rev.DEDUP_SQL,
                        rev.DISABLE_BAD_FORMAT_SQL, rev.CONSTRAINT_SQL,
                        rev.CHECK_SQL, rev.INDEX_SQL):
                result = conn.execute(text(sql))
                if result.returns_rows:
                    result.fetchall()
        self.assertEqual(self.constraints(), before,
                         "重复执行后约束/索引数量不变（幂等）")

    def test_07_legacy_malformed_row_is_disabled_not_fatal(self):
        """存量格式不合法（早年的脏编码）：先 UPDATE 置 disabled，再建 CHECK，不炸。

        真实场景：格式 CHECK 还不存在的库里有 ``'Bad Code'`` 这类编码。升级必须
        **不阻塞**（NOT VALID 不扫描存量），同时把它置为 ``enabled = FALSE`` ——
        严格模式下这些编码本就判无权限，留着 enabled 只会在界面造出假状态。
        编码文本与行数**不变**（PK-02 验收：现有授权数据不变）。
        """
        self.at_head()
        uid = self.ensure_subject()
        with db.engine.begin() as conn:
            conn.execute(text(
                "ALTER TABLE permission_grants DROP CONSTRAINT IF EXISTS "
                f"{FORMAT_CONSTRAINT}"))
            conn.execute(text(
                "INSERT INTO permission_grants (subject_type, subject_id, "
                "permission_code, enabled, created_at) "
                "VALUES ('user', :uid, :bad, TRUE, now())"),
                {"uid": uid, "bad": MALFORMED_CODE})
            before_total = conn.execute(text(
                "SELECT count(*) FROM permission_grants")).scalar()

        self.downgrade()
        report = versioning.prepare_database()
        self.assertEqual(report.action, "upgrade", "脏编码不得让升级失败")

        with db.engine.connect() as conn:
            after_total = conn.execute(text(
                "SELECT count(*) FROM permission_grants")).scalar()
            row = conn.execute(text(
                "SELECT enabled FROM permission_grants WHERE permission_code = :bad"
            ), {"bad": MALFORMED_CODE}).fetchall()
        self.assertEqual(after_total, before_total, "审计行不得被删除（只改 enabled）")
        self.assertEqual(len(row), 1, "脏编码行仍在（保留审计）")
        self.assertFalse(row[0][0], "格式不合法 = 死编码，必须置为 enabled = FALSE")
        (fmt_count, _), uniq_count, _ = self.constraints()
        self.assertEqual((fmt_count, uniq_count), (1, 1),
                         "CHECK 仍然建成（NOT VALID 不阻塞）")
        # 收尾：清掉这行脏编码，避免影响后续用例的授权数据断言
        with db.engine.begin() as conn:
            conn.execute(text(
                "DELETE FROM permission_grants WHERE permission_code = :bad"),
                {"bad": MALFORMED_CODE})

    def test_08_versioning_registration_and_head_source(self):
        """守卫：head 已登记为幂等、锚点仍 0006、head 源码无 op.* DDL。"""
        self.assertIn(versioning.HEAD_REVISION,
                      versioning.STAMP_SAFE_IDEMPOTENT_REVISIONS)
        self.assertIn(PREVIOUS_REVISION,
                      versioning.STAMP_SAFE_IDEMPOTENT_REVISIONS,
                      "0011 仍在锚点之后，必须继续留在幂等名单里")
        self.assertEqual(versioning.STAMP_ANCHOR_REVISION,
                         "0006_customer_followup_v13", "锚点必须保持 0006")

        source = REVISION_FILE.read_text(encoding="utf-8")
        self.assertIn("IF NOT EXISTS", source)
        self.assertIn("pg_constraint", source)
        ddl_calls = re.findall(
            r"\bop\.(?:add_column|drop_column|alter_column|create_index|drop_index"
            r"|create_table|drop_table|create_foreign_key|execute)\s*\(",
            source)
        self.assertEqual(
            ddl_calls, [],
            f"0012 必须走原生幂等 SQL，不用 op.* DDL：{sorted(set(ddl_calls))}")

        script = _migration_script()
        self.assertEqual(script.get_heads(), [versioning.HEAD_REVISION])
        self.assertIsNotNone(script.get_revision(PREVIOUS_REVISION))
        # 迁移链里每个 revision 的 id 都必须塞得进 VARCHAR(32)
        too_long = [rev.revision for rev in script.walk_revisions()
                    if len(rev.revision) > 32]
        self.assertEqual(too_long, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
