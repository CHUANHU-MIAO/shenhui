"""T4：导出收口（D18 / D44）+ 公共池完整档案口径（A2）。

覆盖三件事：

1. **A2**（客户 2026-12-08 裁定，`docs/待确认需求清单-发客户.md` A2 行）：
   公共池完整档案对**总经理与超管开放**；部门经理与员工仍只有
   「企业名称 + 所在地区」（V1.3 §5.1）。`locked`（D88）保持现状不动。
2. **D98 导出授权矩阵**（V1.3 表 3-3；D44 的「协办人默认不可导出」已作废）：
   私有客户**能查看就能导出**（含协办人，不再要求 `customer.export`）；
   公共池只有总经理/超管可导。导出仍走统一数据范围函数，
   软删客户、公共池与锁定客户不得出现在私有导出里。
3. **D18 导出日志与字段白名单**（表 14-1 / F1-6 / Q-export）：`ExportLog`
   的 `filter_snapshot` / `field_scope` / `row_count` 三项真实落库；默认 12 列
   且排除税号与联系人手机；白名单可配置且非法值回落默认。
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

setup_env("runtime_export_authz")
# 与线上一致地打开 CRM 分级可见（必须在 setup_env 之后设，避免被它清掉）
os.environ["SHENHUI_CRM_ENABLED"] = "1"
sys.path.insert(0, str(ROOT / "shenhui_app"))

from openpyxl import load_workbook  # noqa: E402

from app import create_app, init_db  # noqa: E402
from domain.context import (GM, MANAGER, STAFF, SUPER,  # noqa: E402
                           PermissionCode, PermissionContext)
from extensions import db  # noqa: E402
from models import (Customer, CustomerCoOwner, CustomerContact,  # noqa: E402
                    CustomerFollowup, Dept, ExportLog, OpLog, Permission,
                    PermissionGrant, Role, User, set_setting)
from utils import customer_excel  # noqa: E402
from utils.customer_scope import (can_edit_customer, can_export_customer,  # noqa: E402
                                  can_export_customers, can_view_full_archive,
                                  customer_export_query)

DEPT_A = "T4导出甲部"
DEPT_B = "T4导出乙部"


class ExportAuthzBase(unittest.TestCase):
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
                    dept = Dept(name=name, dept_type="sales", sort=190 + idx)
                    db.session.add(dept)
                    db.session.flush()
                depts[name] = dept
                for action in ("view", "edit"):
                    exists = Permission.query.filter_by(
                        dept_id=dept.id, module="customer", action=action).first()
                    if exists is None:
                        db.session.add(Permission(dept_id=dept.id, module="customer",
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

            cls.owner = _user("t4_owner", "T4主负责人", "员工", DEPT_A)
            cls.owner2 = _user("t4_owner2", "T4他人负责人", "员工", DEPT_A)
            cls.co_only = _user("t4_co_only", "T4纯协办", "员工", DEPT_A)
            cls.co_grant = _user("t4_co_grant", "T4协办含授权", "员工", DEPT_A)
            cls.lonely = _user("t4_lonely", "T4无客户员工", "员工", DEPT_A)
            cls.mgr = _user("t4_mgr", "T4甲部经理", "部门经理", DEPT_A)
            cls.mgr_b = _user("t4_mgr_b", "T4乙部经理", "部门经理", DEPT_B)
            cls.gm = _user("t4_gm", "T4总经理", "总经理", DEPT_A)
            cls.super = _user("t4_super", "T4超管", "超级管理员", DEPT_A)
            cls.other = _user("t4_other", "T4乙部员工", "员工", DEPT_B)

            # 协办人默认不可导出；co_grant 单独下发 customer.export 授权点
            if not PermissionGrant.query.filter_by(
                    subject_type="user", subject_id=cls.co_grant.id,
                    permission_code=PermissionCode.CUSTOMER_EXPORT).first():
                db.session.add(PermissionGrant(
                    subject_type="user", subject_id=cls.co_grant.id,
                    permission_code=PermissionCode.CUSTOMER_EXPORT, enabled=True))
            db.session.commit()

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
                "T4-001", "T4自有客户一", owner_id=cls.owner.id,
                dept_id=depts[DEPT_A].id, pool_status="private", stage="意向",
                type="企业", tax_no="T4TAX0001", address="T4地址一",
                remark="T4备注一")
            cls.own2 = _customer(
                "T4-002", "T4自有客户二", owner_id=cls.owner.id,
                dept_id=depts[DEPT_A].id, pool_status="private", stage="线索",
                type="个人")
            cls.shared = _customer(
                "T4-003", "T4协办客户", owner_id=cls.owner2.id,
                dept_id=depts[DEPT_A].id, pool_status="private", stage="线索",
                type="企业", tax_no="T4TAX0003")
            cls.dept_b = _customer(
                "T4-004", "T4乙部客户", owner_id=cls.other.id,
                dept_id=depts[DEPT_B].id, pool_status="private", stage="线索",
                type="企业")
            cls.pub = _customer(
                "T4-005", "T4公共池客户", owner_id=None, dept_id=None,
                pool_status="public", stage="意向", type="企业",
                tax_no="T4PUBSECRET", address="T4池地址", remark="T4池内部备注",
                release_reason="NO_DEMAND")
            cls.locked = _customer(
                "T4-006", "T4锁定客户", owner_id=None, dept_id=None,
                pool_status="locked", stage="意向", type="企业",
                tax_no="T4LOCKSECRET", address="T4锁定地址")
            cls.deleted = _customer(
                "T4-007", "T4已删客户", owner_id=cls.owner.id,
                dept_id=depts[DEPT_A].id, pool_status="private", stage="线索",
                type="企业", is_deleted=True, deleted_at=datetime.now())

            for user in (cls.owner, cls.co_only, cls.co_grant):
                exists = CustomerCoOwner.query.filter_by(
                    customer_id=cls.shared.id, user_id=user.id,
                    status="active").first()
                if exists is None:
                    db.session.add(CustomerCoOwner(
                        customer_id=cls.shared.id, user_id=user.id,
                        status="active"))
            db.session.commit()

            # 主联系人（导出白名单可选列）与一条非主联系人
            if not CustomerContact.query.filter_by(
                    customer_id=cls.own1.id, name="T4联系人甲").first():
                db.session.add(CustomerContact(
                    customer_id=cls.own1.id, name="T4联系人甲",
                    phone="13800000001", is_primary=True))
            if not CustomerContact.query.filter_by(
                    customer_id=cls.own1.id, name="T4联系人乙").first():
                db.session.add(CustomerContact(
                    customer_id=cls.own1.id, name="T4联系人乙",
                    phone="13900000002", is_primary=False))
            db.session.commit()

            # 跟进：2 条有效 + 1 条作废（作废不计入导出）
            if not CustomerFollowup.query.filter_by(
                    customer_id=cls.own1.id, content="T4跟进一").first():
                db.session.add(CustomerFollowup(
                    customer_id=cls.own1.id, follow_date=date(2026, 12, 1),
                    way="电话", content="T4跟进一", owner_id=cls.owner.id,
                    owner_name="T4主负责人", status="active"))
            if not CustomerFollowup.query.filter_by(
                    customer_id=cls.own1.id, content="T4跟进二").first():
                db.session.add(CustomerFollowup(
                    customer_id=cls.own1.id, follow_date=date(2026, 12, 2),
                    way="拜访", content="T4跟进二", owner_id=cls.owner.id,
                    owner_name="T4主负责人", status="active"))
            if not CustomerFollowup.query.filter_by(
                    customer_id=cls.own1.id, content="T4已作废跟进").first():
                db.session.add(CustomerFollowup(
                    customer_id=cls.own1.id, follow_date=date(2026, 12, 3),
                    way="电话", content="T4已作废跟进", owner_id=cls.owner.id,
                    owner_name="T4主负责人", status="deleted"))
            db.session.commit()

            cls.ids = {key: getattr(cls, key).id for key in
                       ("owner", "owner2", "co_only", "co_grant", "lonely",
                        "mgr", "mgr_b", "gm", "super", "other")}
            cls.cids = {key: getattr(cls, key).id for key in
                        ("own1", "own2", "shared", "dept_b", "pub", "locked",
                         "deleted")}
            cls.dept_a_id = depts[DEPT_A].id
            cls.dept_b_id = depts[DEPT_B].id

    def setUp(self):
        # 每个用例都以默认白名单起步（个别用例会改设置）
        with self.app.app_context():
            set_setting(customer_excel.EXPORT_FIELDS_SETTING, "")
            db.session.commit()

    def _client(self, uid):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(uid)
            sess["_fresh"] = True
        return client

    def _sheet(self, resp):
        self.assertEqual(resp.status_code, 200, f"导出应 200，实际 {resp.status_code}")
        return load_workbook(io.BytesIO(resp.data)).active

    def _table(self, resp):
        ws = self._sheet(resp)
        headers = [cell.value for cell in ws[1]]
        rows = [row for row in ws.iter_rows(min_row=2, values_only=True)]
        return headers, rows


class A2PublicArchiveTest(ExportAuthzBase):
    """A2：公共池完整档案对总经理/超管开放，部门经理/员工仍脱敏。"""

    def test_01_gm_gets_full_archive_of_public_customer(self):
        client = self._client(self.ids["gm"])
        resp = client.get(f"/customers/{self.cids['pub']}")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        for needle in ("T4PUBSECRET", "T4池地址", "T4池内部备注"):
            self.assertIn(needle, body, f"总经理应能看到 {needle}")

    def test_02_super_admin_gets_full_archive_of_public_customer(self):
        client = self._client(self.ids["super"])
        resp = client.get(f"/customers/{self.cids['pub']}")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        for needle in ("T4PUBSECRET", "T4池地址", "T4池内部备注"):
            self.assertIn(needle, body, f"超管应能看到 {needle}")

    def test_03_manager_only_sees_name_and_region(self):
        client = self._client(self.ids["mgr"])
        resp = client.get(f"/customers/{self.cids['pub']}", follow_redirects=False)
        self.assertIn(resp.status_code, (302, 403), "部门经理不得打开公共池完整档案")
        body = client.get(f"/customers/{self.cids['pub']}",
                          follow_redirects=True).get_data(as_text=True)
        for needle in ("T4PUBSECRET", "T4池地址", "T4池内部备注"):
            self.assertNotIn(needle, body, f"部门经理不得看到 {needle}")
        # 池列表仍可用，且只有名称/地区
        pool = client.get("/crm/public")
        self.assertEqual(pool.status_code, 200)
        pool_body = pool.get_data(as_text=True)
        self.assertIn("T4公共池客户", pool_body)
        self.assertNotIn("T4PUBSECRET", pool_body)

    def test_04_staff_only_sees_name_and_region(self):
        client = self._client(self.ids["owner"])
        resp = client.get(f"/customers/{self.cids['pub']}", follow_redirects=False)
        self.assertIn(resp.status_code, (302, 403), "员工不得打开公共池完整档案")
        body = client.get(f"/customers/{self.cids['pub']}",
                          follow_redirects=True).get_data(as_text=True)
        for needle in ("T4PUBSECRET", "T4池地址", "T4池内部备注"):
            self.assertNotIn(needle, body, f"员工不得看到 {needle}")

    def test_05_role_matrix_on_archive_and_edit(self):
        """四类角色 ×（完整档案 / 编辑）的纯函数矩阵（与路由同一判定函数）。

        有意翻转：编辑列的超管原为 **False**，编码的是 2026-12-08 之前的旧口径
        「系统管理员不参与业务操作」（`can_edit_customer` 自己坚持该口径，而路由层
        `blueprints/customers.py::_scope_allowed` 走 D42 未收口前的「超管直通」，
        两者不一致的过渡态当时被记为已知问题）。按 2026-12-08 客户裁定
        「超管参与业务、拥有最高权限、不受部门限制」，`can_edit_customer` 对超管
        返回 True，纯函数与路由层口径现已完全一致，过渡态消失。
        """
        with self.app.app_context():
            pub = db.session.get(Customer, self.cids["pub"])
            archive = {SUPER: True, GM: True, MANAGER: False, STAFF: False}
            edit = {SUPER: True, GM: True, MANAGER: False, STAFF: False}
            for role in (SUPER, GM, MANAGER, STAFF):
                ctx = PermissionContext.build(user_id=self.ids["owner"],
                                              dept_id=self.dept_a_id, role=role)
                self.assertEqual(can_view_full_archive(pub, ctx), archive[role],
                                 f"{role} 完整档案")
                self.assertEqual(can_edit_customer(pub, ctx), edit[role],
                                 f"{role} 编辑（与档案闸门共用同一白名单）")
            self.assertFalse(can_view_full_archive(pub, None), "无上下文 fail-closed")

    def test_06_locked_customer_behavior_unchanged(self):
        """D88 保持现状：locked 不在脱敏白名单内，仍按 customer_visible 判定。"""
        with self.app.app_context():
            locked = db.session.get(Customer, self.cids["locked"])
            ctx_gm = PermissionContext.build(user_id=self.ids["gm"],
                                             dept_id=self.dept_a_id, role=GM)
            ctx_staff = PermissionContext.build(user_id=self.ids["owner"],
                                                dept_id=self.dept_a_id, role=STAFF)
            self.assertTrue(can_view_full_archive(locked, ctx_gm))
            self.assertTrue(can_view_full_archive(locked, ctx_staff))  # 非 public，不受本白名单约束
        gm_client = self._client(self.ids["gm"])
        self.assertEqual(gm_client.get(f"/customers/{self.cids['locked']}").status_code, 200)
        staff_client = self._client(self.ids["owner"])
        # 员工对 locked 客户连可见性都没有（customer_visible 的 locked 分支）
        self.assertEqual(
            staff_client.get(f"/customers/{self.cids['locked']}").status_code, 403)


class ExportAuthzTest(ExportAuthzBase):
    """D44：导出授权矩阵（表 3-2 / 表 3-3）。"""

    def _names(self, resp):
        _headers, rows = self._table(resp)
        return [row[0] for row in rows]

    def test_01_owner_exports_own_and_coowned_customers(self):
        """D98：主负责人可导本人主负责 + 有效协办；不含他部门/公共池/软删。"""
        client = self._client(self.ids["owner"])
        resp = client.get("/customers/export")
        names = self._names(resp)
        self.assertIn("T4自有客户一", names)
        self.assertIn("T4自有客户二", names)
        self.assertIn("T4协办客户", names, "D98：协办客户可见即可导")
        self.assertNotIn("T4乙部客户", names, "跨部门不得进导出")
        self.assertNotIn("T4公共池客户", names, "公共池不得进私有客户档案导出")
        self.assertNotIn("T4已删客户", names, "软删客户不得出现在导出里")
        self.assertNotIn("T4锁定客户", names)

    def test_02_pure_coowner_exports_coowned(self):
        """D98：纯协办人（本人无主负责客户）导出其协办客户 → 200。"""
        client = self._client(self.ids["co_only"])
        resp = client.get("/customers/export")
        names = self._names(resp)
        self.assertIn("T4协办客户", names)
        self.assertNotIn("T4自有客户一", names)
        self.assertNotIn("T4乙部客户", names)

    def test_03_staff_without_any_customer_export_forbidden(self):
        """无授权点、又无本人主负责客户 → 403。"""
        client = self._client(self.ids["lonely"])
        self.assertEqual(client.get("/customers/export").status_code, 403)

    def test_04_coowner_with_grant_can_export_coowned(self):
        """下发 customer.export 授权点后，协办人可导出其协办客户（表 3-2「默认」）。"""
        client = self._client(self.ids["co_grant"])
        resp = client.get("/customers/export")
        names = self._names(resp)
        self.assertIn("T4协办客户", names)
        self.assertNotIn("T4自有客户一", names, "授权点不放大到别人的主负责客户")
        self.assertNotIn("T4乙部客户", names)

    def test_05_manager_exports_dept_only(self):
        client = self._client(self.ids["mgr"])
        names = self._names(client.get("/customers/export"))
        self.assertIn("T4自有客户一", names)
        self.assertIn("T4协办客户", names)
        self.assertNotIn("T4乙部客户", names)
        self.assertNotIn("T4公共池客户", names)

    def test_06_manager_b_exports_other_dept(self):
        client = self._client(self.ids["mgr_b"])
        names = self._names(client.get("/customers/export"))
        self.assertIn("T4乙部客户", names)
        self.assertNotIn("T4自有客户一", names)

    def test_07_gm_and_super_export_all_private(self):
        for key in ("gm", "super"):
            names = self._names(self._client(self.ids[key]).get("/customers/export"))
            self.assertIn("T4自有客户一", names, key)
            self.assertIn("T4乙部客户", names, key)
            self.assertNotIn("T4公共池客户", names, key)
            self.assertNotIn("T4已删客户", names, key)

    def test_08_followup_export_matrix(self):
        """跟进导出跟随单客户可见性：主负责/协办/经理均可导（D98）。"""
        cid = self.cids["shared"]  # 协办客户：owner2 主负责，co_only/co_grant 协办
        for key in ("owner2", "co_only", "co_grant", "mgr"):
            self.assertEqual(
                self._client(self.ids[key]).get(
                    f"/customers/{cid}/followups/export").status_code, 200, key)

    def test_09_public_pool_followup_export_only_gm_super(self):
        """D98：公共池客户只有总经理/超管可导，员工/经理 403。"""
        for key in ("owner", "mgr"):
            resp = self._client(self.ids[key]).get(
                f"/customers/{self.cids['pub']}/followups/export")
            self.assertEqual(resp.status_code, 403, key)
        for key in ("gm", "super"):
            resp = self._client(self.ids[key]).get(
                f"/customers/{self.cids['pub']}/followups/export")
            self.assertEqual(resp.status_code, 200, key)

    def test_10_list_page_export_entry_visible_when_exportable(self):
        """D98：有可见私有客户即可见导出入口（纯协办人也显示）；无客户不显示。"""
        co_body = self._client(self.ids["co_only"]).get("/customers").get_data(as_text=True)
        self.assertIn("/customers/export", co_body)
        owner_body = self._client(self.ids["owner"]).get("/customers").get_data(as_text=True)
        self.assertIn("/customers/export", owner_body)
        lonely_body = self._client(self.ids["lonely"]).get("/customers").get_data(as_text=True)
        self.assertNotIn("/customers/export", lonely_body)

    def test_11_pure_functions_match_routes(self):
        with self.app.app_context():
            own1 = db.session.get(Customer, self.cids["own1"])
            shared = db.session.get(Customer, self.cids["shared"])
            pub = db.session.get(Customer, self.cids["pub"])
            ctx_co = PermissionContext.build(user_id=self.ids["co_only"],
                                             dept_id=self.dept_a_id, role=STAFF)
            ctx_grant = PermissionContext.build(user_id=self.ids["co_grant"],
                                                dept_id=self.dept_a_id, role=STAFF,
                                                grants={PermissionCode.CUSTOMER_EXPORT})
            ctx_gm = PermissionContext.build(user_id=self.ids["gm"],
                                             dept_id=self.dept_a_id, role=GM)
            self.assertTrue(can_export_customers(ctx_co), "D98：纯协办人也可导出")
            self.assertTrue(can_export_customers(ctx_grant))
            self.assertTrue(can_export_customers(ctx_gm))
            self.assertFalse(can_export_customer(own1, ctx_co))  # 不是本人主负责
            self.assertTrue(can_export_customer(shared, ctx_grant))
            self.assertTrue(can_export_customer(shared, ctx_co), "D98：协办客户可见即可导")
            self.assertTrue(can_export_customer(pub, ctx_gm), "D98：公共池 GM 可导")
            self.assertFalse(can_export_customer(pub, ctx_co), "D98：公共池员工不可导")
            ids = {row.id for row in customer_export_query(ctx_co).all()}
            self.assertEqual(ids, {self.cids["shared"]}, "纯协办人的导出范围=其协办客户")


class ExportLogAndWhitelistTest(ExportAuthzBase):
    """D18：ExportLog 三项 + 字段白名单（默认 12 列、排除税号与手机）。"""

    def test_01_export_log_records_three_fields(self):
        with self.app.app_context():
            before = ExportLog.query.filter_by(module="customer").count()
        client = self._client(self.ids["owner"])
        resp = client.get("/customers/export",
                          query_string={"q": "T4自有", "type": "企业"})
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            rows = (ExportLog.query.filter_by(module="customer")
                    .order_by(ExportLog.id.desc()).all())
            self.assertEqual(len(rows), before + 1)
            log = rows[0]
            self.assertEqual(log.user_id, self.ids["owner"])
            self.assertEqual(log.row_count, 1)          # 只有「T4自有客户一」是企业
            snapshot = json.loads(log.filter_snapshot)
            self.assertEqual(snapshot["q"], "T4自有")
            self.assertEqual(snapshot["type"], "企业")
            self.assertFalse(snapshot["include_public"])
            self.assertEqual(snapshot["export_scope"],
                             "员工-可见私有客户（主负责∪协办）")
            keys = customer_excel.export_field_keys()
            self.assertEqual(log.field_scope, ",".join(keys))
            self.assertNotIn("tax_no", log.field_scope)
            self.assertNotIn("contact_phone", log.field_scope)
            # 原有 op_logs 留痕保留
            self.assertTrue(OpLog.query.filter_by(
                action="导出", object_type="客户").count() >= 1)

    def test_02_followup_export_log(self):
        client = self._client(self.ids["owner"])
        resp = client.get(f"/customers/{self.cids['own1']}/followups/export")
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            log = (ExportLog.query.filter_by(module="customer_followup")
                   .order_by(ExportLog.id.desc()).first())
            self.assertIsNotNone(log)
            self.assertEqual(log.row_count, 2)          # 作废那条不计
            snapshot = json.loads(log.filter_snapshot)
            self.assertEqual(snapshot["customer_no"], "T4-001")
            self.assertIn("跟进日期", log.field_scope)

    def test_03_default_whitelist_is_12_columns_without_secrets(self):
        keys = customer_excel.export_field_keys()
        self.assertEqual(len(keys), 12, "Q-export：默认 12 列")
        self.assertEqual(keys, customer_excel.DEFAULT_EXPORT_FIELD_KEYS)
        self.assertNotIn("tax_no", keys)
        self.assertNotIn("contact_phone", keys)
        headers, _rows = self._table(self._client(self.ids["owner"]).get("/customers/export"))
        self.assertEqual(len(headers), 12)
        self.assertIn("客户名称", headers)
        self.assertIn("客户阶段", headers)
        self.assertIn("主联系人", headers)
        self.assertNotIn("统一社会信用代码", headers)
        self.assertNotIn("联系人手机", headers)

    def test_04_whitelist_is_configurable(self):
        with self.app.app_context():
            set_setting(customer_excel.EXPORT_FIELDS_SETTING,
                        "name,tax_no,contact_phone")
            db.session.commit()
            self.assertEqual(customer_excel.export_field_keys(),
                             ("name", "tax_no", "contact_phone"))
        headers, rows = self._table(self._client(self.ids["owner"]).get("/customers/export"))
        self.assertEqual(headers, ["客户名称", "统一社会信用代码", "联系人手机"])
        row = next(r for r in rows if r[0] == "T4自有客户一")
        self.assertEqual(row[1], "T4TAX0001")           # 税号（勾选后才导出）
        self.assertEqual(row[2], "13800000001")         # 主联系人手机，非主联系人被排除

    def test_05_invalid_whitelist_falls_back_to_default(self):
        """未知列名按目录过滤；只剩合法子集则用子集，全部非法/为空则回落默认。"""
        with self.app.app_context():
            set_setting(customer_excel.EXPORT_FIELDS_SETTING, "name,not_a_field,")
            db.session.commit()
            self.assertEqual(customer_excel.export_field_keys(), ("name",))
            set_setting(customer_excel.EXPORT_FIELDS_SETTING, "not_a_field,also_bad")
            db.session.commit()
            self.assertEqual(customer_excel.export_field_keys(),
                             customer_excel.DEFAULT_EXPORT_FIELD_KEYS)
            set_setting(customer_excel.EXPORT_FIELDS_SETTING, "")
            db.session.commit()
            self.assertEqual(customer_excel.export_field_keys(),
                             customer_excel.DEFAULT_EXPORT_FIELD_KEYS)

    def test_06_whitelist_does_not_touch_import_template(self):
        """导出白名单与导入模板刻意分离：改导出不应动导入口径。"""
        headers = [h for h, _k, _r, _w in customer_excel.CUSTOMER_COLUMNS]
        self.assertIn("统一社会信用代码", headers)
        self.assertEqual(len(headers), 11)

    def test_07_whitelist_editable_in_settings_page(self):
        """白名单是**配置项**：设置页可勾选，保存后导出列立刻跟着变（不是硬编码）。"""
        client = self._client(self.ids["super"])
        page = client.get("/settings/crm")
        self.assertEqual(page.status_code, 200)
        body = page.get_data(as_text=True)
        self.assertIn('name="crm_export_fields"', body)
        for key in ("name", "tax_no", "contact_phone", "contact_name"):
            self.assertIn(f'value="{key}"', body, key)

        resp = client.post("/settings/save", data={
            "section": "crm",
            "crm_export_fields": ["name", "tax_no"],
        }, follow_redirects=False)
        self.assertIn(resp.status_code, (302, 200))
        with self.app.app_context():
            self.assertEqual(customer_excel.export_field_keys(), ("name", "tax_no"))
        headers, _rows = self._table(self._client(self.ids["owner"]).get("/customers/export"))
        self.assertEqual(headers, ["客户名称", "统一社会信用代码"])

        # 一个都不勾 = 回落默认白名单（而不是导出零列）
        client.post("/settings/save", data={"section": "crm"},
                    follow_redirects=False)
        with self.app.app_context():
            self.assertEqual(customer_excel.export_field_keys(),
                             customer_excel.DEFAULT_EXPORT_FIELD_KEYS)


if __name__ == "__main__":
    unittest.main()
