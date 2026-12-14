"""交付范围开关的专业测试（V1.3 §1.3 一期边界，D90）。

背景
----
V1.3 §1.3「建设边界」：一期纳入范围只有客户维护闭环那 11 项；未列入的能力
「不在本期建设，也不在客户档案上建立引用关系或冗余字段」。项目实现方式是
交付开关 ``SHENHUI_OFF_MODULES``（不删代码，数据保留，随时可逆）。

本文件钉住三件事：
1. 关掉 ``contract/expiry/supplier/file_library/assistant`` 后，这些模块的入口
   与直达 URL 真的不可用（404 / 403），侧栏与快捷入口不再渲染；
2. **客户维护闭环不受影响**：客户列表、详情、公共池、员工档案照常；
3. 客户/跟进附件的**下载**仍然可用 —— 这是 D90 的核心：通用附件端点过去挂在
   ``contracts`` 蓝图下，关掉合同会连带让客户附件 404；现已提到
   ``blueprints/attachments.py``（不随模块开关关闭）。同时客户详情不再渲染
   「关联合同」区块（§1.3 禁止在客户档案上建立范围外引用）。

用独立库 runtime_delivery_scope。
"""
import io
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_delivery_scope")
# 交付口径：只留客户维护（+员工档案/账号权限），其余关闭。与一键启动.bat、
# deploy/start.sh、deploy/shenhui.service 保持一致。
os.environ["SHENHUI_OFF_MODULES"] = "contract,expiry,supplier,file_library,assistant"
sys.path.insert(0, str(ROOT / "shenhui_app"))

from werkzeug.datastructures import FileStorage  # noqa: E402

from app import create_app, init_db  # noqa: E402
from config import disabled_modules  # noqa: E402
from extensions import db  # noqa: E402
from models import (Attachment, Customer, CustomerFollowup, Dept, Permission,  # noqa: E402
                    Role, User, set_setting)
from utils import attachments as att_utils  # noqa: E402

NO = "DS-"


class DeliveryScopeBase(unittest.TestCase):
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
        cls._clean()
        role = Role.query.filter_by(name=NO + "员工").first()
        if role is None:
            role = Role(name=NO + "员工")
            db.session.add(role)
            db.session.commit()
        cls.dept = Dept.query.filter_by(name=NO + "销售部").first()
        if cls.dept is None:
            cls.dept = Dept(name=NO + "销售部", dept_type="sales", sort=81)
            db.session.add(cls.dept)
            db.session.commit()
        for action in ("view", "edit"):
            if not Permission.query.filter_by(
                    dept_id=cls.dept.id, module="customer", action=action).first():
                db.session.add(Permission(dept_id=cls.dept.id, module="customer",
                                          action=action, allowed=True))
        db.session.commit()
        cls.user = User.query.filter_by(username="ds_staff").first()
        if cls.user is None:
            cls.user = User(username="ds_staff", real_name=NO + "员工",
                            dept_id=cls.dept.id, role_id=role.id,
                            password_hash="x", status="启用",
                            must_change_password=False)
            db.session.add(cls.user)
            db.session.commit()
        admin = User.query.filter_by(username="admin").first()
        if admin is not None:
            admin.must_change_password = False
            db.session.commit()
        cls.admin_id = admin.id if admin else cls.user.id

    @classmethod
    def _clean(cls):
        ids = [c.id for c in Customer.query.filter(
            Customer.customer_no.like(NO + "%")).all() if c.id]
        if ids:
            from models import CustomerCoOwner, CustomerTransfer
            CustomerTransfer.query.filter(
                CustomerTransfer.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerCoOwner.query.filter(
                CustomerCoOwner.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerFollowup.query.filter(
                CustomerFollowup.customer_id.in_(ids)).delete(synchronize_session=False)
            Attachment.query.filter(Attachment.biz_type == "customer",
                                    Attachment.biz_id.in_(ids)).delete(
                synchronize_session=False)
            Customer.query.filter(Customer.id.in_(ids)).delete(synchronize_session=False)
        db.session.commit()

    def setUp(self):
        db.session.rollback()
        self._clean()

    # ------------------------------------------------------------ 助手
    def customer(self, no="C001"):
        user = db.session.get(User, self.user.id)
        row = Customer(customer_no=NO + no, name=NO + "客户" + no,
                       std_name=NO + "客户" + no, owner_id=user.id,
                       owner_name=user.real_name, dept_id=self.dept.id,
                       pool_status="private", stage="线索",
                       address="交付范围测试地址")
        db.session.add(row)
        db.session.commit()
        return db.session.get(Customer, row.id)

    def attachment(self, customer):
        storage = FileStorage(
            stream=io.BytesIO(b"delivery-scope-attachment"),
            filename="交付范围附件.txt",
            content_type="text/plain",
        )
        row = att_utils.save_attachment(storage, "customer", customer.id,
                                        self.user.id, self.dept.name)
        db.session.commit()
        return db.session.get(Attachment, row.id)

    def client(self, uid=None):
        from flask import g

        # 夹具长驻同一个 app context；Flask-Login 会把 current_user 缓存在 g 上，
        # 换账号前必须清掉，否则会沿用上一个请求的用户（D11 同类坑）。
        g.pop("_login_user", None)
        c = self.app.test_client()
        with c.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(uid or self.user.id)
            sess["_fresh"] = True
        return c


class TestDisabledModulesTakeEffect(DeliveryScopeBase):
    """验证项 1：关掉的模块入口与直达 URL 都不可用。"""

    def test_01_disabled_parsing(self):
        self.assertEqual(disabled_modules(),
                         {"contract", "expiry", "supplier", "file_library", "assistant"})
        self.assertNotIn("customer", disabled_modules())
        self.assertNotIn("employee", disabled_modules())
        self.assertNotIn("dept", disabled_modules())

    def test_02_disabled_module_urls_are_404(self):
        c = self.client(self.admin_id)
        for path in ("/contracts", "/expiry", "/suppliers", "/files", "/assistant"):
            resp = c.get(path, follow_redirects=False)
            self.assertEqual(resp.status_code, 404, f"{path} 应 404，实际 {resp.status_code}")

    def test_03_receivables_closed_with_contract(self):
        """应收/发票/回款没有独立开关：权限挂在 contract 上，关闭后连直达 URL 也 404。

        用户 2026-12-06 确认：应收随合同一起关，不单独拆 `receivable` 模块 key。
        这里同时证明 404 是**因为模块关闭**（临时打开开关后同路径不再 404）。
        """
        c = self.client(self.admin_id)
        self.assertEqual(c.get("/receivables", follow_redirects=False).status_code, 404)

        saved = os.environ.pop("SHENHUI_OFF_MODULES", None)
        try:
            code = c.get("/receivables", follow_redirects=False).status_code
            self.assertNotEqual(code, 404, "开关打开后应收不应再是 404")
        finally:
            if saved is not None:
                os.environ["SHENHUI_OFF_MODULES"] = saved

    def test_04_nav_has_no_dead_entry(self):
        # 合同与时效都关闭时，根路径 / 不再渲染「经营概览」而是 302 到工作台
        # （2026-12-14：经营概览在没有合同/时效的交付里只剩空卡片，且会把客户待办
        # 漏给无客户权限的部门），这里跟随跳转后校验导航。
        body = self.client(self.admin_id).get("/", follow_redirects=True).get_data(as_text=True)
        for label in ("合同管理", "时效文件", "供应商维护", "统一文件库", "AI 助手"):
            self.assertNotIn(label, body, f"侧栏仍出现已关闭模块：{label}")
        self.assertIn("客户维护", body)


class TestCrmLoopUnaffected(DeliveryScopeBase):
    """验证项 2：客户维护闭环照常，且客户档案不引用范围外数据。"""

    def test_05_customer_pages_still_work(self):
        customer = self.customer()
        c = self.client()
        for path in (f"/customers", f"/customers/{customer.id}", "/crm/public", "/employees"):
            resp = c.get(path, follow_redirects=False)
            self.assertEqual(resp.status_code, 200, f"{path} 应 200，实际 {resp.status_code}")

    def test_06_customer_detail_has_no_contract_block(self):
        """§1.3：不在客户档案上建立范围外引用 —— 关掉合同后整块不渲染。"""
        customer = self.customer("C002")
        body = self.client().get(f"/customers/{customer.id}").get_data(as_text=True)
        self.assertNotIn("关联合同", body)
        self.assertNotIn("/contracts/", body)


class TestAttachmentsSurviveModuleOff(DeliveryScopeBase):
    """验证项 3（D90）：通用附件端点在模块关闭后仍可用。"""

    def test_07_customer_attachment_download_still_works(self):
        customer = self.customer("C003")
        row = self.attachment(customer)
        resp = self.client().get(f"/attachment/{row.id}/download")
        self.assertEqual(resp.status_code, 200, "客户附件下载不得随 contract 关闭")
        self.assertEqual(resp.data, b"delivery-scope-attachment")

    def test_08_customer_detail_renders_attachment_link(self):
        customer = self.customer("C004")
        row = self.attachment(customer)
        body = self.client().get(f"/customers/{customer.id}").get_data(as_text=True)
        self.assertIn(f"/attachment/{row.id}/download", body,
                      "客户详情必须仍能下载自己的附件")

    def test_09_attachment_guard_still_enforces_scope(self):
        """通用端点不等于放开权限：别人（无客户模块权限）下载仍 403。"""
        customer = self.customer("C005")
        row = self.attachment(customer)
        other_role = Role.query.filter_by(name=NO + "无权限").first()
        if other_role is None:
            other_role = Role(name=NO + "无权限")
            db.session.add(other_role)
            db.session.commit()
        other_dept = Dept.query.filter_by(name=NO + "无权限部").first()
        if other_dept is None:
            other_dept = Dept(name=NO + "无权限部", sort=82)
            db.session.add(other_dept)
            db.session.commit()
        other = User.query.filter_by(username="ds_other").first()
        if other is None:
            other = User(username="ds_other", real_name=NO + "他人",
                         dept_id=other_dept.id, role_id=other_role.id,
                         password_hash="x", status="启用",
                         must_change_password=False)
            db.session.add(other)
            db.session.commit()
        resp = self.client(other.id).get(f"/attachment/{row.id}/download",
                                        follow_redirects=False)
        self.assertEqual(resp.status_code, 403, "无权限用户不得下载他人客户附件")


class TestDashboardCustomerScope(DeliveryScopeBase):
    """经营概览「待办卷宗」的客户跟进必须走统一客户范围（2026-12-14 修复）。

    改造前 `dashboard_service.build_dashboard()` 直接查 CustomerFollowup，没有
    归属过滤：财务/技术等非销售部门的账号只要打开 `/` 就能看到全部客户名与跟进
    内容（AGENTS §2.4 越权）。合同/时效关闭时 `/` 已改为跳工作台，但合同加购回来
    后这条读路径仍在，所以范围过滤必须钉在服务层。
    """

    def _followup_due_today(self, customer):
        from datetime import date

        row = CustomerFollowup(customer_id=customer.id, follow_date=date.today(),
                               way="电话", content="到期跟进（范围测试）",
                               next_date=date.today(), status="active",
                               owner_id=self.user.id, owner_name=self.user.real_name)
        db.session.add(row)
        db.session.commit()
        return row

    def _finance_user(self):
        role = Role.query.filter_by(name=NO + "员工").first()
        dept = Dept.query.filter_by(name=NO + "财务部").first()
        if dept is None:
            dept = Dept(name=NO + "财务部", dept_type="finance", sort=83)
            db.session.add(dept)
            db.session.commit()
        user = User.query.filter_by(username="ds_fin").first()
        if user is None:
            user = User(username="ds_fin", real_name=NO + "财务",
                        dept_id=dept.id, role_id=role.id,
                        password_hash="x", status="启用",
                        must_change_password=False)
            db.session.add(user)
            db.session.commit()
        return db.session.get(User, user.id)

    def test_01_customer_todos_follow_data_scope(self):
        from flask_login import login_user

        from services import dashboard_service as svc

        # 白名单只放销售部：财务部不在条线内，客户可见集合应为空
        set_setting("crm_sales_depts", str(self.dept.id))
        db.session.commit()
        customer = self.customer("C900")
        self._followup_due_today(customer)

        with self.app.test_request_context("/"):
            login_user(db.session.get(User, self.user.id))
            sales_todos = [t for t in svc.build_dashboard()["todos"]
                           if t["type"] == "客户跟进"]
        self.assertTrue(sales_todos, "销售部本人负责的客户应出现在待办")

        with self.app.test_request_context("/"):
            login_user(self._finance_user())
            fin_todos = [t for t in svc.build_dashboard()["todos"]
                         if t["type"] == "客户跟进"]
        self.assertEqual(fin_todos, [], "非销售部门不得在经营概览看到客户待办")

    def test_02_root_redirects_to_workbench_when_contracts_off(self):
        resp = self.client(self.admin_id).get("/", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp.headers["Location"].endswith("/workbench"),
                        resp.headers.get("Location"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
