"""第三步界面统一后的渲染契约（列表 / 表单 / 详情）。

这些断言盯的是"页面骨架"这一层的行为，不是像素：
1. 客户列表的类型筛选真的传到后端并生效（模板此前没接这个参数）
2. 详情页与表单页的公共骨架（页头、吸底保存栏、分节）确实渲染出来
3. 权限不足时列表页仍是 403，不会被骨架改动带成 200
"""
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_ui_test")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import Customer, Dept, Permission, Role, User  # noqa: E402

DEPT = "界面测试部"
DEPT2 = "界面无权限部"
U_MAIN = "UI0001"
U_BLIND = "UI0002"


class UiSkeletonTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        with cls.app.app_context():
            init_db()
            admin = User.query.filter_by(username="admin").first()
            admin.must_change_password = False

            dept = Dept.query.filter_by(name=DEPT).first()
            if dept is None:
                dept = Dept(name=DEPT, sort=96)
                db.session.add(dept)
                db.session.commit()

            role = Role.query.filter_by(name="界面测试角色").first()
            if role is None:
                role = Role(name="界面测试角色")
                db.session.add(role)
                db.session.commit()

            main = User.query.filter_by(username=U_MAIN).first()
            if main is None:
                main = User(username=U_MAIN, real_name="界面测试员工",
                            dept_id=dept.id, role_id=role.id,
                            password_hash="x", status="启用",
                            must_change_password=False)
                db.session.add(main)
                db.session.commit()
            # 复审 P1-9：自定义角色建号后无绑定行（最小权限）——骨架测试需要
            # 走通客户建档/编辑页面，给"界面测试角色"授客户模块 view/edit。
            from models import RolePermission as _RP
            from config import MODULE_KEYS, ACTION_KEYS
            for _module in MODULE_KEYS:
                for _action in ACTION_KEYS:
                    _row = _RP.query.filter_by(
                        role_id=role.id, module=_module, action=_action).first()
                    if _row is None:
                        _row = _RP(role_id=role.id, module=_module, action=_action)
                        db.session.add(_row)
                    _row.allowed = True
            db.session.commit()

            # 权限按部门判定，同部门必然同权限：无权限账号单独放一个部门
            blind_dept = Dept.query.filter_by(name=DEPT2).first()
            if blind_dept is None:
                blind_dept = Dept(name=DEPT2, sort=95)
                db.session.add(blind_dept)
                db.session.commit()

            # 复审 P1-9：blind（无权限员工）需独立角色——主角色已授全模块
            # 会破坏"403 期待"，改用专用全 FALSE 角色
            blind_role = Role.query.filter_by(name="界面无权限角色").first()
            if blind_role is None:
                blind_role = Role(name="界面无权限角色")
                db.session.add(blind_role)
                db.session.flush()
                from models import RolePermission as _RP
                for _module in MODULE_KEYS:
                    for _action in ACTION_KEYS:
                        db.session.add(_RP(role_id=blind_role.id, module=_module,
                                           action=_action, allowed=False,
                                           updated_by="测试"))
            db.session.commit()
            blind = User.query.filter_by(username=U_BLIND).first()
            if blind is None:
                blind = User(username=U_BLIND, real_name="无权限员工",
                             dept_id=blind_dept.id, role_id=blind_role.id,
                             password_hash="x", status="启用",
                             must_change_password=False)
                db.session.add(blind)
            blind.role_id = blind_role.id
            db.session.commit()
            if blind.dept_id != blind_dept.id:
                blind.dept_id = blind_dept.id
                db.session.commit()

            # init-db 会给部门补齐默认权限行，这里每次运行都显式撤掉客户的权限
            Permission.query.filter_by(dept_id=blind_dept.id,
                                       module="customer").delete()
            db.session.commit()

            # 只给主账号客户/供应商的查看权限，不给「客户编辑」
            for module, action in (("customer", "view"), ("supplier", "view")):
                key = (role.id, module, action)
                if not Permission.query.filter_by(
                        role_id=role.id, module=module, action=action).first():
                    db.session.add(Permission(role_id=role.id, module=module,
                                              action=action, allowed=True))

            for name, ctype in (("界面测试甲公司", "企业客户"),
                                ("界面测试乙公司", "个人客户")):
                if not Customer.query.filter_by(name=name).first():
                    db.session.add(Customer(
                        customer_no="KH-UI-%04d" % (abs(hash(name)) % 9999),
                        name=name, type=ctype, status="合作中",
                        region="河北省 邯郸市", dept_id=dept.id,
                        owner_id=main.id, owner_name=main.real_name))
            db.session.commit()
            cls.main_id = main.id
            cls.blind_id = blind.id

    def _client(self, uid):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(uid)
            sess["_fresh"] = True
        return client

    # -------------------------------------------------------------- 列表页

    def test_01_customer_list_type_filter(self):
        """客户列表接上了 type 筛选：筛选后只剩该类型的客户。"""
        client = self._client(self.main_id)
        body = client.get("/customers?type=企业客户").get_data(as_text=True)
        self.assertIn("界面测试甲公司", body)
        self.assertNotIn("界面测试乙公司", body, "个人客户不该出现在企业客户筛选结果里")

    def test_02_customer_list_uses_page_head_and_scroll_table(self):
        """列表页统一骨架：页头 + 定高滚动表格（粘性表头靠它生效）。"""
        client = self._client(self.main_id)
        body = client.get("/customers").get_data(as_text=True)
        self.assertIn('class="page-head"', body)
        self.assertIn("tbl-scroll", body)
        self.assertIn('fbar', body)

    def test_03_list_without_permission_is_forbidden(self):
        """骨架改动不能把无权限的列表页带成 200。"""
        client = self._client(self.blind_id)
        self.assertEqual(client.get("/customers").status_code, 403)

    # -------------------------------------------------------- 表单与详情骨架

    def test_07_forms_have_sections_and_sticky_save(self):
        """表单页三段式骨架：分节编号 + 吸底保存栏。"""
        client = self._client(self.main_id)
        for path in ("/customers/new", "/suppliers/new"):
            body = client.get(path).get_data(as_text=True)
            self.assertIn('class="fsec"', body, path)
            self.assertIn('class="fsh"', body, path)
            self.assertIn('class="fcatch"', body, path)

    def test_08_form_head_has_no_duplicate_cancel(self):
        """页头不再重复放「取消」，动作统一收在吸底栏里。"""
        client = self._client(self.main_id)
        body = client.get("/customers/new").get_data(as_text=True)
        head = body.split('class="page-head"', 1)[1].split("</div>\n</div>", 1)[0]
        self.assertNotIn("取消", head, "页头不应再出现取消按钮")

    def test_09_detail_pages_render(self):
        """详情页能正常渲染（骨架改动后不失联）。"""
        client = self._client(self.main_id)
        with self.app.app_context():
            cid = Customer.query.filter_by(name="界面测试甲公司").first().id
        for path in (f"/customers/{cid}",):
            r = client.get(path)
            self.assertEqual(r.status_code, 200, path)

    def test_10_handover_shows_transfer_form_when_has_records(self):
        """名下有记录时给出转交表单与执行按钮（与 0 条时的空状态互补）。"""
        client = self._client(self.main_id)
        body = client.get(f"/admin/handover?from_user_id={self.main_id}").get_data(as_text=True)
        self.assertIn("执行转交", body)
        self.assertIn('id="hoForm"', body)
        self.assertIn("选择接收人", body)


if __name__ == "__main__":
    unittest.main()
