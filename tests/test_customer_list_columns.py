"""F1-2/F1-5：客户列表「最新进展 / 完整协办人」列 + 负责人/更新时间/停滞天数筛选。

验收点（V1.3 3.1「客户主数据」「私有客户维护」「客户阶段与进展」）：

1. 最新进展：每条客户取最近一条 **有效** 进展的 ``way / follow_date / content``，
   已作废（status=deleted）的进展不显示；无进展显示 “—”；摘要截前 20 字；
2. 完整协办人：每条客户当前 **active** 协办人姓名列表，最多 3 个 + “等 N 人”，
   保留“我协办”标识；
3. 筛选：``owner_id``（下拉只列当前可见客户出现过的负责人）、``updated_after``
   （>= 当天 00:00）、``stale_min``（停滞天数 >= N，按 last_followup_at，
   从未跟进按创建时间）；非法值忽略、筛选栏回填；
4. 搜索文案与实际行为一致： placeholder 只写“客户名称 / 编号”，联系人姓名不参与搜索；
5. 列表新增数据为批量查询，不随客户数增加（无 N+1）；
6. 新筛选只叠加在可见范围之后，员工不能借 owner_id 越权；
7. 导出复用同一筛选函数，新参数不会 500。
"""
import re
import sys
import unittest
from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_d10_list")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from sqlalchemy import event  # noqa: E402

from app import create_app, init_db  # noqa: E402
from config import SUPER_ADMIN  # noqa: E402
from extensions import db  # noqa: E402
from models import (Customer, CustomerCoOwner, CustomerContact,  # noqa: E402
                    CustomerFollowup, Dept, Permission, Role, User)

LONG_CONTENT = "一二三四五六七八九十一二三四五六七八九十一二三四五"  # 25 字
LONG_FIRST_20 = "一二三四五六七八九十一二三四五六七八九十"


class CustomerListColumnsTest(unittest.TestCase):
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
        # 幂等：只清本夹具前缀，避免污染同库的其它测试数据。
        stale = Customer.query.filter(Customer.customer_no.like("D10-%")).all()
        if stale:
            ids = [row.id for row in stale]
            CustomerFollowup.query.filter(
                CustomerFollowup.customer_id.in_(ids)).delete(
                synchronize_session=False)
            CustomerCoOwner.query.filter(
                CustomerCoOwner.customer_id.in_(ids)).delete(
                synchronize_session=False)
            CustomerContact.query.filter(
                CustomerContact.customer_id.in_(ids)).delete(
                synchronize_session=False)
            Customer.query.filter(Customer.id.in_(ids)).delete(
                synchronize_session=False)
            db.session.commit()

        roles = {}
        for name in ("员工", "部门经理", "总经理", SUPER_ADMIN):
            role = Role.query.filter_by(name=name).first()
            if role is None:
                role = Role(name=name)
                db.session.add(role)
                db.session.flush()
            roles[name] = role

        depts = {}
        for index, name in enumerate(("D10甲部", "D10乙部"), 1):
            dept = Dept.query.filter_by(name=name).first()
            if dept is None:
                dept = Dept(name=name, dept_type="sales", sort=1010 + index)
                db.session.add(dept)
                db.session.flush()
            depts[name] = dept
            for action in ("view", "edit"):
                exists = Permission.query.filter_by(
                    dept_id=dept.id, module="customer", action=action).first()
                if exists is None:
                    db.session.add(Permission(
                        dept_id=dept.id, module="customer", action=action,
                        allowed=True))
        db.session.commit()

        def make_user(username, real_name, role_name, dept_name):
            user = User.query.filter_by(username=username).first()
            if user is None:
                user = User(username=username, password_hash="x")
                db.session.add(user)
            user.real_name = real_name
            user.role_id = roles[role_name].id
            user.dept_id = depts[dept_name].id
            user.status = "启用"
            user.must_change_password = False
            db.session.commit()
            return user

        staff_a = make_user("d10_staff_a", "D10甲部员工", "员工", "D10甲部")
        staff_b = make_user("d10_staff_b", "D10甲部同组", "员工", "D10甲部")
        staff_out = make_user("d10_staff_out", "D10乙部员工", "员工", "D10乙部")
        manager_a = make_user(
            "d10_manager_a", "D10甲部经理", "部门经理", "D10甲部")
        gm = make_user("d10_gm", "D10总经理", "总经理", "D10甲部")
        super_user = make_user(
            "d10_super", "D10超管", SUPER_ADMIN, "D10甲部")

        now = datetime.now()

        def make_customer(no, name, owner, dept_name, stage, updated_days_ago,
                          created_days_ago, last_followup_at):
            row = Customer(
                customer_no=no,
                name=name,
                std_name=name,
                owner_id=owner.id,
                dept_id=depts[dept_name].id,
                pool_status="private",
                stage=stage,
                type="企业",
                region="北京市",
                region_code="110000",
                updated_at=now - timedelta(days=updated_days_ago),
                created_at=now - timedelta(days=created_days_ago),
                last_followup_at=last_followup_at,
            )
            db.session.add(row)
            db.session.flush()
            return row

        c1 = make_customer(
            "D10-001", "D10甲部重点意向", staff_a, "D10甲部", "意向",
            updated_days_ago=1, created_days_ago=90,
            last_followup_at=datetime(2026, 12, 10, 10, 0))
        c2 = make_customer(
            "D10-002", "D10甲部长期未跟进", staff_a, "D10甲部", "线索",
            updated_days_ago=40, created_days_ago=40, last_followup_at=None)
        c3 = make_customer(
            "D10-003", "D10甲部多协办", staff_b, "D10甲部", "成交",
            updated_days_ago=10, created_days_ago=60,
            last_followup_at=datetime(2026, 10, 1, 9, 0))
        c4 = make_customer(
            "D10-004", "D10乙部他人客户", staff_out, "D10乙部", "意向",
            updated_days_ago=0, created_days_ago=5,
            last_followup_at=datetime(2026, 12, 11, 8, 0))

        # 最新进展：同客户三条（旧 / 最新有效 / 更晚但已作废），只显示最新有效一条。
        db.session.add_all([
            CustomerFollowup(
                customer_id=c1.id, follow_date=date(2026, 12, 1),
                way="拜访", content="旧进展不应显示", status="active",
                created_at=now - timedelta(days=10)),
            CustomerFollowup(
                customer_id=c1.id, follow_date=date(2026, 12, 10),
                way="电话", content="沟通产品报价与交期", status="active",
                created_at=now - timedelta(days=1)),
            CustomerFollowup(
                customer_id=c1.id, follow_date=date(2026, 12, 11),
                way="电话", content="作废进展不得显示", status="deleted",
                created_at=now),
            CustomerFollowup(
                customer_id=c3.id, follow_date=date(2026, 10, 1),
                way="拜访", content=LONG_CONTENT, status="active",
                created_at=now - timedelta(days=70)),
        ])

        # c3 有 4 名有效协办人（含当前查看人 staff_a），用于验证“最多 3 个 + 等 N 人”。
        coowner_users = [staff_a, manager_a, gm, super_user]
        for offset, coowner in enumerate(coowner_users):
            db.session.add(CustomerCoOwner(
                customer_id=c3.id,
                user_id=coowner.id,
                status="active",
                added_by=staff_a.id,
                added_at=now - timedelta(minutes=10 - offset),
            ))
        # 已解除的协办人不得出现在姓名列表里。
        db.session.add(CustomerCoOwner(
            customer_id=c3.id,
            user_id=staff_out.id,
            status="removed",
            added_by=staff_a.id,
            added_at=now,
            removed_at=now,
        ))

        # 联系人姓名不是搜索维度：q 命中联系人也不应返回客户。
        db.session.add(CustomerContact(
            customer_id=c1.id, name="D10联系人甲",
            phone="13800000000", is_primary=True))
        db.session.commit()

        # 只把主键/字符串带出应用上下文，避免 ORM 对象脱管（也避免跨请求缓存
        # current_user：测试客户端会复用外层 app_context 的 g）。
        cls.staff_a_id = staff_a.id
        cls.staff_b_id = staff_b.id
        cls.staff_out_id = staff_out.id
        cls.manager_a_id = manager_a.id
        cls.gm_id = gm.id
        cls.super_id = super_user.id
        cls.customer_ids = {
            "c1": c1.id, "c2": c2.id, "c3": c3.id, "c4": c4.id,
        }
        cls.customer_names = {
            "c1": c1.name, "c2": c2.name, "c3": c3.name, "c4": c4.name,
        }

    # ------------------------------------------------------------ helpers
    def _client(self, user_id):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(user_id)
            sess["_fresh"] = True
        return client

    def _body(self, user_id, **params):
        resp = self._client(user_id).get("/customers", query_string=params)
        self.assertEqual(resp.status_code, 200,
                         f"筛选 {params} 应返回 200，实际 {resp.status_code}")
        return resp.get_data(as_text=True)

    def _row(self, body, key):
        match = re.search(
            r'<tr data-customer-id="%d">.*?</tr>' % self.customer_ids[key],
            body, re.S)
        self.assertIsNotNone(
            match, f"列表应包含客户 {self.customer_names[key]} 的行")
        return match.group(0)

    # ------------------------------------------------------- 1. 最新进展列
    def test_01_latest_followup_column(self):
        body = self._body(self.manager_a_id)
        self.assertIn(">最新进展</th>", body, "列表应新增“最新进展”列")

        row = self._row(body, "c1")
        self.assertIn("电话 · 2026-12-10 · 沟通产品报价与交期", row,
                      "应显示最近一条有效进展的 方式 · 日期 · 摘要")
        self.assertNotIn("旧进展不应显示", row, "较旧的有效进展不应显示")
        self.assertNotIn("作废进展不得显示", row, "已作废进展不得显示")

        # 无进展的客户显示 “—”。
        empty_row = self._row(body, "c2")
        self.assertIn("cl-latest", empty_row)
        self.assertIn("—", empty_row)

        # 摘要截前 20 字：可见文本不含完整 25 字，但 title 保留全文。
        long_row = self._row(body, "c3")
        self.assertIn(LONG_FIRST_20 + "…", long_row, "摘要应截断为前 20 字 + 省略号")
        self.assertNotIn(LONG_CONTENT + "</span>", long_row,
                         "可见摘要不得输出完整长文本")

    # ------------------------------------------------------- 2. 协办人列
    def test_02_coowner_column(self):
        body = self._body(self.manager_a_id)
        self.assertIn(">协办人</th>", body, "列表应新增“协办人”列")

        row = self._row(body, "c3")
        self.assertIn("D10甲部员工、D10甲部经理、D10总经理 等 4 人", row,
                      "协办人应显示前 3 个姓名 + 等 N 人（不含已解除者）")
        self.assertNotIn("D10乙部员工", row, "已解除的协办人不得显示")

        untouched = self._row(body, "c2")
        self.assertIn("cl-coowners", untouched)
        self.assertIn(">—</span>", untouched, "无协办人显示 “—”")

        # 当前用户是协办人时保留“我协办”标识（员工默认 scope=my，c3 在 coowner 页签）。
        staff_body = self._body(self.staff_a_id, scope="coowner")
        staff_row = self._row(staff_body, "c3")
        self.assertIn("我协办", staff_row, "当前用户是协办人时应保留“我协办”标识")

    # ------------------------------------------- 3a. owner_id 筛选 + 回填
    def test_03_owner_filter_and_options(self):
        body = self._body(self.manager_a_id, owner_id=self.staff_b_id)
        self.assertIn(">D10甲部多协办</a>", body, "owner_id 应收窄到该负责人的客户")
        self.assertNotIn(">D10甲部重点意向</a>", body)
        self.assertNotIn(">D10甲部长期未跟进</a>", body)
        self.assertIn(
            f'<option value="{self.staff_b_id}" selected>', body,
            "owner_id 筛选值应回填")

        # 下拉只列当前可见客户中出现过的负责人。
        owner_block = re.search(
            r'<select name="owner_id".*?</select>', body, re.S).group(0)
        self.assertIn("D10甲部同组", owner_block)
        self.assertIn("D10甲部员工", owner_block)
        self.assertNotIn("D10乙部员工", owner_block,
                         "部门经理的下拉不得列出可见范围外的负责人")

        gm_body = self._body(self.gm_id)
        gm_block = re.search(
            r'<select name="owner_id".*?</select>', gm_body, re.S).group(0)
        self.assertIn("D10乙部员工", gm_block, "总经理可见范围内负责人应完整列出")

    # ------------------------------------------- 3b. updated_after 筛选
    def test_04_updated_after_filter(self):
        threshold = (date.today() - timedelta(days=2)).isoformat()
        body = self._body(self.manager_a_id, updated_after=threshold)
        self.assertIn(">D10甲部重点意向</a>", body, "2 天内更新过的客户应保留")
        self.assertNotIn(">D10甲部多协办</a>", body, "10 天前更新的客户应排除")
        self.assertNotIn(">D10甲部长期未跟进</a>", body,
                         "40 天前更新的客户应排除")
        self.assertIn(f'name="updated_after"\n           value="{threshold}"',
                      body, "updated_after 筛选值应回填")

        # 非法日期忽略：与不加条件一致，不报 500。
        for raw in ("not-a-date", "2026-13-01", "20261210x"):
            fallback = self._body(self.manager_a_id, updated_after=raw)
            for name in ("D10甲部重点意向", "D10甲部长期未跟进", "D10甲部多协办"):
                self.assertIn(f">{name}</a>", fallback,
                              f"非法 updated_after={raw} 应被忽略")

    # ------------------------------------------- 3c. stale_min 筛选
    def test_05_stale_min_filter(self):
        body = self._body(self.manager_a_id, stale_min=30)
        self.assertIn(">D10甲部长期未跟进</a>", body,
                      "从未跟进且创建 40 天的客户应命中")
        self.assertIn(">D10甲部多协办</a>", body,
                      "最近跟进 70 天前的客户应命中")
        self.assertNotIn(">D10甲部重点意向</a>", body,
                         "昨天刚跟进的客户不应命中")
        self.assertIn('name="stale_min"', body)
        self.assertIn('value="30"', body, "stale_min 筛选值应回填")

        # 非法值（0 / 负数 / 小数 / 非数字）一律忽略。
        for raw in ("0", "-3", "1.5", "abc"):
            fallback = self._body(self.manager_a_id, stale_min=raw)
            for name in ("D10甲部重点意向", "D10甲部长期未跟进", "D10甲部多协办"):
                self.assertIn(f">{name}</a>", fallback,
                              f"非法 stale_min={raw} 应被忽略")

    # ------------------------------------------- 4. 搜索文案与行为一致
    def test_06_search_placeholder_matches_behavior(self):
        body = self._body(self.manager_a_id)
        self.assertIn('placeholder="客户名称 / 编号"', body)
        self.assertNotIn("客户名称 / 编号 / 信用代码 / 联系人", body,
                         "placeholder 不得再宣称搜索信用代码/联系人")

        by_no = self._body(self.manager_a_id, q="D10-001")
        self.assertIn(">D10甲部重点意向</a>", by_no, "编号仍应可搜索")
        by_name = self._body(self.manager_a_id, q="重点意向")
        self.assertIn(">D10甲部重点意向</a>", by_name, "名称仍应可搜索")

        by_contact = self._body(self.manager_a_id, q="D10联系人甲")
        self.assertNotIn(">D10甲部重点意向</a>", by_contact,
                         "联系人姓名不是搜索维度（文案与行为一致）")

    # ------------------------------------------- 5. 无 N+1（SQL 计数）
    def test_07_latest_and_coowners_are_batched(self):
        with self.app.app_context():
            engine = db.engine
        statements = []

        def capture(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        event.listen(engine, "before_cursor_execute", capture)
        try:
            body = self._body(self.manager_a_id)
        finally:
            event.remove(engine, "before_cursor_execute", capture)

        self.assertIn(">D10甲部重点意向</a>", body)
        # 批量查询是 IN (...) / 窗口函数；N+1 会逐客户产生单行 WHERE。
        per_row_followup = [
            s for s in statements
            if re.search(r"customer_followups\.customer_id = %", s)
        ]
        per_row_coowner = [
            s for s in statements
            if re.search(r"customer_co_owners\.customer_id = %", s)
        ]
        self.assertEqual(per_row_followup, [],
                         f"不得按客户逐行查询进展，实际 {len(per_row_followup)} 条")
        self.assertEqual(per_row_coowner, [],
                         f"不得按客户逐行查询协办，实际 {len(per_row_coowner)} 条")
        # 最新进展 + 停滞天数各一条聚合查询即可覆盖整页。
        followup_sql = [s for s in statements if "customer_followups" in s]
        self.assertLessEqual(len(followup_sql), 2,
                             f"进展查询应批量（最多 2 条），实际 {len(followup_sql)} 条")

    # ------------------------------------------- 6. 权限范围不越权
    def test_08_new_filters_never_widen_scope(self):
        body = self._body(self.staff_a_id, owner_id=self.staff_out_id)
        self.assertNotIn(">D10乙部他人客户</a>", body,
                         "员工不得借 owner_id 查看范围外客户")
        self.assertIn("共 <b>0</b> 家客户", body,
                      "范围外负责人只能收窄为空集")

        for params in (
            {"updated_after": "2000-01-01"},
            {"stale_min": "1"},
            {"owner_id": self.staff_out_id, "stale_min": "1"},
        ):
            narrowed = self._body(self.staff_a_id, **params)
            self.assertNotIn(">D10乙部他人客户</a>", narrowed,
                             f"筛选 {params} 不得越过数据范围")

    # ------------------------------------------- 7. 导出复用筛选不 500
    def test_09_export_tolerates_new_filters(self):
        from openpyxl import load_workbook

        resp = self._client(self.gm_id).get(
            "/customers/export",
            query_string={
                "q": "长期未跟进",
                "owner_id": self.staff_a_id,
                "updated_after": (date.today() - timedelta(days=60)).isoformat(),
                "stale_min": "30",
            },
        )
        self.assertEqual(resp.status_code, 200, "导出复用筛选不得 500")
        sheet = load_workbook(BytesIO(resp.data)).active
        headers = [cell.value for cell in sheet[1]]
        name_index = headers.index("客户名称")
        names = {row[name_index].value for row in sheet.iter_rows(min_row=2)}
        self.assertIn("D10甲部长期未跟进", names)
        self.assertNotIn("D10甲部重点意向", names,
                         "导出应与列表同一筛选口径（stale_min 生效）")

        # 非法值同样只忽略，不 500。
        invalid = self._client(self.gm_id).get(
            "/customers/export",
            query_string={
                "updated_after": "bogus",
                "stale_min": "0",
                "owner_id": "abc",
            },
        )
        self.assertEqual(invalid.status_code, 200)


if __name__ == "__main__":
    unittest.main()
