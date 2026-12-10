"""客户表单即时查重接口专项测试（POST /api/customers/dup-check）。

覆盖（对应本次交付的验收项）：
1. 未登录 401（JSON 错误体，未登录不返回整页 HTML）；
2. 无 ``customer.view`` 权限 403；
3. 名称归一口径命中（阻断级 candidates，``match_dimension = name``）；
4. 税号命中（``match_dimension = tax_no``）；
5. ``exclude_id`` 编辑态排除自身 → 无候选；
6. 敏感字段不回传：税号 / 电话 / 地址 / 备注 / 信用代码不出现在响应里，
   候选只有六个约定字段；
7. 前端挂钩：新建客户表单含 ``data-dup-check``、新 JS 与接口地址。

环境隔离按 D25／tests/_env.py：``setup_env`` 硬赋值 ``SHENHUI_DATA_DIR``
并清掉外部连接串，且发生在 ``import app`` 之前。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shenhui_app"))
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env

from _env import setup_env  # noqa: E402

setup_env("runtime_d7_dup")

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import (  # noqa: E402
    Customer, CustomerContact, Dept, Permission, Role, User,
)

PREFIX = "D7DUP"
URL = "/api/customers/dup-check"

ROLE_NAME = "D7查重角色"
DEPT_OK_NAME = "D7查重部"
DEPT_DENIED_NAME = "D7无权部"

NAME = "D7 河北即时查重科技有限公司"
NAME_KEY_EQ = "D7河北即时查重科技有限公司"   # 名称归一后同一条（去空格）
TAX_NO = "91130400D7DUP0001X"
CREDIT_CODE = "91130400D7DUP0001X"
PHONE = "0310-8888666"
ADDRESS = "邯郸市建设大街1号"
REMARK = "内部备注-不得外传"
OTHER_NAME = "D7 无关贸易有限公司"
OTHER_TAX_NO = "91130400D7DUP0002X"

CANDIDATE_KEYS = {"name", "customer_no", "status", "pool_status",
                  "reason", "match_dimension"}


class DupCheckApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        with cls.app.app_context():
            init_db()
            cls._seed()

    @classmethod
    def _seed(cls):
        """幂等播种：一个有权部门 / 一个无权部门 / 两条客户档案。"""
        ids = [row.id for row in Customer.query.filter(
            Customer.customer_no.like(PREFIX + "-%")).all()]
        if ids:
            CustomerContact.query.filter(
                CustomerContact.customer_id.in_(ids)).delete(synchronize_session=False)
            Customer.query.filter(Customer.id.in_(ids)).delete(synchronize_session=False)
            db.session.commit()

        role = Role.query.filter_by(name=ROLE_NAME).first()
        if role is None:
            role = Role(name=ROLE_NAME)
            db.session.add(role)
            db.session.commit()

        def dept(name):
            row = Dept.query.filter_by(name=name).first()
            if row is None:
                row = Dept(name=name, sort=95)
                db.session.add(row)
                db.session.commit()
            return row

        dept_ok = dept(DEPT_OK_NAME)
        dept_denied = dept(DEPT_DENIED_NAME)

        # 有权部门：customer.view + customer.edit（编辑用于打开新建表单）
        for action in ("view", "edit"):
            row = Permission.query.filter_by(
                dept_id=dept_ok.id, module="customer", action=action).first()
            if row is None:
                row = Permission(dept_id=dept_ok.id, module="customer",
                                 action=action, allowed=True)
                db.session.add(row)
            else:
                row.allowed = True
        # 无权部门：init_db 会给**已存在**部门补默认权限，重跑时必须显式清掉，
        # 否则第二次运行会因默认矩阵行而假绿（403 用例静默变成 200）。
        Permission.query.filter(
            Permission.dept_id == dept_denied.id,
            Permission.module == "customer",
        ).delete(synchronize_session=False)
        db.session.commit()

        def user(username, real_name, d):
            row = User.query.filter_by(username=username).first()
            if row is None:
                row = User(username=username, real_name=real_name, dept_id=d.id,
                           role_id=role.id, password_hash="x", status="启用",
                           must_change_password=False)
                db.session.add(row)
            row.dept_id = d.id
            row.role_id = role.id
            row.status = "启用"
            db.session.commit()
            return row

        cls.ids = {
            "ok": user("d7_dup_ok", "D7查重员工", dept_ok).id,
            "denied": user("d7_dup_denied", "D7无权员工", dept_denied).id,
        }

        main = Customer(customer_no=PREFIX + "-001", name=NAME)
        main.tax_no = TAX_NO
        main.credit_code = CREDIT_CODE
        main.type = "企业"
        main.region = "邯郸"
        main.address = ADDRESS
        main.remark = REMARK
        main.status = "合作中"
        db.session.add(main)
        db.session.commit()
        db.session.add(CustomerContact(customer_id=main.id, name="张三",
                                       phone=PHONE, is_primary=True))

        other = Customer(customer_no=PREFIX + "-002", name=OTHER_NAME)
        other.tax_no = OTHER_TAX_NO
        other.type = "企业"
        other.region = "石家庄"
        db.session.add(other)
        db.session.commit()

        cls.main_id = main.id
        cls.main_no = main.customer_no

    # ------------------------------------------------------------ helpers
    def _login(self, who):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(self.ids[who])
            sess["_fresh"] = True
        return client

    def _post(self, client, payload):
        return client.post(URL, json=payload)

    # ------------------------------------------------------------ 权限门禁
    def test_01_unauthenticated_401(self):
        client = self.app.test_client()
        resp = self._post(client, {"name": NAME})
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.get_json().get("error"), "请先登录")

    def test_02_without_permission_403(self):
        client = self._login("denied")
        resp = self._post(client, {"name": NAME})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("error"), "当前账号无权查看客户档案")

    # ------------------------------------------------------------ 命中维度
    def test_03_name_hit_is_blocked(self):
        client = self._login("ok")
        resp = self._post(client, {"name": NAME_KEY_EQ, "customer_type": "企业"})
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        hits = [c for c in body["candidates"] if c["name"] == NAME]
        self.assertEqual(len(hits), 1, body)
        hit = hits[0]
        self.assertEqual(hit["match_dimension"], "name")
        self.assertEqual(hit["status"], "blocked")
        self.assertEqual(hit["customer_no"], self.main_no)

    def test_04_tax_no_hit(self):
        client = self._login("ok")
        # 小写 + 首尾空格：命中说明税号走了 tax_no_key 同一归一（未复制规则）
        resp = self._post(client, {"name": "D7 全新未建档公司",
                                   "tax_no": "  " + TAX_NO.lower() + " "})
        self.assertEqual(resp.status_code, 200)
        hits = [c for c in resp.get_json()["candidates"]
                if c["match_dimension"] == "tax_no"]
        self.assertTrue(hits, resp.get_json())
        self.assertEqual(hits[0]["customer_no"], self.main_no)
        self.assertEqual(hits[0]["status"], "blocked")

    def test_05_exclude_id_skips_self(self):
        client = self._login("ok")
        resp = self._post(client, {"name": NAME, "tax_no": TAX_NO,
                                   "exclude_id": self.main_id})
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body["candidates"], [])
        self.assertEqual(body["warnings"], [])

    def test_06_phone_similarity_is_warning_only(self):
        client = self._login("ok")
        resp = self._post(client, {"name": "D7 电话相同的公司",
                                   "phone": "0310 888 8666"})
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body["candidates"], [])   # 提示级不阻断
        warns = [w for w in body["warnings"] if w["customer_no"] == self.main_no]
        self.assertTrue(warns, body)
        self.assertEqual(warns[0]["status"], "warning")
        self.assertEqual(warns[0]["match_dimension"], "phone")

    # ------------------------------------------------------------ 脱敏
    def test_07_sensitive_fields_not_leaked(self):
        client = self._login("ok")
        resp = self._post(client, {"name": NAME, "tax_no": TAX_NO,
                                   "phone": PHONE, "address": ADDRESS})
        self.assertEqual(resp.status_code, 200)
        raw = resp.get_data(as_text=True)
        for secret in (TAX_NO, CREDIT_CODE, PHONE, ADDRESS, REMARK):
            self.assertNotIn(secret, raw, f"响应泄露了敏感字段：{secret}")

        body = resp.get_json()
        for item in body["candidates"] + body["warnings"]:
            self.assertEqual(set(item.keys()), CANDIDATE_KEYS, item)

    def test_08_empty_payload_returns_empty(self):
        client = self._login("ok")
        resp = self._post(client, {})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"candidates": [], "warnings": []})

    # ------------------------------------------------------------ 前端挂钩
    def test_09_customer_form_wires_dup_check(self):
        client = self._login("ok")
        resp = client.get("/customers/new")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn('data-dup-check="name"', html)
        self.assertIn('data-dup-check="tax_no"', html)
        self.assertIn("data-dup-url=", html)
        self.assertIn("/api/customers/dup-check", html)
        self.assertIn("js/customer-dup-check.js", html)

        # 原有服务端查重与 duplicate_candidates 回显逻辑必须保留（只增不改）：
        # 那两个面板只在真有重复时渲染，所以直接校验模板源码。
        template = (ROOT / "shenhui_app" / "templates" / "customer_form.html").read_text(
            encoding="utf-8")
        self.assertIn("duplicate_candidates", template)
        self.assertIn("duplicate_warnings", template)
        self.assertIn("dupCheckBox", template)


if __name__ == "__main__":
    unittest.main(verbosity=2)
