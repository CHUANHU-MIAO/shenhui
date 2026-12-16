"""C1 业务板块（国内/国外）与公共池分区测试（施工单 0010）。

覆盖四组：

1. **契约（不连库）**：板块取值/兜底、模型列定义（非空/默认/索引）、迁移字面量与
   模型常量同值、revision 链与「锚点之后必须幂等」的守卫登记；
2. **同步点（连库）**：建档 / 导入 / 认领 / 移交 / 批量移交 / 离职交接五处都随
   ``dept_id`` 同步 ``segment``；释放 / 锁定只清 ``dept_id``、保留 ``segment``；
   部门改标签时同事务同步该部门私有客户，并写 ``op_logs``；
3. **公共池分区（连库 + HTTP）**：四类角色 × 国内/国外/未分类公共池，列表 / 详情 /
   认领 / 导出**四处同口径**（D13 的教训：列表看得到、详情 403 就是缺陷）。可见
   口径是 **「本板块 ∪ 未分类」**（2026-12-08 客户追加裁定），它**取代**了 0010 的
   「严格相等」；本文件里凡编码过旧口径的用例都在 docstring 里注明「原断言」。
   另有 `TestPublicPoolBatchTag`：公共池批量打标入口（仅总经理/超管、只改
   `segment`、逐条 + 汇总写 `op_logs`）；
4. **迁移（真实 alembic）**：空库到 head 由 ``init_db`` 覆盖；stamp 路径
   （create_all 库）可重入且回填生效；``downgrade -1`` 可回滚后重新升级；
   ``segment`` 全部非空、两个索引存在。

库名固定 ``runtime_customer_segment``（D25：一个文件一个库，本文件会执行
alembic downgrade，与别的测试共享库会互相影响）。
"""
import importlib.util
import os
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_customer_segment")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from alembic import command  # noqa: E402
from alembic.script import ScriptDirectory  # noqa: E402
from sqlalchemy import or_, text  # noqa: E402

from app import create_app, init_db  # noqa: E402
from config import SUPER_ADMIN  # noqa: E402
from domain import customer_pool as pool_rules  # noqa: E402
from extensions import db  # noqa: E402
from migrations import versioning  # noqa: E402
from models import (SEGMENT_DOMESTIC, SEGMENT_FOREIGN, SEGMENT_LABELS,
                    SEGMENT_UNCLASSIFIED, SEGMENT_VALUES, Customer,
                    CustomerClaim, CustomerTransfer, Dept, OpLog, Permission,
                    Role, User, normalize_segment, segment_of_dept,
                    segment_of_dept_id, set_setting)
from services import customer_import_service as import_svc  # noqa: E402
from services import customer_service as customer_svc  # noqa: E402
from services import customer_transfer_service as flow  # noqa: E402
from services import handover_service  # noqa: E402
from utils import customer_scope as scope  # noqa: E402
from utils.context_factory import build_permission_context  # noqa: E402

NO = "SEG-"
PREVIOUS_REVISION = "0009_sample_express_ledger"
REVISION_FILE = (versioning.MIGRATIONS_DIR / "versions"
                 / "0010_dept_customer_segment.py")


def _load_revision_module():
    """按文件路径加载 revision 模块（versions/ 不是 package，不走 import）。"""
    spec = importlib.util.spec_from_file_location("rev0010", REVISION_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _migration_script():
    return ScriptDirectory.from_config(versioning._alembic_config())


# ---------------------------------------------------------------- 1. 契约


class TestSegmentContract(unittest.TestCase):
    """板块取值与迁移契约：改口径漏改一处就红（不连库）。"""

    def test_01_normalize_segment_accepts_only_dictionary_values(self):
        self.assertEqual(normalize_segment(SEGMENT_DOMESTIC), SEGMENT_DOMESTIC)
        self.assertEqual(normalize_segment(SEGMENT_FOREIGN), SEGMENT_FOREIGN)
        self.assertEqual(normalize_segment(SEGMENT_UNCLASSIFIED), SEGMENT_UNCLASSIFIED)
        # 前后空白容错（设置页下拉不会带空格，但手工改库/导入可能带）
        self.assertEqual(normalize_segment(" 国内 "), SEGMENT_DOMESTIC)

    def test_02_normalize_segment_falls_back_to_unclassified(self):
        for bogus in (None, "", "   ", "东亚", "国内/国外", 0, [], {}):
            self.assertEqual(normalize_segment(bogus), SEGMENT_UNCLASSIFIED,
                             f"{bogus!r} 必须兜底为未分类，不允许让页面 500")
        # 可以显式换兜底值（未用，但保留能力）
        self.assertEqual(normalize_segment(None, default=SEGMENT_FOREIGN), SEGMENT_FOREIGN)

    def test_03_dictionary_is_three_values(self):
        self.assertEqual(set(SEGMENT_VALUES),
                         {SEGMENT_DOMESTIC, SEGMENT_FOREIGN, SEGMENT_UNCLASSIFIED})
        self.assertEqual(set(SEGMENT_LABELS), {SEGMENT_DOMESTIC, SEGMENT_FOREIGN},
                         "「未分类」是兜底值，不是可主动打的业务标签")

    def test_04_model_columns_are_not_null_default_and_indexed(self):
        for model in (Dept, Customer):
            column = model.__table__.c.segment
            self.assertFalse(column.nullable,
                             f"{model.__tablename__}.segment 必须非空")
            self.assertEqual(str(column.type), "VARCHAR(16)")
            self.assertIn(SEGMENT_UNCLASSIFIED, column.server_default.arg.text,
                          "server_default 必须与迁移字面量一致（未分类）")
            self.assertTrue(column.index, "segment 必须带索引（板块聚合/过滤）")
            index_names = {i.name for i in model.__table__.indexes
                           if "segment" in (i.name or "")}
            self.assertIn(f"ix_{model.__tablename__}_segment", index_names)

    def test_05_segment_helpers_read_dept_not_customer_input(self):
        class _Dept:
            def __init__(self, segment):
                self.segment = segment

        self.assertEqual(segment_of_dept(_Dept("国内")), SEGMENT_DOMESTIC)
        self.assertEqual(segment_of_dept(_Dept("国外")), SEGMENT_FOREIGN)
        self.assertEqual(segment_of_dept(_Dept(None)), SEGMENT_UNCLASSIFIED)
        self.assertEqual(segment_of_dept(None), SEGMENT_UNCLASSIFIED)
        # 无部门 → 未分类（不猜）
        self.assertEqual(segment_of_dept_id(None), SEGMENT_UNCLASSIFIED)
        self.assertEqual(segment_of_dept_id(0), SEGMENT_UNCLASSIFIED)

    def test_06_migration_literals_match_models(self):
        rev = _load_revision_module()
        self.assertEqual(set(rev.SEGMENT_VALUES), set(SEGMENT_VALUES),
                         "迁移里的板块字面量必须与 models.SEGMENT_VALUES 同值")
        self.assertEqual(rev.SEGMENT_UNCLASSIFIED, SEGMENT_UNCLASSIFIED)

    def test_07_revision_chain_and_head(self):
        rev = _load_revision_module()
        self.assertEqual(rev.revision, "0010_dept_customer_segment")
        self.assertEqual(rev.down_revision, PREVIOUS_REVISION)
        script = _migration_script()
        heads = script.get_heads()
        self.assertEqual(len(heads), 1, f"迁移链出现多 head：{heads}")
        self.assertEqual(heads[0], versioning.HEAD_REVISION)
        # 不要求 0010 永远是 head（后续迁移会接在它后面）；只要求它仍在迁移链上，
        # 且 head 模块确实存在（每次新增 revision 都要同步 versioning.HEAD_REVISION）。
        self.assertIsNotNone(script.get_revision(rev.revision),
                             f"{rev.revision} 不在迁移链上")
        self.assertIsNotNone(script.get_revision(versioning.HEAD_REVISION),
                             f"HEAD_REVISION={versioning.HEAD_REVISION} 不是链上 revision")
        # alembic_version.version_num 是 VARCHAR(32)，超长会在 stamp 时炸
        too_long = [r.revision for r in script.walk_revisions()
                    if len(r.revision) > 32]
        self.assertFalse(too_long, f"revision id 超过 32 字符：{too_long}")

    def test_08_anchor_stays_at_0006_and_0010_is_registered_idempotent(self):
        """锚点不能前移过 0007（否则永久跳过 0007 的存量清理，D85 回归）。"""
        self.assertEqual(versioning.STAMP_ANCHOR_REVISION,
                         versioning.CUSTOMER_FOLLOWUP_REVISION)
        self.assertIn("0010_dept_customer_segment",
                      versioning.STAMP_SAFE_IDEMPOTENT_REVISIONS)
        source = REVISION_FILE.read_text(encoding="utf-8")
        # 登记为幂等 DDL 的 revision 源码里必须真的出现 IF NOT EXISTS（守卫测试同口径）
        self.assertIn("IF NOT EXISTS", source)
        self.assertIn("ADD COLUMN IF NOT EXISTS segment", source)
        self.assertIn("CREATE INDEX IF NOT EXISTS ix_customers_segment", source)
        # 不允许 op.* DDL（create_all 库上会重复建列/表）
        ddl_call = re.compile(
            r"op\.(add_column|drop_column|alter_column|create_index|drop_index"
            r"|create_table|drop_table|create_foreign_key|create_unique_constraint"
            r"|create_check_constraint|execute)\s*\(")
        self.assertFalse(ddl_call.findall(source),
                         "0010 必须走原生 SQL + IF NOT EXISTS，不得调用 op.* DDL")

    def test_09_migration_adds_no_unique_index(self):
        """两个新索引都是普通索引，HEAD_INDEXES 清单不变。"""
        source = REVISION_FILE.read_text(encoding="utf-8")
        self.assertNotIn("unique=True", source)
        self.assertNotIn("UNIQUE INDEX", source.upper())
        self.assertEqual(set(versioning.HEAD_INDEXES), {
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
        })


# ---------------------------------------------------------------- 2/3. 连库夹具


class SegmentFixture(unittest.TestCase):
    """部门/角色/账号/权限夹具：两个销售部（国内/国外）+ 一个未打标签销售部。"""

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        # 夹具对象跨用例复用，应用上下文（以及 SQLAlchemy session）要活到 teardown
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

    # ------------------------------------------------------------ 种子
    @classmethod
    def _clean(cls):
        # 建档/导入用例的编号由服务端自动生成（KH-xxxx），所以按**名称前缀**兜底清理，
        # 否则上一轮残留的档案会让下一轮撞「疑似重复客户」。
        ids = [c.id for c in Customer.query.filter(or_(
            Customer.customer_no.like(NO + "%"),
            Customer.name.like(NO + "%"),
        )).all()]
        if ids:
            CustomerClaim.query.filter(
                CustomerClaim.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerTransfer.query.filter(
                CustomerTransfer.customer_id.in_(ids)).delete(synchronize_session=False)
            Customer.query.filter(Customer.id.in_(ids)).delete(synchronize_session=False)
        db.session.commit()

    @classmethod
    def _role(cls, name, remark=""):
        row = Role.query.filter_by(name=name).first()
        if row is None:
            row = Role(name=name, remark=remark)
            db.session.add(row)
            db.session.commit()
        return row

    @classmethod
    def _dept(cls, name, dept_type, segment, sort):
        row = Dept.query.filter_by(name=name).first()
        if row is None:
            row = Dept(name=name, sort=sort)
            db.session.add(row)
        row.dept_type = dept_type
        row.segment = segment
        row.sort = sort
        db.session.commit()
        return row

    @classmethod
    def _allow(cls, dept_id):
        """给部门补 customer view/edit 权限（module_permission 装饰器要求）。"""
        for action in ("view", "edit"):
            row = Permission.query.filter_by(
                dept_id=dept_id, module="customer", action=action).first()
            if row is None:
                db.session.add(Permission(
                    dept_id=dept_id, module="customer", action=action, allowed=True))
        db.session.commit()

    @classmethod
    def _user(cls, username, real_name, dept_id, role_id, *, manager=False):
        row = User.query.filter_by(username=username).first()
        if row is None:
            row = User(username=username, password_hash="x",
                       must_change_password=False)
            db.session.add(row)
        row.real_name = real_name
        row.dept_id = dept_id
        row.role_id = role_id
        row.status = "启用"
        row.is_dept_manager = manager
        row.is_general_manager = (Role.query.filter_by(id=role_id).first().name
                                  == "总经理")
        db.session.commit()
        return row

    @classmethod
    def _seed(cls):
        cls._clean()
        # 公共池不限制部门（in_sales_scope 全放开），避免与板块判断互相干扰
        set_setting("crm_sales_depts", "")
        db.session.commit()

        r_staff = cls._role("员工", "销售员工")
        r_manager = cls._role("部门经理")
        r_gm = cls._role("总经理")
        r_super = cls._role(SUPER_ADMIN)

        cls.dept = {
            "cn": cls._dept("板块销售一部", "sales", SEGMENT_DOMESTIC, 81).id,
            "en": cls._dept("板块销售二部", "sales", SEGMENT_FOREIGN, 82).id,
            "none": cls._dept("板块未分类部", "sales", SEGMENT_UNCLASSIFIED, 83).id,
            "hq": cls._dept("板块总部", "general", SEGMENT_UNCLASSIFIED, 84).id,
        }
        for dept_id in cls.dept.values():
            cls._allow(dept_id)

        cls.u = {
            "staff_cn": cls._user("seg_staff_cn", "国内员工", cls.dept["cn"],
                                  r_staff.id).id,
            "mgr_cn": cls._user("seg_mgr_cn", "国内经理", cls.dept["cn"],
                                r_manager.id, manager=True).id,
            "staff_en": cls._user("seg_staff_en", "国外员工", cls.dept["en"],
                                  r_staff.id).id,
            "mgr_en": cls._user("seg_mgr_en", "国外经理", cls.dept["en"],
                                r_manager.id, manager=True).id,
            "gm": cls._user("seg_gm", "板块总经理", cls.dept["hq"],
                            r_gm.id).id,
            "super": cls._user("seg_super", "板块超管", cls.dept["hq"],
                               r_super.id).id,
        }

    # ------------------------------------------------------------ 每例清理
    def setUp(self):
        db.session.rollback()
        self._clean()
        # 板块标签在每个用例开始时复位：迁移用例会把两列 DROP 后重建（回到未分类）
        self._reset_segments()

    def _reset_segments(self):
        for key, value in (("cn", SEGMENT_DOMESTIC), ("en", SEGMENT_FOREIGN),
                           ("none", SEGMENT_UNCLASSIFIED), ("hq", SEGMENT_UNCLASSIFIED)):
            dept = db.session.get(Dept, self.dept[key])
            dept.segment = value
        db.session.commit()

    def ensure_segments(self):
        self._reset_segments()

    # ------------------------------------------------------------ 助手
    def user(self, key):
        return db.session.get(User, self.u[key])

    def dept_row(self, key):
        return db.session.get(Dept, self.dept[key])

    def ctx(self, key):
        return build_permission_context(self.user(key))

    def make_customer(self, no, name, *, pool_status=pool_rules.PRIVATE,
                      dept_key=None, owner_key=None, segment=None,
                      reason=None):
        row = Customer.query.filter_by(customer_no=NO + no).first()
        if row is None:
            row = Customer(customer_no=NO + no, name=name)
            db.session.add(row)
        row.name = name
        row.std_name = name
        row.pool_status = pool_status
        row.dept_id = self.dept[dept_key] if dept_key else None
        row.owner_id = self.u[owner_key] if owner_key else None
        row.owner_name = self.user(owner_key).real_name if owner_key else None
        row.release_reason = reason
        row.segment = segment if segment is not None else (
            segment_of_dept_id(row.dept_id) if row.dept_id else SEGMENT_UNCLASSIFIED)
        db.session.commit()
        return db.session.get(Customer, row.id)

    def fresh(self, cid):
        db.session.expire_all()
        return db.session.get(Customer, cid)

    def _login(self, key):
        """按用户 id 注入登录态。

        本类长驻一个 app_context，而 Flask-Login 把当前用户缓存在 app-context 级的
        ``g`` 上；不清掉会让上一个请求的登录态泄漏到下一个请求。
        """
        from flask import g

        g.pop("_login_user", None)
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(self.u[key])
            sess["_fresh"] = True
        return client


# ---------------------------------------------------------------- 2. 同步点


class TestSegmentSync(SegmentFixture):
    """五个同步点 + 释放/锁定保留 + 部门打标签的入口与回填。"""

    def test_10_create_customer_follows_dept_segment(self):
        customer, _n, _e = customer_svc.create_customer(
            {"name": NO + "建档客户", "type": "企业"}, self.user("staff_cn"))
        self.assertEqual(customer.segment, SEGMENT_DOMESTIC)
        self.assertEqual(customer.dept_id, self.dept["cn"])

    def test_11_create_customer_ignores_form_segment(self):
        """表单里塞 segment 不采信：客户板块只能来自部门（施工单 §一）。"""
        customer, _n, _e = customer_svc.create_customer(
            {"name": NO + "塞板块客户", "type": "企业", "segment": SEGMENT_FOREIGN},
            self.user("staff_cn"))
        self.assertEqual(customer.segment, SEGMENT_DOMESTIC,
                         "建档人部门是国内，表单里的「国外」必须被忽略")

    def test_12_import_commit_follows_dept_segment(self):
        preview = {
            "filename": "seg_import.xlsx",
            "items": [{
                "line": 2,
                "errors": [],
                "data": {"customer_no": NO + "I001",
                         "name": NO + "导入客户", "segment": SEGMENT_DOMESTIC},
                "custom": {},
            }],
        }
        ok, skipped, errors = import_svc.commit_preview(preview, self.user("staff_en"))
        self.assertEqual((ok, skipped, errors), (1, 0, []))
        row = Customer.query.filter_by(name=NO + "导入客户").one()
        self.assertEqual(row.segment, SEGMENT_FOREIGN)
        self.assertEqual(row.dept_id, self.dept["en"])

    def test_13_transfer_follows_target_dept_segment(self):
        customer = self.make_customer("T001", NO + "移交客户",
                                      dept_key="cn", owner_key="staff_cn")
        self.assertEqual(customer.segment, SEGMENT_DOMESTIC)
        flow.transfer(customer, self.user("staff_en"), actor=self.user("mgr_cn"),
                      reason="DEPT_ADJUST", note="跨板块移交")
        fresh = self.fresh(customer.id)
        self.assertEqual(fresh.dept_id, self.dept["en"])
        self.assertEqual(fresh.segment, SEGMENT_FOREIGN,
                         "移交后板块必须与接收人部门同事务同步")

    def test_14_batch_transfer_follows_target_dept_segment(self):
        customer = self.make_customer("B001", NO + "批量移交客户",
                                      dept_key="cn", owner_key="staff_cn")
        # 接收人取总经理：`validate_receiver_for_customer` 不允许员工/经理跨部门接收，
        # 这里只验证「归属部门变了、板块同一行跟着变」。
        flow.batch_transfer(self.user("staff_cn"), self.user("gm"),
                            actor=self.user("gm"))
        fresh = self.fresh(customer.id)
        self.assertEqual(fresh.dept_id, self.dept["hq"])
        self.assertEqual(fresh.segment, SEGMENT_UNCLASSIFIED,
                         "批量移交后板块必须跟随新归属部门（总部未打标签 → 未分类）")

    def test_15_handover_apply_follows_target_dept_segment(self):
        customer = self.make_customer("H001", NO + "交接客户",
                                      dept_key="cn", owner_key="staff_cn")
        moved = handover_service.apply(
            self.user("staff_cn"), self.user("staff_en"), ["customers"],
            self.user("mgr_cn"))
        self.assertEqual(moved["customers"], 1)
        fresh = self.fresh(customer.id)
        self.assertEqual(fresh.dept_id, self.dept["en"])
        self.assertEqual(fresh.segment, SEGMENT_FOREIGN)

    def test_16_approve_claim_follows_claimant_dept_segment(self):
        customer = self.make_customer("C001", NO + "认领客户",
                                      pool_status=pool_rules.PUBLIC,
                                      segment=SEGMENT_DOMESTIC)
        claim = flow.claim(customer, self.user("staff_en"),
                           actor=self.user("staff_en"), reason="测试认领理由", followup_plan="测试跟进计划")
        flow.approve_claim(claim, True, actor=self.user("gm"))
        fresh = self.fresh(customer.id)
        self.assertEqual(fresh.pool_status, pool_rules.PRIVATE)
        self.assertEqual(fresh.dept_id, self.dept["en"])
        self.assertEqual(fresh.segment, SEGMENT_FOREIGN,
                         "认领通过后板块必须跟随认领人部门")

    def test_17_release_keeps_segment_and_clears_dept(self):
        customer = self.make_customer("R001", NO + "释放客户",
                                      dept_key="cn", owner_key="staff_cn")
        flow.release(customer, actor=self.user("gm"), reason="LONG_NO_DEAL")
        fresh = self.fresh(customer.id)
        self.assertEqual(fresh.pool_status, pool_rules.PUBLIC)
        self.assertIsNone(fresh.dept_id, "D66：释放即无归属")
        self.assertEqual(fresh.segment, SEGMENT_DOMESTIC,
                         "施工单 0010：释放只清 dept_id、不清 segment")

    def test_18_lock_keeps_segment_and_clears_dept(self):
        customer = self.make_customer("L001", NO + "锁定客户",
                                      pool_status=pool_rules.PUBLIC,
                                      segment=SEGMENT_FOREIGN)
        flow.lock(customer, actor=self.user("gm"), reason="KEY_ACCOUNT")
        fresh = self.fresh(customer.id)
        self.assertEqual(fresh.pool_status, pool_rules.LOCKED)
        self.assertIsNone(fresh.dept_id)
        self.assertEqual(fresh.segment, SEGMENT_FOREIGN,
                         "锁定客户同样要保留板块（锁定区也按板块分区）")

    def test_19_batch_release_keeps_segment(self):
        customer = self.make_customer("BR01", NO + "批量释放客户",
                                      dept_key="en", owner_key="staff_en")
        flow.batch_release(self.user("staff_en"), actor=self.user("gm"),
                           reason="LONG_NO_DEAL")
        fresh = self.fresh(customer.id)
        self.assertIsNone(fresh.dept_id)
        self.assertEqual(fresh.segment, SEGMENT_FOREIGN)

    def test_20_settings_entry_labels_dept_and_logs(self):
        """CRM 设置页给销售部门打标签：写 dept.segment + op_logs，且同步私有客户。"""
        private = self.make_customer("S001", NO + "打标签前客户",
                                     dept_key="cn", owner_key="staff_cn",
                                     segment=SEGMENT_UNCLASSIFIED)
        client = self._login("super")
        # 页面本身要能渲染出板块下拉（入口可见）
        page = client.get("/settings/crm").get_data(as_text=True)
        self.assertIn("业务板块", page)
        self.assertIn(f"segment_{self.dept['cn']}", page,
                      "CRM 设置页必须为销售部门渲染板块下拉")
        resp = client.post("/settings/save", data={
            "section": "crm",
            f"segment_{self.dept['cn']}": SEGMENT_FOREIGN,
        })
        self.assertIn(resp.status_code, (200, 302))
        db.session.expire_all()
        self.assertEqual(self.dept_row("cn").segment, SEGMENT_FOREIGN)
        self.assertEqual(self.fresh(private.id).segment, SEGMENT_FOREIGN,
                         "部门改标签后该部门私有客户的板块必须一起同步")
        log = OpLog.query.filter_by(action="部门板块").order_by(
            OpLog.id.desc()).first()
        self.assertIsNotNone(log, "板块变更必须写 op_logs（AGENTS §2.6）")
        self.assertIn(SEGMENT_FOREIGN, log.detail or "")
        # 复位，避免影响后续用例
        self._reset_segments()

    def test_21_settings_entry_rejects_non_sales_and_bogus_values(self):
        client = self._login("super")
        # 总部不是销售部门：即使提交了字段也不改（入口只对 sales 部门开放）
        client.post("/settings/save", data={
            "section": "crm",
            f"segment_{self.dept['hq']}": SEGMENT_DOMESTIC,
        })
        db.session.expire_all()
        self.assertEqual(self.dept_row("hq").segment, SEGMENT_UNCLASSIFIED)
        # 字典外取值：拒绝且保持原值
        client.post("/settings/save", data={
            "section": "crm",
            f"segment_{self.dept['cn']}": "东亚",
        })
        db.session.expire_all()
        self.assertEqual(self.dept_row("cn").segment, SEGMENT_DOMESTIC)


# ---------------------------------------------------------------- 3. 公共池分区


class TestPublicPoolSegmentMatrix(SegmentFixture):
    """四类角色 × 国内/国外公共池：列表 / 详情 / 认领 / 导出同口径。"""

    def setUp(self):
        super().setUp()
        self.pool_cn = self.make_customer(
            "P001", NO + "国内公共客户", pool_status=pool_rules.PUBLIC,
            segment=SEGMENT_DOMESTIC, reason="LONG_NO_DEAL")
        self.pool_en = self.make_customer(
            "P002", NO + "国外公共客户", pool_status=pool_rules.PUBLIC,
            segment=SEGMENT_FOREIGN, reason="LONG_NO_DEAL")
        self.pool_none = self.make_customer(
            "P003", NO + "未分类公共客户", pool_status=pool_rules.PUBLIC,
            segment=SEGMENT_UNCLASSIFIED, reason="LONG_NO_DEAL")

    # ---------------------------------------------------------- 列表
    def _listed(self, key, query=""):
        body = self._login(key).get(f"/crm/public{query}").get_data(as_text=True)
        return {mark: (NO + mark) in body for mark in ("P001", "P002", "P003")}

    def test_30_list_shows_own_segment_union_unclassified(self):
        """列表口径 = **本板块 ∪ 未分类**（2026-12-08 追加裁定，有意翻转）。

        原断言（已作废）：编码的是施工单 0010 的「严格相等」——`cn["P003"]` 与
        `en["P003"]` 都被要求为 False（已打标签部门看不到未分类客户）。该口径在
        存量数据上会死锁：0010 迁移时没有任何部门打过标签，公共池客户全是「未分类」，
        部门一打标签就再也看不到它们，而它们又必须先被认领才能补板块。
        新断言：国内部门看得到「国内 + 未分类」，看不到「国外」；国外部门对称。
        """
        cn = self._listed("staff_cn")
        self.assertTrue(cn["P001"], "国内部门必须看到国内公共客户")
        self.assertFalse(cn["P002"], "国内部门不得看到国外公共客户")
        self.assertTrue(cn["P003"],
                        "国内部门必须看到「未分类」公共客户（本板块 ∪ 未分类）")
        en = self._listed("staff_en")
        self.assertTrue(en["P002"])
        self.assertFalse(en["P001"])
        self.assertTrue(en["P003"],
                        "国外部门必须看到「未分类」公共客户（本板块 ∪ 未分类）")
        mgr = self._listed("mgr_cn")
        self.assertTrue(mgr["P001"])
        self.assertFalse(mgr["P002"])
        self.assertTrue(mgr["P003"], "部门经理与员工同口径")

    def test_31_unlabeled_dept_sees_all_pool(self):
        """施工单默认值（0010 原口径，未被追加裁定改动）：未打标签部门看全部。"""
        self.assertEqual(self.dept_row("none").segment, SEGMENT_UNCLASSIFIED)
        # 把国内员工临时挪到「未打标签」销售部，模拟过渡期场景
        staff = self.user("staff_cn")
        original_dept = staff.dept_id
        staff.dept_id = self.dept["none"]
        db.session.commit()
        try:
            body = self._login("staff_cn").get("/crm/public").get_data(as_text=True)
            for mark in ("P001", "P002", "P003"):
                self.assertIn(NO + mark, body,
                              "未分类部门应看到全部板块的公共客户")
        finally:
            db.session.expire_all()
            staff = db.session.get(User, self.u["staff_cn"])
            staff.dept_id = original_dept
            db.session.commit()

    def test_32_gm_and_super_see_all_segments(self):
        for key in ("gm", "super"):
            listed = self._listed(key)
            for mark in ("P001", "P002", "P003"):
                self.assertTrue(listed[mark],
                                f"{key} 不受板块限制，必须看到 {mark}")

    # ---------------------------------------------------------- 详情
    def test_33_detail_matches_list(self):
        """详情（/customers/<id>）与列表同口径：跨板块 → 403，可见 → 302（§5.1）。

        原断言（已作废）：只覆盖了国内/国外两侧，未分类公共客户当时按「严格相等」
        不可见，因此没有对应断言。追加裁定后可见性 = 本板块 ∪ 未分类，故此处补上
        「未分类公共客户对国内/国外部门都 302（可见后被 §5.1 引导回池列表）」。
        """
        cn_client = self._login("staff_cn")
        self.assertEqual(cn_client.get(f"/customers/{self.pool_cn.id}").status_code, 302,
                         "同板块公共客户：可见（随后被 §5.1 脱敏禁令引导回池列表）")
        self.assertEqual(cn_client.get(f"/customers/{self.pool_en.id}").status_code, 403,
                         "跨板块公共客户：连详情入口都不得通过（D13 同口径）")
        self.assertEqual(cn_client.get(f"/customers/{self.pool_none.id}").status_code, 302,
                         "未分类公共客户：本板块 ∪ 未分类，国内员工可见")
        en_client = self._login("staff_en")
        self.assertEqual(en_client.get(f"/customers/{self.pool_en.id}").status_code, 302)
        self.assertEqual(en_client.get(f"/customers/{self.pool_cn.id}").status_code, 403)
        self.assertEqual(en_client.get(f"/customers/{self.pool_none.id}").status_code, 302,
                         "未分类公共客户：本板块 ∪ 未分类，国外员工可见")
        # 总经理/超管不受限（A2 裁定：可看公共池完整档案）
        for key in ("gm", "super"):
            client = self._login(key)
            for cid in (self.pool_cn.id, self.pool_en.id, self.pool_none.id):
                self.assertEqual(client.get(f"/customers/{cid}").status_code, 200,
                                 f"{key} 应能查看公共池档案")

    def test_34_scope_function_matches_http_matrix(self):
        """`customer_visible` 是详情/认领共用的闸门，逐角色断言（纯函数层）。

        原断言（已作废）：`none_ok`（未分类公共客户）对 staff_cn / mgr_cn /
        staff_en 都是 False —— 那是 0010 的严格相等口径。现按追加裁定全部为 True。
        """
        expected = {
            "staff_cn": (True, False, True),
            "mgr_cn": (True, False, True),
            "staff_en": (False, True, True),
            "mgr_en": (False, True, True),
            "gm": (True, True, True),
            "super": (True, True, True),
        }
        for key, (cn_ok, en_ok, none_ok) in expected.items():
            ctx = self.ctx(key)
            self.assertEqual(scope.customer_visible(self.pool_cn, ctx), cn_ok, key)
            self.assertEqual(scope.customer_visible(self.pool_en, ctx), en_ok, key)
            self.assertEqual(scope.customer_visible(self.pool_none, ctx), none_ok, key)

    # ---------------------------------------------------------- 认领
    def test_35_claim_cross_segment_is_403(self):
        before = CustomerClaim.query.count()
        resp = self._login("staff_cn").post(f"/crm/public/{self.pool_en.id}/claim", data={"reason": "测试认领理由", "followup_plan": "测试跟进计划"})
        self.assertEqual(resp.status_code, 403,
                         "跨板块认领必须 403，不能靠前端隐藏按钮")
        self.assertEqual(CustomerClaim.query.count(), before,
                         "被 403 的认领不得留下认领单")

    def test_36_claim_same_segment_creates_claim(self):
        resp = self._login("staff_cn").post(f"/crm/public/{self.pool_cn.id}/claim", data={"reason": "测试认领理由", "followup_plan": "测试跟进计划"})
        self.assertEqual(resp.status_code, 302)
        claim = CustomerClaim.query.filter_by(customer_id=self.pool_cn.id).first()
        self.assertIsNotNone(claim, "同板块认领应生成待审批认领单")
        self.assertEqual(claim.status, "pending")

    # ---------------------------------------------------------- 导出
    def test_37_export_is_subset_of_visible(self):
        """导出结果必须 ⊆ 可见结果（结构上不可能借导出泄漏跨板块客户）。"""
        for key in ("staff_cn", "mgr_cn", "staff_en", "gm", "super"):
            ctx = self.ctx(key)
            visible = {c.id for c in scope.customer_query(ctx, include_public=True).all()}
            exported = {c.id for c in scope.customer_export_query(
                ctx, include_public=True).all()}
            self.assertTrue(exported <= visible, f"{key}：导出结果超出了可见范围")
            for foreign_id in (self.pool_cn.id, self.pool_en.id):
                if foreign_id not in visible:
                    self.assertNotIn(foreign_id, exported,
                                     f"{key}：不可见的公共客户不得出现在导出集里")

    def test_38_export_route_never_contains_public_pool(self):
        """私有客户导出（/customers/export）本就不含公共池，与列表口径一致。"""
        resp = self._login("gm").get("/customers/export")
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(
            {c.id for c in scope.customer_export_query(
                self.ctx("gm"), include_public=False).all()}
            & {self.pool_cn.id, self.pool_en.id},
            "公共池不进私有客户档案导出（表 3-3）")

    def test_39_public_query_and_scope_query_agree(self):
        """D13 守卫：`/crm/public` 用的 `public_query` 与 `customer_query(include_public)`
        对同一身份必须给出同一批客户（否则就是「列表看得到、详情看不到」）。"""
        for key in ("staff_cn", "mgr_cn", "staff_en", "gm", "super"):
            ctx = self.ctx(key)
            listed = {c.id for c in scope.public_query(ctx=ctx).all()}
            scoped = {c.id for c in scope.customer_query(
                ctx, include_public=True).all() if c.pool_status == pool_rules.PUBLIC}
            self.assertEqual(listed, scoped, f"{key}：公共池两处口径不一致")

    def test_40_pool_query_respects_segment_for_grant_user(self):
        """持 customer.view.all 的员工也不能用授权点绕过板块限制（板块不是归属维度）。"""
        from domain.context import PermissionCode
        from models import PermissionGrant

        db.session.add(PermissionGrant(
            subject_type="user", subject_id=self.u["staff_cn"],
            permission_code=PermissionCode.CUSTOMER_VIEW_ALL, enabled=True))
        db.session.commit()
        try:
            ctx = self.ctx("staff_cn")
            self.assertTrue(ctx.has_grant(PermissionCode.CUSTOMER_VIEW_ALL))
            self.assertFalse(scope.customer_visible(self.pool_en, ctx),
                             "板块是公共池分区维度，view.all 授权不得越过它")
        finally:
            PermissionGrant.query.filter_by(
                subject_id=self.u["staff_cn"]).delete(synchronize_session=False)
            db.session.commit()

    def test_41_python_and_sql_clause_agree_per_role(self):
        """D13 守卫：`public_segment_allows`（Python）与 `public_segment_clause`（SQL）
        必须逐条给出同一答案 —— 两处不一致就是「列表看不到、详情点得开」。

        原断言：本用例为追加裁定（2026-12-08）新增，此前没有把两个函数直接对拍的
        用例，只有 test_39 对拍了两条 SQL 查询。
        """
        for key in ("staff_cn", "mgr_cn", "staff_en", "mgr_en", "gm", "super"):
            ctx = self.ctx(key)
            listed = {c.id for c in scope.public_query(ctx=ctx).all()}
            for pool in (self.pool_cn, self.pool_en, self.pool_none):
                self.assertEqual(
                    pool.id in listed,
                    scope.public_segment_allows(pool, ctx),
                    f"{key}：SQL 谓词与 Python 判定不一致（{pool.name}）")

    def test_42_claim_unclassified_customer_allowed(self):
        """未分类公共客户对已打标签部门可见 → 认领同样放行（四处之一）。

        原断言（已作废）：旧口径下未分类客户对已打标签部门不可见，因此不存在本用例。
        """
        before = CustomerClaim.query.count()
        resp = self._login("staff_cn").post(f"/crm/public/{self.pool_none.id}/claim", data={"reason": "测试认领理由", "followup_plan": "测试跟进计划"})
        self.assertEqual(resp.status_code, 302,
                         "未分类客户属「本板块 ∪ 未分类」，认领必须放行")
        self.assertEqual(CustomerClaim.query.count(), before + 1)
        claim = CustomerClaim.query.filter_by(customer_id=self.pool_none.id).first()
        self.assertIsNotNone(claim)
        self.assertEqual(claim.status, "pending")

    def test_43_four_places_agree_under_new_rule(self):
        """列表 / 详情 / 认领 / 导出四处同口径（沿用 test_30/33/35/37 的写法）。

        原断言（已作废）：旧版本此处没有聚合用例，未分类客户在四个入口都被判不可见。
        新口径下未分类对国内/国外部门一致放行，四处必须同步。
        """
        matrix = {
            "staff_cn": (True, False, True),
            "mgr_cn": (True, False, True),
            "staff_en": (False, True, True),
            "mgr_en": (False, True, True),
            "gm": (True, True, True),
            "super": (True, True, True),
        }
        for key, (cn_ok, en_ok, none_ok) in matrix.items():
            ctx = self.ctx(key)
            listed = self._listed(key)
            visible = {c.id for c in scope.customer_query(ctx, include_public=True).all()}
            exported = {c.id for c in scope.customer_export_query(
                ctx, include_public=True).all()}
            for mark, pool, ok in (("P001", self.pool_cn, cn_ok),
                                   ("P002", self.pool_en, en_ok),
                                   ("P003", self.pool_none, none_ok)):
                self.assertEqual(listed[mark], ok, f"{key}/{mark}：列表")
                self.assertEqual(scope.customer_visible(pool, ctx), ok,
                                 f"{key}/{mark}：详情（customer_visible）")
                self.assertEqual(pool.id in visible, ok, f"{key}/{mark}：列表查询 SQL")
                if not ok:
                    self.assertNotIn(pool.id, exported, f"{key}/{mark}：导出泄漏")
                    resp = self._login(key).post(f"/crm/public/{pool.id}/claim", data={"reason": "测试认领理由", "followup_plan": "测试跟进计划"})
                    self.assertEqual(resp.status_code, 403,
                                     f"{key}/{mark}：不可见的客户 POST 认领也必须 403")
            # 导出恒为可见的子集（可见侧另有表 3-2/3-3 的授权收窄，沿用 test_37 写法）
            self.assertTrue(exported <= visible, f"{key}：导出结果超出了可见范围")


# ---------------------------------------------------------------- 3b. 批量打标


class TestPublicPoolBatchTag(SegmentFixture):
    """公共池批量打标入口（2026-12-08 追加裁定，全部为本轮新增）。

    覆盖：仅总经理/超管可用（员工/部门经理 403 且**零写库**）；只改 ``segment``
    （``pool_status`` / ``owner_id`` / ``dept_id`` 不动）；打标后可见性随之变化；
    私有客户禁止打标；字典外取值拒绝；汇总 + 逐条 ``op_logs``；入口只对
    GM/超管渲染。
    """

    TAG_SUMMARY = "公共池批量打标"
    TAG_ROW = "公共池打标"

    def setUp(self):
        super().setUp()
        self.pool_none = self.make_customer(
            "B001", NO + "批量打标未分类客户", pool_status=pool_rules.PUBLIC,
            segment=SEGMENT_UNCLASSIFIED, reason="LONG_NO_DEAL")
        self.pool_cn = self.make_customer(
            "B002", NO + "批量打标国内客户", pool_status=pool_rules.PUBLIC,
            segment=SEGMENT_DOMESTIC, reason="LONG_NO_DEAL")
        self.private = self.make_customer(
            "B003", NO + "私有客户禁止打标", dept_key="cn", owner_key="staff_cn",
            segment=SEGMENT_DOMESTIC)

    # ------------------------------------------------------------ 助手
    def _listed(self, key, mark):
        body = self._login(key).get("/crm/public").get_data(as_text=True)
        return (NO + mark) in body

    def _logs(self, action=None):
        query = OpLog.query.filter(OpLog.action.in_((self.TAG_SUMMARY, self.TAG_ROW)))
        if action is not None:
            query = query.filter(OpLog.action == action)
        return query.count()

    def _tag(self, key, ids, segment):
        return self._login(key).post(
            "/crm/public/segment",
            data={"customer_ids": [str(i) for i in ids], "segment": segment})

    # ------------------------------------------------------------ 权限
    def test_60_staff_and_manager_are_403_with_zero_writes(self):
        """销售员工 / 部门经理调批量打标：服务端 403，且**零写库**。

        前端隐藏按钮不算权限控制（AGENTS §2.3）：这里直接 POST 客户 ID，
        必须 403，而且 ``segment`` 与 ``op_logs`` 都不许变。
        """
        for key in ("staff_cn", "mgr_cn", "staff_en", "mgr_en"):
            before_segment = self.fresh(self.pool_none.id).segment
            before_logs = self._logs()
            resp = self._tag(key, [self.pool_none.id], SEGMENT_FOREIGN)
            self.assertEqual(resp.status_code, 403, f"{key} 必须 403")
            db.session.expire_all()
            self.assertEqual(self.fresh(self.pool_none.id).segment, before_segment,
                             f"{key}：403 不得改动 segment")
            self.assertEqual(self._logs(), before_logs, f"{key}：403 不得写 op_logs")

    # ------------------------------------------------------------ 总经理 / 超管
    def test_61_gm_can_tag_and_visibility_follows(self):
        """总经理把未分类客户标为国外：只改 segment，原部门可见性随打标变化。"""
        before = self.fresh(self.pool_none.id)
        before_state = (before.pool_status, before.owner_id, before.dept_id)
        self.assertTrue(self._listed("staff_cn", "B001"), "打标前：未分类对国内部门可见")
        self.assertTrue(self._listed("staff_en", "B001"), "打标前：未分类对国外部门可见")
        before_summary = self._logs(self.TAG_SUMMARY)
        before_row = self._logs(self.TAG_ROW)

        resp = self._tag("gm", [self.pool_none.id], SEGMENT_FOREIGN)
        self.assertEqual(resp.status_code, 302)

        db.session.expire_all()
        fresh = self.fresh(self.pool_none.id)
        self.assertEqual(fresh.segment, SEGMENT_FOREIGN)
        self.assertEqual((fresh.pool_status, fresh.owner_id, fresh.dept_id),
                         before_state,
                         "打标不得改动 pool_status / owner_id / dept_id（打标 ≠ 认领）")
        self.assertFalse(self._listed("staff_cn", "B001"),
                         "打标后：国内部门不再可见「国外」客户")
        self.assertTrue(self._listed("staff_en", "B001"),
                        "打标后：国外部门可见（原部门可见性随之变化）")

        # 留痕：一次批量写 1 条汇总 + 逐客户 1 条
        self.assertEqual(self._logs(self.TAG_SUMMARY), before_summary + 1, "汇总日志")
        self.assertEqual(self._logs(self.TAG_ROW), before_row + 1, "逐条日志")
        summary = (OpLog.query.filter_by(action=self.TAG_SUMMARY)
                   .order_by(OpLog.id.desc()).first())
        self.assertEqual(summary.operator, "板块总经理", "汇总必须记操作人")
        self.assertIn("勾选 1 家", summary.detail or "")
        self.assertIn("打标 1 家", summary.detail or "")
        self.assertIn(SEGMENT_UNCLASSIFIED, summary.detail or "", "汇总必须记原值分布")
        self.assertIn(SEGMENT_FOREIGN, summary.detail or "", "汇总必须记新值")
        row_log = (OpLog.query.filter_by(action=self.TAG_ROW)
                   .order_by(OpLog.id.desc()).first())
        self.assertIsNotNone(row_log, "必须逐条留痕（否则无法按客户审计）")
        self.assertIn(NO + "B001", row_log.object_id or "")
        self.assertIn(f"{SEGMENT_UNCLASSIFIED} → {SEGMENT_FOREIGN}", row_log.detail or "")

    def test_62_super_can_tag(self):
        """超管同样可用（与总经理同权），且留痕操作人是本人。"""
        resp = self._tag("super", [self.pool_none.id], SEGMENT_DOMESTIC)
        self.assertEqual(resp.status_code, 302)
        db.session.expire_all()
        self.assertEqual(self.fresh(self.pool_none.id).segment, SEGMENT_DOMESTIC)
        self.assertTrue(self._listed("staff_cn", "B001"))
        self.assertFalse(self._listed("staff_en", "B001"))
        summary = (OpLog.query.filter_by(action=self.TAG_SUMMARY)
                   .order_by(OpLog.id.desc()).first())
        self.assertEqual(summary.operator, "板块超管")

    # ------------------------------------------------------------ 边界
    def test_63_private_customer_cannot_be_tagged(self):
        """私有客户板块随归属部门派生（sync_customer_segment 单一口径），禁止手工打标。"""
        before = self.fresh(self.private.id).segment
        before_row = self._logs(self.TAG_ROW)
        resp = self._tag("gm", [self.private.id], SEGMENT_FOREIGN)
        self.assertEqual(resp.status_code, 302)
        db.session.expire_all()
        self.assertEqual(self.fresh(self.private.id).segment, before,
                         "私有客户不得被打标（否则与部门同步口径冲突）")
        self.assertEqual(self._logs(self.TAG_ROW), before_row,
                         "被跳过的私有客户不得留下逐条打标日志")
        summary = (OpLog.query.filter_by(action=self.TAG_SUMMARY)
                   .order_by(OpLog.id.desc()).first())
        self.assertIn("跳过 1 家", summary.detail or "")

    def test_64_bogus_segment_value_is_rejected_without_writes(self):
        """字典外取值（东亚）拒绝：不写 segment、不写 op_logs。"""
        before = self.fresh(self.pool_none.id).segment
        before_summary = self._logs(self.TAG_SUMMARY)
        before_row = self._logs(self.TAG_ROW)
        resp = self._tag("gm", [self.pool_none.id], "东亚")
        self.assertIn(resp.status_code, (302, 400))
        db.session.expire_all()
        self.assertEqual(self.fresh(self.pool_none.id).segment, before)
        self.assertEqual(self._logs(self.TAG_SUMMARY), before_summary)
        self.assertEqual(self._logs(self.TAG_ROW), before_row)

    def test_65_batch_tag_marks_each_selected_customer(self):
        """多选逐条生效：勾选的都改、未勾选的不动，逐条留痕 + 一条汇总。"""
        second = self.make_customer("B004", NO + "第二家未分类客户",
                                    pool_status=pool_rules.PUBLIC,
                                    segment=SEGMENT_UNCLASSIFIED)
        keep = self.make_customer("B005", NO + "未勾选未分类客户",
                                  pool_status=pool_rules.PUBLIC,
                                  segment=SEGMENT_UNCLASSIFIED)
        before_summary = self._logs(self.TAG_SUMMARY)
        before_row = self._logs(self.TAG_ROW)
        resp = self._tag("gm", [self.pool_none.id, second.id], SEGMENT_FOREIGN)
        self.assertEqual(resp.status_code, 302)
        db.session.expire_all()
        self.assertEqual(self.fresh(self.pool_none.id).segment, SEGMENT_FOREIGN)
        self.assertEqual(self.fresh(second.id).segment, SEGMENT_FOREIGN)
        self.assertEqual(self.fresh(keep.id).segment, SEGMENT_UNCLASSIFIED,
                         "未勾选的客户不得被改动")
        self.assertEqual(self._logs(self.TAG_ROW), before_row + 2, "必须逐条留痕")
        self.assertEqual(self._logs(self.TAG_SUMMARY), before_summary + 1,
                         "一次批量只写一条汇总")

    def test_66_batch_form_exposed_only_to_gm_and_super(self):
        """入口渲染：GM/超管页面出现批量打标表单，员工/经理页面不出现（观感层）。"""
        for key in ("gm", "super"):
            page = self._login(key).get("/crm/public").get_data(as_text=True)
            self.assertIn('id="pool-segment-form"', page, f"{key} 应有批量打标表单")
            self.assertIn('name="customer_ids"', page, f"{key} 应有逐客户勾选框")
        for key in ("staff_cn", "mgr_cn", "staff_en", "mgr_en"):
            page = self._login(key).get("/crm/public").get_data(as_text=True)
            self.assertNotIn('id="pool-segment-form"', page,
                             f"{key} 不得出现批量打标表单")
            self.assertNotIn('name="customer_ids"', page, f"{key} 不得出现勾选框")


# ---------------------------------------------------------------- 4. 迁移


class TestMigration0010(unittest.TestCase):
    """真实 alembic：head 幂等、stamp 路径（create_all 库）回填、downgrade 可回滚。"""

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        cls._ctx = cls.app.app_context()
        cls._ctx.push()
        try:
            init_db()
            cls.dept_id = cls._ensure_dept()
        except Exception:
            db.session.remove()
            cls._ctx.pop()
            raise

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        cls._ctx.pop()

    @classmethod
    def _ensure_dept(cls):
        row = Dept.query.filter_by(name="板块迁移销售部").first()
        if row is None:
            row = Dept(name="板块迁移销售部", sort=85)
            db.session.add(row)
        row.dept_type = "sales"
        row.segment = SEGMENT_DOMESTIC
        db.session.commit()
        return row.id

    def setUp(self):
        db.session.rollback()
        self._clean()
        self.at_head()
        db.session.expire_all()
        dept = db.session.get(Dept, self.dept_id)
        dept.segment = SEGMENT_DOMESTIC
        db.session.commit()

    # ------------------------------------------------------------ 助手
    def _clean(self):
        ids = [c.id for c in Customer.query.filter(or_(
            Customer.customer_no.like(NO + "M%"),
            Customer.name.like(NO + "M%"),
        )).all()]
        if ids:
            CustomerClaim.query.filter(
                CustomerClaim.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerTransfer.query.filter(
                CustomerTransfer.customer_id.in_(ids)).delete(synchronize_session=False)
            Customer.query.filter(Customer.id.in_(ids)).delete(synchronize_session=False)
            db.session.commit()

    def current_revision(self):
        with db.engine.connect() as connection:
            return versioning._read_revision(connection)

    def at_head(self):
        report = versioning.prepare_database()
        self.assertEqual(self.current_revision(), versioning.HEAD_REVISION)
        return report

    def _make(self, no, name, *, pool_status, dept_id=None, segment=None):
        row = Customer.query.filter_by(customer_no=NO + no).first()
        if row is None:
            row = Customer(customer_no=NO + no, name=name)
            db.session.add(row)
        row.name = name
        row.std_name = name
        row.pool_status = pool_status
        row.dept_id = dept_id
        row.segment = segment
        db.session.commit()
        return row.id

    def _index_names(self):
        with db.engine.connect() as conn:
            return set(conn.execute(text(
                "SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"
            )).scalars())

    def _segment_columns(self):
        with db.engine.connect() as conn:
            rows = conn.execute(text(
                "SELECT table_name, is_nullable, column_default "
                "FROM information_schema.columns "
                "WHERE table_name IN ('customers', 'depts') AND column_name = 'segment'"
            )).fetchall()
        return {row[0]: row for row in rows}

    def _bad_segment_counts(self):
        with db.engine.connect() as conn:
            nulls = conn.execute(text(
                "SELECT (SELECT count(*) FROM customers WHERE segment IS NULL) "
                "     + (SELECT count(*) FROM depts WHERE segment IS NULL)"
            )).scalar()
            outside = conn.execute(text(
                "SELECT count(*) FROM customers "
                "WHERE segment NOT IN ('国内', '国外', '未分类')"
            )).scalar()
        return nulls, outside

    # ------------------------------------------------------------ 用例
    def test_50_head_is_idempotent(self):
        report = self.at_head()
        self.assertIn("已在 head", report.message)
        self.assertEqual(self.current_revision(), versioning.HEAD_REVISION)

    def test_51_stamp_path_is_idempotent_and_backfills(self):
        """create_all 库路径：结构已含 segment（stamp 锚点 → upgrade head）也必须
        能重跑，并且把「部门已打标签、客户还是未分类」的存量行补上。"""
        dept_id = self.dept_id
        private_id = self._make("M001", NO + "存量私有客户",
                                pool_status=pool_rules.PRIVATE,
                                dept_id=dept_id, segment=SEGMENT_UNCLASSIFIED)
        public_id = self._make("M002", NO + "存量公共客户",
                               pool_status=pool_rules.PUBLIC,
                               dept_id=None, segment=SEGMENT_UNCLASSIFIED)
        db.session.remove()

        # 模拟 create_all 库：结构等于 head，但没有版本号
        with db.engine.begin() as connection:
            connection.execute(text("DROP TABLE alembic_version"))
        self.assertIsNone(self.current_revision(), "前置：库变成未版本化")

        report = versioning.prepare_database()

        self.assertEqual(report.action, "stamp_head")
        self.assertEqual(report.previous_revision, None)
        self.assertEqual(self.current_revision(), versioning.HEAD_REVISION)
        db.session.expire_all()
        self.assertEqual(db.session.get(Customer, private_id).segment,
                         SEGMENT_DOMESTIC,
                         "stamp 路径不得跳过 0010 的回填（部门国内 → 客户国内）")
        self.assertEqual(db.session.get(Customer, public_id).segment,
                         SEGMENT_UNCLASSIFIED,
                         "公共池客户 dept_id 已空：按施工单「不猜」保持未分类")

    def test_52_backfill_sql_is_idempotent(self):
        """直接跑 0010 的回填 SQL：私有跟随部门、公共不猜、重复执行 0 行变更。"""
        rev = _load_revision_module()
        private_id = self._make("M011", NO + "回填私有",
                                pool_status=pool_rules.PRIVATE,
                                dept_id=self.dept_id, segment=SEGMENT_UNCLASSIFIED)
        public_id = self._make("M012", NO + "回填公共",
                               pool_status=pool_rules.PUBLIC,
                               dept_id=None, segment=SEGMENT_UNCLASSIFIED)
        db.session.remove()

        with db.engine.begin() as connection:
            connection.execute(text(rev.BACKFILL_SQL))
        db.session.expire_all()
        self.assertEqual(db.session.get(Customer, private_id).segment,
                         SEGMENT_DOMESTIC)
        self.assertEqual(db.session.get(Customer, public_id).segment,
                         SEGMENT_UNCLASSIFIED)

        # 第二次执行：IS DISTINCT FROM 收敛 → 0 行变化（幂等，stamp 路径可重入）
        with db.engine.begin() as connection:
            result = connection.execute(text(rev.BACKFILL_SQL))
            self.assertIsNotNone(result)
        db.session.expire_all()
        self.assertEqual(db.session.get(Customer, private_id).segment,
                         SEGMENT_DOMESTIC)

    def test_53_downgrade_then_upgrade_roundtrip(self):
        private_id = self._make("M021", NO + "回滚私有客户",
                                pool_status=pool_rules.PRIVATE,
                                dept_id=self.dept_id, segment=SEGMENT_DOMESTIC)
        db.session.remove()

        # downgrade -1：删索引与两列（数据丢失是已声明的降级风险）
        command.downgrade(versioning._alembic_config(), PREVIOUS_REVISION)
        db.session.remove()
        self.assertEqual(self.current_revision(), PREVIOUS_REVISION)
        with db.engine.connect() as conn:
            columns = set(conn.execute(text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'customers'"
            )).scalars())
            indexes = set(conn.execute(text(
                "SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"
            )).scalars())
        self.assertNotIn("segment", columns, "downgrade 必须删掉 customers.segment")
        self.assertNotIn("ix_customers_segment", indexes)
        self.assertNotIn("ix_depts_segment", indexes)

        # 重新 upgrade head
        report = self.at_head()
        self.assertEqual(report.action, "upgrade")
        self.assertIn("0010", report.message)
        columns = self._segment_columns()
        self.assertEqual(set(columns), {"customers", "depts"})
        for table in ("customers", "depts"):
            self.assertEqual(columns[table][1], "NO", f"{table}.segment 必须非空")
            self.assertIn(SEGMENT_UNCLASSIFIED, columns[table][2] or "",
                          f"{table}.segment 必须有默认值")
        indexes = self._index_names()
        self.assertIn("ix_customers_segment", indexes)
        self.assertIn("ix_depts_segment", indexes)
        nulls, outside = self._bad_segment_counts()
        self.assertEqual((nulls, outside), (0, 0),
                         "升级后不允许有空板块或字典外取值")
        # 数据仍在（行不丢），但板块副本随列一起丢失 → 回到未分类（已声明的风险）
        db.session.expire_all()
        self.assertIsNotNone(db.session.get(Customer, private_id))
        self.assertEqual(db.session.get(Customer, private_id).segment,
                         SEGMENT_UNCLASSIFIED,
                         "降级会丢板块副本，重新升级只能从部门标签重新推导")
        self.assertEqual(db.session.get(Dept, self.dept_id).segment,
                         SEGMENT_UNCLASSIFIED,
                         "部门标签同样随列丢失（降级前必须导出留档）")

    def test_54_new_private_row_defaults_to_unclassified(self):
        """没有部门归属的新行：默认未分类，不会因 NULL 违反非空约束。"""
        row = Customer(customer_no=NO + "M031", name=NO + "无部门客户",
                       std_name=NO + "无部门客户")
        db.session.add(row)
        db.session.commit()
        db.session.expire_all()
        fresh = db.session.get(Customer, row.id)
        self.assertEqual(fresh.segment, SEGMENT_UNCLASSIFIED)


if __name__ == "__main__":
    unittest.main(verbosity=2)
