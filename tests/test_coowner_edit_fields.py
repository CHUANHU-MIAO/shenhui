"""A3 协办人「业务字段白名单」编辑专项验收。

口径（2026-12-09 客户已确认）
-----------------------------
* 可编辑白名单（固定常量）：``industry`` 行业、``region`` 地区、``region_code``
  地区编码、``type`` 客户类型、``address`` 地址、``remark`` 备注；
* 只读：``name`` / ``std_name``、``tax_no`` / ``credit_code``、``customer_no``、
  ``owner_id`` / ``dept_id``、``stage``、``last_deal_date``、``pool_status`` /
  ``claim_status`` / ``release_reason``、``status``、``level``、``is_deleted``；
  自定义字段本包不动。
* 有效协办人可打开编辑页并保存**仅白名单字段**；提交里**只要**含任何非白名单
  字段的**变更** → **整次拒绝**（403 + 回显 + 明确提示），不静默丢弃、不部分保存。
* 主负责人 / 部门经理 / 总经理 / 超管现有编辑行为不变；非协办人（陌生人）仍 403。

覆盖（全部走 HTTP 路由，真实表单/会话，不 mock 权限函数）：
1. 协办人改行业/地区/类型/地址/备注 → 302 成功、落库、写 op_logs；
2. 协办人改名称/税号/负责人/阶段 → 403、零写库；
3. 协办人一次提交「白名单字段 + 名称」 → 整次拒绝，白名单字段也不落库；
4. 主负责人 / 部门经理编辑行为不变（各 1 条）；
5. 非协办人（陌生人）GET/POST 仍 403。

环境隔离按 D25 / ``tests/_env.py``：``setup_env`` 硬赋值 ``SHENHUI_DATA_DIR`` 并清掉
外部连接串，发生在 ``import app`` 之前。库名 ``runtime_d4_coowner``（跑完 DROP）。
"""
import os
import sys
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_d4_coowner")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from domain import customer_pool as pool_rules  # noqa: E402
from extensions import db  # noqa: E402
from models import (Customer, CustomerCoOwner, Dept, OpLog, Permission,  # noqa: E402
                    Role, User)
from services import customer_coowner_edit as coedit  # noqa: E402

NO = "D4-"
WHITELIST = coedit.COOWNER_EDITABLE_FIELDS


class CoownerEditBase(unittest.TestCase):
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

    # ---------------------------------------------------------------- 夹具
    @classmethod
    def _clean(cls):
        ids = [c.id for c in Customer.query.filter(
            Customer.customer_no.like(NO + "%")).all()]
        if ids:
            CustomerCoOwner.query.filter(
                CustomerCoOwner.customer_id.in_(ids)).delete(synchronize_session=False)
            Customer.query.filter(Customer.id.in_(ids)).delete(synchronize_session=False)
        db.session.commit()

    @classmethod
    def _seed(cls):
        cls._clean()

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
                row = Dept(name=name, dept_type="sales", sort=sort)
                db.session.add(row)
                db.session.commit()
            for action in ("view", "edit"):
                if not Permission.query.filter_by(
                        dept_id=row.id, module="customer", action=action).first():
                    db.session.add(Permission(
                        dept_id=row.id, module="customer", action=action, allowed=True))
            db.session.commit()
            return row

        cls.r_staff = ensure_role("员工")
        cls.r_mgr = ensure_role("部门经理")
        cls.r_gm = ensure_role("总经理")
        cls.d1 = ensure_dept("D4销售一部", 81)

        def user(username, name, role_id, dept):
            row = User.query.filter_by(username=username).first()
            if not row:
                row = User(username=username, real_name=name, dept_id=dept.id,
                           role_id=role_id, password_hash="x", status="启用",
                           must_change_password=False)
                db.session.add(row)
            row.dept_id = dept.id
            row.role_id = role_id
            row.status = "启用"
            row.must_change_password = False
            db.session.commit()
            return row

        cls.u_owner = user("d4_owner", "D4主负责人", cls.r_staff.id, cls.d1)
        cls.u_co = user("d4_coowner", "D4协办人", cls.r_staff.id, cls.d1)
        cls.u_stranger = user("d4_stranger", "D4陌生人", cls.r_staff.id, cls.d1)
        cls.u_mgr = user("d4_mgr", "D4一部经理", cls.r_mgr.id, cls.d1)

    def setUp(self):
        db.session.rollback()
        self._clean()

    def users(self):
        return {n: db.session.get(User, getattr(self, n).id)
                for n in ("u_owner", "u_co", "u_stranger", "u_mgr")}

    def customer(self, no, owner, *, with_coowner=None):
        row = Customer(
            customer_no=NO + no, name=f"D4测试客户{no}",
            owner_id=owner.id, owner_name=owner.real_name,
            dept_id=owner.dept_id, pool_status=pool_rules.PRIVATE,
            stage="线索", industry="原行业", region="原地区",
            region_code="110000", type="企业", address="原地址", remark="原备注",
            level="B", status="合作中",
        )
        db.session.add(row)
        db.session.flush()
        if with_coowner is not None:
            db.session.add(CustomerCoOwner(
                customer_id=row.id, user_id=with_coowner.id, status="active",
                added_at=datetime.now(), added_by=with_coowner.id))
        db.session.commit()
        return db.session.get(Customer, row.id)

    def _login(self, attr):
        from flask import g

        g.pop("_login_user", None)
        user = db.session.get(User, getattr(self, attr).id)
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(user.id)
            sess["_fresh"] = True
        return client

    def edit_form(self, customer, **overrides):
        """与真实编辑表单同构的提交体（form_data 口径）。"""
        payload = {
            "customer_no": customer.customer_no,
            "name": customer.name,
            "credit_code": customer.credit_code or "",
            "tax_no": customer.tax_no or "",
            "type": customer.type or "企业",
            "stage": customer.stage or "线索",
            "industry": customer.industry or "",
            "region": customer.region or "",
            "region_code": customer.region_code or "",
            "level": customer.level or "B",
            "status": customer.status or "合作中",
            "owner_id": str(customer.owner_id or ""),
            "dept_id": str(customer.dept_id or ""),
            "address": customer.address or "",
            "remark": customer.remark or "",
        }
        payload.update(overrides)
        return payload

    def fresh(self, cid):
        db.session.expire_all()
        return db.session.get(Customer, cid)


# ------------------------------------------------ 1. 白名单字段：成功 + 落库 + 日志

class TestCoownerWhitelistSuccess(CoownerEditBase):
    def test_coowner_edits_whitelist_fields_and_writes_log(self):
        u = self.users()
        c = self.customer("W001", u["u_owner"], with_coowner=u["u_co"])
        client = self._login("u_co")
        # 编辑页放行（不再 403），且只渲染白名单为可编辑
        page = client.get(f"/customers/{c.id}/edit")
        self.assertEqual(page.status_code, 200, "协办人应能打开编辑页")
        body = page.get_data(as_text=True)
        self.assertIn("协办人编辑", body)
        # 详情页出现「编辑业务字段」入口（前端配合显隐，服务端仍独立强制）
        detail = client.get(f"/customers/{c.id}").get_data(as_text=True)
        self.assertIn("编辑业务字段", detail)
        # 名称控件在协办人编辑态应为 disabled（只读）
        self.assertIn('name="name"', body)
        self.assertIn("disabled", body)

        before = OpLog.query.count()
        resp = client.post(f"/customers/{c.id}/edit", data=self.edit_form(
            c, industry="新行业", region="新地区", region_code="130400",
            type="个人", address="新地址", remark="新备注"))
        self.assertEqual(resp.status_code, 302, "协办人改白名单字段应成功")
        fresh = self.fresh(c.id)
        self.assertEqual(fresh.industry, "新行业")
        self.assertEqual(fresh.region, "新地区")
        self.assertEqual(fresh.region_code, "130400")
        self.assertEqual(fresh.type, "个人")
        self.assertEqual(fresh.address, "新地址")
        self.assertEqual(fresh.remark, "新备注")
        # 非白名单字段保持原值（未提交变更）
        self.assertEqual(fresh.name, c.name)
        self.assertEqual(fresh.owner_id, u["u_owner"].id)
        self.assertGreater(OpLog.query.count(), before, "关键写操作必须写 op_logs")

    def test_coowner_can_edit_country_and_region_with_validation(self):
        """2026-12-18：地区改为国别联动后，协办人可同时改国别与地区，但仍走跨国校验。"""
        u = self.users()
        c = self.customer("W002", u["u_owner"], with_coowner=u["u_co"])
        client = self._login("u_co")
        resp = client.post(f"/customers/{c.id}/edit", data=self.edit_form(
            c, country="美国", region="Los Angeles"))
        self.assertEqual(resp.status_code, 302)
        fresh = self.fresh(c.id)
        self.assertEqual(fresh.country, "美国")
        self.assertEqual(fresh.market, "国际")
        self.assertEqual(fresh.region, "加利福尼亚州 · Los Angeles")

        resp = client.post(f"/customers/{c.id}/edit", data=self.edit_form(
            c, country="美国", region="河北省"))
        self.assertEqual(resp.status_code, 200)
        self.assertIn("不属于所选国别", resp.get_data(as_text=True))
        again = self.fresh(c.id)
        self.assertEqual(again.country, "美国")
        self.assertEqual(again.region, "加利福尼亚州 · Los Angeles")


# ------------------------------------------------ 2. 非白名单字段：整次拒绝、零写库

class TestCoownerNonWhitelistRejected(CoownerEditBase):
    def test_coowner_changing_name_is_rejected(self):
        u = self.users()
        c = self.customer("R001", u["u_owner"], with_coowner=u["u_co"])
        resp = self._login("u_co").post(
            f"/customers/{c.id}/edit",
            data=self.edit_form(c, name="被协办改掉的名称"))
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.fresh(c.id).name, c.name, "越权字段不得落库")

    def test_coowner_changing_tax_no_is_rejected(self):
        u = self.users()
        c = self.customer("R002", u["u_owner"], with_coowner=u["u_co"])
        resp = self._login("u_co").post(
            f"/customers/{c.id}/edit",
            data=self.edit_form(c, tax_no="91310000MA1FL0000X"))
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.fresh(c.id).tax_no, c.tax_no)

    def test_coowner_changing_owner_is_rejected(self):
        u = self.users()
        c = self.customer("R003", u["u_owner"], with_coowner=u["u_co"])
        resp = self._login("u_co").post(
            f"/customers/{c.id}/edit",
            data=self.edit_form(c, owner_id=str(u["u_co"].id)))
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.fresh(c.id).owner_id, u["u_owner"].id)

    def test_coowner_changing_stage_is_rejected(self):
        u = self.users()
        c = self.customer("R004", u["u_owner"], with_coowner=u["u_co"])
        resp = self._login("u_co").post(
            f"/customers/{c.id}/edit",
            data=self.edit_form(c, stage="意向"))
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.fresh(c.id).stage, "线索")

    def test_coowner_changing_level_status_credit_code_is_rejected(self):
        u = self.users()
        c = self.customer("R005", u["u_owner"], with_coowner=u["u_co"])
        for field, value in (("level", "A"), ("status", "已终止"),
                             ("credit_code", "91310000MA1FL0000Y")):
            resp = self._login("u_co").post(
                f"/customers/{c.id}/edit",
                data=self.edit_form(c, **{field: value}))
            self.assertEqual(resp.status_code, 403, f"{field} 变更必须被拒")


# ------------------------------------------------ 3. 白名单 + 非白名单同提交：整次拒绝

class TestCoownerMixedSubmitRejected(CoownerEditBase):
    def test_whitelist_plus_name_rejects_whole_submission(self):
        u = self.users()
        c = self.customer("M001", u["u_owner"], with_coowner=u["u_co"])
        resp = self._login("u_co").post(
            f"/customers/{c.id}/edit",
            data=self.edit_form(c, name="改名", industry="本应落库的新行业"))
        self.assertEqual(resp.status_code, 403, "含非白名单变更 → 整次拒绝")
        fresh = self.fresh(c.id)
        self.assertEqual(fresh.name, c.name, "名称不得落库")
        self.assertEqual(fresh.industry, "原行业",
                         "白名单字段也不得部分落库（整次拒绝）")
        self.assertIn("协办人只能修改业务字段", resp.get_data(as_text=True))


# ------------------------------------------------ 4. 主负责人 / 经理：行为不变

class TestOwnerAndManagerUnchanged(CoownerEditBase):
    def test_owner_edit_still_works(self):
        u = self.users()
        c = self.customer("O001", u["u_owner"])
        resp = self._login("u_owner").post(
            f"/customers/{c.id}/edit",
            data=self.edit_form(c, address="主负责人改的地址"))
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.fresh(c.id).address, "主负责人改的地址")

    def test_manager_edit_still_works(self):
        u = self.users()
        c = self.customer("O002", u["u_owner"])
        resp = self._login("u_mgr").post(
            f"/customers/{c.id}/edit",
            data=self.edit_form(c, address="经理改的地址"))
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.fresh(c.id).address, "经理改的地址")


# ------------------------------------------------ 5. 非协办人：仍 403

class TestStrangerStillDenied(CoownerEditBase):
    def test_stranger_cannot_open_or_submit(self):
        u = self.users()
        c = self.customer("S001", u["u_owner"], with_coowner=u["u_co"])
        client = self._login("u_stranger")
        self.assertEqual(client.get(f"/customers/{c.id}/edit").status_code, 403)
        resp = client.post(f"/customers/{c.id}/edit",
                           data=self.edit_form(c, industry="陌生人的行业"))
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.fresh(c.id).industry, "原行业", "越权请求不得落库")


# ------------------------------------------------ 6. 服务层纯函数：白名单与过滤

class TestFilterHelper(CoownerEditBase):
    def test_whitelist_constant_is_expected(self):
        self.assertEqual(set(WHITELIST),
                         {"industry", "country", "region", "region_code", "type",
                          "address", "remark"})

    def test_filter_splits_allowed_and_rejected_ignoring_unchanged(self):
        u = self.users()
        c = self.customer("F001", u["u_owner"], with_coowner=u["u_co"])
        allowed, rejected = coedit.filter_coowner_update(c, {
            "name": c.name,            # 同值 → 忽略
            "industry": "新行业",      # 变更且白名单 → allowed
            "address": "新地址",       # 变更且白名单 → allowed
            "tax_no": "91310000MA1FL0000Z",  # 变更且非白名单 → rejected
        })
        self.assertEqual(allowed, {"industry": "新行业", "address": "新地址"})
        self.assertEqual(rejected, ["tax_no"])

    def test_custom_fields_are_rejected_not_silently_dropped(self):
        """协办人提交自定义字段（嵌套 __custom__）必须整次拒绝，不能静默丢弃。"""
        u = self.users()
        c = self.customer("F003", u["u_owner"], with_coowner=u["u_co"])
        allowed, rejected = coedit.filter_coowner_update(c, {
            "__custom__": {"cf_0001": "伪造值"},
            "industry": "新行业",
        })
        self.assertIn("自定义字段", rejected,
                      "自定义字段必须进入 rejected，由路由整次拒绝、零写库")

    def test_is_active_coowner(self):
        u = self.users()
        c = self.customer("F002", u["u_owner"], with_coowner=u["u_co"])
        self.assertTrue(coedit.is_active_coowner(c, u["u_co"].id))
        self.assertFalse(coedit.is_active_coowner(c, u["u_stranger"].id))


if __name__ == "__main__":
    unittest.main(verbosity=2)
