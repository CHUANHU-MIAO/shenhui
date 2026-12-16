"""PK-03 部门负责人字段 + 部门树工具（施工包-权限与数据范围-V1.3 §PK-03）。

覆盖四组：

1. **纯领域（不连库）**：`domain/dept_tree.py` 的
   `descendant_ids` / `ancestor_ids` / `is_in_subtree`；单层 / 多层 / 环 /
   自引用 / 不存在部门 / 空值；行列表与 `{id: parent_id}` 映射两种入参；
   **缓存不带数据范围**（同一 `DeptTree` 复用不同起始部门不互相污染）；
   深度上限兜底。
2. **负责人权限矩阵（连库 + HTTP）**：员工与部门经理 → 列表页 403、写入 403
   且**零写库**（`depts.leader_id` 不变、`op_logs` 不增行）；总经理与超管 →
   列表页 200、写入生效并写 `op_logs`。
3. **单负责人约束**：`depts.leader_id` 单值列（一列、一张表），同一部门改指派
   是**覆盖**而不是新增行；同一人可以负责多个部门（不是唯一索引）。
4. **迁移三态（真实 alembic）**：空库 `upgrade head`；
   create_all 库（结构已到 head、FK 是 PG 自动命名、无版本表）走
   `prepare_database()` 的 stamp 路径且不重复挂外键；`downgrade -1` 后重新
   `upgrade head`；`versioning` 登记（HEAD_REVISION / 幂等名单 / IF NOT EXISTS）。

HTTP 夹具刻意**不**在类上常驻 app context（`tests/test_roles_perm_ui.py` 同一口径）：
flask_login 把当前用户缓存在 `g`，而 `g` 属于 app context；若整个类共用一个
app context，第二个客户端的请求会拿到上一个请求缓存的用户，权限矩阵就会被测错。

库名固定 ``runtime_dept_leader_tree``（D25：一个文件一个库，本文件会执行
alembic downgrade 与 drop schema，与别的测试共享库会互相影响）。
建库：``python scripts\\create_test_dbs.py``（幂等；本文件不使用 setdefault）。
"""
import re
import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_dept_leader_tree")  # 硬赋值，禁止 setdefault（D25）
sys.path.insert(0, str(ROOT / "shenhui_app"))

from alembic import command  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app import create_app, init_db  # noqa: E402
from config import (  # noqa: E402
    DEPT_MANAGER, GENERAL_MANAGER, STAFF, SUPER_ADMIN,
)
from domain import dept_tree  # noqa: E402
from extensions import db  # noqa: E402
from migrations import versioning  # noqa: E402
from models import (  # noqa: E402
    Dept, OpLog, Permission, Role, User, USER_STATUS_ACTIVE, USER_STATUS_FROZEN,
)

PREVIOUS_REVISION = "0010_dept_customer_segment"
LEADER_FK_NAME = "fk_depts_leader_id_users"
LEADER_INDEX_NAME = "ix_depts_leader_id"


# ---------------------------------------------------------------- 1. 纯领域


class TestDeptTreeDomain(unittest.TestCase):
    """`domain/dept_tree.py`：不触库、不触 HTTP。"""

    # 多层：1 → 2 → {3, 4}; 5 独立; 6 的父不存在（悬空，按顶级处理）
    ROWS = [
        {"id": 1, "parent_id": None},
        {"id": 2, "parent_id": 1},
        {"id": 3, "parent_id": 2},
        {"id": 4, "parent_id": 2},
        {"id": 5, "parent_id": None},
        {"id": 6, "parent_id": 99},
    ]
    MAP = {1: None, 2: 1, 3: 2, 4: 2, 5: None, 6: 99}

    def test_01_single_layer(self):
        tree = {1: None, 2: 1, 3: 1}
        self.assertEqual(dept_tree.descendant_ids(1, tree), {1, 2, 3})
        self.assertEqual(dept_tree.descendant_ids(2, tree), {2})
        self.assertEqual(dept_tree.ancestor_ids(2, tree), [1])
        self.assertEqual(dept_tree.ancestor_ids(1, tree), [])
        self.assertTrue(dept_tree.is_in_subtree(2, 1, tree))
        self.assertFalse(dept_tree.is_in_subtree(1, 2, tree))

    def test_02_multi_layer_from_rows_and_mapping(self):
        """行列表与 {id: parent_id} 映射必须给出同一答案（入参两种口径）。"""
        by_map = dept_tree.descendant_ids(1, self.MAP)
        by_rows = dept_tree.descendant_ids(1, self.ROWS)
        self.assertEqual(by_map, {1, 2, 3, 4})
        self.assertEqual(by_rows, by_map)
        self.assertEqual(dept_tree.ancestor_ids(3, self.ROWS), [2, 1])
        # 悬空 parent_id（99 不在快照里）按顶级处理，但仍可单独查询自己
        self.assertEqual(dept_tree.descendant_ids(6, self.ROWS), {6})
        self.assertEqual(dept_tree.root_ids(self.ROWS), {1, 5, 6})

    def test_03_tuple_and_object_rows(self):
        class Row:
            def __init__(self, dept_id, parent_id):
                self.id, self.parent_id = dept_id, parent_id

        objects = [Row(1, None), Row(2, 1), Row(3, 2)]
        tuples = [(1, None), (2, 1), (3, 2)]
        self.assertEqual(dept_tree.descendant_ids(1, objects), {1, 2, 3})
        self.assertEqual(dept_tree.descendant_ids(1, tuples), {1, 2, 3})

    def test_04_cycle_and_self_reference_raise(self):
        """环与自引用都抛错，不静默截断（截断会把部门悄悄排除出范围）。"""
        cycle = {1: 2, 2: 3, 3: 1}
        with self.assertRaises(dept_tree.DeptTreeCycleError):
            dept_tree.descendant_ids(1, cycle)
        with self.assertRaises(dept_tree.DeptTreeCycleError):
            dept_tree.ancestor_ids(1, cycle)
        with self.assertRaises(dept_tree.DeptTreeCycleError):
            dept_tree.descendant_ids(7, {7: 7})

    def test_05_unknown_department_and_empty_input(self):
        """不存在部门 → 空集（fail-closed）；空输入 → 空集，不抛异常。"""
        self.assertEqual(dept_tree.descendant_ids(42, self.MAP), set())
        self.assertEqual(dept_tree.ancestor_ids(42, self.MAP), [])
        self.assertFalse(dept_tree.is_in_subtree(42, 1, self.MAP))
        self.assertEqual(dept_tree.descendant_ids(None, self.MAP), set())
        self.assertEqual(dept_tree.descendant_ids(1, None), set())
        self.assertEqual(dept_tree.build_parent_map([]), {})
        self.assertEqual(dept_tree.descendant_ids(1, {}), set())

    def test_06_null_parent_values_are_roots(self):
        """空值（None / "" / 0）都当成顶级，不产生父子边。"""
        tree = {1: None, 2: "", 3: 0, 4: 1}
        self.assertEqual(dept_tree.root_ids(tree), {1, 2, 3})
        self.assertEqual(dept_tree.descendant_ids(1, tree), {1, 4})

    def test_07_depth_limit_is_enforced(self):
        deep = {i: (i - 1 if i > 1 else None) for i in range(1, 90)}
        self.assertEqual(len(dept_tree.descendant_ids(1, deep, max_depth=90)), 89)
        with self.assertRaises(dept_tree.DeptTreeDepthError):
            dept_tree.descendant_ids(1, deep, max_depth=10)
        self.assertTrue(dept_tree.MAX_DEPTH >= 16)

    def test_08_cache_does_not_carry_data_scope(self):
        """缓存口径：同一棵树的重复查询互不污染，也不记住"上次的范围"。

        反例（本用例要钉住的）：若实现把第一次 `descendant_ids(2)` 的结果缓存成
        "整棵树的可见集合"，第二次用别的起始部门就会拿到错误答案；
        若把数据范围塞进缓存，则换个范围的调用方会拿到上一个范围的结果。
        """
        tree = dept_tree.DeptTree(self.ROWS)
        first = tree.descendant_ids(1)
        second = tree.descendant_ids(2)
        self.assertEqual(first, frozenset({1, 2, 3, 4}))
        self.assertEqual(second, frozenset({2, 3, 4}))
        # 再查一次必须与第一次一致（缓存命中也不能变形）
        self.assertEqual(tree.descendant_ids(1), first)
        self.assertEqual(tree.descendant_ids(2), second)
        # 缓存只装"树"，不带范围：调用方施加范围是调用方的事
        scoped = set(tree.descendant_ids(1)) & {2, 3}
        self.assertEqual(scoped, {2, 3})
        self.assertEqual(tree.descendant_ids(1), first, "外部求交不得改写缓存")
        # 父指针快照是副本：改入参映射不影响已建好的树
        source = dict(self.MAP)
        snapshot = dept_tree.DeptTree(source)
        source[4] = None
        self.assertEqual(snapshot.descendant_ids(1), frozenset({1, 2, 3, 4}))

    def test_09_module_imports_nothing_from_flask_or_models(self):
        """依赖单向（AGENTS §2）：domain 不得 import models / flask / sqlalchemy。"""
        source = (ROOT / "shenhui_app" / "domain" / "dept_tree.py").read_text(
            encoding="utf-8")
        forbidden = re.findall(
            r"^\s*(?:from|import)\s+(models|flask|sqlalchemy)\b",
            source, flags=re.MULTILINE)
        self.assertEqual(forbidden, [],
                         f"domain/dept_tree.py 不得引用 {forbidden}")


# ---------------------------------------------------------------- 2/3. 连库


class LeaderBase(unittest.TestCase):
    """共享库夹具：每个用例自己造部门/账号，全部以 id 跨 app context 传递。"""

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        with cls.app.app_context():
            init_db()
            cls.roles = {r.name: r.id for r in Role.query.all()}
            # init_db 建的 admin 带「首登强制改密」标记，会让所有请求被 302 到
            # 改密页（web/hooks.force_password_change），先清掉（同其它测试）。
            admin = User.query.filter_by(username="admin").first()
            admin.must_change_password = False
            db.session.commit()

    def setUp(self):
        with self.app.app_context():
            db.session.rollback()
            self._cleanup()
            db.session.commit()

    def tearDown(self):
        with self.app.app_context():
            db.session.rollback()

    def _cleanup(self):
        """只清本文件造的数据（前缀 PK03），不动夹具部门/账号。

        调用方必须已在 app context 内。
        """
        depts = Dept.query.filter(Dept.name.like("PK03-%")).all()
        dept_ids = [dept.id for dept in depts]
        users = User.query.filter(User.username.like("pk03%")).all()
        for dept in depts:
            dept.leader_id = None
        db.session.flush()
        if dept_ids:
            Permission.query.filter(Permission.dept_id.in_(dept_ids)).delete(
                synchronize_session=False)
        # 2026-12-16：user_roles.user_id 外键无级联，删账号先清分配行
        from models import UserRole as _UR, Employee as _Emp
        _UR.query.filter(_UR.user_id.in_(
            [u.id for u in users] or [0])).delete(synchronize_session=False)
        for user in users:
            _Emp.query.filter_by(employee_no=user.username).delete(
                synchronize_session=False)
            OpLog.query.filter_by(object_id=user.username).delete(
                synchronize_session=False)
            db.session.delete(user)
        for dept in depts:
            OpLog.query.filter_by(object_id=dept.name).delete(
                synchronize_session=False)
            db.session.delete(dept)
        db.session.flush()

    # ---------------------------------------------------------- 造数（返回 id）

    def make_dept(self, name, parent_id=None):
        with self.app.app_context():
            dept = Dept(name=f"PK03-{name}", sort=900, dept_type="sales",
                        parent_id=parent_id)
            db.session.add(dept)
            db.session.commit()
            return dept.id

    def make_user(self, role_name, *, dept_id=None, status=USER_STATUS_ACTIVE,
                  name="负责人"):
        with self.app.app_context():
            user = User(
                username="pk03" + uuid.uuid4().hex[:10],
                real_name=name,
                dept_id=dept_id,
                role_id=self.roles.get(role_name),
                password_hash="x",
                status=status,
            )
            db.session.add(user)
            db.session.commit()
            return user.id

    def login(self, user_id):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(user_id)
            sess["_fresh"] = True
        return client

    def leader_of(self, dept_id):
        with self.app.app_context():
            return db.session.get(Dept, dept_id).leader_id

    def dept_name(self, dept_id):
        with self.app.app_context():
            return db.session.get(Dept, dept_id).name

    def log_count(self):
        with self.app.app_context():
            return OpLog.query.count()

    def last_log(self):
        with self.app.app_context():
            return OpLog.query.order_by(OpLog.id.desc()).first()

    def admin_id(self):
        with self.app.app_context():
            return User.query.filter_by(username="admin").first().id


class TestLeaderPermissionMatrix(LeaderBase):
    """负责人维护入口的角色矩阵：员工/部门经理 403 且零写库；总经理/超管放行。"""

    def _matrix(self, role_name):
        dept_id = self.make_dept(f"矩阵{role_name}")
        actor_id = self.make_user(role_name, dept_id=dept_id, name=f"{role_name}本人")
        target_id = self.make_user(STAFF, dept_id=dept_id, name="候选负责人")
        return self.login(actor_id), dept_id, target_id

    def test_01_staff_is_forbidden_and_writes_nothing(self):
        client, dept_id, target_id = self._matrix(STAFF)
        self.assertEqual(client.get("/admin/dept-leaders").status_code, 403)
        before_logs = self.log_count()
        resp = client.post(f"/admin/depts/{dept_id}/leader",
                           data={"leader_id": str(target_id)})
        self.assertEqual(resp.status_code, 403)
        self.assertIsNone(self.leader_of(dept_id), "员工不得写部门负责人")
        self.assertEqual(self.log_count(), before_logs, "403 不得留痕（没发生写操作）")

    def test_02_dept_manager_is_forbidden_even_with_matrix_edit(self):
        """部门经理即使矩阵 dept:edit 打开也不能指派负责人（防自我扩范围）。"""
        client, dept_id, target_id = self._matrix(DEPT_MANAGER)
        # 刻意把矩阵 dept:view / dept:edit 都打开：角色闸门必须自己挡住经理
        with self.app.app_context():
            for action in ("view", "edit"):
                row = Permission.query.filter_by(
                    dept_id=dept_id, module="dept", action=action).first()
                if row is None:
                    row = Permission(dept_id=dept_id, module="dept", action=action)
                    db.session.add(row)
                row.allowed = True
            db.session.commit()
        self.assertEqual(client.get("/admin/dept-leaders").status_code, 403)
        before_logs = self.log_count()
        resp = client.post(f"/admin/depts/{dept_id}/leader",
                           data={"leader_id": str(target_id)})
        self.assertEqual(resp.status_code, 403)
        self.assertIsNone(self.leader_of(dept_id))
        self.assertEqual(self.log_count(), before_logs)

    def test_03_general_manager_can_open_and_assign(self):
        """2026-12-16 客户决策：负责人页下线（与部门经理角色统一）。

        GET /admin/dept-leaders 现在 302 重定向到 /admin/departments；
        set_dept_leader 服务端路由保留（存量兼容），总经理仍可指派。
        """
        client, dept_id, target_id = self._matrix(GENERAL_MANAGER)
        page = client.get("/admin/dept-leaders")
        self.assertEqual(page.status_code, 302)
        self.assertEqual(page.headers["Location"], "/admin/departments")

        before_logs = self.log_count()
        resp = client.post(f"/admin/depts/{dept_id}/leader",
                           data={"leader_id": str(target_id),
                                 "origin": "admin.dept_leaders_page"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.leader_of(dept_id), target_id)
        self.assertEqual(self.log_count(), before_logs + 1, "变更必须写 op_logs")
        log = self.last_log()
        self.assertEqual(log.action, "设置部门负责人")
        self.assertEqual(log.object_type, "部门")
        self.assertEqual(log.object_id, self.dept_name(dept_id))
        self.assertIn("→", log.detail)

    def test_04_super_admin_can_assign_and_clear(self):
        """2026-12-16 客户决策：负责人页下线；指派 API 保留但页面不暴露。"""
        client, dept_id, target_id = self._matrix(SUPER_ADMIN)
        self.assertEqual(client.get("/admin/dept-leaders").status_code, 302)
        # /admin 现为账号管理页，不再渲染负责人区块（deptLeaders id 已移除）
        home = client.get("/admin").get_data(as_text=True)
        self.assertNotIn('id="deptLeaders"', home,
                         "账号管理页不应再暴露部门负责人指派区块")
        self.assertEqual(client.post(
            f"/admin/depts/{dept_id}/leader",
            data={"leader_id": str(target_id)}).status_code, 302)
        self.assertEqual(self.leader_of(dept_id), target_id)

        # 清空 = 撤销指派（NULL，不猜默认负责人）
        self.assertEqual(client.post(
            f"/admin/depts/{dept_id}/leader",
            data={"leader_id": ""}).status_code, 302)
        self.assertIsNone(self.leader_of(dept_id))

    def test_05_frozen_account_rejected(self):
        client, dept_id, _ = self._matrix(GENERAL_MANAGER)
        frozen_id = self.make_user(STAFF, status=USER_STATUS_FROZEN, name="冻结账号")
        resp = client.post(f"/admin/depts/{dept_id}/leader",
                           data={"leader_id": str(frozen_id)})
        self.assertEqual(resp.status_code, 302)
        self.assertIsNone(self.leader_of(dept_id), "冻结账号不能担任负责人")

    def test_06_unknown_account_and_bad_param_rejected(self):
        client, dept_id, _ = self._matrix(GENERAL_MANAGER)
        self.assertEqual(client.post(f"/admin/depts/{dept_id}/leader",
                                     data={"leader_id": "999999"}).status_code, 302)
        self.assertIsNone(self.leader_of(dept_id))
        self.assertEqual(client.post(f"/admin/depts/{dept_id}/leader",
                                     data={"leader_id": "abc"}).status_code, 302)
        self.assertIsNone(self.leader_of(dept_id))
        self.assertEqual(client.post("/admin/depts/999999/leader",
                                     data={"leader_id": ""}).status_code, 404)

    def test_07_origin_is_whitelisted(self):
        """返回页白名单：外部 origin 一律回落 /admin（不开放重定向）。"""
        client, dept_id, target_id = self._matrix(SUPER_ADMIN)
        resp = client.post(f"/admin/depts/{dept_id}/leader",
                           data={"leader_id": str(target_id),
                                 "origin": "https://evil.example/x"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers["Location"], "/admin")

    def test_08_anonymous_redirected_to_login(self):
        dept_id = self.make_dept("匿名")
        with self.app.test_client() as anon:
            self.assertIn(anon.get("/admin/dept-leaders").status_code, (302, 401))
            self.assertIn(anon.post(f"/admin/depts/{dept_id}/leader",
                                    data={"leader_id": ""}).status_code, (302, 401))


class TestSingleLeaderContract(LeaderBase):
    """一个部门一个负责人（客户 2026-12-08 裁定）：单值列、覆盖写、非唯一。"""

    def test_01_column_is_single_nullable_integer_with_fk(self):
        with self.app.app_context():
            rows = db.session.execute(text(
                "SELECT table_name, data_type, is_nullable FROM information_schema.columns "
                "WHERE column_name = 'leader_id'"
            )).fetchall()
            fk_count = db.session.execute(text(
                "SELECT count(*) FROM pg_constraint c "
                "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey) "
                "WHERE c.contype = 'f' AND c.conrelid = 'depts'::regclass "
                "  AND c.confrelid = 'users'::regclass AND a.attname = 'leader_id'"
            )).scalar()
            index_names = set(db.session.execute(text(
                "SELECT indexname FROM pg_indexes WHERE tablename = 'depts'"
            )).scalars())
        self.assertEqual([r[0] for r in rows], ["depts"],
                         "负责人只能挂在 depts 一张表的单值列上，不得另起关联表")
        self.assertEqual(rows[0][1], "integer")
        self.assertEqual(rows[0][2], "YES", "可空：未指派 = NULL")
        self.assertEqual(fk_count, 1, "外键有且只有一条")
        self.assertIn(LEADER_INDEX_NAME, index_names, "普通索引（非唯一）")
        # 唯一索引会拦住"同一人负责多个部门"，必须不存在（见 0011 的说明）
        self.assertFalse(
            [name for name in index_names if name.startswith("ux_depts_leader")],
            f"负责人列不得有唯一索引：{sorted(index_names)}")

    def test_02_reassign_overwrites_single_value(self):
        dept_id = self.make_dept("覆盖")
        other_id = self.make_dept("覆盖兄弟")
        first_id = self.make_user(STAFF, dept_id=dept_id, name="第一任")
        second_id = self.make_user(STAFF, dept_id=dept_id, name="第二任")
        client = self.login(self.admin_id())

        client.post(f"/admin/depts/{dept_id}/leader",
                    data={"leader_id": str(first_id)})
        self.assertEqual(self.leader_of(dept_id), first_id)
        # 同一个人可以负责多个部门（单值列的兄弟关系，不是"一人一部门"）
        client.post(f"/admin/depts/{other_id}/leader",
                    data={"leader_id": str(first_id)})
        self.assertEqual(self.leader_of(other_id), first_id)

        client.post(f"/admin/depts/{dept_id}/leader",
                    data={"leader_id": str(second_id)})
        with self.app.app_context():
            count = db.session.execute(text(
                "SELECT count(*) FROM depts WHERE id = :did AND leader_id IS NOT NULL"
            ), {"did": dept_id}).scalar()
        self.assertEqual(self.leader_of(dept_id), second_id, "改指派是覆盖，不是新增")
        self.assertEqual(count, 1)


# ---------------------------------------------------------------- 4. 迁移


class TestLeaderMigration(unittest.TestCase):
    """真实 alembic：空库 upgrade head / create_all 库 stamp 路径 / 回滚往返。

    本类会 **drop 整个 schema**（模拟空库）并执行 downgrade，务必单独一个库。
    """

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        cls._ctx = cls.app.app_context()
        cls._ctx.push()
        try:
            init_db()
        except Exception:
            db.session.remove()
            cls._ctx.pop()
            raise

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        cls._ctx.pop()

    # ---------------------------------------------------------- 助手

    def current_revision(self):
        with db.engine.connect() as connection:
            return versioning._read_revision(connection)

    def drop_everything(self):
        """模拟空库：整个 public schema 删掉重建（视图随 CASCADE 一起走）。

        A1 删除合同/应收模块后，当前 ``db.metadata`` 不再含 invoices/contracts
        等旧表，而 0001 baseline 仍会建它们——只按 metadata 删表会残留旧模块表，
        导致空库 `upgrade head` 时 0001 撞 DuplicateTable。因此改为整 schema
        重建，任何来源的残留都清干净。
        """
        db.session.remove()
        with db.engine.begin() as conn:
            conn.execute(text("DROP SCHEMA public CASCADE"))
            conn.execute(text("CREATE SCHEMA public"))
        db.session.remove()

    def structure(self):
        with db.engine.connect() as conn:
            columns = conn.execute(text(
                "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
                "WHERE table_name = 'depts' AND column_name = 'leader_id'"
            )).fetchall()
            fk_count = conn.execute(text(
                "SELECT count(*) FROM pg_constraint c "
                "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey) "
                "WHERE c.contype = 'f' AND c.conrelid = 'depts'::regclass "
                "  AND c.confrelid = 'users'::regclass AND a.attname = 'leader_id'"
            )).scalar()
            indexes = set(conn.execute(text(
                "SELECT indexname FROM pg_indexes WHERE tablename = 'depts'"
            )).scalars())
        return columns, fk_count, indexes

    # ---------------------------------------------------------- 用例

    def test_01_empty_database_upgrade_head(self):
        """路径一：空库 `upgrade head`（0001 → 0011 全链）。"""
        self.drop_everything()
        report = versioning.prepare_database()
        self.assertEqual(report.action, "upgrade")
        self.assertEqual(report.previous_revision, None)
        self.assertEqual(self.current_revision(), versioning.HEAD_REVISION)
        columns, fk_count, indexes = self.structure()
        self.assertEqual(len(columns), 1, "空库升级后必须有 depts.leader_id")
        self.assertEqual(columns[0][1], "integer")
        self.assertEqual(columns[0][2], "YES")
        self.assertEqual(fk_count, 1)
        self.assertIn(LEADER_INDEX_NAME, indexes)

    def test_02_head_is_idempotent(self):
        versioning.prepare_database()
        report = versioning.prepare_database()
        self.assertEqual(self.current_revision(), versioning.HEAD_REVISION)
        self.assertIn("已在 head", report.message)
        _, fk_count, _ = self.structure()
        self.assertEqual(fk_count, 1, "重复 upgrade 不得重复挂外键")

    def test_03_create_all_library_stamp_path(self):
        """路径二：create_all 库（结构已到 head、外键是 PG 自动命名、无版本表）。

        `prepare_database()` 必须走 stamp 锚点 + upgrade head，且因为 0011 按
        「列上是否已有外键」判重，不能在自动命名的外键旁再挂一条。
        """
        versioning.prepare_database()
        db.session.remove()
        with db.engine.begin() as conn:
            # 还原成 create_all 会建出来的样子：PG 自动命名的外键 + 无版本表
            conn.execute(text("ALTER TABLE depts DROP CONSTRAINT IF EXISTS "
                              f"{LEADER_FK_NAME}"))
            conn.execute(text(f"DROP INDEX IF EXISTS {LEADER_INDEX_NAME}"))
            conn.execute(text("ALTER TABLE depts DROP COLUMN IF EXISTS leader_id"))
            conn.execute(text("ALTER TABLE depts ADD COLUMN leader_id INTEGER"))
            conn.execute(text("ALTER TABLE depts ADD CONSTRAINT depts_leader_id_fkey "
                              "FOREIGN KEY (leader_id) REFERENCES users (id)"))
            conn.execute(text(f"CREATE INDEX {LEADER_INDEX_NAME} ON depts (leader_id)"))
            conn.execute(text("DROP TABLE alembic_version"))
        self.assertIsNone(self.current_revision(), "前置：库变成未版本化")

        report = versioning.prepare_database()

        self.assertEqual(report.action, "stamp_head")
        self.assertEqual(report.previous_revision, None)
        self.assertEqual(self.current_revision(), versioning.HEAD_REVISION)
        columns, fk_count, indexes = self.structure()
        self.assertEqual(len(columns), 1)
        self.assertEqual(fk_count, 1,
                         "create_all 库上的自动命名外键必须被识别，不能重复挂第二条")
        self.assertIn(LEADER_INDEX_NAME, indexes)

    def test_04_downgrade_then_upgrade_roundtrip(self):
        """路径三：`downgrade -1` → 再 `upgrade head`。"""
        versioning.prepare_database()
        # 降级前造一个负责人，验证降级确实丢列（数据丢失风险已在 0011 声明）
        with db.engine.begin() as conn:
            uid = conn.execute(text(
                "INSERT INTO users (username, real_name, password_hash, status, session_epoch) "
                "VALUES ('pk03mig', '迁移测试负责人', 'x', '启用', 0) RETURNING id"
            )).scalar()
            did = conn.execute(text(
                "INSERT INTO depts (name, sort, status, dept_type, segment) "
                "VALUES ('PK03-迁移测试部门', 901, '启用', 'sales', '未分类') RETURNING id"
            )).scalar()
            conn.execute(text("UPDATE depts SET leader_id = :uid WHERE id = :did"),
                         {"uid": uid, "did": did})
        db.session.remove()
        with db.engine.connect() as conn:
            self.assertEqual(conn.execute(text(
                "SELECT count(*) FROM depts WHERE leader_id IS NOT NULL")).scalar(), 1,
                "前置：库里有 1 个部门已指派负责人")

        command.downgrade(versioning._alembic_config(), PREVIOUS_REVISION)
        db.session.remove()
        self.assertEqual(self.current_revision(), PREVIOUS_REVISION)
        columns, fk_count, indexes = self.structure()
        self.assertEqual(columns, [], "downgrade 必须删掉 depts.leader_id")
        self.assertEqual(fk_count, 0)
        self.assertNotIn(LEADER_INDEX_NAME, indexes)

        report = versioning.prepare_database()
        self.assertEqual(report.action, "upgrade")
        self.assertIn("0011", report.message)
        self.assertEqual(self.current_revision(), versioning.HEAD_REVISION)
        columns, fk_count, indexes = self.structure()
        self.assertEqual(len(columns), 1, "重新升级必须把列加回来")
        self.assertEqual(fk_count, 1)
        self.assertIn(LEADER_INDEX_NAME, indexes)
        with db.engine.connect() as conn:
            assigned = conn.execute(text(
                "SELECT count(*) FROM depts WHERE leader_id IS NOT NULL")).scalar()
        self.assertEqual(assigned, 0, "降级丢数据：重新升级后一律回到 NULL（不猜）")

    def test_05_versioning_registration(self):
        """守卫：**当前 head** 已登记为幂等、锚点不变、链上只有一个 head。

        断言对象是「head 对应的那个模块」而不是写死的 0011 —— 否则每加一个迁移
        这条守卫都会红（2026-12-08 实测踩到）。锚点之后的所有 revision 都必须
        可重入，所以这条守卫对**每个新 head** 都成立。
        """
        self.assertIn(versioning.HEAD_REVISION,
                      versioning.STAMP_SAFE_IDEMPOTENT_REVISIONS)
        self.assertEqual(versioning.STAMP_ANCHOR_REVISION,
                         "0006_customer_followup_v13", "锚点必须保持 0006")

        head_source = (ROOT / "shenhui_app" / "migrations" / "versions"
                       / f"{versioning.HEAD_REVISION}.py").read_text(encoding="utf-8")
        # 2026-12-16：head 可能是 DDL（IF NOT EXISTS）或 DML（NOT EXISTS 幂等）迁移
        self.assertTrue(
            "IF NOT EXISTS" in head_source or "NOT EXISTS" in head_source,
            "head 迁移必须幂等可重入（DDL: IF NOT EXISTS / DML: NOT EXISTS 守卫）")
        ddl_calls = re.findall(
            r"\bop\.(?:add_column|drop_column|alter_column|create_index|drop_index"
            r"|create_table|drop_table|create_foreign_key|execute)\s*\(",
            head_source)
        self.assertEqual(ddl_calls, [],
                         f"{versioning.HEAD_REVISION} 必须走原生幂等 SQL，"
                         f"不用 op.* DDL：{sorted(set(ddl_calls))}")

        # 0011 自身的契约（不要求它仍然是 head）——见下方 script.get_revision("0011_...") 断言

        # 迁移链仍然只有一个 head
        from alembic.script import ScriptDirectory

        script = ScriptDirectory.from_config(versioning._alembic_config())
        heads = script.get_heads()
        self.assertEqual(heads, [versioning.HEAD_REVISION])
        self.assertIsNotNone(script.get_revision("0011_dept_leader"),
                             "0011_dept_leader 不在迁移链上")


if __name__ == "__main__":
    unittest.main()
