"""D41 修复验收：客户写路径的范围级授权 + 归属只能走移交。

复现的漏洞（Lead 探针）
-----------------------
``/customers/<id>/edit`` 过去只校验「部门模块矩阵 + 可见性」，从不做范围级编辑
授权 —— ``utils/customer_scope.py`` 的 ``can_edit_customer`` / ``can_write_followup``
全仓零调用。结果是协办人可改客户主数据，并可借通用编辑把 ``owner_id`` 改成自己，
绕过 R3-1/R3-2/R3-3 的整条移交流程且不留归属流水。

本文件覆盖（全部走 HTTP 路由，真实表单/会话，不 mock 权限函数）：

1. 协办人编辑主数据 → 403，库内 address 不变（不得先落库再报错）；
2. 协办人 ``+confirm=1`` 改 ``owner_id`` 为自己 → 403，``owner_id`` 不变；
3. 协办人仍可写进展（R5-2：主负责人与协办人均可填写进展）且落库填写人是本人；
4. 主负责人编辑一般字段 → 302 且落库；
5. 本部门经理 / 总经理编辑成功；跨部门经理编辑他部门客户 → 403；
6. 归属改不动（对所有人）：主负责人经通用编辑改 ``owner_id`` / 显式清空 → 拒绝并
   提示「归属变更请走移交」、``customer_transfers`` 不增；改用
   ``customer_transfer_service.transfer`` 走正规移交 → 成功且归属流水 +1；
7. 编辑表单不再下发可提交的归属控件（前端配合；服务端仍独立强制）。

环境隔离按 D25 / ``tests/_env.py``：``setup_env`` 硬赋值 ``SHENHUI_DATA_DIR`` 并清掉
外部连接串，发生在 ``import app`` 之前。库名 ``runtime_d41_authz``（跑完 DROP）。
"""
import os
import sys
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_d41_authz")
os.environ["SHENHUI_CRM_ENABLED"] = "1"
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from domain import customer_pool as pool_rules  # noqa: E402
from extensions import db  # noqa: E402
from models import (Customer, CustomerCoOwner, CustomerFollowup,  # noqa: E402
                    CustomerTransfer, Dept, Permission, Role, User)
from services import customer_service as svc  # noqa: E402
from services import customer_transfer_service as flow  # noqa: E402

NO = "D41-"
OWNERSHIP_HINT = "归属变更请走移交"


class EditAuthzBase(unittest.TestCase):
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
            CustomerTransfer.query.filter(
                CustomerTransfer.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerCoOwner.query.filter(
                CustomerCoOwner.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerFollowup.query.filter(
                CustomerFollowup.customer_id.in_(ids)).delete(synchronize_session=False)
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
            # 模块矩阵给足 customer:view + edit，把干扰项排除掉：
            # 403 只可能来自范围级授权（这正是 D41 的复现前提）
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
        cls.d1 = ensure_dept("D41销售一部", 91)
        cls.d2 = ensure_dept("D41销售二部", 92)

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

        cls.u_owner = user("d41_owner", "D41主负责人", cls.r_staff.id, cls.d1)
        cls.u_co = user("d41_coowner", "D41协办人", cls.r_staff.id, cls.d1)
        cls.u_mgr1 = user("d41_mgr1", "D41一部经理", cls.r_mgr.id, cls.d1)
        cls.u_mgr2 = user("d41_mgr2", "D41二部经理", cls.r_mgr.id, cls.d2)
        cls.u_gm = user("d41_gm", "D41总经理", cls.r_gm.id, cls.d2)
        cls.u_target = user("d41_target", "D41接收人", cls.r_staff.id, cls.d1)

        # 超管用于验证 W-1（本模块沿用 module_permission 的超管直通语义）
        admin = User.query.filter_by(username="admin").first()
        admin.must_change_password = False
        db.session.commit()
        cls.admin_id = admin.id

    def setUp(self):
        db.session.rollback()
        self._clean()

    def users(self):
        names = ("u_owner", "u_co", "u_mgr1", "u_mgr2", "u_gm", "u_target")
        return {n: db.session.get(User, getattr(self, n).id) for n in names}

    def customer(self, no, owner, *, with_coowner=None):
        """按编号幂等建档：owner 为 User；with_coowner 传 User 时建立有效协办关系。"""
        row = Customer(
            customer_no=NO + no, name=f"D41测试客户{no}",
            owner_id=owner.id, owner_name=owner.real_name,
            dept_id=owner.dept_id, pool_status=pool_rules.PRIVATE,
            stage="线索", address="原地址",
            # A3：补齐表单其余控件的基线值，使 edit_form() 的同值提交不被判为
            # 「非白名单字段变更」（协办人字段级白名单启用后，None→值的伪变更会误伤）。
            type="企业", level="B", status="合作中",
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
        """登录态注入（本类长驻 app context，先清 Flask-Login 在 g 上的缓存）。"""
        from flask import g

        g.pop("_login_user", None)
        user = db.session.get(User, getattr(self, attr).id if isinstance(attr, str)
                              else attr)
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(user.id)
            sess["_fresh"] = True
        return client

    def edit_form(self, customer, **overrides):
        """与真实编辑表单同构的提交体（form_data 口径：owner/dept 默认回填当前值）。"""
        payload = {
            "customer_no": customer.customer_no,
            "name": customer.name,
            "credit_code": customer.credit_code or "",
            "tax_no": customer.tax_no or "",
            "type": customer.type or "企业",
            "stage": customer.stage or "线索",
            "industry": "", "region": "", "region_code": "",
            "level": customer.level or "B",
            "status": customer.status or "合作中",
            "owner_id": str(customer.owner_id or ""),
            "dept_id": str(customer.dept_id or ""),
            "address": customer.address or "",
            "remark": "",
        }
        payload.update(overrides)
        return payload

    def fresh(self, cid):
        db.session.expire_all()
        return db.session.get(Customer, cid)

    def transfers(self, cid):
        return CustomerTransfer.query.filter_by(customer_id=cid).count()

    # ------------------------------------------------- 1. 协办人编辑主数据（A3 翻转）

    def test_01_coowner_edits_whitelist_only_and_nonwhitelist_is_403(self):
        """【A3 翻转】原断言编码的是 D41/D43 的「严格解」：协办人一律 403。

        2026-12-09 客户裁定按 V1.3 表 3-2「协办人可编辑**业务字段**」收口为
        **字段级白名单**（services/customer_coowner_edit.py）：有效协办人可打开
        编辑页、可改白名单字段（行业/地区/地区编码/类型/地址/备注），但**非白名单**
        字段一旦变更，整次拒绝且零写库。故此处 GET 改为 200、白名单字段成功落库，
        另断言非白名单字段（名称）仍 403 且不落库。
        """
        u = self.users()
        c = self.customer("E001", u["u_owner"], with_coowner=u["u_co"])
        client = self._login("u_co")
        # 有效协办人可进入编辑页（A3：不再 403）
        self.assertEqual(client.get(f"/customers/{c.id}/edit").status_code, 200,
                         "A3：有效协办人可打开编辑页")
        # 白名单字段（地址）可保存并落库
        resp = client.post(f"/customers/{c.id}/edit",
                           data=self.edit_form(c, address="协办人改的地址"))
        self.assertEqual(resp.status_code, 302, "A3：协办人可改白名单字段（地址）")
        self.assertEqual(self.fresh(c.id).address, "协办人改的地址")
        # 非白名单字段（名称）→ 403，且不得先落库再报错
        resp = client.post(f"/customers/{c.id}/edit",
                           data=self.edit_form(c, name="协办人改的名称"))
        self.assertEqual(resp.status_code, 403, "A3：协办人改非白名单字段必须 403")
        self.assertEqual(self.fresh(c.id).name, c.name,
                         "越权请求不得先落库再报错")

    # ------------------------------------------------- 2. 协办人不能改归属

    def test_02_coowner_cannot_take_ownership_even_with_confirm(self):
        u = self.users()
        c = self.customer("E002", u["u_owner"], with_coowner=u["u_co"])
        client = self._login("u_co")
        resp = client.post(f"/customers/{c.id}/edit",
                           data=self.edit_form(c, owner_id=str(u["u_co"].id),
                                               confirm="1"))
        self.assertEqual(resp.status_code, 403,
                         "协办人把 owner_id 改成自己必须 403（授权先于一切写入）")
        self.assertEqual(self.fresh(c.id).owner_id, u["u_owner"].id)
        self.assertEqual(self.transfers(c.id), 0, "被拒请求不得产生归属流水")

    # ------------------------------------------------- 3. 协办人仍可写进展（R5-2）

    def test_03_coowner_can_still_write_followup(self):
        u = self.users()
        c = self.customer("E003", u["u_owner"], with_coowner=u["u_co"])
        client = self._login("u_co")
        # R5-1（W5a 校订）：三项必填（方式/内容 ≥10 字/下次跟进时间）由服务端强制；
        # 原夹具缺 next_at 且内容只有 8 字，编码的是 D49 旧宽松行为。补齐后断言
        # 语义不变（协办人可写进展、记录填写人、写进展不改归属）。
        resp = client.post(f"/customers/{c.id}/followups", data={
            "follow_date": date.today().isoformat(), "way": "电话",
            "content": "协办人填写的进展记录",
            "next_at": (date.today() + timedelta(days=7)).isoformat(),
            "owner_id": str(u["u_co"].id)})
        self.assertEqual(resp.status_code, 302, "R5-2：协办人可填写进展")
        row = CustomerFollowup.query.filter_by(
            customer_id=c.id, status="active").one()
        self.assertEqual(row.owner_id, u["u_co"].id, "进展必须记录填写人")
        self.assertEqual(row.owner_name, u["u_co"].real_name)
        self.assertEqual(row.user_id, u["u_co"].id,
                         "R5-2：user_id 必须是实际提交人")
        self.assertEqual(row.content, "协办人填写的进展记录")
        self.assertEqual(self.fresh(c.id).owner_id, u["u_owner"].id,
                         "写进展不得改变归属")

    # ------------------------------------------------- 4. 主负责人不受影响

    def test_04_owner_general_edit_still_works(self):
        u = self.users()
        c = self.customer("E004", u["u_owner"])
        client = self._login("u_owner")
        resp = client.post(f"/customers/{c.id}/edit",
                           data=self.edit_form(c, address="主负责人改的地址"))
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.fresh(c.id).address, "主负责人改的地址")

    # ------------------------------------------- 5. 经理 / 总经理 / 跨部门经理

    def test_05_manager_and_gm_allowed_cross_dept_manager_403(self):
        u = self.users()
        # 本部门经理（D1）编辑 D1 客户
        c1 = self.customer("E005", u["u_owner"])
        resp = self._login("u_mgr1").post(
            f"/customers/{c1.id}/edit",
            data=self.edit_form(c1, address="一部经理改的地址"))
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.fresh(c1.id).address, "一部经理改的地址")

        # 总经理编辑
        resp = self._login("u_gm").post(
            f"/customers/{c1.id}/edit",
            data=self.edit_form(c1, address="总经理改的地址"))
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.fresh(c1.id).address, "总经理改的地址")

        # 跨部门经理（D2）编辑 D1 客户 → 403
        c2 = self.customer("E006", u["u_owner"])
        resp = self._login("u_mgr2").post(
            f"/customers/{c2.id}/edit",
            data=self.edit_form(c2, address="二部经理改的地址"))
        self.assertEqual(resp.status_code, 403, "跨部门经理编辑他部门客户必须 403")
        self.assertEqual(self.fresh(c2.id).address, "原地址")

    # ------------------------------------------- 6. 归属只能走移交（对所有人）

    def test_06_ownership_only_changes_through_transfer(self):
        u = self.users()
        c = self.customer("E007", u["u_owner"])
        client = self._login("u_owner")

        # 6a. 主负责人自己经通用编辑把归属改给别人 → 拒绝 + 明确提示
        resp = client.post(f"/customers/{c.id}/edit",
                           data=self.edit_form(c, owner_id=str(u["u_target"].id),
                                               confirm="1"))
        self.assertEqual(resp.status_code, 200, "归属变更不落库，回显表单")
        self.assertIn(OWNERSHIP_HINT, resp.get_data(as_text=True),
                      "必须提示「归属变更请走移交」")
        self.assertEqual(self.fresh(c.id).owner_id, u["u_owner"].id)
        self.assertEqual(self.transfers(c.id), 0)

        # 6b. 归属留空（表单里选"—"）→ 按 D26「字段缺失 ≠ 显式置空」保留原归属，
        #     绝不会把客户变成"私有但无主负责人"。
        resp = client.post(f"/customers/{c.id}/edit",
                           data=self.edit_form(c, owner_id="", confirm="1"))
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.fresh(c.id).owner_id, u["u_owner"].id,
                         "表单空选择不得清空归属")

        # 6b'. 非表单调用方显式传空串（真要清空归属）→ 直接拒绝并提示走移交
        with self.assertRaises(svc.ValidationError) as raised:
            svc.update_customer(self.fresh(c.id),
                                {"name": c.name, "owner_id": "", "confirm": "1"},
                                u["u_owner"])
        self.assertIn(OWNERSHIP_HINT, str(raised.exception))
        self.assertEqual(self.fresh(c.id).owner_id, u["u_owner"].id)

        # 6c. 归属部门同样改不动
        resp = client.post(f"/customers/{c.id}/edit",
                           data=self.edit_form(c, dept_id=str(self.d2.id), confirm="1"))
        self.assertEqual(resp.status_code, 200)
        self.assertIn(OWNERSHIP_HINT, resp.get_data(as_text=True))
        self.assertEqual(self.fresh(c.id).dept_id, self.d1.id)

        # 6d. 正路畅通：正规移交成功并写归属变更流水（R3-3）
        before = self.transfers(c.id)
        flow.transfer(self.fresh(c.id), u["u_target"], actor=u["u_owner"],
                      reason="DEPT_ADJUST", note="D41 验证：归属只能走移交")
        after = self.fresh(c.id)
        self.assertEqual(after.owner_id, u["u_target"].id)
        self.assertEqual(self.transfers(c.id), before + 1,
                         "正规移交必须新增 1 行归属变更流水")
        row = CustomerTransfer.query.filter_by(customer_id=c.id).order_by(
            CustomerTransfer.id.desc()).first()
        self.assertEqual(row.from_user_id, u["u_owner"].id)
        self.assertEqual(row.to_user_id, u["u_target"].id)
        self.assertEqual(row.action, flow.ACTION_TRANSFER)

    # ------------------------------------------------- 7. 表单不再下发归属控件

    def test_07_edit_form_has_no_submittable_ownership_controls(self):
        u = self.users()
        c = self.customer("E008", u["u_owner"])
        body = self._login("u_owner").get(
            f"/customers/{c.id}/edit").get_data(as_text=True)
        self.assertNotIn('name="owner_id"', body,
                         "编辑表单不得再下发可提交的责任人控件")
        self.assertNotIn('name="dept_id"', body,
                         "编辑表单不得再下发可提交的归属部门控件")
        self.assertIn(u["u_owner"].real_name, body, "归属仍应只读展示")
        self.assertIn("移交", body)

    # ------------------------------------------------- 8. 超管现状（W-1，供决策）

    def test_08_super_admin_still_edits_but_cannot_move_ownership(self):
        """W-1：本模块沿用 module_permission 的「超管直通」语义（回归基线依赖），
        但归属改写对超管同样被 R1-8 拦下。"""
        u = self.users()
        c = self.customer("E009", u["u_owner"])
        client = self._login(self.admin_id)
        resp = client.post(f"/customers/{c.id}/edit",
                           data=self.edit_form(c, address="超管改的地址"))
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.fresh(c.id).address, "超管改的地址")

        resp = client.post(f"/customers/{c.id}/edit",
                           data=self.edit_form(c, owner_id=str(u["u_target"].id),
                                               confirm="1"))
        self.assertEqual(resp.status_code, 200)
        self.assertIn(OWNERSHIP_HINT, resp.get_data(as_text=True))
        self.assertEqual(self.fresh(c.id).owner_id, u["u_owner"].id)

    # ------------------------------------- 9. 移交的目标部门授权（D82）
    #
    # 路由原先只在解析 target **之前**调 can_transfer(customer, ctx)，因此
    # can_transfer 里「目标部门」那条校验（customer_scope.py）形同虚设；候选人
    # 过滤又只对部门经理生效。持 customer.transfer 授权的员工于是可以把客户交给
    # 其它部门的人 —— D66 之后还会连归属部门一起搬过去（越权 + 跨部门）。

    def test_09_grant_holder_cannot_transfer_to_other_dept(self):
        from domain.context import PermissionCode
        from models import PermissionGrant

        u = self.users()
        owner, gm = u["u_owner"], u["u_gm"]     # gm 属于 d2，作为跨部门接收人
        grant = PermissionGrant.query.filter_by(
            subject_type="user", subject_id=owner.id,
            permission_code=PermissionCode.CUSTOMER_TRANSFER).first()
        if grant is None:
            grant = PermissionGrant(
                subject_type="user", subject_id=owner.id,
                permission_code=PermissionCode.CUSTOMER_TRANSFER, enabled=True)
            db.session.add(grant)
            db.session.commit()
        try:
            c = self.customer("E010", owner)
            client = self._login("u_owner")
            resp = client.post(f"/crm/customers/{c.id}/transfer", data={
                "to_user_id": str(gm.id), "confirm": "1",
                "reason": "OTHER", "note": "D82 跨部门越权",
            }, follow_redirects=False)
            self.assertEqual(resp.status_code, 403,
                             "跨部门移交必须被目标部门校验拦下")
            fresh = self.fresh(c.id)
            self.assertEqual(fresh.owner_id, owner.id, "越权移交不得落库")
            self.assertEqual(fresh.dept_id, self.d1.id,
                             "越权移交不得改写归属部门")
            self.assertEqual(self.transfers(c.id), 0, "被拒请求不得产生流水")

            # 同部门目标仍然放行（收口不能把正常路径一起挡掉）
            resp = client.post(f"/crm/customers/{c.id}/transfer", data={
                "to_user_id": str(u["u_target"].id), "confirm": "1",
                "reason": "OTHER", "note": "D82 同部门正常移交",
            }, follow_redirects=False)
            self.assertIn(resp.status_code, (302, 200))
            fresh = self.fresh(c.id)
            self.assertEqual(fresh.owner_id, u["u_target"].id,
                             "同部门移交必须仍然可用")
            self.assertEqual(fresh.dept_id, self.d1.id)
        finally:
            if grant.id is not None:
                db.session.delete(db.session.get(PermissionGrant, grant.id))
                db.session.commit()



if __name__ == "__main__":
    unittest.main()

