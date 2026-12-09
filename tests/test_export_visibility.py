"""D98：导出与查看权限一致 + 公共池导出仅 GM/超管。

口径（2026-12-09 客户确认，D44 作废）：
* 私有客户：**能查看就能导出**；协办人不再需要 `customer.export` 授权点；
  员工/经理/GM/超管按各自可见范围导出。
* 公共池：**只有 GM/超管可导出**；员工/经理即使能看脱敏列表也 403。
* 锁定客户：非 GM/超管不可见，自然不可导出。
* 跟进导出跟随单客户可见性；公共池客户只有 GM/超管可导。
* 导出日志与字段白名单保持不变。

覆盖层次：
1. 纯函数：`can_export_customer` / `can_export_customers` / `customer_export_query`；
2. HTTP：私有导出、公共池导出、跟进导出、公共池按钮显隐；
3. 审计：公共池导出写 `ExportLog`。
"""
import io
import json
import os
import sys
import unittest
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_d4_export")
# 与线上一致地打开 CRM 分级可见（必须在 setup_env 之后设，避免被它清掉）
os.environ["SHENHUI_CRM_ENABLED"] = "1"
sys.path.insert(0, str(ROOT / "shenhui_app"))

from openpyxl import load_workbook  # noqa: E402

from app import create_app, init_db  # noqa: E402
from domain.context import (GM, MANAGER, STAFF, SUPER,  # noqa: E402
                           PermissionContext)
from extensions import db  # noqa: E402
from models import (Customer, CustomerCoOwner, CustomerFollowup, Dept,  # noqa: E402
                    ExportLog, Permission, Role, User)
from utils.customer_scope import (can_export_customer, can_export_customers,  # noqa: E402
                                  customer_export_query)

DEPT_A = "D98导出甲部"
DEPT_B = "D98导出乙部"


class ExportVisibilityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        with cls.app.app_context():
            init_db()

            roles = {}
            for name in ("员工", "部门经理", "总经理", "超级管理员"):
                role = Role.query.filter_by(name=name).first()
                if role is None:
                    role = Role(name=name)
                    db.session.add(role)
                    db.session.flush()
                roles[name] = role

            depts = {}
            for idx, name in enumerate((DEPT_A, DEPT_B)):
                dept = Dept.query.filter_by(name=name).first()
                if dept is None:
                    dept = Dept(name=name, dept_type="sales", sort=198 + idx)
                    db.session.add(dept)
                    db.session.flush()
                depts[name] = dept
                for action in ("view", "edit"):
                    if Permission.query.filter_by(
                            dept_id=dept.id, module="customer",
                            action=action).first() is None:
                        db.session.add(Permission(
                            dept_id=dept.id, module="customer",
                            action=action, allowed=True))
            db.session.commit()

            def _user(username, real_name, role_name, dept_name):
                user = User.query.filter_by(username=username).first()
                if user is None:
                    user = User(username=username, real_name=real_name,
                                password_hash="x", status="启用")
                    db.session.add(user)
                user.dept_id = depts[dept_name].id if dept_name else None
                user.role_id = roles[role_name].id
                user.must_change_password = False
                db.session.commit()
                return user

            cls.owner = _user("d98_owner", "D98主负责", "员工", DEPT_A)
            cls.owner2 = _user("d98_owner2", "D98另一主负责", "员工", DEPT_A)
            cls.co_only = _user("d98_co_only", "D98纯协办", "员工", DEPT_A)
            cls.lonely = _user("d98_lonely", "D98无客户员工", "员工", DEPT_A)
            cls.mgr = _user("d98_mgr", "D98甲部经理", "部门经理", DEPT_A)
            cls.mgr_b = _user("d98_mgr_b", "D98乙部经理", "部门经理", DEPT_B)
            cls.gm = _user("d98_gm", "D98总经理", "总经理", DEPT_A)
            cls.super = _user("d98_super", "D98超管", "超级管理员", DEPT_A)
            cls.other = _user("d98_other", "D98乙部员工", "员工", DEPT_B)

            def _customer(no, name, **kw):
                row = Customer.query.filter_by(customer_no=no).first()
                if row is None:
                    row = Customer(customer_no=no, name=name, std_name=name, **kw)
                    db.session.add(row)
                for key, value in kw.items():
                    setattr(row, key, value)
                db.session.commit()
                return row

            cls.own1 = _customer(
                "D98-001", "D98自有客户一", owner_id=cls.owner.id,
                dept_id=depts[DEPT_A].id, pool_status="private", stage="意向",
                type="企业")
            cls.own2 = _customer(
                "D98-002", "D98自有客户二", owner_id=cls.owner.id,
                dept_id=depts[DEPT_A].id, pool_status="private", stage="线索",
                type="个人")
            cls.shared = _customer(
                "D98-003", "D98协办客户", owner_id=cls.owner2.id,
                dept_id=depts[DEPT_A].id, pool_status="private", stage="线索",
                type="企业")
            cls.dept_b = _customer(
                "D98-004", "D98乙部客户", owner_id=cls.other.id,
                dept_id=depts[DEPT_B].id, pool_status="private", stage="线索",
                type="企业")
            cls.pub1 = _customer(
                "D98-005", "D98公共池甲", owner_id=None, dept_id=None,
                pool_status="public", stage="意向", type="企业",
                release_reason="NO_DEMAND")
            cls.pub2 = _customer(
                "D98-006", "D98公共池乙", owner_id=None, dept_id=None,
                pool_status="public", stage="线索", type="企业")
            cls.locked = _customer(
                "D98-007", "D98锁定客户", owner_id=None, dept_id=None,
                pool_status="locked", stage="意向", type="企业")
            cls.deleted = _customer(
                "D98-008", "D98已删客户", owner_id=cls.owner.id,
                dept_id=depts[DEPT_A].id, pool_status="private", stage="线索",
                type="企业", is_deleted=True, deleted_at=datetime.now())

            # 纯协办人：只协办 shared，没有主负责客户
            if CustomerCoOwner.query.filter_by(
                    customer_id=cls.shared.id, user_id=cls.co_only.id,
                    status="active").first() is None:
                db.session.add(CustomerCoOwner(
                    customer_id=cls.shared.id, user_id=cls.co_only.id,
                    status="active"))
            # 跟进导出：shared 上一条有效进展
            if CustomerFollowup.query.filter_by(
                    customer_id=cls.shared.id, content="D98协办跟进").first() is None:
                db.session.add(CustomerFollowup(
                    customer_id=cls.shared.id, follow_date=date(2026, 12, 9),
                    way="电话", content="D98协办跟进", owner_id=cls.owner2.id,
                    owner_name="D98另一主负责", status="active"))
            db.session.commit()

            cls.ids = {key: getattr(cls, key).id for key in
                       ("owner", "owner2", "co_only", "lonely", "mgr", "mgr_b",
                        "gm", "super", "other")}
            cls.cids = {key: getattr(cls, key).id for key in
                        ("own1", "own2", "shared", "dept_b", "pub1", "pub2",
                         "locked", "deleted")}
            cls.dept_a_id = depts[DEPT_A].id
            cls.dept_b_id = depts[DEPT_B].id

    def _client(self, uid):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(uid)
            sess["_fresh"] = True
        return client

    def _names(self, resp):
        self.assertEqual(resp.status_code, 200, f"导出应 200，实际 {resp.status_code}")
        sheet = load_workbook(io.BytesIO(resp.data)).active
        return [row[0] for row in sheet.iter_rows(min_row=2, values_only=True)]

    # ------------------------------------------------------------ 私有导出
    def test_coowner_can_export_coowned_only(self):
        """纯协办人可导出其协办客户，且不包含未协办客户。"""
        names = self._names(self._client(self.ids["co_only"]).get("/customers/export"))
        self.assertIn("D98协办客户", names)
        for name in ("D98自有客户一", "D98自有客户二", "D98乙部客户",
                     "D98公共池甲", "D98公共池乙", "D98锁定客户", "D98已删客户"):
            self.assertNotIn(name, names)

    def test_staff_exports_own_only(self):
        """普通员工（无协办）只导出本人主负责的私有客户。"""
        names = self._names(self._client(self.ids["owner"]).get("/customers/export"))
        self.assertIn("D98自有客户一", names)
        self.assertIn("D98自有客户二", names)
        for name in ("D98协办客户", "D98乙部客户", "D98公共池甲",
                     "D98公共池乙", "D98锁定客户", "D98已删客户"):
            self.assertNotIn(name, names)

    def test_manager_exports_dept_only(self):
        names = self._names(self._client(self.ids["mgr"]).get("/customers/export"))
        for name in ("D98自有客户一", "D98自有客户二", "D98协办客户"):
            self.assertIn(name, names)
        for name in ("D98乙部客户", "D98公共池甲", "D98公共池乙"):
            self.assertNotIn(name, names)
        names_b = self._names(self._client(self.ids["mgr_b"]).get("/customers/export"))
        self.assertIn("D98乙部客户", names_b)
        self.assertNotIn("D98自有客户一", names_b)

    def test_gm_and_super_export_all_private(self):
        for key in ("gm", "super"):
            names = self._names(self._client(self.ids[key]).get("/customers/export"))
            for name in ("D98自有客户一", "D98自有客户二", "D98协办客户",
                         "D98乙部客户"):
                self.assertIn(name, names, key)
            for name in ("D98公共池甲", "D98公共池乙", "D98锁定客户",
                         "D98已删客户"):
                self.assertNotIn(name, names, key)

    # ------------------------------------------------------------ 公共池导出
    def test_public_pool_export_denied_for_staff_and_manager(self):
        for key in ("owner", "co_only", "lonely", "mgr"):
            resp = self._client(self.ids[key]).get("/crm/public/export")
            self.assertEqual(resp.status_code, 403, key)

    def test_public_pool_export_gm_super_only_public(self):
        for key in ("gm", "super"):
            names = self._names(self._client(self.ids[key]).get("/crm/public/export"))
            self.assertIn("D98公共池甲", names, key)
            self.assertIn("D98公共池乙", names, key)
            for name in ("D98锁定客户", "D98自有客户一", "D98协办客户",
                         "D98乙部客户", "D98已删客户"):
                self.assertNotIn(name, names, key)

    def test_public_pool_export_respects_filters(self):
        names = self._names(
            self._client(self.ids["gm"]).get("/crm/public/export",
                                             query_string={"q": "公共池甲"}))
        self.assertEqual(names, ["D98公共池甲"])

    def test_public_pool_page_button_visibility(self):
        gm_body = self._client(self.ids["gm"]).get("/crm/public").get_data(as_text=True)
        self.assertIn("/crm/public/export", gm_body)
        super_body = self._client(self.ids["super"]).get("/crm/public").get_data(as_text=True)
        self.assertIn("/crm/public/export", super_body)
        for key in ("owner", "mgr"):
            body = self._client(self.ids[key]).get("/crm/public").get_data(as_text=True)
            self.assertNotIn("/crm/public/export", body, key)

    # ------------------------------------------------------------ 跟进导出
    def test_followup_export_follows_customer_visibility(self):
        cid = self.cids["shared"]
        # 协办人：可见即可导（D98）
        self.assertEqual(
            self._client(self.ids["co_only"]).get(
                f"/customers/{cid}/followups/export").status_code, 200)
        # 主负责人/本部门经理/总经理同样可导
        for key in ("owner2", "mgr", "gm", "super"):
            self.assertEqual(
                self._client(self.ids[key]).get(
                    f"/customers/{cid}/followups/export").status_code, 200, key)
        # 非本人主负责、也非协办的员工不可导
        self.assertEqual(
            self._client(self.ids["owner"]).get(
                f"/customers/{cid}/followups/export").status_code, 403)

    def test_public_pool_followup_export_matrix(self):
        cid = self.cids["pub1"]
        for key in ("owner", "co_only", "mgr"):
            self.assertEqual(
                self._client(self.ids[key]).get(
                    f"/customers/{cid}/followups/export").status_code, 403, key)
        for key in ("gm", "super"):
            self.assertEqual(
                self._client(self.ids[key]).get(
                    f"/customers/{cid}/followups/export").status_code, 200, key)

    # ------------------------------------------------------------ 导出日志
    def test_public_export_writes_export_log(self):
        with self.app.app_context():
            before = ExportLog.query.filter_by(module="crm_public_pool").count()
        client = self._client(self.ids["gm"])
        resp = client.get("/crm/public/export")
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            rows = (ExportLog.query.filter_by(module="crm_public_pool")
                    .order_by(ExportLog.id.desc()).all())
            self.assertEqual(len(rows), before + 1)
            log = rows[0]
            self.assertEqual(log.user_id, self.ids["gm"])
            self.assertEqual(log.row_count, 2)
            snapshot = json.loads(log.filter_snapshot)
            self.assertEqual(snapshot["pool_status"], "public")
            self.assertFalse(snapshot["include_locked"])
            self.assertEqual(snapshot["role"], GM)
            self.assertTrue(log.field_scope)

    # ------------------------------------------------------------ 纯函数矩阵
    def test_pure_function_matrix(self):
        with self.app.app_context():
            own1 = db.session.get(Customer, self.cids["own1"])
            shared = db.session.get(Customer, self.cids["shared"])
            pub = db.session.get(Customer, self.cids["pub1"])
            locked = db.session.get(Customer, self.cids["locked"])
            ctx_co = PermissionContext.build(
                user_id=self.ids["co_only"], dept_id=self.dept_a_id, role=STAFF)
            ctx_lonely = PermissionContext.build(
                user_id=self.ids["lonely"], dept_id=self.dept_a_id, role=STAFF)
            ctx_mgr = PermissionContext.build(
                user_id=self.ids["mgr"], dept_id=self.dept_a_id, role=MANAGER)
            ctx_gm = PermissionContext.build(
                user_id=self.ids["gm"], dept_id=self.dept_a_id, role=GM)

            # 入口：纯协办人有可见私有客户 → 允许；无客户员工 → 拒绝
            self.assertTrue(can_export_customers(ctx_co))
            self.assertFalse(can_export_customers(ctx_lonely))
            self.assertTrue(can_export_customers(ctx_mgr))
            self.assertTrue(can_export_customers(ctx_gm))

            # 单条：私有客户可见即可导（含协办）；别人的主负责客户不可导
            self.assertTrue(can_export_customer(shared, ctx_co))
            self.assertFalse(can_export_customer(own1, ctx_co))
            # 公共池/锁定：员工一律不可导，GM/SUPER 可导
            self.assertFalse(can_export_customer(pub, ctx_co))
            self.assertTrue(can_export_customer(pub, ctx_gm))
            self.assertFalse(can_export_customer(locked, ctx_co))
            self.assertTrue(can_export_customer(locked, ctx_gm))

            # 范围查询：协办客户进入结果集，公共池/锁定不混入
            co_ids = {row.id for row in customer_export_query(ctx_co).all()}
            self.assertEqual(co_ids, {self.cids["shared"]})
            gm_ids = {row.id for row in customer_export_query(ctx_gm).all()}
            self.assertIn(self.cids["shared"], gm_ids)
            self.assertIn(self.cids["own1"], gm_ids)
            self.assertIn(self.cids["dept_b"], gm_ids)
            self.assertNotIn(self.cids["pub1"], gm_ids)
            self.assertNotIn(self.cids["locked"], gm_ids)
            self.assertNotIn(self.cids["deleted"], gm_ids)


if __name__ == "__main__":
    unittest.main()
