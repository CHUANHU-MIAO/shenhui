"""W4a 池状态语义 + 并发守卫 + 释放原因字典 专项测试。

覆盖派单要求的验证项：

1. 状态语义：``lock`` 后 ``pool_status='locked'`` 且 ``claim_status`` 不含「总经理锁定」；
   ``unlock`` 回 ``public``。
2. 释放必填：不传原因编码被拒（状态不变、无归属流水）；``NO_DEMAND`` → 无效客户区；
   ``LONG_NO_DEAL`` → 可认领区。
3. 释放清协办：释放前有 active 协办，释放后协办关系失效。
4. 并发认领互斥：两个线程同时认领只成功 1 个、pending 记录数 = 1；部分唯一索引直测。
5. 审批复查：pending 期间客户被改为 private/locked → 审批通过被拒，归属不被覆盖。
6. D26：``update_customer`` 不传 ``owner_id`` → 归属保持；显式空串 → 清空 + 二次确认。
   D28：``credit_code`` 纳入关键字段。
7. 迁移口径守卫：``versioning.HEAD_REVISION`` == alembic head，``HEAD_INDEXES`` 覆盖
   迁移链建立的唯一索引（防"加了 0005 忘同步"）。
8. A2 兼容路径：只写旧 ``pool`` → 换算进 ``pool_status``；同一次写入显式
   ``pool_status`` → 压过旧 ``pool``（这是过渡性兼容路径，待夹具改用 pool_status 后清理）。
9. R3-4/R3-5/R3-7/R3-8：移交协办默认保留/可清空、原持有人失权、协办人不能发起移交、
   历史记录不丢。

用独立 PostgreSQL 库 runtime_w4a_pool（D25：setup_env 硬赋值 DATA_DIR 并清污染变量）。
"""
import ast
import os
import re
import sys
import threading
import unittest
from datetime import date, timedelta
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_w4a_pool")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from domain import customer_pool as pool_rules  # noqa: E402
from extensions import db  # noqa: E402
from models import (Customer, CustomerClaim, CustomerCoOwner, CustomerFollowup,  # noqa: E402
                    CustomerStageHistory, CustomerTransfer, Dept, OpLog,
                    Permission, Role, User, set_setting)
from services import customer_service as svc  # noqa: E402
from services import customer_transfer_service as flow  # noqa: E402

NO = "POOL-"
LOCK_LITERAL = "总经理锁定"       # 历史字面量（§5.5 起禁止写 claim_status）
PENDING_LABEL = "待审批"          # 认领审批固定枚举


# ---------------------------------------------------------------- 纯领域

class TestPoolDomain(unittest.TestCase):
    """状态机 / 字典 / 分区映射：不触库。"""

    def test_allowed_transitions(self):
        self.assertTrue(pool_rules.can_transition(pool_rules.PRIVATE, pool_rules.PUBLIC))
        self.assertTrue(pool_rules.can_transition(pool_rules.PUBLIC, pool_rules.PRIVATE))
        self.assertTrue(pool_rules.can_transition(pool_rules.PUBLIC, pool_rules.LOCKED))
        self.assertTrue(pool_rules.can_transition(pool_rules.LOCKED, pool_rules.PUBLIC))

    def test_illegal_transitions_report_error(self):
        # private → locked 非法（锁定只能对公共客户）
        self.assertFalse(pool_rules.can_transition(pool_rules.PRIVATE, pool_rules.LOCKED))
        # locked → private 非法（必须先解锁，否则认领会绕过锁定）
        self.assertFalse(pool_rules.can_transition(pool_rules.LOCKED, pool_rules.PRIVATE))
        # 同值不是转移
        self.assertFalse(pool_rules.can_transition(pool_rules.PRIVATE, pool_rules.PRIVATE))
        # 未知值
        self.assertFalse(pool_rules.can_transition("garbage", pool_rules.PUBLIC))
        with self.assertRaises(pool_rules.InvalidPoolTransition):
            pool_rules.ensure_transition(pool_rules.PRIVATE, pool_rules.LOCKED)
        with self.assertRaises(pool_rules.InvalidPoolStatus):
            pool_rules.ensure_transition("garbage", pool_rules.PUBLIC)
        with self.assertRaises(pool_rules.InvalidPoolStatus):
            pool_rules.ensure_pool_status("garbage")

    def test_release_reason_dictionary_is_verbatim(self):
        """表 5-4 的 10 个编码逐字照抄：中文名 / 是否属有需求未成交 / 分区归属。"""
        labels = {
            "LONG_NO_DEAL": "长期未成交",
            "NO_DEMAND": "客户无需求",
            "WRONG_INDUSTRY": "非目标行业",
            "PRICE": "价格不匹配",
            "QUALITY": "产品质量不达标",
            "COMPETITION": "市场竞争失利",
            "CAPACITY": "业务员精力不足",
            "CLOSED": "客户停业或转产",
            "GIVE_UP": "主动放弃",
            "OTHER": "其他",
        }
        scenarios = {
            "LONG_NO_DEAL": "未成单超期、成交后无新成交",
            "NO_DEMAND": "无效客户",
            "WRONG_INDUSTRY": "无效客户",
            "PRICE": "成交后无新成交",
            "QUALITY": "成交后无新成交",
            "COMPETITION": "成交后无新成交",
            "CAPACITY": "成交后无新成交、主动释放",
            "CLOSED": "成交后无新成交、主动释放",
            "GIVE_UP": "主动释放",
            "OTHER": "通用",
        }
        demand = {
            "LONG_NO_DEAL": True, "NO_DEMAND": False, "WRONG_INDUSTRY": False,
            "PRICE": True, "QUALITY": True, "COMPETITION": True, "CAPACITY": True,
            "CLOSED": False, "GIVE_UP": True, "OTHER": None,
        }
        zones = {
            "NO_DEMAND": pool_rules.ZONE_INVALID,
            "WRONG_INDUSTRY": pool_rules.ZONE_INVALID,
            "CLOSED": pool_rules.ZONE_ARCHIVED,
        }
        self.assertEqual(len(labels), 10, "表 5-4 是 10 个编码")
        self.assertEqual(set(pool_rules.RELEASE_REASON_CODES), set(labels))
        for code, label in labels.items():
            item = pool_rules.RELEASE_REASONS[code]
            self.assertEqual(item[0], label, f"{code} 中文名与表 5-4 不一致")
            self.assertEqual(item[1], scenarios[code], f"{code} 适用情形不一致")
            self.assertEqual(item[2], demand[code], f"{code} 有需求未成交标记不一致")
            self.assertEqual(item[3], zones.get(code, pool_rules.ZONE_CLAIMABLE),
                             f"{code} 分区归属不一致")

    def test_zone_mapping_and_claimable(self):
        self.assertEqual(pool_rules.release_zone("NO_DEMAND"), pool_rules.ZONE_INVALID)
        self.assertEqual(pool_rules.release_zone("WRONG_INDUSTRY"), pool_rules.ZONE_INVALID)
        self.assertEqual(pool_rules.release_zone("LONG_NO_DEAL"), pool_rules.ZONE_CLAIMABLE)
        self.assertEqual(pool_rules.release_zone("CLOSED"), pool_rules.ZONE_ARCHIVED)
        # 无原因/非法原因：保守归入可认领区（不从无效/归档分区凭空排除）
        self.assertEqual(pool_rules.release_zone(None), pool_rules.ZONE_CLAIMABLE)
        self.assertTrue(pool_rules.is_claimable_reason("NO_DEMAND"),
                        "无效客户仍可被认领（§5.5）")
        self.assertTrue(pool_rules.is_claimable_reason(None))
        self.assertFalse(pool_rules.is_claimable_reason("CLOSED"))
        self.assertEqual(set(pool_rules.INVALID_ZONE_CODES), {"NO_DEMAND", "WRONG_INDUSTRY"})
        self.assertEqual(set(pool_rules.ARCHIVED_ZONE_CODES), {"CLOSED"})

    def test_require_release_reason(self):
        """R2-8：空原因/非法编码都不允许提交。"""
        self.assertEqual(pool_rules.require_release_reason(" no_demand "), "NO_DEMAND")
        with self.assertRaises(pool_rules.ReleaseReasonRequired):
            pool_rules.require_release_reason("")
        with self.assertRaises(pool_rules.ReleaseReasonRequired):
            pool_rules.require_release_reason(None)
        with self.assertRaises(pool_rules.ReleaseReasonInvalid):
            pool_rules.require_release_reason("自由文本原因")

    def test_claim_status_normalization_translates_legacy_lock(self):
        """§5.5：claim_status 只留认领审批枚举；历史「总经理锁定」转写为 locked。"""
        self.assertEqual(pool_rules.normalize_claim_status(PENDING_LABEL),
                         (PENDING_LABEL, None))
        self.assertEqual(pool_rules.normalize_claim_status(""),
                         (pool_rules.CLAIM_STATUS_NONE, None))
        self.assertEqual(pool_rules.normalize_claim_status(LOCK_LITERAL),
                         (pool_rules.CLAIM_STATUS_NONE, pool_rules.LOCKED))

    def test_legacy_mapping(self):
        self.assertEqual(pool_rules.legacy_pool_status("public", ""), pool_rules.PUBLIC)
        self.assertEqual(pool_rules.legacy_pool_status("private", LOCK_LITERAL),
                         pool_rules.LOCKED)
        self.assertEqual(pool_rules.legacy_pool_status(None, None), pool_rules.PRIVATE)
        # 旧 pool 是二值：locked 归入 public，老读代码语义不失效
        self.assertEqual(pool_rules.legacy_pool_value(pool_rules.LOCKED), "public")
        self.assertEqual(pool_rules.legacy_pool_value(pool_rules.PRIVATE), "private")


# ---------------------------------------------------------------- 迁移口径守卫

def _unique_index_names_from_migrations(versions_dir):
    """解析迁移里的唯一索引：op.create_index(unique=True) + 原生 CREATE UNIQUE INDEX。"""
    created = set()
    from migrations import versioning as _versioning
    anchor = _versioning.STAMP_ANCHOR_REVISION
    for path in sorted(versions_dir.glob("*.py")):
        source = path.read_text(encoding="utf-8")
        # 锚点之后的迁移允许用原生幂等 SQL 建唯一索引，AST 解析不到，补文本扫描。
        # 锚点之前（0001/0014）的历史唯一索引不属于 HEAD_INDEXES 维护范围。
        if path.stem >= anchor:
            created.update(re.findall(
                r"CREATE\s+UNIQUE\s+INDEX(?:\s+IF\s+NOT\s+EXISTS)?\s+([A-Za-z_][A-Za-z0-9_]*)",
                source, re.IGNORECASE,
            ))
            created.update(re.findall(
                r"CONSTRAINT\s+([A-Za-z_][A-Za-z0-9_]*)\s+UNIQUE\s*\(",
                source, re.IGNORECASE,
            ))
        tree = ast.parse(source)
        consts = {}
        for node in tree.body:
            if (isinstance(node, ast.Assign) and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name)
                    and isinstance(node.value, ast.Constant)
                    and isinstance(node.value.value, str)):
                consts[node.targets[0].id] = node.value.value
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not (isinstance(func, ast.Attribute) and func.attr == "create_index"):
                continue
            if not any(kw.arg == "unique" and getattr(kw.value, "value", False) is True
                       for kw in node.keywords):
                continue
            if not node.args:
                continue
            arg = node.args[0]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                created.add(arg.value)
            elif isinstance(arg, ast.Name) and arg.id in consts:
                created.add(consts[arg.id])
    return created


class TestVersioningGuard(unittest.TestCase):
    """防回归：以后新增 revision 忘了同步 versioning.py 时当场红。"""

    @classmethod
    def setUpClass(cls):
        from migrations import versioning
        cls.versioning = versioning

    def test_head_constant_matches_alembic_head(self):
        from alembic.script import ScriptDirectory

        script = ScriptDirectory.from_config(self.versioning._alembic_config())
        heads = script.get_heads()
        self.assertEqual(len(heads), 1, f"迁移链出现多 head：{heads}")
        self.assertEqual(heads[0], self.versioning.HEAD_REVISION,
                         "versioning.HEAD_REVISION 与实际 alembic head 不一致")
        self.assertIsNotNone(script.get_revision(self.versioning.HEAD_REVISION))

    def test_head_indexes_cover_unique_indexes_from_migrations(self):
        """HEAD_INDEXES 必须与迁移链建立的唯一索引集合一致（双向）。"""
        versions = Path(self.versioning.MIGRATIONS_DIR) / "versions"
        created = _unique_index_names_from_migrations(versions)
        self.assertTrue(created, "未从迁移文件里解析出任何唯一索引，检查解析逻辑")
        self.assertEqual(
            created, set(self.versioning.HEAD_INDEXES),
            "迁移链建立的唯一索引与 versioning.HEAD_INDEXES 不一致："
            f"迁移 {sorted(created)} vs 登记 {sorted(self.versioning.HEAD_INDEXES)}")


# ---------------------------------------------------------------- 库级夹具

class PoolBase(unittest.TestCase):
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
        set_setting("crm_sales_depts", "")
        set_setting("crm_stale_days", "30")
        cls._clean()
        db.session.commit()

        def ensure_role(name):
            row = Role.query.filter_by(name=name).first()
            if not row:
                row = Role(name=name)
                db.session.add(row)
                db.session.commit()
            return row

        staff_role = ensure_role("W4A员工")
        mgr_role = ensure_role("部门经理")
        gm_role = ensure_role("总经理")
        dept = Dept.query.filter_by(name="W4A销售部").first()
        if not dept:
            dept = Dept(name="W4A销售部", sort=95)
            db.session.add(dept)
            db.session.commit()
        cls.dept_id = dept.id
        for action in ("view", "edit"):
            if not Permission.query.filter_by(
                    dept_id=dept.id, module="customer", action=action).first():
                db.session.add(Permission(
                    dept_id=dept.id, module="customer", action=action, allowed=True))
        db.session.commit()

        def user(username, name, role_id, mgr=False, gm=False):
            row = User.query.filter_by(username=username).first()
            if not row:
                row = User(username=username, real_name=name, dept_id=dept.id,
                           role_id=role_id, password_hash="x", status="启用",
                           must_change_password=False)
                db.session.add(row)
            row.dept_id = dept.id
            row.role_id = role_id
            row.is_dept_manager = mgr
            row.is_general_manager = gm
            row.status = "启用"
            db.session.commit()
            return row

        cls.u_staff_a = user("w4a_staff_a", "W4A员工甲", staff_role.id)
        cls.u_staff_b = user("w4a_staff_b", "W4A员工乙", staff_role.id)
        cls.u_manager = user("w4a_manager", "W4A部门经理", mgr_role.id, mgr=True)
        cls.u_gm = user("w4a_gm", "W4A总经理", gm_role.id, gm=True)

    @classmethod
    def _clean(cls):
        ids = [c.id for c in Customer.query.filter(
            Customer.customer_no.like(NO + "%")).all()]
        if ids:
            CustomerClaim.query.filter(
                CustomerClaim.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerTransfer.query.filter(
                CustomerTransfer.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerCoOwner.query.filter(
                CustomerCoOwner.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerFollowup.query.filter(
                CustomerFollowup.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerStageHistory.query.filter(
                CustomerStageHistory.customer_id.in_(ids)).delete(synchronize_session=False)
            Customer.query.filter(Customer.id.in_(ids)).delete(synchronize_session=False)

    def setUp(self):
        db.session.rollback()
        self._clean()
        db.session.commit()

    def users(self):
        return {
            "staff_a": db.session.get(User, self.u_staff_a.id),
            "staff_b": db.session.get(User, self.u_staff_b.id),
            "manager": db.session.get(User, self.u_manager.id),
            "gm": db.session.get(User, self.u_gm.id),
        }

    def customer(self, no, name, owner=None, status=None, reason=None):
        """按 no 幂等建档；owner 传 User 或 None；status 默认由 owner 推断。"""
        row = Customer.query.filter_by(customer_no=NO + no).first()
        if not row:
            row = Customer(customer_no=NO + no, name=name)
            db.session.add(row)
            db.session.flush()
        pool_status = status or (
            pool_rules.PUBLIC if owner is None else pool_rules.PRIVATE)
        row.pool_status = pool_status
        row.owner_id = owner.id if owner else None
        row.owner_name = owner.real_name if owner else None
        row.dept_id = (
            owner.dept_id if owner is not None
            and pool_status == pool_rules.PRIVATE else None
        )
        row.release_reason = reason
        db.session.commit()
        fresh = db.session.get(Customer, row.id)
        if owner is not None:
            _ = fresh.owner  # 预加载关系，避免 release 后懒加载触发过早 autoflush。
        return fresh

    def add_coowner(self, customer, user):
        row = CustomerCoOwner(customer_id=customer.id, user_id=user.id,
                              status="active", added_by=customer.owner_id)
        db.session.add(row)
        db.session.commit()
        return row

    def release(self, customer, **kwargs):
        """调用释放服务前重新预加载 owner，避免测试会话 autoflush 时序干扰。"""
        fresh = db.session.get(Customer, customer.id)
        _ = fresh.owner
        return flow.release(fresh, **kwargs)


class TestPoolStatusDeptDatabaseConstraint(PoolBase):
    """库级不变量：只有 private 客户允许携带 dept_id。"""

    INSERT_SQL = text("""
        INSERT INTO customers
            (customer_no, name, std_name, stage, pool_status, dept_id, is_deleted)
        VALUES
            (:customer_no, :name, :std_name, '线索', :pool_status, :dept_id, false)
        RETURNING id
    """)

    def test_public_with_dept_is_rejected_by_database(self):
        with self.assertRaises(IntegrityError):
            with db.engine.begin() as connection:
                connection.execute(self.INSERT_SQL, {
                    "customer_no": NO + "DB001",
                    "name": "库约束公共池带部门",
                    "std_name": "库约束公共池带部门",
                    "pool_status": pool_rules.PUBLIC,
                    "dept_id": self.dept_id,
                })

    def test_private_with_dept_and_public_without_dept_are_allowed(self):
        with db.engine.begin() as connection:
            private_id = connection.execute(self.INSERT_SQL, {
                "customer_no": NO + "DB002",
                "name": "库约束私有带部门",
                "std_name": "库约束私有带部门",
                "pool_status": pool_rules.PRIVATE,
                "dept_id": self.dept_id,
            }).scalar_one()
            public_id = connection.execute(self.INSERT_SQL, {
                "customer_no": NO + "DB003",
                "name": "库约束公共池无部门",
                "std_name": "库约束公共池无部门",
                "pool_status": pool_rules.PUBLIC,
                "dept_id": None,
            }).scalar_one()

        self.assertIsNotNone(private_id)
        self.assertIsNotNone(public_id)


class TestPoolStatusSemantics(PoolBase):
    """验证项 1：lock/unlock 走 pool_status，claim_status 不再承载锁定。"""

    def test_lock_writes_pool_status_and_unlock_restores_public(self):
        u = self.users()
        c = self.customer("S001", "锁定测试客户", owner=None,
                          status=pool_rules.PUBLIC)
        flow.lock(c, actor=u["gm"], reason="RISK")
        fresh = db.session.get(Customer, c.id)
        self.assertEqual(fresh.pool_status, pool_rules.LOCKED)
        self.assertEqual(fresh.claim_status, pool_rules.CLAIM_STATUS_NONE)
        self.assertNotEqual(fresh.claim_status, LOCK_LITERAL)
        # 旧 pool 双写：locked 归入 public，老读代码语义不失效
        self.assertEqual(fresh.pool, "public")
        self.assertEqual(CustomerTransfer.query.filter_by(
            customer_id=fresh.id, action=flow.ACTION_LOCK).count(), 1)

        flow.unlock(fresh, actor=u["gm"], reason="OTHER")
        fresh = db.session.get(Customer, c.id)
        self.assertEqual(fresh.pool_status, pool_rules.PUBLIC)
        self.assertEqual(fresh.pool, "public")
        self.assertEqual(CustomerTransfer.query.filter_by(
            customer_id=fresh.id, action=flow.ACTION_UNLOCK).count(), 1)
        from utils.customer_scope import public_query
        self.assertIn(fresh.id, [x.id for x in public_query().all()])

    def test_lock_private_customer_is_illegal_by_state_machine(self):
        u = self.users()
        c = self.customer("S002", "私有不可锁定", owner=u["staff_a"],
                          status=pool_rules.PRIVATE)
        with self.assertRaises(flow.TransferError):
            flow.lock(c, actor=u["gm"])
        self.assertEqual(db.session.get(Customer, c.id).pool_status,
                         pool_rules.PRIVATE)

    def test_legacy_lock_literal_is_translated_not_stored(self):
        c = self.customer("S003", "历史字面量", owner=None,
                          status=pool_rules.PUBLIC)
        stale = db.session.get(Customer, c.id)
        stale.pool = "public"
        stale.claim_status = LOCK_LITERAL
        db.session.commit()
        fresh = db.session.get(Customer, c.id)
        self.assertEqual(fresh.pool_status, pool_rules.LOCKED)
        self.assertEqual(fresh.claim_status, "", "「总经理锁定」不得落库")


class TestReleaseRules(PoolBase):
    """验证项 2/3：释放必填编码 + 分区映射 + 清协办。"""

    def test_release_without_reason_is_rejected(self):
        u = self.users()
        c = self.customer("R001", "释放必填客户", owner=u["staff_a"])
        with self.assertRaises(flow.TransferError):
            self.release(c, actor=u["gm"], reason="")
        with self.assertRaises(flow.TransferError):
            self.release(c, actor=u["gm"], reason="自由文本原因")
        fresh = db.session.get(Customer, c.id)
        self.assertEqual(fresh.pool_status, pool_rules.PRIVATE)
        self.assertIsNone(fresh.release_reason)
        self.assertEqual(CustomerTransfer.query.filter_by(
            customer_id=fresh.id).count(), 0, "被拒的释放不得写归属流水")
        self.assertEqual(fresh.owner_id, u["staff_a"].id)

    def test_release_no_demand_goes_invalid_zone(self):
        u = self.users()
        c = self.customer("R002", "客户无需求客户", owner=u["staff_a"])
        self.release(c, actor=u["gm"], reason="no_demand")  # 大小写不敏感，落库大写
        fresh = db.session.get(Customer, c.id)
        self.assertEqual(fresh.pool_status, pool_rules.PUBLIC)
        self.assertEqual(fresh.release_reason, "NO_DEMAND")
        self.assertIsNone(fresh.owner_id)
        self.assertIsNone(fresh.owner_name)
        self.assertEqual(pool_rules.release_zone(fresh.release_reason),
                         pool_rules.ZONE_INVALID)
        self.assertTrue(pool_rules.is_claimable_reason(fresh.release_reason),
                        "无效客户仍可被认领（§5.5）")
        rows = CustomerTransfer.query.filter_by(
            customer_id=fresh.id, action=flow.ACTION_RELEASE).all()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].reason, "NO_DEMAND")

    def test_release_long_no_deal_goes_claimable_zone(self):
        u = self.users()
        c = self.customer("R003", "长期未成交客户", owner=u["staff_a"])
        self.release(c, actor=u["gm"], reason="LONG_NO_DEAL")
        fresh = db.session.get(Customer, c.id)
        self.assertEqual(fresh.release_reason, "LONG_NO_DEAL")
        self.assertEqual(pool_rules.release_zone(fresh.release_reason),
                         pool_rules.ZONE_CLAIMABLE)

    def test_release_clears_active_coowners(self):
        u = self.users()
        c = self.customer("R004", "释放清协办客户", owner=u["staff_a"])
        self.add_coowner(c, u["staff_b"])
        self.assertEqual(active_coowners(c.id), 1)
        self.release(c, actor=u["gm"], reason="CAPACITY")
        self.assertEqual(active_coowners(c.id), 0)
        row = CustomerCoOwner.query.filter_by(customer_id=c.id).first()
        self.assertEqual(row.status, "removed")
        self.assertIsNotNone(row.removed_at)
        self.assertEqual(row.removed_by, u["gm"].id)

    def test_release_zone_query_filter(self):
        """§5.6：分区不落物理表，靠原因归类映射生成视图筛选条件。"""
        u = self.users()
        invalid = self.customer("R005", "非目标行业客户", owner=u["staff_a"])
        claimable = self.customer("R006", "价格不匹配客户", owner=u["staff_a"])
        archived = self.customer("R007", "停业转产客户", owner=u["staff_a"])
        self.release(invalid, actor=u["gm"], reason="WRONG_INDUSTRY")
        self.release(claimable, actor=u["gm"], reason="PRICE")
        self.release(archived, actor=u["gm"], reason="CLOSED")
        from blueprints.crm import _zone_query
        from utils.customer_scope import public_query
        invalid_ids = {x.id for x in _zone_query(
            public_query(), pool_rules.ZONE_INVALID).all()}
        claimable_ids = {x.id for x in _zone_query(
            public_query(), pool_rules.ZONE_CLAIMABLE).all()}
        archived_ids = {x.id for x in _zone_query(
            public_query(), pool_rules.ZONE_ARCHIVED).all()}
        default_ids = {x.id for x in _zone_query(public_query(), "").all()}
        self.assertIn(invalid.id, invalid_ids)
        self.assertNotIn(invalid.id, claimable_ids)
        self.assertIn(claimable.id, claimable_ids)
        self.assertNotIn(claimable.id, invalid_ids)
        # 归档（CLOSED）不进默认公共池视图，只有显式选归档才可见
        self.assertIn(archived.id, archived_ids)
        self.assertNotIn(archived.id, default_ids)
        self.assertIn(invalid.id, default_ids)
        self.assertIn(claimable.id, default_ids)


class TestClaimRules(PoolBase):
    """验证项 4/5 + 认领语义。"""

    def test_second_claim_is_refused(self):
        u = self.users()
        c = self.customer("C001", "重复认领客户", owner=None,
                          status=pool_rules.PUBLIC)
        row = flow.claim(
            c, u["staff_a"], actor=u["staff_a"],
            reason="客户业务需求与本人负责范围匹配",
            followup_plan="本周电话联系并安排下次拜访",
        )
        self.assertEqual(row.status, "pending")
        fresh = db.session.get(Customer, c.id)
        self.assertEqual(fresh.claim_status, PENDING_LABEL)
        self.assertEqual(fresh.pool_status, pool_rules.PUBLIC,
                         "待审批期间客户仍在公共池")
        with self.assertRaises(flow.TransferError):
            flow.claim(db.session.get(Customer, c.id), u["staff_b"],
                       actor=u["staff_b"],
                       reason="客户业务需求与本人负责范围匹配",
                       followup_plan="本周电话联系并安排下次拜访")
        self.assertEqual(pending_claims(c.id), 1)

    def test_partial_unique_index_blocks_second_pending(self):
        """R2-2 数据库层兜底：同客户第二条 pending 认领被索引拦下。"""
        u = self.users()
        c = self.customer("C002", "并发索引客户", owner=None,
                          status=pool_rules.PUBLIC)
        db.session.add(CustomerClaim(customer_id=c.id, claimant_id=u["staff_a"].id,
                                     claimant_name=u["staff_a"].real_name,
                                     status="pending"))
        db.session.commit()
        db.session.add(CustomerClaim(customer_id=c.id, claimant_id=u["staff_b"].id,
                                     claimant_name=u["staff_b"].real_name,
                                     status="pending"))
        with self.assertRaises(Exception) as ctx:
            db.session.commit()
        db.session.rollback()
        self.assertIn("ux_customer_claims_pending", str(ctx.exception),
                      "冲突应来自部分唯一索引")

    def test_concurrent_claim_only_one_succeeds(self):
        """两个线程同时认领同一客户：只成功 1 个，pending 记录数 = 1。"""
        u = self.users()
        c = self.customer("C003", "并发认领客户", owner=None,
                          status=pool_rules.PUBLIC)
        cid = c.id
        staff_a_id, staff_b_id = u["staff_a"].id, u["staff_b"].id
        barrier = threading.Barrier(2)
        results = []
        lock = threading.Lock()

        def worker(uid, tag):
            with self.app.app_context():
                try:
                    barrier.wait(timeout=10)
                    user = db.session.get(User, uid)
                    target = db.session.get(Customer, cid)
                    flow.claim(
                        target, user, actor=user,
                        reason="客户业务需求与本人负责范围匹配",
                        followup_plan="本周电话联系并安排下次拜访",
                    )
                    with lock:
                        results.append((tag, "ok"))
                except flow.TransferError:
                    with lock:
                        results.append((tag, "refused"))
                except Exception as exc:  # noqa: BLE001
                    with lock:
                        results.append((tag, type(exc).__name__))
                finally:
                    db.session.remove()

        threads = [threading.Thread(target=worker, args=(staff_a_id, "a")),
                   threading.Thread(target=worker, args=(staff_b_id, "b"))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        ok = [tag for tag, result in results if result == "ok"]
        self.assertEqual(len(ok), 1, f"并发认领必须只成功一个：{results}")
        self.assertEqual(pending_claims(cid), 1)
        # 失败方必须得到明确拒绝，不是静默失败
        self.assertIn("refused", [r for _t, r in results])

    def test_claim_then_approve_binds_and_clears_release_reason(self):
        u = self.users()
        c = self.customer("C004", "认领转私有客户", owner=None,
                          status=pool_rules.PUBLIC, reason="NO_DEMAND")
        row = flow.claim(
            c, u["staff_b"], actor=u["staff_b"],
            reason="客户已有明确采购意向",
            followup_plan="本周确认预算，下周安排产品演示",
        )
        flow.approve_claim(row, True, actor=u["manager"], opinion="同意")
        fresh = db.session.get(Customer, c.id)
        self.assertEqual(fresh.pool_status, pool_rules.PRIVATE)
        self.assertEqual(fresh.owner_id, u["staff_b"].id)
        self.assertEqual(fresh.claim_status, "")
        self.assertIsNone(fresh.release_reason, "转私有后不再挂释放原因")
        self.assertEqual(fresh.pool, "private")

    def test_approve_refused_when_customer_no_longer_public(self):
        """验证项 5：审批期间客户被改为 private/locked → 审批通过被拒。"""
        u = self.users()
        c = self.customer("C005", "审批复查客户", owner=None,
                          status=pool_rules.PUBLIC)
        row = flow.claim(
            c, u["staff_b"], actor=u["staff_b"],
            reason="客户需求与产品能力匹配",
            followup_plan="本周电话确认需求并记录进展",
        )
        # 审批期间：客户被移交给别人（private + owner）
        hijacked = db.session.get(Customer, c.id)
        hijacked.pool_status = pool_rules.PRIVATE
        hijacked.owner_id = u["staff_a"].id
        hijacked.owner_name = u["staff_a"].real_name
        hijacked.dept_id = u["staff_a"].dept_id
        db.session.commit()
        with self.assertRaises(flow.TransferError):
            flow.approve_claim(row, True, actor=u["manager"])
        fresh = db.session.get(Customer, c.id)
        self.assertEqual(fresh.owner_id, u["staff_a"].id, "归属不得被审批覆盖")
        self.assertEqual(fresh.pool_status, pool_rules.PRIVATE)
        self.assertEqual(db.session.get(CustomerClaim, row.id).status, "pending",
                         "被拒的审批不改认领单状态（交人工驳回）")

        # 锁定态同样拒绝
        locked = db.session.get(Customer, c.id)
        locked.pool_status = pool_rules.LOCKED
        locked.owner_id = None
        locked.dept_id = None
        db.session.commit()
        with self.assertRaises(flow.TransferError):
            flow.approve_claim(row, True, actor=u["manager"])

    def test_approve_is_idempotent(self):
        u = self.users()
        c = self.customer("C006", "重复审批客户", owner=None,
                          status=pool_rules.PUBLIC)
        row = flow.claim(
            c, u["staff_b"], actor=u["staff_b"],
            reason="客户需求与产品能力匹配",
            followup_plan="本周电话确认需求并记录进展",
        )
        flow.approve_claim(row, True, actor=u["manager"])
        self.assertEqual(pending_claims(c.id), 0)
        flows_before = CustomerTransfer.query.filter_by(customer_id=c.id).count()
        with self.assertRaises(flow.TransferError):
            flow.approve_claim(row, True, actor=u["manager"])
        self.assertEqual(
            CustomerTransfer.query.filter_by(customer_id=c.id).count(),
            flows_before, "重复审批不得重复写流水")
        self.assertEqual(pending_claims(c.id), 0)

    def test_reject_uses_claim_reject_action_and_keeps_public(self):
        u = self.users()
        c = self.customer("C007", "驳回回池客户", owner=None,
                          status=pool_rules.PUBLIC)
        row = flow.claim(
            c, u["staff_b"], actor=u["staff_b"],
            reason="客户需求与产品能力匹配",
            followup_plan="本周电话确认需求并记录进展",
        )
        flow.approve_claim(row, False, actor=u["manager"])
        fresh = db.session.get(Customer, c.id)
        self.assertEqual(fresh.pool_status, pool_rules.PUBLIC)
        self.assertIsNone(fresh.owner_id)
        self.assertEqual(fresh.claim_status, "")
        self.assertEqual(CustomerTransfer.query.filter_by(
            customer_id=c.id, action=flow.ACTION_CLAIM_REJECT).count(), 1)

    def test_archived_customer_cannot_be_claimed(self):
        """归档（CLOSED）客户不进公共池列表、不参与认领（服务端强制）。"""
        u = self.users()
        c = self.customer("C008", "归档不可认领客户", owner=None,
                          status=pool_rules.PUBLIC, reason="CLOSED")
        with self.assertRaises(flow.TransferError):
            flow.claim(
                c, u["staff_a"], actor=u["staff_a"],
                reason="客户需求与产品能力匹配",
                followup_plan="本周电话确认需求并记录进展",
            )


class TestTransferRules(PoolBase):
    """R3-4/R3-5/R3-6/R3-7/R3-8。"""

    def test_transfer_requires_reason_and_note(self):
        u = self.users()
        c = self.customer("T001", "移交必填客户", owner=u["staff_a"])
        with self.assertRaises(flow.TransferError):
            flow.transfer(c, u["staff_b"], actor=u["manager"])  # 无原因无备注
        with self.assertRaises(flow.TransferError):
            flow.transfer(c, u["staff_b"], actor=u["manager"],
                          reason="自由文本原因", note="备注")
        with self.assertRaises(flow.TransferError):
            flow.transfer(c, u["staff_b"], actor=u["manager"],
                          reason="DEPT_ADJUST", note="")
        fresh = db.session.get(Customer, c.id)
        self.assertEqual(fresh.owner_id, u["staff_a"].id)
        self.assertEqual(CustomerTransfer.query.filter_by(
            customer_id=fresh.id).count(), 0)
        # 合法提交：落库 + 流水含编码与备注
        flow.transfer(fresh, u["staff_b"], actor=u["manager"],
                      reason="dept_adjust", note="部门调整交接")
        fresh = db.session.get(Customer, c.id)
        self.assertEqual(fresh.owner_id, u["staff_b"].id)
        self.assertEqual(fresh.pool_status, pool_rules.PRIVATE)
        row = CustomerTransfer.query.filter_by(
            customer_id=fresh.id, action=flow.ACTION_TRANSFER).one()
        self.assertEqual(row.reason, "DEPT_ADJUST")
        self.assertEqual(row.note, "部门调整交接")
        self.assertEqual(row.from_user_id, u["staff_a"].id)
        self.assertEqual(row.to_user_id, u["staff_b"].id)

    def test_transfer_keeps_coowners_by_default_and_can_clear(self):
        u = self.users()
        c = self.customer("T002", "协办保留客户", owner=u["staff_a"])
        self.add_coowner(c, u["staff_b"])
        flow.transfer(c, u["staff_b"], actor=u["manager"],
                      reason="WORKLOAD", note="负荷调整")
        self.assertEqual(active_coowners(c.id), 1, "R3-4：默认保留协办关系")
        c2 = self.customer("T003", "协办清空客户", owner=u["staff_a"])
        self.add_coowner(c2, u["staff_b"])
        flow.transfer(c2, u["staff_b"], actor=u["manager"],
                      reason="WORKLOAD", note="负荷调整", clear_coowners=True)
        self.assertEqual(active_coowners(c2.id), 0)

    def test_transfer_keeps_history_and_revokes_old_owner(self):
        """R3-5/R3-8：原持有人立即失权；进展/阶段流水/原归属与时间都不丢。"""
        u = self.users()
        c = self.customer("T004", "历史保留客户", owner=u["staff_a"])
        c.stage = "意向"
        db.session.add(CustomerFollowup(
            customer_id=c.id, follow_date=date.today() - timedelta(days=3),
            content="historical progress", owner_id=u["staff_a"].id, status="active"))
        db.session.add(CustomerStageHistory(
            customer_id=c.id, from_stage="线索", to_stage="意向", source="manual",
            operator_id=u["staff_a"].id))
        db.session.commit()
        followups_before = CustomerFollowup.query.filter_by(customer_id=c.id).count()
        stages_before = CustomerStageHistory.query.filter_by(customer_id=c.id).count()
        flow.transfer(c, u["staff_b"], actor=u["manager"],
                      reason="RESIGN", note="离职交接")
        fresh = db.session.get(Customer, c.id)
        from utils.customer_scope import in_scope
        self.assertEqual(fresh.owner_id, u["staff_b"].id)
        self.assertFalse(in_scope(fresh, u["staff_a"]), "原持有人立即失去权限")
        self.assertTrue(in_scope(fresh, u["staff_b"]))
        self.assertEqual(CustomerFollowup.query.filter_by(
            customer_id=fresh.id).count(), followups_before)
        self.assertEqual(CustomerStageHistory.query.filter_by(
            customer_id=fresh.id).count(), stages_before)
        self.assertEqual(fresh.stage, "意向", "归属变化不改阶段（§5.3）")
        row = CustomerTransfer.query.filter_by(
            customer_id=fresh.id, action=flow.ACTION_TRANSFER).one()
        self.assertIsNotNone(row.created_at, "归属变更流水保留时间")

    def test_transfer_rejects_coowner_as_actor(self):
        """R3-7：协办人不能发起移交（权限层由 customer_scope 拒绝）。"""
        u = self.users()
        c = self.customer("T005", "协办发起客户", owner=u["staff_a"])
        self.add_coowner(c, u["staff_b"])
        from utils.context_factory import build_permission_context
        from utils.customer_scope import can_transfer
        self.assertFalse(can_transfer(c, build_permission_context(u["staff_b"]),
                                      u["staff_a"]))

    def test_batch_release_requires_dictionary_reason(self):
        u = self.users()
        self.customer("B001", "批量释放一", owner=u["staff_a"])
        self.customer("B002", "批量释放二", owner=u["staff_a"])
        with self.assertRaises(flow.TransferError):
            flow.batch_release(u["staff_a"], actor=u["manager"], reason="")
        with self.assertRaises(flow.TransferError):
            # RESIGN 是移交原因，不是表 5-4 释放原因
            flow.batch_release(u["staff_a"], actor=u["manager"], reason="RESIGN")
        n = flow.batch_release(u["staff_a"], actor=u["manager"], reason="CAPACITY",
                               note="离职批量释放")
        self.assertEqual(n, 2)
        for no in ("B001", "B002"):
            fresh = Customer.query.filter_by(customer_no=NO + no).one()
            self.assertEqual(fresh.pool_status, pool_rules.PUBLIC)
            self.assertEqual(fresh.release_reason, "CAPACITY")
            self.assertIsNone(fresh.owner_id)


class TestCustomerServiceGuards(PoolBase):
    """验证项 6 + D28 + A2 兼容路径。"""

    def test_update_without_owner_id_keeps_owner(self):
        u = self.users()
        c = self.customer("D001", "缺字段保归属", owner=u["staff_a"])
        cid, owner_id = c.id, c.owner_id
        svc.update_customer(db.session.get(Customer, cid),
                            {"name": c.name, "owner_id": None,
                             "address": "新地址一"}, u["staff_a"])
        fresh = db.session.get(Customer, cid)
        self.assertEqual(fresh.owner_id, owner_id, "字段缺失不得静默清空归属")
        self.assertEqual(fresh.address, "新地址一")
        self.assertEqual(fresh.pool_status, pool_rules.PRIVATE)

    def test_update_without_owner_id_over_http_keeps_owner(self):
        """Lead 复现路径：POST 编辑表单不带 owner_id 字段。"""
        u = self.users()
        c = self.customer("D002", "表单缺字段客户", owner=u["staff_a"])
        cid, owner_id = c.id, c.owner_id
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(u["staff_a"].id)
            sess["_fresh"] = True
        resp = client.post(f"/customers/{cid}/edit", data={
            "customer_no": "", "name": c.name, "credit_code": "", "tax_no": "",
            "type": "企业", "stage": "线索", "industry": "",
            "region": "", "region_code": "", "level": "B",
            "status": "合作中", "dept_id": str(self.dept_id),
            "address": "新地址二", "remark": "",
        })
        self.assertEqual(resp.status_code, 302)
        fresh = db.session.get(Customer, cid)
        self.assertEqual(fresh.owner_id, owner_id)
        self.assertEqual(fresh.address, "新地址二")

    def test_explicit_empty_owner_is_rejected_by_generic_edit(self):
        """通用编辑不再接受归属变更：显式空串也一律拒绝（R1-8 / D41 配套）。

        **原断言编码的是漏洞行为**：本用例此前名为
        ``test_explicit_empty_owner_clears_after_confirm``，断言
        ``update_customer`` 传 ``owner_id=""`` + ``confirm="1"`` 会把主负责人清空
        （客户变成"私有但无主负责人"，对所有人不可见），即**允许经通用编辑直接
        改写归属字段**。

        V1.3 R1-8 明确「客户与主负责人的归属变更只能通过移交或释放完成，任何入口
        都不允许直接改写归属字段」，R3-3 又要求归属变更在单一事务内写归属变更流水。
        故改为断言：无论是否带二次确认，``owner_id=""`` 都抛 ``ValidationError``
        且提示「归属变更请走移交」，库内 ``owner_id`` 保持不变；清空归属的正路是
        ``customer_transfer_service.release``（释放），不是通用编辑。
        """
        u = self.users()
        c = self.customer("D003", "显式清空归属", owner=u["staff_a"])
        cid, owner_id = c.id, c.owner_id
        # 未确认：以前抛 ConfirmRequired（用户还有一次"确认后清空"的机会），
        # 现在直接拒绝，连二次确认都不给（避免确认一次注定非法的归属变更）
        with self.assertRaises(svc.ValidationError) as unconfirmed:
            svc.update_customer(db.session.get(Customer, cid),
                                {"name": c.name, "owner_id": "", "confirm": ""},
                                u["staff_a"])
        self.assertIn("归属变更请走移交", str(unconfirmed.exception))
        self.assertEqual(db.session.get(Customer, cid).owner_id, owner_id,
                         "被拒的归属清空不得落库")
        # 显式确认同样拒绝：归属不能经通用编辑清空
        with self.assertRaises(svc.ValidationError) as confirmed:
            svc.update_customer(db.session.get(Customer, cid),
                                {"name": c.name, "owner_id": "", "confirm": "1"},
                                u["staff_a"])
        self.assertIn("归属变更请走移交", str(confirmed.exception))
        self.assertEqual(db.session.get(Customer, cid).owner_id, owner_id,
                         "确认后也不得清空归属")

    def test_credit_code_is_key_field(self):
        """D28：tax_no 为空时改 credit_code 必须二次确认并留痕，税号随钩子派生。

        「tax_no 为空、credit_code 有值」只能由历史/非 ORM 路径产生（模型钩子
        总会把 tax_no 派生出来），这里用批量 UPDATE 绕过钩子造出该状态。
        """
        u = self.users()
        c = self.customer("D004", "信用代码关键字段", owner=u["staff_a"])
        cid = c.id
        Customer.query.filter_by(id=cid).update(
            {"credit_code": "91130100W4A000001", "tax_no": None},
            synchronize_session=False)
        db.session.commit()
        db.session.expire_all()
        legacy = db.session.get(Customer, cid)
        self.assertEqual(legacy.credit_code, "91130100W4A000001")
        self.assertIsNone(legacy.tax_no, "造出 tax_no 为空的 D28 状态")
        name = legacy.name

        with self.assertRaises(svc.ConfirmRequired):
            svc.update_customer(db.session.get(Customer, cid),
                                {"name": name, "credit_code": "91130100W4A000002",
                                 "confirm": ""}, u["staff_a"])
        after = db.session.get(Customer, cid)
        self.assertEqual(after.credit_code, "91130100W4A000001", "未确认不得落库")
        self.assertIsNone(after.tax_no, "未确认不得静默派生税号")

        svc.update_customer(db.session.get(Customer, cid),
                            {"name": name, "credit_code": "91130100W4A000002",
                             "confirm": "1"}, u["staff_a"])
        fresh = db.session.get(Customer, cid)
        self.assertEqual(fresh.credit_code, "91130100W4A000002")
        self.assertEqual(fresh.tax_no, "91130100W4A000002", "税号随信用代码派生")
        log = (OpLog.query.filter_by(action="关键字段变更")
               .order_by(OpLog.id.desc()).first())
        self.assertIsNotNone(log)
        self.assertIn("统一社会信用代码", log.detail)

    def test_legacy_pool_only_write_is_converted(self):
        """A2 兼容路径（过渡性）：只写旧 pool → 换算进 pool_status。"""
        row = Customer(customer_no=NO + "L001", name="legacy pool writer")
        db.session.add(row)
        db.session.flush()
        row.pool = "public"
        db.session.commit()
        fresh = db.session.get(Customer, row.id)
        self.assertEqual(fresh.pool_status, pool_rules.PUBLIC)
        self.assertEqual(fresh.pool, "public")

    def test_explicit_pool_status_wins_over_legacy_pool(self):
        """A2 关键边界：同一次写入显式 pool_status 压过旧 pool，绝不被覆盖。"""
        row = Customer(customer_no=NO + "L002", name="explicit status writer")
        db.session.add(row)
        db.session.flush()
        row.pool = "public"
        row.pool_status = "private"
        db.session.commit()
        fresh = db.session.get(Customer, row.id)
        self.assertEqual(fresh.pool_status, pool_rules.PRIVATE)
        self.assertEqual(fresh.pool, "private")


class TestExplicitPoolStatusAuthority(PoolBase):
    """Lead/Codex 复审缺陷回归：显式 ``pool_status`` 不得被旧 ``claim_status``

    字面量「总经理锁定」覆盖（同一次写入时显式权威 > 历史字面量），
    同时保留字面量的两条既有职责：**永远落不了库**、**唯一信号时仍表示 locked**。
    """

    def test_insert_explicit_private_wins_over_legacy_lock_literal(self):
        row = Customer(customer_no=NO + "A001", name="显式私有压字面量",
                       pool_status=pool_rules.PRIVATE, claim_status=LOCK_LITERAL)
        db.session.add(row)
        db.session.commit()
        fresh = db.session.get(Customer, row.id)
        self.assertEqual(fresh.pool_status, pool_rules.PRIVATE,
                         "显式 pool_status 必须压过字面量")
        self.assertEqual(fresh.claim_status, "", "字面量仍必须落不了库")
        self.assertEqual(fresh.pool, "private")

    def test_insert_explicit_public_wins_over_legacy_lock_literal(self):
        row = Customer(customer_no=NO + "A002", name="显式公共压字面量",
                       pool_status=pool_rules.PUBLIC, claim_status=LOCK_LITERAL)
        db.session.add(row)
        db.session.commit()
        fresh = db.session.get(Customer, row.id)
        self.assertEqual(fresh.pool_status, pool_rules.PUBLIC)
        self.assertEqual(fresh.claim_status, "")

    def test_update_explicit_public_wins_over_legacy_lock_literal(self):
        c = self.customer("A003", "显式公共更新压字面量", owner=None,
                          status=pool_rules.PRIVATE)
        fresh = db.session.get(Customer, c.id)
        fresh.pool_status = pool_rules.PUBLIC
        fresh.claim_status = LOCK_LITERAL
        db.session.commit()
        fresh = db.session.get(Customer, c.id)
        self.assertEqual(fresh.pool_status, pool_rules.PUBLIC,
                         "同批显式 pool_status 必须压过字面量")
        self.assertEqual(fresh.claim_status, "")

    def test_legacy_lock_literal_alone_still_means_locked(self):
        """保底：不给 pool_status 时，字面量仍是锁定信号（兼容逻辑没弄丢）。"""
        row = Customer(customer_no=NO + "A004", name="只给字面量",
                       pool="public")
        db.session.add(row)
        db.session.flush()
        row.claim_status = LOCK_LITERAL
        db.session.commit()
        fresh = db.session.get(Customer, row.id)
        self.assertEqual(fresh.pool_status, pool_rules.LOCKED)
        self.assertEqual(fresh.claim_status, "")
        self.assertEqual(fresh.pool, "public", "locked 双写回旧 pool 的 public")

    def test_stored_legacy_lock_literal_is_cleared_on_any_update(self):
        """库里已存字面量（批量 UPDATE 绕过钩子）→ 改别的字段也必须清掉。"""
        c = self.customer("A005", "库存字面量清理", owner=None,
                          status=pool_rules.PUBLIC)
        Customer.query.filter_by(id=c.id).update(
            {"claim_status": LOCK_LITERAL}, synchronize_session=False)
        db.session.commit()
        db.session.expire_all()
        stored = db.session.get(Customer, c.id)
        self.assertEqual(stored.claim_status, LOCK_LITERAL,
                         "造出绕过钩子的库存字面量")
        stored.remark = "只改别的字段"
        db.session.commit()
        fresh = db.session.get(Customer, c.id)
        self.assertEqual(fresh.claim_status, "", "库存字面量在任何更新时必须被清")
        # 本批没有显式 pool_status：字面量是唯一锁定信号 → 判为 locked
        self.assertEqual(fresh.pool_status, pool_rules.LOCKED)


class TestPoolHttp(PoolBase):
    """表现层：公共池分区渲染、锁定/解锁路由、R3-7 HTTP 门禁、离职批量释放原因。

    每个 HTTP 请求走独立的 app context/session，所以断言前必须 expire_all，
    否则读到本类长驻 session 的陈旧对象（test_crm 用块级 context 没这个问题）。
    """

    def _login(self, attrib):
        # 本类长驻一个 app_context（夹具对象需要它），而 Flask-Login 把
        # 当前用户缓存在 app-context 级的 g 上；请求会复用这个 app context，
        # 于是上一次请求的登录态会泄漏到下一次。发请求前必须清掉。
        from flask import g

        g.pop("_login_user", None)
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(getattr(self, attrib).id)
            sess["_fresh"] = True
        return client

    def fresh(self, cid):
        db.session.expire_all()
        return db.session.get(Customer, cid)

    def test_public_pool_renders_zones_and_invalid_badge(self):
        u = self.users()
        invalid = self.customer("H001", "无效分区客户", owner=u["staff_a"])
        claimable = self.customer("H002", "可认领分区客户", owner=u["staff_a"])
        self.release(invalid, actor=u["gm"], reason="NO_DEMAND")
        self.release(claimable, actor=u["gm"], reason="LONG_NO_DEAL")
        body = self._login("u_manager").get("/crm/public").get_data(as_text=True)
        self.assertIn("无效客户区", body)
        self.assertIn("无效", body)
        self.assertIn(NO + "H001", body)
        self.assertIn(NO + "H002", body)
        self.assertIn("可认领区", body)

    def test_lock_route_validates_reason_and_unlock_restores(self):
        u = self.users()
        c = self.customer("H003", "锁定路由客户", owner=None,
                          status=pool_rules.PUBLIC)
        cid = c.id
        client = self._login("u_gm")
        # 非法编码：拒绝且状态不变
        client.post(f"/crm/public/{cid}/lock", data={"reason": "bogus"})
        self.assertEqual(self.fresh(cid).pool_status, pool_rules.PUBLIC)
        # 合法锁定
        client.post(f"/crm/public/{cid}/lock", data={"reason": "KEY_ACCOUNT"})
        fresh = self.fresh(cid)
        self.assertEqual(fresh.pool_status, pool_rules.LOCKED)
        self.assertEqual(fresh.claim_status, "")
        # 总经理页面显示锁定区与解锁入口
        body = client.get("/crm/public").get_data(as_text=True)
        self.assertIn("已锁定客户", body)
        self.assertIn(f"/crm/public/{cid}/unlock", body)
        # 解锁 → 回公共池
        client.post(f"/crm/public/{cid}/unlock", data={"reason": "OTHER"})
        self.assertEqual(self.fresh(cid).pool_status, pool_rules.PUBLIC)
        # 部门经理无锁定/解锁权限
        self.assertEqual(
            self._login("u_manager").post(
                f"/crm/public/{cid}/unlock", data={}).status_code, 403)

    def test_transfer_route_blocks_coowner_confirmer(self):
        """R3-7：协办人即使有移交权限也不能发起移交（HTTP 403）。"""
        u = self.users()
        c = self.customer("H004", "协办门禁客户", owner=u["staff_b"])
        self.add_coowner(c, u["manager"])
        client = self._login("u_manager")
        resp = client.post(
            f"/crm/customers/{c.id}/transfer",
            data={"to_user_id": str(u["staff_a"].id), "confirm": "1",
                  "reason": "DEPT_ADJUST", "note": "部门调整"})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.fresh(c.id).owner_id, u["staff_b"].id)
        # 解除协办关系后，同一个经理可以正常走移交流程
        co = CustomerCoOwner.query.filter_by(
            customer_id=c.id, user_id=u["manager"].id, status="active").one()
        co.status = "removed"
        db.session.commit()
        client.post(f"/crm/customers/{c.id}/transfer",
                    data={"to_user_id": str(u["staff_a"].id), "confirm": "1",
                          "reason": "DEPT_ADJUST", "note": "部门调整"})
        self.assertEqual(self.fresh(c.id).owner_id, u["staff_a"].id)

    def test_handover_release_requires_reason(self):
        u = self.users()
        self.customer("H005", "离职释放客户", owner=u["staff_a"])
        db.session.expire_all()
        cid = Customer.query.filter_by(customer_no=NO + "H005").one().id
        client = self._login("u_gm")
        client.post(f"/crm/handover/{u['staff_a'].id}",
                    data={"mode": "release", "customer_ids": str(cid)})
        fresh = self.fresh(cid)
        self.assertEqual(fresh.pool_status, pool_rules.PRIVATE, "无原因不得释放")
        self.assertIsNone(fresh.release_reason)
        client.post(f"/crm/handover/{u['staff_a'].id}",
                    data={"mode": "release", "customer_ids": str(cid),
                          "reason": "CAPACITY"})
        fresh = self.fresh(cid)
        self.assertEqual(fresh.pool_status, pool_rules.PUBLIC)
        self.assertEqual(fresh.release_reason, "CAPACITY")

    def test_transfer_page_renders_reason_dictionary(self):
        u = self.users()
        c = self.customer("H006", "移交表单客户", owner=u["staff_a"])
        body = self._login("u_manager").get(
            f"/crm/customers/{c.id}/transfer").get_data(as_text=True)
        self.assertIn("DEPT_ADJUST", body)
        self.assertIn('name="note"', body)
        self.assertIn("clear_coowners", body)


# ---------------------------------------------------------------- 工具

def active_coowners(customer_id):
    return CustomerCoOwner.query.filter_by(
        customer_id=customer_id, status="active").count()


def pending_claims(customer_id):
    return CustomerClaim.query.filter_by(
        customer_id=customer_id, status="pending").count()


if __name__ == "__main__":
    unittest.main()
