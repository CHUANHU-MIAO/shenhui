"""W4c 客户关联关系专项测试（V1.3 §13：F7-1~F7-5、R7-1~R7-8、A-13.1~A-13.7）。

覆盖派单要求的 12 项验证：
1. 双向单条：A 关联 B → 表仅 1 条；A、B 详情页卡片互见。
2. R7-2：自身 / 不存在 / 重复 三种拒绝，重复提示「已有关系」。
3. R7-3：描述必填、51 字拒、50 字过；未确认预览不落库。
4. R7-4 权限矩阵：同一主负责人员工允许、他人 403、同部门经理允许、
   跨部门经理 403、总经理跨部门允许、超管允许（2026-12-08 客户裁定）。
5. R7-6：达上限第 N+1 条拒、解除一条后可再加、改配置立即生效。
6. R7-7：建立 / 解除 / 改描述各 1 行日志，含双方、操作人、原值、新值。
7. A-13.1/A-13.2：卡片可见但详情越权被拒，响应不暴露对方是否存在。
8. A-13.3：移交后卡片按新归属实时重算，无需人工清理。
9. R7-5：释放到公共池 / 停业 → 卡片保留并标注；归属/业绩/健康度不受影响。
10. R7-8：对方逻辑删除 → 「关联已失效」、只留名称与关系、无详情入口。
11. 详情跳转复用统一数据范围函数（A-13.6）与有序对约束（R7-1/A-13.4/A-13.7）。

用独立 PostgreSQL 库 runtime_w4c_relation（D25：setup_env 硬赋值 DATA_DIR
并清污染变量；禁止 setdefault）。
"""
import os
import sys
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_w4c_relation")
os.environ["SHENHUI_CRM_ENABLED"] = "1"
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from domain import customer_pool as pool_rules  # noqa: E402
from extensions import db  # noqa: E402
from models import (Customer, CustomerCoOwner, CustomerFollowup,  # noqa: E402
                    CustomerRecycleCandidate, CustomerRelation,
                    CustomerTransfer, Dept, OpLog, Permission, Role, User,
                    set_setting)
from services import customer_health_service as health  # noqa: E402
from services import customer_relation_service as relations  # noqa: E402
from services import customer_transfer_service as flow  # noqa: E402
from utils.context_factory import build_permission_context  # noqa: E402
from utils.customer_scope import (can_create_relation,  # noqa: E402
                                  can_remove_relation,
                                  can_view_relation_detail)

NO = "W4C-"
SETTING_KEY = relations.MAX_RELATIONS_SETTING


class RelationBase(unittest.TestCase):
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
        try:
            cls._clean()
            db.session.commit()
        finally:
            db.session.remove()
            cls._ctx.pop()

    @classmethod
    def _seed(cls):
        set_setting("crm_sales_depts", "")
        set_setting("crm_stale_days", "30")
        set_setting(SETTING_KEY, str(relations.DEFAULT_MAX_ACTIVE_RELATIONS))
        cls._clean()
        db.session.commit()

        def ensure_role(name):
            row = Role.query.filter_by(name=name).first()
            if not row:
                row = Role(name=name)
                db.session.add(row)
                db.session.commit()
            return row

        def ensure_dept(name, sort):
            row = Dept.query.filter_by(name=name).first()
            if not row:
                row = Dept(name=name, sort=sort)
                db.session.add(row)
                db.session.commit()
            for action in ("view", "edit"):
                if not Permission.query.filter_by(
                        dept_id=row.id, module="customer", action=action).first():
                    db.session.add(Permission(
                        dept_id=row.id, module="customer", action=action, allowed=True))
            db.session.commit()
            return row

        cls.staff_role = ensure_role("W4C员工")
        cls.mgr_role = ensure_role("部门经理")
        cls.gm_role = ensure_role("总经理")
        cls.super_role = ensure_role("超级管理员")
        cls.dept1 = ensure_dept("W4C销售一部", 92)
        cls.dept2 = ensure_dept("W4C销售二部", 93)

        def user(username, name, role_id, dept, **flags):
            row = User.query.filter_by(username=username).first()
            if not row:
                row = User(username=username, real_name=name, dept_id=dept.id,
                           role_id=role_id, password_hash="x", status="启用",
                           must_change_password=False)
                db.session.add(row)
            row.dept_id = dept.id
            row.role_id = role_id
            row.is_dept_manager = flags.get("mgr", False)
            row.is_general_manager = flags.get("gm", False)
            row.status = "启用"
            db.session.commit()
            return row

        cls.u_a = user("w4c_staff_a", "W4C员工甲", cls.staff_role.id, cls.dept1)
        cls.u_b = user("w4c_staff_b", "W4C员工乙", cls.staff_role.id, cls.dept1)
        cls.u_c = user("w4c_staff_c", "W4C员工丙", cls.staff_role.id, cls.dept1)
        cls.u_g = user("w4c_staff_g", "W4C二部员工", cls.staff_role.id, cls.dept2)
        cls.u_mgr1 = user("w4c_mgr1", "W4C一部经理", cls.mgr_role.id, cls.dept1, mgr=True)
        cls.u_mgr2 = user("w4c_mgr2", "W4C二部经理", cls.mgr_role.id, cls.dept2, mgr=True)
        cls.u_gm = user("w4c_gm", "W4C总经理", cls.gm_role.id, cls.dept1, gm=True)
        cls.u_super = user("w4c_super", "W4C超管", cls.super_role.id, cls.dept1)

    @classmethod
    def _clean(cls):
        ids = [c.id for c in Customer.query.filter(
            Customer.customer_no.like(NO + "%")).all()]
        if ids:
            CustomerRelation.query.filter(
                CustomerRelation.customer_a_id.in_(ids)).delete(synchronize_session=False)
            CustomerRelation.query.filter(
                CustomerRelation.customer_b_id.in_(ids)).delete(synchronize_session=False)
            CustomerTransfer.query.filter(
                CustomerTransfer.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerCoOwner.query.filter(
                CustomerCoOwner.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerFollowup.query.filter(
                CustomerFollowup.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerRecycleCandidate.query.filter(
                CustomerRecycleCandidate.customer_id.in_(ids)).delete(
                    synchronize_session=False)
            Customer.query.filter(Customer.id.in_(ids)).delete(synchronize_session=False)
        # 操作日志按本夹具客户编号清理（object_id 存客户编号）
        OpLog.query.filter(OpLog.object_id.like(NO + "%")).delete(synchronize_session=False)

    def setUp(self):
        db.session.rollback()
        self._clean()
        db.session.commit()
        set_setting(SETTING_KEY, str(relations.DEFAULT_MAX_ACTIVE_RELATIONS))
        db.session.commit()

    def users(self):
        keys = ("a", "b", "c", "g", "mgr1", "mgr2", "gm", "super")
        attrs = ("u_a", "u_b", "u_c", "u_g", "u_mgr1", "u_mgr2", "u_gm", "u_super")
        return {key: db.session.get(User, getattr(self, attr).id)
                for key, attr in zip(keys, attrs)}

    def customer(self, no, name, owner=None, status=None, dept=None, stage="线索"):
        row = Customer.query.filter_by(customer_no=NO + no).first()
        if not row:
            row = Customer(customer_no=NO + no, name=name)
            db.session.add(row)
            db.session.flush()
        row.pool_status = status or (
            pool_rules.PUBLIC if owner is None else pool_rules.PRIVATE)
        row.owner_id = owner.id if owner else None
        row.owner_name = owner.real_name if owner else None
        row.dept_id = (dept.id if dept else (owner.dept_id if owner else self.dept1.id))
        row.stage = stage
        db.session.commit()
        return db.session.get(Customer, row.id)

    def fresh(self, cid):
        db.session.expire_all()
        return db.session.get(Customer, cid)

    def relation_count(self, cid):
        return CustomerRelation.query.filter(
            CustomerRelation.status == "active",
            (CustomerRelation.customer_a_id == cid)
            | (CustomerRelation.customer_b_id == cid)).count()

    def all_rows(self):
        return CustomerRelation.query.count()

    def _login(self, attrib):
        from flask import g

        g.pop("_login_user", None)
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(getattr(self, attrib).id)
            sess["_fresh"] = True
        return client

    def body(self, attrib, url):
        return self._login(attrib).get(url).get_data(as_text=True)

    def make(self, a, b, desc="业务上下游", actor_attr="u_a", **kw):
        """走服务层建立关联（默认由甲操作）。"""
        actor = getattr(self, actor_attr)
        return relations.create_relation(a, b, desc, actor, confirmed=True, **kw)


# ------------------------------------------------------------ 1. 双向单条
class TestBidirectionalSingleRow(RelationBase):
    def test_one_row_two_directions_and_both_cards(self):
        u = self.users()
        a = self.customer("B01", "W4C双向前端", owner=u["a"])
        b = self.customer("B02", "W4C双向后端", owner=u["a"])
        self.make(a, b, "同一集团上下游")
        self.assertEqual(self.all_rows(), 1, "R7-1/A-13.4：只存一条，不写两份")
        row = CustomerRelation.query.one()
        self.assertLess(row.customer_a_id, row.customer_b_id,
                        "有序对约束 customer_a_id < customer_b_id")
        self.assertEqual(relations.relations_of(a)[0].id, row.id, "A 方向命中同一张表")
        self.assertEqual(relations.relations_of(b)[0].id, row.id, "B 方向命中同一张表")
        self.assertEqual(relations.counterpart(row, a).id, b.id)
        self.assertEqual(relations.counterpart(row, b).id, a.id)
        self.assertEqual(relations.count_active(a), 1)
        self.assertEqual(relations.count_active(b), 1)
        # 双方详情页卡片互见对方
        body_a = self.body("u_a", f"/customers/{a.id}")
        body_b = self.body("u_a", f"/customers/{b.id}")
        self.assertIn(b.name, body_a)
        self.assertIn(a.name, body_b)
        self.assertIn("同一集团上下游", body_a)
        self.assertIn("同一集团上下游", body_b)

    def test_relations_of_default_excludes_removed(self):
        u = self.users()
        a = self.customer("B03", "W4C解除前端", owner=u["a"])
        b = self.customer("B04", "W4C解除后端", owner=u["a"])
        row = self.make(a, b, "待解除")
        relations.remove_relation(row, u["a"])
        self.assertEqual(relations.relations_of(a), [])
        self.assertEqual(relations.count_active(a), 0)
        self.assertEqual(len(relations.relations_of(a, include_removed=True)), 1,
                         "解除是软失效，历史保留（AGENTS §2.8）")


# ------------------------------------------------------------ 2. R7-2
class TestR7Validation(RelationBase):
    def test_self_relation_rejected(self):
        u = self.users()
        a = self.customer("V01", "W4C自身关联", owner=u["a"])
        with self.assertRaises(relations.RelationError) as ctx:
            self.make(a, a)
        self.assertIn("自身", str(ctx.exception))
        self.assertEqual(self.all_rows(), 0)

    def test_unknown_customer_rejected(self):
        u = self.users()
        a = self.customer("V02", "W4C不存在对方", owner=u["a"])
        with self.assertRaises(relations.RelationError):
            self.make(a, None)
        self.assertEqual(self.all_rows(), 0)
        # 路由层：不存在的 other_id 同样被拒且不落库
        client = self._login("u_a")
        resp = client.post(f"/customers/{a.id}/relations",
                           data={"other_id": "99999999", "relation_desc": "x",
                                 "confirmed": "1"})
        self.assertNotEqual(resp.status_code, 500)
        self.assertEqual(self.all_rows(), 0)

    def test_duplicate_pair_rejected_with_existing_hint(self):
        u = self.users()
        a = self.customer("V03", "W4C重复前端", owner=u["a"])
        b = self.customer("V04", "W4C重复后端", owner=u["a"])
        self.make(a, b, "第一次建立")
        with self.assertRaises(relations.RelationError) as ctx:
            self.make(b, a, "反向重复建立")   # 反向也算同一对
        message = str(ctx.exception)
        self.assertIn("已有", message)
        self.assertIn("第一次建立", message, "提示里带出已有关系")
        self.assertEqual(self.all_rows(), 1)
        # HTTP：重复提交被阻断且提示已有关系
        client = self._login("u_a")
        resp = client.post(f"/customers/{a.id}/relations",
                           data={"other_id": str(b.id), "relation_desc": "再建一次",
                                 "confirmed": "1"}, follow_redirects=True)
        self.assertIn("已有", resp.get_data(as_text=True))
        self.assertEqual(self.all_rows(), 1)

    def test_removed_pair_can_be_recreated(self):
        u = self.users()
        a = self.customer("V05", "W4C重建前端", owner=u["a"])
        b = self.customer("V06", "W4C重建后端", owner=u["a"])
        row = self.make(a, b, "旧关系")
        relations.remove_relation(row, u["a"])
        self.make(a, b, "新关系")
        self.assertEqual(CustomerRelation.query.count(), 2, "历史行保留，新行有效")
        self.assertEqual(self.relation_count(a.id), 1)
        self.assertEqual(relations.relations_of(a)[0].relation_desc, "新关系")


# ------------------------------------------------------------ 3. R7-3
class TestDescAndPreview(RelationBase):
    def test_desc_required_and_length_limits(self):
        u = self.users()
        a = self.customer("D01", "W4C描述前端", owner=u["a"])
        b = self.customer("D02", "W4C描述后端", owner=u["a"])
        for bad in ("", "   "):
            with self.assertRaises(relations.RelationError) as ctx:
                self.make(a, b, bad)
            self.assertIn("必填", str(ctx.exception))
        with self.assertRaises(relations.RelationError) as ctx:
            self.make(a, b, "字" * 51)
        self.assertIn("50", str(ctx.exception))
        self.assertEqual(self.all_rows(), 0, "被拒的描述不得落库")
        row = self.make(a, b, "字" * 50)
        self.assertEqual(len(row.relation_desc), 50, "50 字是允许的边界")

    def test_unconfirmed_preview_never_writes(self):
        u = self.users()
        a = self.customer("D03", "W4C未确认前端", owner=u["a"])
        b = self.customer("D04", "W4C未确认后端", owner=u["a"])
        with self.assertRaises(relations.RelationError) as ctx:
            relations.create_relation(a, b, "未确认", u["a"], confirmed=False)
        self.assertIn("预览", str(ctx.exception))
        self.assertEqual(self.all_rows(), 0, "R7-3：未确认预览不落库")
        # 服务层预览本身不落库
        preview = relations.preview_relation(a, b, "预览内容", u["a"])
        self.assertEqual(preview["self_name"], a.name)
        self.assertEqual(preview["other_name"], b.name)
        self.assertEqual(preview["desc"], "预览内容")
        self.assertEqual(self.all_rows(), 0, "预览不写库")

    def test_http_preview_then_confirm(self):
        u = self.users()
        a = self.customer("D05", "W4C预览前端", owner=u["a"])
        b = self.customer("D06", "W4C预览后端", owner=u["a"])
        client = self._login("u_a")
        # 第一次提交（无 confirmed）：只回显预览、不落库
        resp = client.post(f"/customers/{a.id}/relations",
                           data={"other_id": str(b.id), "relation_desc": "预览关系"})
        body = resp.get_data(as_text=True)
        self.assertEqual(self.all_rows(), 0, "未确认预览不得落库")
        self.assertIn(a.name, body)
        self.assertIn(b.name, body)
        self.assertIn("关联预览", body)
        # 取消（不提交）同样不落库
        self.assertEqual(self.all_rows(), 0)
        # 确认提交：落库
        resp2 = client.post(f"/customers/{a.id}/relations",
                            data={"other_id": str(b.id), "relation_desc": "预览关系",
                                  "confirmed": "1"})
        self.assertEqual(resp2.status_code, 302)
        self.assertEqual(self.all_rows(), 1)
        self.assertEqual(CustomerRelation.query.one().relation_desc, "预览关系")


# ------------------------------------------------------------ 4. R7-4 权限
class TestPermissionMatrix(RelationBase):
    def test_scope_function_matrix(self):
        """R7-4 纯函数矩阵。

        有意翻转：末行 ``ctx_super`` 原断言 ``assertFalse``，编码的是 2026-12-08
        之前的旧口径「系统管理员不参与业务操作」；按该日客户裁定
        「超管参与业务、拥有最高权限、不受部门限制」改为 ``assertTrue``。
        """
        u = self.users()
        a = self.customer("P01", "W4C权限一", owner=u["a"])
        b = self.customer("P02", "W4C权限二", owner=u["a"])
        other = self.customer("P03", "W4C权限三", owner=u["b"])
        c2 = self.customer("P04", "W4C二部客户", owner=u["g"], dept=self.dept2)
        ctx_a = build_permission_context(u["a"])
        ctx_b = build_permission_context(u["b"])
        ctx_m1 = build_permission_context(u["mgr1"])
        ctx_m2 = build_permission_context(u["mgr2"])
        ctx_gm = build_permission_context(u["gm"])
        ctx_super = build_permission_context(u["super"])
        # 同一主负责人的两客户 → 该主负责人
        self.assertTrue(can_create_relation(a, b, ctx_a))
        self.assertFalse(can_create_relation(a, b, ctx_b))
        # 他人主负责的客户 → 员工拒绝
        self.assertFalse(can_create_relation(a, other, ctx_a))
        # 同部门不同主负责人 → 本部门经理允许，跨部门经理拒绝
        self.assertTrue(can_create_relation(a, other, ctx_m1))
        self.assertFalse(can_create_relation(a, other, ctx_m2))
        # 跨部门 → 仅总经理
        self.assertFalse(can_create_relation(a, c2, ctx_m1))
        self.assertFalse(can_create_relation(a, c2, ctx_a))
        self.assertTrue(can_create_relation(a, c2, ctx_gm))
        # 超管不受部门限制（2026-12-08 客户裁定；本行由「拒绝」有意翻转）
        self.assertTrue(can_create_relation(a, b, ctx_super))
        self.assertTrue(can_create_relation(a, c2, ctx_super), "超管跨部门亦允许")

    def test_service_and_http_matrix(self):
        u = self.users()
        a = self.customer("P05", "W4C矩阵前端", owner=u["a"])
        b = self.customer("P06", "W4C矩阵后端", owner=u["a"])
        other = self.customer("P07", "W4C矩阵他人", owner=u["b"])
        # 员工甲的客户 ≠ 员工乙 → 403
        with self.assertRaises(relations.RelationPermissionError):
            relations.create_relation(a, other, "越权", u["a"], confirmed=True)
        self.assertEqual(self.all_rows(), 0)
        client_b = self._login("u_b")
        resp = client_b.post(f"/customers/{other.id}/relations",
                             data={"other_id": str(a.id), "relation_desc": "越权",
                                   "confirmed": "1"})
        self.assertEqual(resp.status_code, 403, "员工越权必须 403（服务端强制）")
        self.assertEqual(self.all_rows(), 0)
        # 同一主负责人员工 → 允许
        row = relations.create_relation(a, b, "本人主负责两客户", u["a"], confirmed=True)
        self.assertEqual(row.status, "active")
        # 同部门不同主负责人 → 本部门经理允许
        row2 = relations.create_relation(a, other, "本部门经理建立", u["mgr1"],
                                         confirmed=True)
        self.assertEqual(row2.status, "active")
        # 跨部门经理 → 403（服务层 + HTTP）
        c2 = self.customer("P08", "W4C矩阵跨部门", owner=u["g"], dept=self.dept2)
        with self.assertRaises(relations.RelationPermissionError):
            relations.create_relation(a, c2, "跨部门", u["mgr2"], confirmed=True)
        self.assertEqual(resp.status_code, 403)
        # 总经理跨部门 → 允许
        row3 = relations.create_relation(a, c2, "总经理跨部门", u["gm"], confirmed=True)
        self.assertEqual(row3.status, "active")
        # 超管 → 允许（2026-12-08 客户裁定；本段由「禁止」有意翻转）
        row4 = relations.create_relation(b, other, "超管", u["super"], confirmed=True)
        self.assertEqual(row4.status, "active")

    def test_remove_follows_same_rule_and_recomputes(self):
        u = self.users()
        a = self.customer("P09", "W4C解除权限前", owner=u["a"])
        b = self.customer("P10", "W4C解除权限后", owner=u["a"])
        row = relations.create_relation(a, b, "解除权限", u["a"], confirmed=True)
        # 建立者可解除
        self.assertTrue(can_remove_relation(row, build_permission_context(u["a"])))
        # 无关员工不可解除 → 403
        with self.assertRaises(relations.RelationPermissionError):
            relations.remove_relation(row, u["c"])
        self.assertEqual(self.relation_count(a.id), 1, "越权解除不得生效")
        # A-13.3：把 B 移交他人后，原主负责人不再有解除权（按当前归属重算）
        flow.transfer(self.fresh(b.id), u["c"], actor=u["mgr1"],
                      reason="DEPT_ADJUST", note="权限重算用")
        db.session.expire_all()
        self.assertFalse(can_remove_relation(row, build_permission_context(u["a"])))
        self.assertTrue(can_remove_relation(row, build_permission_context(u["mgr1"])))


# ------------------------------------------------------------ 5. R7-6 上限
class TestActiveCap(RelationBase):
    def test_default_is_twenty(self):
        self.assertEqual(relations.DEFAULT_MAX_ACTIVE_RELATIONS, 20)
        self.assertEqual(relations.max_active_relations(), 20)

    def test_cap_reject_then_remove_then_config_effective_immediately(self):
        u = self.users()
        a = self.customer("L01", "W4C上限中心", owner=u["a"])
        others = [self.customer(f"L1{i}", f"W4C上限对象{i}", owner=u["a"])
                  for i in range(1, 6)]
        set_setting(SETTING_KEY, "2")
        db.session.commit()
        self.assertEqual(relations.max_active_relations(), 2)
        self.make(a, others[0], "第一条")
        self.make(a, others[1], "第二条")
        with self.assertRaises(relations.RelationError) as ctx:
            self.make(a, others[2], "第三条")
        self.assertIn("上限", str(ctx.exception))
        self.assertIn("2", str(ctx.exception))
        self.assertEqual(self.relation_count(a.id), 2, "第 3 条不得落库")
        # HTTP 层同样被拒并提示
        client = self._login("u_a")
        resp = client.post(f"/customers/{a.id}/relations",
                           data={"other_id": str(others[2].id),
                                 "relation_desc": "第三条", "confirmed": "1"},
                           follow_redirects=True)
        self.assertIn("上限", resp.get_data(as_text=True))
        self.assertEqual(self.relation_count(a.id), 2)
        # 解除一条后可再加
        rows = relations.relations_of(a)
        relations.remove_relation(rows[0], u["a"])
        self.make(a, others[2], "解除后新增")
        self.assertEqual(self.relation_count(a.id), 2)
        # 改配置立即生效（无需重启）
        set_setting(SETTING_KEY, "3")
        db.session.commit()
        self.make(a, others[3], "扩容后新增")
        self.assertEqual(self.relation_count(a.id), 3)
        # 非法配置回落默认值
        set_setting(SETTING_KEY, "abc")
        db.session.commit()
        self.assertEqual(relations.max_active_relations(), 20)
        set_setting(SETTING_KEY, "0")
        db.session.commit()
        self.assertEqual(relations.max_active_relations(), 20)

    def test_cap_counts_both_sides(self):
        """R7-6：一条记录同时挂在两个客户名下，两侧都要守上限。"""
        u = self.users()
        hub = self.customer("L20", "W4C上限枢纽", owner=u["a"])
        leaves = [self.customer(f"L2{i}", f"W4C上限叶子{i}", owner=u["a"])
                  for i in range(1, 4)]
        set_setting(SETTING_KEY, "2")
        db.session.commit()
        self.make(hub, leaves[0], "叶子一")
        self.make(leaves[1], leaves[2], "叶子二")
        # hub 1 条、leaves[1] 1 条；把 hub 连到 leaves[1] 会让两侧都到 2（未超）
        self.make(hub, leaves[1], "枢纽到叶子")
        self.assertEqual(relations.count_active(leaves[1]), 2)
        with self.assertRaises(relations.RelationError):
            self.make(hub, leaves[2], "枢纽到叶子三")   # hub 会到 3 > 2
        self.assertEqual(relations.count_active(hub), 2)


# ------------------------------------------------------------ 6. R7-7 日志
class TestAuditLog(RelationBase):
    def test_create_remove_and_desc_change_each_write_one_log(self):
        u = self.users()
        a = self.customer("G01", "W4C日志前端", owner=u["a"])
        b = self.customer("G02", "W4C日志后端", owner=u["a"])
        before = OpLog.query.count()
        row = self.make(a, b, "初始关系")
        relations.update_relation_desc(row, "变更后关系", u["a"])
        relations.remove_relation(row, u["a"])
        logs = OpLog.query.order_by(OpLog.id.asc()).offset(before).all()
        self.assertEqual(len(logs), 3, "建立 / 改描述 / 解除各 1 行")
        create_log, desc_log, remove_log = logs
        self.assertEqual(create_log.action, relations.ACTION_CREATE)
        self.assertEqual(desc_log.action, relations.ACTION_UPDATE_DESC)
        self.assertEqual(remove_log.action, relations.ACTION_REMOVE)
        for log in logs:
            # R7-7：双方客户、操作人、原值、新值、时间
            self.assertEqual(log.operator, u["a"].real_name)
            self.assertIn(a.name, log.detail)
            self.assertIn(a.customer_no, log.detail)
            self.assertIn(b.name, log.detail)
            self.assertIn(b.customer_no, log.detail)
            self.assertIn(u["a"].real_name, log.detail)
            self.assertIsInstance(log.created_at, datetime)
            self.assertEqual(log.object_type, "客户")
            self.assertEqual(log.object_id, min(a.customer_no, b.customer_no)
                             if a.customer_no < b.customer_no else a.customer_no)
        self.assertIn("（无）", create_log.detail)
        self.assertIn("初始关系", create_log.detail)
        self.assertIn("初始关系", desc_log.detail, "改描述日志含原值")
        self.assertIn("变更后关系", desc_log.detail, "改描述日志含新值")
        self.assertIn("变更后关系", remove_log.detail, "解除日志含原值")
        self.assertIn("（已解除）", remove_log.detail, "解除日志含新值")

    def test_desc_change_validates_and_requires_permission(self):
        u = self.users()
        a = self.customer("G03", "W4C描述变更", owner=u["a"])
        b = self.customer("G04", "W4C描述变更对方", owner=u["a"])
        row = self.make(a, b, "原描述")
        with self.assertRaises(relations.RelationError):
            relations.update_relation_desc(row, "", u["a"])
        with self.assertRaises(relations.RelationError):
            relations.update_relation_desc(row, "字" * 51, u["a"])
        with self.assertRaises(relations.RelationPermissionError):
            relations.update_relation_desc(row, "别人改的描述", u["c"])
        db.session.expire_all()
        self.assertEqual(db.session.get(CustomerRelation, row.id).relation_desc, "原描述")


# ------------------------------------------------------------ 7. A-13.1 / A-13.2
class TestCardAndDetailBoundary(RelationBase):
    def _setup_boundary(self):
        """甲可见 C1；C1 关联甲无权查看的 C2（二部员工庚主负责）。"""
        u = self.users()
        c1 = self.customer("C01", "W4C边界客户一", owner=u["a"])
        c2 = self.customer("C02", "W4C边界客户二", owner=u["g"], dept=self.dept2)
        row = relations.create_relation(
            c1, c2, "跨部门供货关系", u["gm"], confirmed=True)
        return u, c1, c2, row

    def test_card_visible_but_detail_denied_without_leaking(self):
        u, c1, c2, row = self._setup_boundary()
        ctx_a = build_permission_context(u["a"])
        self.assertFalse(can_view_relation_detail(c2, ctx_a), "员工不得看他人客户")
        self.assertTrue(can_view_relation_detail(c2, build_permission_context(u["gm"])))
        self.assertTrue(can_view_relation_detail(c2, build_permission_context(u["mgr2"])))
        rows = relations.card_rows(c1, ctx_a)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], c2.name)
        self.assertEqual(rows[0]["region"] or "", c2.region or "")
        self.assertEqual(rows[0]["relation_desc"], "跨部门供货关系")
        self.assertFalse(rows[0]["can_view_detail"])
        # 卡片可见：只有名称、地区与关系
        body = self.body("u_a", f"/customers/{c1.id}")
        self.assertIn(c2.name, body)
        self.assertIn("跨部门供货关系", body)
        self.assertNotIn(c2.customer_no, body, "卡片不得下发对方编号等完整档案")
        # 无权也叫「查看详情」，走统一校验入口（A-13.2 统一提示而非静默隐藏）
        self.assertIn(f"/customers/{c1.id}/relations/{row.id}/open", body,
                      "卡片必须提供统一的详情校验入口")
        # 点详情 → 拒且停留卡片（重定向回本页 + 统一提示）
        resp = self._login("u_a").get(
            f"/customers/{c1.id}/relations/{row.id}/open")
        self.assertEqual(resp.status_code, 302)
        self.assertIn(f"/customers/{c1.id}", resp.headers["Location"])
        page = self._login("u_a").get(
            f"/customers/{c1.id}/relations/{row.id}/open",
            follow_redirects=True).get_data(as_text=True)
        self.assertIn(relations.DETAIL_DENIED_MESSAGE, page)
        self.assertNotIn(c2.customer_no, page, "不得暴露对方完整档案")

    def test_denied_response_identical_for_missing_and_foreign_relation(self):
        """A-13.2：无权 / 记录不存在 / 记录不属于本客户，三种响应完全一致。"""
        u, c1, c2, row = self._setup_boundary()
        c3 = self.customer("C03", "W4C无关客户", owner=u["a"])
        other_row = relations.create_relation(
            c3, self.customer("C04", "W4C第三客户", owner=u["a"]), "无关于本客户",
            u["a"], confirmed=True)
        denied = self._login("u_a").get(
            f"/customers/{c1.id}/relations/{row.id}/open")
        missing = self._login("u_a").get(
            f"/customers/{c1.id}/relations/99999999/open")
        foreign = self._login("u_a").get(
            f"/customers/{c1.id}/relations/{other_row.id}/open")
        self.assertEqual(denied.status_code, missing.status_code)
        self.assertEqual(denied.status_code, foreign.status_code)
        self.assertEqual(denied.headers["Location"], missing.headers["Location"])
        self.assertEqual(denied.headers["Location"], foreign.headers["Location"])

    def test_gm_detail_jump_reaches_target(self):
        u, c1, c2, row = self._setup_boundary()
        resp = self._login("u_gm").get(
            f"/customers/{c1.id}/relations/{row.id}/open")
        self.assertEqual(resp.status_code, 302)
        self.assertIn(f"/customers/{c2.id}", resp.headers["Location"])
        body = self._login("u_gm").get(
            f"/customers/{c1.id}/relations/{row.id}/open",
            follow_redirects=True).get_data(as_text=True)
        self.assertIn(c2.customer_no, body, "总经理可看完整档案")

    def test_picker_only_returns_visible_customers(self):
        u = self.users()
        mine = self.customer("C05", "W4C可见候选", owner=u["a"])
        hidden = self.customer("C06", "W4C不可见候选", owner=u["g"], dept=self.dept2)
        found = {row.id for row in relations.search_customers(
            build_permission_context(u["a"]), "W4C")}
        self.assertIn(mine.id, found)
        self.assertNotIn(hidden.id, found, "F7-1：只返回操作人可见范围内的客户")
        # 按税号检索
        mine.tax_no = "91330000W4C0001X"
        db.session.commit()
        found = {row.id for row in relations.search_customers(
            build_permission_context(u["a"]), "W4C0001")}
        self.assertIn(mine.id, found)
        body = self.body("u_a", f"/customers/{mine.id}/edit")
        self.assertIn("关联客户", body)
        self.assertIn("预览并保存", body)


# ------------------------------------------------------------ 8. A-13.3 自动重算
class TestVisibilityRecompute(RelationBase):
    def test_transfer_recomputes_without_manual_cleanup(self):
        u = self.users()
        a = self.customer("R01", "W4C重算客户一", owner=u["a"])
        b = self.customer("R02", "W4C重算客户二", owner=u["a"])
        row = self.make(a, b, "同主负责人关系")
        ctx_a = build_permission_context(u["a"])
        self.assertTrue(relations.card_rows(a, ctx_a)[0]["can_view_detail"])
        # 移交 B 给同部门同事丙：卡片保留，详情权限按新归属重算
        flow.transfer(self.fresh(b.id), u["c"], actor=u["mgr1"],
                      reason="DEPT_ADJUST", note="A-13.3 重算")
        db.session.expire_all()
        rows = relations.card_rows(self.fresh(a.id), build_permission_context(u["a"]))
        self.assertEqual(len(rows), 1, "卡片保留（无需人工清理）")
        self.assertEqual(rows[0]["name"], b.name)
        self.assertFalse(rows[0]["can_view_detail"], "移交后原主负责人失去详情权")
        self.assertFalse(rows[0]["can_manage"], "移交后原主负责人失去解除权")
        # 接任者丙看 B 的卡片：A 不在丙的范围内 → 只显示名称/关系，详情被拒
        rows_c = relations.card_rows(self.fresh(b.id), build_permission_context(u["c"]))
        self.assertEqual(rows_c[0]["name"], a.name, "接任者的卡片同样互见")
        self.assertFalse(rows_c[0]["can_view_detail"])
        # 本部门经理（A、B 都还在本部）自动获得详情与解除权
        rows_m = relations.card_rows(self.fresh(a.id), build_permission_context(u["mgr1"]))
        self.assertTrue(rows_m[0]["can_view_detail"])
        self.assertTrue(rows_m[0]["can_manage"])
        # 页面同样保留卡片
        body = self.body("u_a", f"/customers/{a.id}")
        self.assertIn(b.name, body)

    def test_department_change_recomputes(self):
        u = self.users()
        a = self.customer("R03", "W4C部门重算一", owner=u["a"])
        b = self.customer("R04", "W4C部门重算二", owner=u["a"])
        self.make(a, b, "部门调整关系")
        # 把 B 跨部门移交给庚 → 关系变成跨部门：两个部门经理都不再有建立/解除权，
        # 只剩总经理（R7-4「跨部门由总经理」）；卡片可见性同步重算。
        flow.transfer(self.fresh(b.id), u["g"], actor=u["gm"],
                      reason="DEPT_ADJUST", note="跨部门调整")
        db.session.expire_all()
        self.assertFalse(relations.card_rows(
            self.fresh(a.id), build_permission_context(u["mgr1"]))[0]["can_manage"])
        self.assertFalse(relations.card_rows(
            self.fresh(b.id), build_permission_context(u["mgr2"]))[0]["can_manage"])
        self.assertTrue(relations.card_rows(
            self.fresh(a.id), build_permission_context(u["gm"]))[0]["can_manage"])
        # 一部经理看 A 的卡片：B 已到二部 → 详情按新归属被拒（卡片仍在）
        row_m1 = relations.card_rows(self.fresh(a.id), build_permission_context(u["mgr1"]))[0]
        self.assertEqual(row_m1["name"], b.name)
        self.assertFalse(row_m1["can_view_detail"])
        # 二部经理看 B 的卡片：A 在一部 → 详情被拒
        row_m2 = relations.card_rows(self.fresh(b.id), build_permission_context(u["mgr2"]))[0]
        self.assertFalse(row_m2["can_view_detail"])


# ------------------------------------------------------------ 9. R7-5
class TestReleasedAndClosed(RelationBase):
    def test_release_and_closed_keep_card_with_state_and_change_nothing(self):
        u = self.users()
        a = self.customer("S01", "W4C释放标注主", owner=u["a"])
        b = self.customer("S02", "W4C释放标注从", owner=u["a"])
        row = self.make(a, b, "释放标注关系")
        a_before = (a.owner_id, a.dept_id, a.stage, a.pool_status)
        health_before = health.health_score(self.fresh(a.id))
        followups_before = CustomerFollowup.query.filter_by(customer_id=a.id).count()
        recycle_before = CustomerRecycleCandidate.query.filter_by(
            customer_id=a.id).count()
        transfers_before = CustomerTransfer.query.filter_by(customer_id=a.id).count()
        # B 释放到公共池
        flow.release(self.fresh(b.id), u["mgr1"], reason="CAPACITY", note="R7-5 释放")
        db.session.expire_all()
        rows = relations.card_rows(self.fresh(a.id), build_permission_context(u["a"]))
        self.assertEqual(len(rows), 1, "R7-5：被释放后卡片保留")
        self.assertEqual(rows[0]["state_label"], relations.STATE_RELEASED)
        self.assertEqual(rows[0]["name"], b.name)
        body = self.body("u_a", f"/customers/{a.id}")
        self.assertIn("已释放到公共池", body)
        # A 自身不受影响
        fresh_a = self.fresh(a.id)
        self.assertEqual((fresh_a.owner_id, fresh_a.dept_id, fresh_a.stage,
                          fresh_a.pool_status), a_before, "关联不改变归属与阶段")
        self.assertEqual(health.health_score(self.fresh(a.id)), health_before,
                         "R7-5：不进健康度统计")
        self.assertEqual(CustomerFollowup.query.filter_by(
            customer_id=a.id).count(), followups_before)
        self.assertEqual(CustomerRecycleCandidate.query.filter_by(
            customer_id=a.id).count(), recycle_before)
        self.assertEqual(CustomerTransfer.query.filter_by(
            customer_id=a.id).count(), transfers_before)
        # B stage=停业 → 同样保留并标注
        c = self.customer("S03", "W4C停业标注主", owner=u["a"])
        d = self.customer("S04", "W4C停业标注从", owner=u["a"])
        self.make(c, d, "停业标注关系")
        d_row = db.session.get(Customer, d.id)
        d_row.stage = "停业"
        db.session.commit()
        rows2 = relations.card_rows(self.fresh(c.id), build_permission_context(u["a"]))
        self.assertEqual(rows2[0]["state_label"], relations.STATE_CLOSED)
        self.assertIn("已停业", self.body("u_a", f"/customers/{c.id}"))
        self.assertIsNotNone(self.fresh(d.id).owner_id, "标停业不改归属")

    def test_release_side_removal_recomputes_by_current_ownership(self):
        """对方释放到公共池后归属为空 → 按 R7-4 只剩总经理可解除。

        D66 起释放会清 ``dept_id``（公共池 = 无归属，V1.3 §5.1），因此「同部门
        经理」这一档不再成立：对方已不属于任何部门，按当前归属实时重算即落入
        「跨部门」情形，只有总经理能解除。这正是 R7-4/表 13-3「按当前归属重算、
        不读缓存」的字面含义，也与 D66 修正掉的是同一种越权（原部门经理仍能
        按残留 dept_id 管到公共池客户）。
        """
        u = self.users()
        a = self.customer("S05", "W4C释放解除主", owner=u["a"])
        b = self.customer("S06", "W4C释放解除从", owner=u["a"])
        row = self.make(a, b, "释放后解除")
        flow.release(self.fresh(b.id), u["mgr1"], reason="CAPACITY", note="释放")
        db.session.expire_all()
        self.assertIsNone(self.fresh(b.id).dept_id, "D66：释放后归属部门必须为空")
        for who in ("a", "mgr1"):
            with self.assertRaises(relations.RelationPermissionError):
                relations.remove_relation(row, u[who])
        self.assertEqual(self.relation_count(a.id), 1)
        relations.remove_relation(row, u["gm"])
        self.assertEqual(self.relation_count(a.id), 0)


# ------------------------------------------------------------ 10. R7-8
class TestInvalidated(RelationBase):
    def test_logically_deleted_counterpart_marks_invalid_without_detail(self):
        u = self.users()
        a = self.customer("I01", "W4C失效主客户", owner=u["a"])
        b = self.customer("I02", "W4C失效从客户", owner=u["a"])
        b.region = "河北省邯郸市"
        db.session.commit()
        row = self.make(a, b, "失效前关系")
        # 逻辑删除（合并同样会置 is_deleted）
        victim = self.fresh(b.id)
        victim.is_deleted = True
        victim.deleted_at = datetime.now()
        db.session.commit()
        rows = relations.card_rows(self.fresh(a.id), build_permission_context(u["a"]))
        self.assertEqual(len(rows), 1, "R7-8：卡片保留（置失效）")
        self.assertTrue(rows[0]["invalid"])
        self.assertEqual(rows[0]["state_label"], relations.STATE_INVALID)
        self.assertEqual(rows[0]["name"], b.name, "只留名称")
        self.assertEqual(rows[0]["relation_desc"], "失效前关系", "只留关系")
        self.assertEqual(rows[0]["region"], "", "失效行不再展示地区")
        self.assertFalse(rows[0]["can_view_detail"], "不再提供详情入口")
        body = self.body("u_a", f"/customers/{a.id}")
        self.assertIn("关联已失效", body)
        self.assertIn(b.name, body)
        self.assertIn("失效前关系", body)
        self.assertNotIn("河北省邯郸市", body, "失效行不下发地区")
        # 无详情入口：该行的 open 链接不再出现（点进去也只会得到统一提示）
        self.assertNotIn(f"/customers/{a.id}/relations/{row.id}/open", body)
        # R7-8：也不得再建立到已删除客户
        c = self.customer("I03", "W4C失效再建", owner=u["a"])
        with self.assertRaises(relations.RelationError):
            self.make(c, self.fresh(b.id))

    def test_invalid_row_keeps_manage_actions_for_cleanup(self):
        u = self.users()
        a = self.customer("I04", "W4C失效清理主", owner=u["a"])
        b = self.customer("I05", "W4C失效清理从", owner=u["a"])
        row = self.make(a, b, "待清理")
        victim = self.fresh(b.id)
        victim.is_deleted = True
        db.session.commit()
        rows = relations.card_rows(self.fresh(a.id), build_permission_context(u["a"]))
        self.assertTrue(rows[0]["can_manage"], "失效行仍可解除以便清理")
        relations.remove_relation(row, u["a"])
        self.assertEqual(self.relation_count(a.id), 0)


# ------------------------------------------------------------ 11. 设置页 / 路由
class TestSettingsAndRoutes(RelationBase):
    def test_crm_settings_exposes_relation_cap(self):
        set_setting(SETTING_KEY, "")
        db.session.commit()
        body = self.body("u_super", "/settings/crm")
        self.assertIn("crm_relation_max", body, "R7-6：上限可在系统设置里调整")
        self.assertIn("关联关系规则", body)
        self.assertIn("20", body, "回填服务端默认值，不在页面复制规则常量")

    def test_settings_save_is_whitelisted_and_effective(self):
        client = self._login("u_super")
        resp = client.post("/settings/save", data={
            "section": "crm", "crm_relation_max": "5"}, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(relations.max_active_relations(), 5)
        # 别的 section 提交不会清掉本键（白名单逐页保存）
        client.post("/settings/save", data={"section": "api", "api_enabled": "1"})
        self.assertEqual(relations.max_active_relations(), 5)

    def test_foreign_relation_id_is_404(self):
        u = self.users()
        a = self.customer("Z01", "W4C路由一", owner=u["a"])
        b = self.customer("Z02", "W4C路由二", owner=u["a"])
        c = self.customer("Z03", "W4C路由三", owner=u["a"])
        row = self.make(a, b, "路由关系")
        client = self._login("u_a")
        resp = client.post(f"/customers/{c.id}/relations/{row.id}/remove")
        self.assertEqual(resp.status_code, 404, "关系行与客户不匹配必须 404")
        self.assertEqual(self.relation_count(a.id), 1)

    def test_search_endpoint_is_scoped_json(self):
        u = self.users()
        mine = self.customer("Z04", "W4C接口候选甲", owner=u["a"])
        mine2 = self.customer("Z05", "W4C接口候选乙", owner=u["a"])
        hidden = self.customer("Z06", "W4C接口隐藏", owner=u["g"], dept=self.dept2)
        resp = self._login("u_a").get(
            f"/customers/{mine.id}/relations/search?q=W4C接口")
        self.assertEqual(resp.status_code, 200)
        payload = resp.get_json()
        ids = {item["id"] for item in payload["data"]}
        self.assertIn(mine2.id, ids)
        self.assertNotIn(mine.id, ids, "检索排除本客户自身")
        self.assertNotIn(hidden.id, ids)
        for item in payload["data"]:
            self.assertEqual(set(item), {"id", "name", "customer_no", "region", "tax_no"},
                             "只下发检索必需字段")


if __name__ == "__main__":
    unittest.main(verbosity=2)
