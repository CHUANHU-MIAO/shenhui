"""`utils/scope.py` 兼容壳的**请求级缓存**（性能回退修复）。

背景
----
PK-05 第二阶段把 `utils/scope.py` 改成兼容壳后，每次 `apply_scope` 都会：

1. `data_scope.current_context()` 重建一次 `PermissionContext`
   （crm 设置 + 最多 3 条 `permission_grants`）；
2. `data_scope.scope_of()` 再查一次 `depts` 全表快照。

首页看板有 9～11 处 `apply_scope`，同一请求内这些查询完全重复。本文件钉住修复后的
四条契约：

* 同一请求内多次调用只构造一次上下文（上下文构造器计数 + `depts` 查询计数）；
* 同一 app_context（甚至同一 request）内切换登录人，结果按人隔离、不串号；
* 无请求上下文（CLI / 后台任务）时现场构造、不复用旧缓存；
* 权限点变更在**下一次请求**生效（同一请求不重复查库是有意设计）。

用独立库 runtime_scope_cache；首次运行前先 `python scripts\\create_test_dbs.py`。
"""
import contextlib
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_scope_cache")
os.environ["SHENHUI_CRM_ENABLED"] = "1"
sys.path.insert(0, str(ROOT / "shenhui_app"))

from flask_login import login_user, logout_user  # noqa: E402
from sqlalchemy import event  # noqa: E402

from app import create_app, init_db  # noqa: E402
from domain.context import PermissionCode  # noqa: E402
from extensions import db  # noqa: E402
from models import Customer, Dept, PermissionGrant, Role, User  # noqa: E402
from utils import data_scope  # noqa: E402
from utils import scope as scope_compat  # noqa: E402

NO = "SCX-"
GRANT_CODE = PermissionCode.CUSTOMER_VIEW_ALL


def _dept(name, sort):
    row = Dept.query.filter_by(name=name).first()
    if row is None:
        row = Dept(name=name, sort=sort, dept_type="sales")
        db.session.add(row)
        db.session.commit()
    return row


def _role(name):
    row = Role.query.filter_by(name=name).first()
    if row is None:
        row = Role(name=name)
        db.session.add(row)
        db.session.commit()
    return row


def _user(username, real_name, role, dept):
    row = User.query.filter_by(username=username).first()
    if row is None:
        row = User(username=username, real_name=real_name, password_hash="x")
        db.session.add(row)
    row.real_name = real_name
    row.role_id = role.id
    row.dept_id = dept.id if dept else None
    row.status = "启用"
    row.must_change_password = False
    db.session.commit()
    return row


def _customer(no, owner, dept):
    row = Customer.query.filter_by(customer_no=no).first()
    if row is None:
        row = Customer(customer_no=no, name=no, std_name=no)
        db.session.add(row)
    row.owner_id = owner.id
    row.owner_name = owner.real_name
    row.dept_id = dept.id
    row.pool_status = "private"
    row.stage = "线索"
    row.is_deleted = False
    db.session.commit()
    return row


@contextlib.contextmanager
def _select_counter():
    """统计当前请求内执行的 SELECT 语句（用于确认 depts 只查一次）。"""
    statements = []

    def _listener(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(db.engine, "before_cursor_execute", _listener)
    try:
        yield statements
    finally:
        event.remove(db.engine, "before_cursor_execute", _listener)


class ScopeCacheTest(unittest.TestCase):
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

    # ------------------------------------------------------------ 夹具
    @classmethod
    def _seed(cls):
        cls._clean()
        cls.d_a = _dept(NO + "甲部", 81)
        cls.d_b = _dept(NO + "乙部", 82)
        gm_role = _role("总经理")
        staff_role = _role("员工")
        cls.u_gm = _user("sc_cache_gm", "缓存总经理", gm_role, cls.d_a)
        cls.u_staff_a = _user("sc_cache_staff_a", "缓存员工甲", staff_role, cls.d_a)
        cls.u_staff_b = _user("sc_cache_staff_b", "缓存员工乙", staff_role, cls.d_b)
        cls.c1 = _customer(NO + "C1", cls.u_staff_a, cls.d_a)
        cls.c2 = _customer(NO + "C2", cls.u_staff_b, cls.d_b)
        cls.c3 = _customer(NO + "C3", cls.u_staff_b, cls.d_a)

        # 每次运行前清掉本组夹具可能遗留的授权点，保证"权限点变更"用例从干净状态开始。
        subject_ids = {
            "user": [cls.u_gm.id, cls.u_staff_a.id, cls.u_staff_b.id],
            "role": [gm_role.id, staff_role.id],
            "dept": [cls.d_a.id, cls.d_b.id],
        }
        for subject_type, ids in subject_ids.items():
            PermissionGrant.query.filter(
                PermissionGrant.subject_type == subject_type,
                PermissionGrant.subject_id.in_(ids),
            ).delete(synchronize_session=False)
        db.session.commit()

    @classmethod
    def _clean(cls):
        ids = [c.id for c in Customer.query.filter(
            Customer.customer_no.like(NO + "%")).all() if c.id]
        if ids:
            Customer.query.filter(Customer.id.in_(ids)).delete(
                synchronize_session=False)
            db.session.commit()

    # ------------------------------------------------------------ 助手
    def _login(self, user):
        logout_user()
        login_user(db.session.get(User, user.id), force=True)

    def visible_nos(self):
        rows = scope_compat.apply_scope(Customer.query, Customer).all()
        return sorted(r.customer_no for r in rows
                      if r.customer_no.startswith(NO))

    @staticmethod
    def _nos(*numbers):
        return sorted(NO + number for number in numbers)

    # ------------------------------------------------------------ 用例
    def test_same_request_builds_context_once(self):
        """同一请求内 11 次 apply_scope：上下文与 depts 快照各只构造/查询一次。"""
        builds = []
        dept_loads = []
        original_build = data_scope.build_permission_context
        original_load = data_scope._load_dept_rows

        def counting_build(user, **kwargs):
            builds.append(getattr(user, "id", None))
            return original_build(user, **kwargs)

        def counting_load():
            dept_loads.append(1)
            return original_load()

        with self.app.test_request_context("/"):
            self._login(self.u_gm)
            with mock.patch.object(data_scope, "build_permission_context",
                                   side_effect=counting_build), \
                    mock.patch.object(data_scope, "_load_dept_rows",
                                      side_effect=counting_load), \
                    _select_counter() as statements:
                for _ in range(11):
                    scope_compat.apply_scope(Customer.query, Customer)

            self.assertEqual(len(builds), 1,
                             f"同一请求内应只构造一次上下文，实际 {len(builds)} 次")
            self.assertEqual(len(dept_loads), 1,
                             f"同一请求内应只查一次 depts，实际 {len(dept_loads)} 次")
            dept_selects = [s for s in statements if "from depts" in s.lower()]
            self.assertEqual(len(dept_selects), 1,
                             f"depts SELECT 应为 1 条，实际 {len(dept_selects)} 条")
            # 结果仍是总经理的全量。
            self.assertEqual(self.visible_nos(), self._nos("C1", "C2", "C3"))

    def test_switch_login_within_same_request_does_not_mix_cache(self):
        """同一 request 内反复切换登录人：缓存键按 (user_id, dept_id) 隔离。"""
        with self.app.test_request_context("/"):
            self._login(self.u_gm)
            self.assertEqual(self.visible_nos(), self._nos("C1", "C2", "C3"))

            self._login(self.u_staff_a)
            self.assertEqual(self.visible_nos(), self._nos("C1", "C3"),
                             "员工甲只应看到本部门（甲部）与本人负责的客户")

            self._login(self.u_staff_b)
            self.assertEqual(self.visible_nos(), self._nos("C2", "C3"),
                             "员工乙只应看到本部门（乙部）与本人负责的客户")

            self._login(self.u_gm)
            self.assertEqual(self.visible_nos(), self._nos("C1", "C2", "C3"),
                             "切回总经理后不得沿用员工甲的缓存")

            # 键里同时含 user_id 与 dept_id：三个登录人各一份，互不覆盖。
            self.assertEqual(set(scope_compat._request_cache()), {
                (self.u_gm.id, self.d_a.id),
                (self.u_staff_a.id, self.d_a.id),
                (self.u_staff_b.id, self.d_b.id),
            })

    def test_switch_login_across_requests_same_app_context(self):
        """同一 app_context 内连续多个 request_context：跨请求不串号。"""
        expectations = [
            (self.u_gm, self._nos("C1", "C2", "C3")),
            (self.u_staff_a, self._nos("C1", "C3")),
            (self.u_staff_b, self._nos("C2", "C3")),
            (self.u_gm, self._nos("C1", "C2", "C3")),
        ]
        for user, expected in expectations:
            with self.app.test_request_context("/"):
                self._login(user)
                self.assertEqual(self.visible_nos(), expected,
                                 f"{user.username} 在新请求里取到了串号的缓存")
                # 新请求只有自己这一份缓存，上一请求的桶不会带过来。
                self.assertEqual(
                    set(scope_compat._request_cache()),
                    {(user.id, user.dept_id)},
                    "新请求应使用独立的缓存桶（跨请求不缓存/不串号）")

    def test_without_request_context_builds_fresh_each_time(self):
        """无请求上下文（CLI / 后台任务）：不抛错、不缓存、也不复用旧缓存。"""
        builds = []
        original_build = data_scope.build_permission_context

        def counting_build(user, **kwargs):
            builds.append(user)
            return original_build(user, **kwargs)

        with mock.patch.object(data_scope, "build_permission_context",
                               side_effect=counting_build):
            first = scope_compat.apply_scope(Customer.query, Customer).count()
            second = scope_compat.apply_scope(Customer.query, Customer).count()

        self.assertEqual(first, 0)
        self.assertEqual(second, 0)
        self.assertEqual(len(builds), 2,
                         f"无请求上下文时每次都该现场构造，实际 {len(builds)} 次")
        self.assertIsNone(scope_compat._request_cache(),
                          "无请求上下文时不应使用请求缓存")

    def test_grant_change_takes_effect_on_next_request(self):
        """同一请求内不重复查库；权限点变更在下一请求生效。"""
        grant = PermissionGrant.query.filter_by(
            subject_type="user", subject_id=self.u_staff_a.id,
            permission_code=GRANT_CODE).first()

        try:
            with self.app.test_request_context("/"):
                self._login(self.u_staff_a)
                first = scope_compat._cached_entry()
                self.assertFalse(first.ctx.has_grant(GRANT_CODE),
                                 "夹具里员工甲不应预先拥有该授权点")

                # 同一请求内新增授权点：缓存命中，不重新查库（有意设计）。
                db.session.add(PermissionGrant(
                    subject_type="user", subject_id=self.u_staff_a.id,
                    permission_code=GRANT_CODE, enabled=True,
                ))
                db.session.commit()
                again = scope_compat._cached_entry()
                self.assertIs(again, first, "同一请求内应命中同一份缓存")
                self.assertFalse(again.ctx.has_grant(GRANT_CODE),
                                 "同一请求内不重复查库，授权点不应立刻生效")

            # 下一次请求：重新构造上下文，授权点生效（跨请求不缓存）。
            with self.app.test_request_context("/"):
                self._login(self.u_staff_a)
                refreshed = scope_compat._cached_entry()
                self.assertIsNot(refreshed, first, "新请求应重建缓存")
                self.assertTrue(refreshed.ctx.has_grant(GRANT_CODE),
                                "权限点变更应在下一次请求生效")
        finally:
            PermissionGrant.query.filter_by(
                subject_type="user", subject_id=self.u_staff_a.id,
                permission_code=GRANT_CODE).delete(synchronize_session=False)
            db.session.commit()


if __name__ == "__main__":
    unittest.main(verbosity=2)
