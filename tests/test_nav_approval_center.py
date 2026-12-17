"""客户维护二级导航与审批中心三段式专项测试。"""
import re
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_d10_nav_approval")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from config import (DEPT_MANAGER, GENERAL_MANAGER, STAFF, SUPER_ADMIN)  # noqa: E402
from extensions import db  # noqa: E402
from models import (Customer, CustomerClaim, CustomerReleaseRequest,
                    CustomerTransferRequest, Dept, Permission, Role,
                    User)  # noqa: E402

NO_PREFIX = "NAV-"


class NavigationAndApprovalCenterTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        with cls.app.app_context():
            init_db()
            cls._seed_people()

    @classmethod
    def _seed_people(cls):
        def role(name):
            row = Role.query.filter_by(name=name).first()
            if row is None:
                row = Role(name=name)
                db.session.add(row)
                db.session.flush()
            return row

        def dept(name):
            row = Dept.query.filter_by(name=name).first()
            if row is None:
                row = Dept(name=name, sort=121)
                db.session.add(row)
                db.session.flush()
            return row

        cls.staff_role = role(STAFF)
        cls.manager_role = role(DEPT_MANAGER)
        cls.gm_role = role(GENERAL_MANAGER)
        cls.super_role = role(SUPER_ADMIN)
        cls.dept_a = dept("NAV销售一部")
        cls.dept_b = dept("NAV销售二部")

        for department in (cls.dept_a, cls.dept_b):
            for action in ("view", "edit"):
                row = Permission.query.filter_by(
                    dept_id=department.id,
                    module="customer",
                    action=action,
                ).first()
                if row is None:
                    db.session.add(Permission(
                        dept_id=department.id,
                        module="customer",
                        action=action,
                        allowed=True,
                    ))
                else:
                    row.allowed = True

        def user(username, real_name, department, role_row):
            row = User.query.filter_by(username=username).first()
            if row is None:
                row = User(username=username, password_hash="x")
                db.session.add(row)
            row.real_name = real_name
            row.dept_id = department.id
            row.role_id = role_row.id
            row.status = "启用"
            row.must_change_password = False
            db.session.flush()
            return row

        cls.staff_a = user(
            "nav_staff_a", "导航员工甲", cls.dept_a, cls.staff_role)
        cls.staff_b = user(
            "nav_staff_b", "导航员工乙", cls.dept_a, cls.staff_role)
        cls.outside = user(
            "nav_outside", "导航外部门员工", cls.dept_b, cls.staff_role)
        cls.manager = user(
            "nav_manager", "导航部门经理", cls.dept_a, cls.manager_role)
        cls.gm = user(
            "nav_gm", "导航总经理", cls.dept_a, cls.gm_role)
        cls.super_user = user(
            "nav_super", "导航超管", cls.dept_a, cls.super_role)
        db.session.commit()
        cls.ids = {
            "staff_a": cls.staff_a.id,
            "staff_b": cls.staff_b.id,
            "outside": cls.outside.id,
            "manager": cls.manager.id,
            "gm": cls.gm.id,
            "super": cls.super_user.id,
        }

    @classmethod
    def _clean_rows(cls):
        CustomerClaim.query.delete()
        CustomerReleaseRequest.query.delete()
        CustomerTransferRequest.query.delete()
        Customer.query.filter(
            Customer.customer_no.like(f"{NO_PREFIX}%")
        ).delete(synchronize_session=False)
        db.session.commit()

    def setUp(self):
        with self.app.app_context():
            self._clean_rows()

    def _client(self, key):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(self.ids[key])
            sess["_fresh"] = True
        return client

    def _get(self, key, path):
        return self._client(key).get(path)

    def _user(self, key):
        return db.session.get(User, self.ids[key])

    def _customer(self, no, name, owner=None, *, pool="private"):
        user = self._user(owner) if owner else None
        row = Customer(
            customer_no=f"{NO_PREFIX}{no}",
            name=name,
            owner_id=user.id if user else None,
            owner_name=user.real_name if user else None,
            pool_status=pool,
            pool="public" if pool == "public" else "private",
            dept_id=user.dept_id if user else None,
            tax_no=f"TAX-{no}",
            region_code="130400",
        )
        db.session.add(row)
        db.session.commit()
        return row.id

    def _claim(self, customer_id, claimant_id, status="pending", when=None):
        claimant = db.session.get(User, claimant_id)
        when = when or datetime.now()
        row = CustomerClaim(
            customer_id=customer_id,
            claimant_id=claimant_id,
            claimant_name=claimant.real_name,
            status=status,
            submitted_at=when - timedelta(hours=2),
            approved_at=None if status == "pending" else when,
            approver_id=None if status == "pending" else self.ids["manager"],
            approver_name=None if status == "pending" else "导航部门经理",
        )
        db.session.add(row)
        db.session.commit()
        return row.id

    def _release(self, customer_id, applicant_id, status="pending", when=None):
        when = when or datetime.now()
        row = CustomerReleaseRequest(
            customer_id=customer_id,
            applicant_id=applicant_id,
            reason_code="LONG_NO_DEAL",
            note="导航审批中心测试",
            status=status,
            approver_id=None if status == "pending" else self.ids["manager"],
            opinion=None if status == "pending" else "导航审批结论",
            created_at=when - timedelta(hours=1),
            decided_at=None if status == "pending" else when,
        )
        db.session.add(row)
        db.session.commit()
        return row.id

    def _transfer(self, customer_id, applicant_id, to_user_id,
                  status="pending", when=None):
        when = when or datetime.now()
        customer = db.session.get(Customer, customer_id)
        row = CustomerTransferRequest(
            customer_id=customer_id,
            applicant_id=applicant_id,
            from_user_id=customer.owner_id or applicant_id,
            to_user_id=to_user_id,
            reason="HANDOVER",
            note="导航审批中心测试",
            status=status,
            decided_by_id=None if status == "pending" else self.ids["manager"],
            decided_at=None if status == "pending" else when,
            decision_note=None if status == "pending" else "导航审批结论",
            created_at=when - timedelta(minutes=30),
            updated_at=when,
        )
        db.session.add(row)
        db.session.commit()
        return row.id

    def _seed_approvals(self):
        ca = self._customer("CA", "导航待办认领甲", pool="public")
        cb = self._customer("CB", "导航待办认领乙", pool="public")
        cx = self._customer("CX", "导航待办认领外部", pool="public")
        ra = self._customer("RA", "导航待办释放甲", owner="staff_a")
        rx = self._customer("RX", "导航待办释放外部", owner="outside")
        ta = self._customer("TA", "导航待办移交甲", owner="staff_a")
        tx = self._customer("TX", "导航待办移交外部", owner="outside")

        self._claim(ca, self.ids["staff_a"])
        self._claim(cb, self.ids["staff_b"])
        self._claim(cx, self.ids["outside"])
        self._release(ra, self.ids["staff_a"])
        self._release(rx, self.ids["outside"])
        self._transfer(ta, self.ids["staff_a"], self.ids["staff_b"])
        self._transfer(tx, self.ids["outside"], self.ids["gm"])

        now = datetime.now()
        h1 = self._customer("HCA", "导航历史认领甲", pool="public")
        h2 = self._customer("HCB", "导航历史认领乙", pool="public")
        h3 = self._customer("HCX", "导航历史认领外部", pool="public")
        self._claim(h1, self.ids["staff_a"], "approved", now - timedelta(minutes=5))
        self._claim(h2, self.ids["staff_b"], "rejected", now - timedelta(minutes=4))
        self._claim(h3, self.ids["outside"], "approved", now - timedelta(minutes=3))

        hr = self._customer("HRA", "导航历史释放甲", owner="staff_a")
        hrx = self._customer("HRX", "导航历史释放外部", owner="outside")
        hpr = self._customer("HPRA", "导航历史已释放甲", pool="public")
        self._release(
            hr, self.ids["staff_a"], "rejected", now - timedelta(minutes=2))
        self._release(
            hrx, self.ids["outside"], "approved", now - timedelta(minutes=2))
        self._release(
            hpr, self.ids["staff_a"], "approved", now - timedelta(minutes=2))

        ht = self._customer("HTA", "导航历史移交甲", owner="staff_a")
        htx = self._customer("HTX", "导航历史移交外部", owner="outside")
        self._transfer(
            ht, self.ids["staff_a"], self.ids["staff_b"],
            "cancelled", now - timedelta(minutes=1),
        )
        self._transfer(
            htx, self.ids["outside"], self.ids["gm"],
            "approved", now - timedelta(minutes=1),
        )

    def test_customer_subnav_has_six_items_and_highlights_parent(self):
        """2026-12-16 二次导航重组（客户确认口径）：六个一级组。

        首页 / 业务管理（公共客户池、客户维护、样品管理、档案管理、客户看板、
        客户地图）/ 待办中心（认领审批、回收复核、待办计划）/ 资料管理
        （客户管理、供应商管理、部门管理、员工管理、档案管理文件中心）/
        智能助手 / 系统设置（修改密码、系统参数、字段管理、权限设置、操作日志）。
        账号管理、角色管理、成员授权、权限审计改放权限设置页面顶部页签；
        界面开通与角色管理重复，已合并进角色管理；字典维护放系统参数页面顶部页签，
        不再堆在左侧二级导航。
        客户维护页 = /customers/maintenance（无新建/导入/导出）。
        """
        response = self._get("super", "/customers/maintenance")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        sidebar = html.split('<aside class="sidebar">', 1)[1].split(
            "</aside>", 1)[0]

        for first_level in (
            "首页", "业务管理", "待办中心", "资料管理", "智能助手", "系统设置",
        ):
            self.assertGreaterEqual(
                sidebar.count(f'<span class="tx">{first_level}</span>'), 1,
                f"一级导航缺少：{first_level}")
        # 通知中心已下线；顶部快捷新建已删除
        self.assertNotIn('<span class="tx">通知</span>', sidebar)
        self.assertNotIn('href="/notifications"', sidebar)
        # 客户维护视图不出现建档/导入/导出入口（收口到资料管理→客户管理）
        customer_part = sidebar.split('<a href="/customers/maintenance"', 1)[1]
        for label in ("批量导入", "导出 Excel", "+ 新建客户"):
            self.assertNotIn(label, html)
        # 业务管理组含六个子项
        for label in ("公共客户池", "客户维护", "样品管理", "档案管理",
                      "客户看板", "客户地图"):
            self.assertIn(f'<span class="tx">{label}</span>', sidebar)
        # 待办中心组三项
        for label in ("客户认领审批单", "回收复核", "待办计划（待办任务）"):
            self.assertIn(f'<span class="tx">{label}</span>', sidebar)
        # 资料管理组五项
        for label in ("客户管理", "供应商管理", "部门管理", "员工管理",
                      "档案管理（文件中心）"):
            self.assertIn(f'<span class="tx">{label}</span>', sidebar)
        # 系统设置左侧只保留五个二级入口；三级入口改为页内顶部页签
        for label in ("修改密码", "系统参数", "字段管理", "权限设置", "操作日志"):
            self.assertIn(f'<span class="tx">{label}</span>', sidebar)
        for label in ("字典维护", "账号管理", "角色管理", "界面开通",
                      "成员授权", "权限审计"):
            self.assertNotIn(f'<span class="tx">{label}</span>', sidebar)

    def test_approval_center_three_scopes_switch_and_scope_rows(self):
        with self.app.app_context():
            self._seed_approvals()

        mine = self._get("manager", "/workbench?tab=approvals&scope=mine")
        self.assertEqual(mine.status_code, 200)
        mine_html = mine.get_data(as_text=True)
        self.assertIn("待我处理", mine_html)
        self.assertIn("我发起的", mine_html)
        self.assertIn("历史", mine_html)
        self.assertIn("导航待办认领甲", mine_html)
        self.assertIn("导航待办认领乙", mine_html)
        self.assertIn("导航待办释放甲", mine_html)
        self.assertIn("导航待办移交甲", mine_html)
        self.assertNotIn("导航待办认领外部", mine_html)
        self.assertNotIn("导航待办移交外部", mine_html)
        # 聚合页只做提醒：认领行应深链到专用审批页，而不是行内审批表单。
        self.assertIn("/crm/claims?tab=pending", mine_html)
        self.assertNotIn("/workbench/claims/", mine_html)
        self.assertIn(
            'data-nav-toggle="todo" aria-expanded="true"', mine_html)
        self.assertIn(
            '<a href="/workbench?tab=approvals" class="active">',
            mine_html,
        )

        submitted = self._get(
            "staff_a", "/workbench?tab=approvals&scope=submitted")
        submitted_html = submitted.get_data(as_text=True)
        self.assertIn('id="wb-scope-submitted"', submitted_html)
        self.assertIn("导航待办认领甲", submitted_html)
        self.assertIn("导航待办释放甲", submitted_html)
        self.assertIn("导航待办移交甲", submitted_html)
        self.assertNotIn("导航待办认领乙", submitted_html)
        self.assertNotIn("导航待办认领外部", submitted_html)
        self.assertNotIn("/decide", submitted_html)

        history = self._get(
            "manager", "/workbench?tab=approvals&scope=history")
        history_html = history.get_data(as_text=True)
        self.assertIn("导航历史认领甲", history_html)
        self.assertIn("导航历史认领乙", history_html)
        self.assertIn("导航历史释放甲", history_html)
        self.assertIn("导航历史已释放甲", history_html)
        self.assertIn("导航历史移交甲", history_html)
        self.assertNotIn("导航历史认领外部", history_html)
        self.assertNotIn("导航历史释放外部", history_html)
        self.assertNotIn("导航历史移交外部", history_html)
        self.assertIn("通过", history_html)
        self.assertIn("驳回", history_html)
        self.assertIn("已取消", history_html)
        self.assertNotIn("/decide", history_html)

    def test_submitted_and_history_keep_person_or_role_scope(self):
        with self.app.app_context():
            self._seed_approvals()

        staff_history = self._get(
            "staff_a", "/workbench?tab=approvals&scope=history")
        staff_html = staff_history.get_data(as_text=True)
        self.assertIn("导航历史认领甲", staff_html)
        self.assertIn("导航历史释放甲", staff_html)
        self.assertIn("导航历史已释放甲", staff_html)
        self.assertIn("导航历史移交甲", staff_html)
        self.assertNotIn("导航历史认领乙", staff_html)
        self.assertNotIn("导航历史认领外部", staff_html)

        gm_history = self._get(
            "gm", "/workbench?tab=approvals&scope=history")
        gm_html = gm_history.get_data(as_text=True)
        for name in (
            "导航历史认领甲", "导航历史认领乙", "导航历史认领外部",
            "导航历史释放甲", "导航历史已释放甲", "导航历史释放外部",
            "导航历史移交甲", "导航历史移交外部",
        ):
            self.assertIn(name, gm_html)

    def test_cross_scope_posts_still_return_403(self):
        with self.app.app_context():
            public_customer = self._customer(
                "P403", "导航越权认领", pool="public")
            claim_id = self._claim(public_customer, self.ids["staff_a"])
            outside_customer = self._customer(
                "P403R", "导航越权释放", owner="outside")
            release_id = self._release(
                outside_customer, self.ids["outside"])

        staff = self._client("staff_a")
        response = staff.post(
            f"/workbench/claims/{claim_id}/decide",
            data={"action": "approve", "opinion": "自批"},
        )
        self.assertEqual(response.status_code, 403)

        manager = self._client("manager")
        response = manager.post(
            f"/workbench/release-requests/{release_id}/decide",
            data={"decision": "approve", "opinion": "跨部门"},
        )
        self.assertEqual(response.status_code, 403)


if __name__ == "__main__":
    unittest.main()
