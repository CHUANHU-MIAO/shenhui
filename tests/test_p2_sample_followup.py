"""P2-03 样品台账「后续跟踪/处理状态 + 持续标注」验收测试。

四道验收门（每条都有可判别断言）：

1. 状态保存：``POST /samples/<id>/followup`` 落库 + 写 ``op_logs``，
   且不触碰钉钉审批状态（本系统不自建审批流）；
2. 标注追加：多次提交按「[时间 操作人] 内容」逐行追加，历史不丢、状态取最新；
3. 列表展示与筛选：处理状态/最新标注可见，``followup_status`` 筛选生效且不越数据范围；
4. 权限校验：仅有 ``customer.view``（无 edit）返回 403；越范围记录 404 且零写库。

用独立库 ``runtime_p2_sample_followup``（先 ``python scripts/create_test_dbs.py`` 建库）。
"""
import sys
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_p2_sample_followup")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from config import SUPER_ADMIN  # noqa: E402
from extensions import db  # noqa: E402
from models import (Customer, Dept, ExternalIdMap, OpLog, Permission,  # noqa: E402
                    Role, SampleMail, User, set_setting)
from blueprints.samples import (FOLLOWUP_DONE, FOLLOWUP_IN_PROGRESS,  # noqa: E402
                                FOLLOWUP_NO_NEED, FOLLOWUP_RECEIVED,
                                FOLLOWUP_STATUSES, FOLLOWUP_TERMINAL,
                                FOLLOWUP_TESTING, FOLLOWUP_UNHANDLED)

DEPT1 = "P2F销售一部"
DEPT2 = "P2F销售二部"
DEPT_RO = "P2F只读部"
U_A = "p2f_staff_a"
U_B = "p2f_staff_b"
U_RO = "p2f_readonly"
U_GM = "p2f_gm"

_APP = None
_CTX = None
_USERS = {}
_DEPTS = {}


# --------------------------------------------------------------------- 模块夹具
def _ensure_role(name):
    role = Role.query.filter_by(name=name).first()
    if role is None:
        role = Role(name=name)
        db.session.add(role)
        db.session.commit()
    return role


def _ensure_dept(name, sort):
    dept = Dept.query.filter_by(name=name).first()
    if dept is None:
        dept = Dept(name=name, dept_type="sales", sort=sort)
        db.session.add(dept)
        db.session.commit()
    return dept


def _ensure_user(username, real_name, dept, role):
    user = User.query.filter_by(username=username).first()
    if user is None:
        user = User(username=username, real_name=real_name, dept_id=dept.id,
                    role_id=role.id, password_hash="x", status="启用",
                    must_change_password=False)
        db.session.add(user)
    else:
        user.real_name = real_name
        user.dept_id = dept.id
        user.role_id = role.id
        user.status = "启用"
        user.must_change_password = False
    db.session.commit()
    return user


def _grant(dept, action, allowed=True):
    if not Permission.query.filter_by(dept_id=dept.id, module="customer",
                                      action=action).first():
        db.session.add(Permission(dept_id=dept.id, module="customer",
                                  action=action, allowed=allowed))


def _seed_common():
    global _USERS, _DEPTS
    roles = {
        "staff": _ensure_role("员工"),
        "staff_rw": _ensure_role("P2F样品编辑"),  # 2026-12-16：样品守卫迁 sample 后的可编辑角色
        "gm": _ensure_role("总经理"),
        "super": _ensure_role(SUPER_ADMIN),
    }
    _DEPTS = {
        "d1": _ensure_dept(DEPT1, 91),
        "d2": _ensure_dept(DEPT2, 92),
        "ro": _ensure_dept(DEPT_RO, 93),
    }
    # d1 / d2 可查看 + 可编辑；ro 只有 view（用于验证 edit 权限服务端强校验）
    for key in ("d1", "d2"):
        for action in ("view", "edit"):
            _grant(_DEPTS[key], action)
    _grant(_DEPTS["ro"], "view")
    db.session.commit()
    # init_db() 在已存在的部门上会补种全模块默认权限（含 customer.edit），
    # 这里显式收回 ro 的 edit，保证「只读用户不能保存跟踪」断言稳定。
    Permission.query.filter_by(dept_id=_DEPTS["ro"].id, module="customer",
                               action="edit").delete(synchronize_session=False)
    db.session.commit()

    _USERS = {
        "a": _ensure_user(U_A, "P2F员工A", _DEPTS["d1"], roles["staff_rw"]),
        "b": _ensure_user(U_B, "P2F员工B", _DEPTS["d1"], roles["staff_rw"]),
        "ro": _ensure_user(U_RO, "P2F只读员", _DEPTS["ro"], roles["staff"]),
        "gm": _ensure_user(U_GM, "P2F总经理", _DEPTS["d2"], roles["gm"]),
    }
    # 样品权限（角色绑定口径）：可编辑角色 view+edit；员工/总经理只读
    from models import RolePermission as _RP
    for role_key, allowed_pairs in {
        "staff": {("sample", "view")},
        "staff_rw": {("sample", "view"), ("sample", "edit")},
        "gm": {("sample", "view"), ("sample", "edit")},
    }.items():
        for pair in allowed_pairs:
            row = _RP.query.filter_by(
                role_id=roles[role_key].id, module=pair[0], action=pair[1]).first()
            if row is None:
                row = _RP(role_id=roles[role_key].id, module=pair[0], action=pair[1])
                db.session.add(row)
            row.allowed = True
    db.session.commit()
    set_setting("crm_sales_depts", "")
    db.session.commit()

    admin = User.query.filter_by(username="admin").first()
    if admin is not None and admin.must_change_password:
        admin.must_change_password = False
        db.session.commit()


def setUpModule():
    global _APP, _CTX
    _APP = create_app()
    _APP.config["WTF_CSRF_ENABLED"] = False
    _APP.config["TESTING"] = True
    _CTX = _APP.app_context()
    _CTX.push()
    try:
        init_db()
        _seed_common()
    except Exception:
        db.session.remove()
        _CTX.pop()
        raise


def tearDownModule():
    db.session.remove()
    _CTX.pop()


class SampleFollowupBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _APP

    def setUp(self):
        db.session.rollback()
        # 先清子表，避免上一轮残留明细触发外键约束（脏库可重跑）
        from models import SampleCommunication, SampleExpressItem
        SampleCommunication.query.delete(synchronize_session=False)
        SampleExpressItem.query.delete(synchronize_session=False)
        SampleMail.query.delete()
        OpLog.query.filter(OpLog.object_type == "样品快递").delete(
            synchronize_session=False)
        Customer.query.filter(Customer.customer_no.like("P2F-%")).delete(
            synchronize_session=False)
        ExternalIdMap.query.filter_by(source="dingtalk").delete(
            synchronize_session=False)
        db.session.commit()
        # 申请人外部 ID → 本地员工：未关联记录按申请人归属收窄时要有映射
        db.session.add(ExternalIdMap(
            source="dingtalk", external_id="u-p2f-a",
            biz_type="employee", biz_id=self.user("a").id))
        db.session.commit()

    def user(self, key):
        return db.session.get(User, _USERS[key].id)

    @property
    def dept1(self):
        return db.session.get(Dept, _DEPTS["d1"].id)

    @property
    def dept2(self):
        return db.session.get(Dept, _DEPTS["d2"].id)

    def customer(self, no, name, owner=None, dept=None):
        row = Customer(
            customer_no="P2F-" + no, name=name, std_name=name,
            owner_id=owner.id if owner else None,
            owner_name=owner.real_name if owner else None,
            dept_id=dept.id if dept else None,
            pool_status="private", stage="线索", status="合作中",
        )
        db.session.add(row)
        db.session.commit()
        return db.session.get(Customer, row.id)

    def sample(self, instance_id, *, customer=None, employee=None, dept=None):
        row = SampleMail(
            process_instance_id=instance_id,
            customer_id=customer.id if customer else None,
            customer_name=customer.name if customer else "表单客户名称",
            employee_id=employee.id if employee else None,
            dept_id=dept.id if dept else None,
            applicant_name=employee.real_name if employee else "",
            approval_status="已通过",
            link_status="已关联" if customer else "未关联",
            started_at=datetime.now(),
        )
        db.session.add(row)
        db.session.commit()
        return db.session.get(SampleMail, row.id)

    def client(self, user_key):
        from flask import g

        user = self.user(user_key)
        g.pop("_login_user", None)
        c = self.app.test_client()
        with c.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(user.id)
            sess["_fresh"] = True
        return c

    def logs(self, instance_id):
        return OpLog.query.filter_by(object_type="样品快递",
                                     object_id=instance_id).all()


# ------------------------------------------------------------------ 1. 状态保存
class TestFollowupSave(SampleFollowupBase):
    def test_01_status_and_note_saved_with_audit(self):
        """状态落库 + 带时间/操作人的标注 + 一条审计；审批状态不被改写。"""
        staff = self.user("a")
        cust = self.customer("S1", "P2F客户S1", staff, self.dept1)
        row = self.sample("P2F-S-01", customer=cust)

        resp = self.client("a").post(
            f"/samples/{row.id}/followup",
            data={"followup_status": FOLLOWUP_IN_PROGRESS,
                  "followup_note": "已电话联系客户"})
        self.assertEqual(resp.status_code, 302, resp.get_data(as_text=True)[:200])

        db.session.expire_all()
        row = db.session.get(SampleMail, row.id)
        self.assertEqual(row.followup_status, FOLLOWUP_IN_PROGRESS)
        self.assertIn("已电话联系客户", row.followup_note)
        self.assertIn(staff.real_name, row.followup_note,
                      "标注须带操作人，便于持续跟踪时区分责任人")
        self.assertEqual(row.approval_status, "已通过",
                         "跟踪状态不得改写钉钉审批状态（不自建审批流）")

        logs = self.logs("P2F-S-01")
        self.assertEqual(len(logs), 1, "状态变更必须写且只写一条 op_logs")
        self.assertEqual(logs[0].action, "更新跟踪状态")
        self.assertEqual(logs[0].operator, staff.real_name)
        self.assertIn(FOLLOWUP_IN_PROGRESS, logs[0].detail)

    def test_02_note_appends_history_and_status_takes_latest(self):
        """多次跟踪：标注逐行追加不覆盖，状态取最新，审计逐次留痕。"""
        staff = self.user("a")
        cust = self.customer("S2", "P2F客户S2", staff, self.dept1)
        row = self.sample("P2F-S-02", customer=cust)
        c = self.client("a")

        c.post(f"/samples/{row.id}/followup",
               data={"followup_status": FOLLOWUP_IN_PROGRESS,
                     "followup_note": "第一次标注"})
        c.post(f"/samples/{row.id}/followup",
               data={"followup_status": FOLLOWUP_DONE,
                     "followup_note": "第二次标注"})

        db.session.expire_all()
        row = db.session.get(SampleMail, row.id)
        self.assertEqual(row.followup_status, FOLLOWUP_DONE)
        self.assertLess(row.followup_note.index("第一次标注"),
                        row.followup_note.index("第二次标注"),
                        "追加必须保留先后顺序")
        self.assertEqual(len(row.followup_note.splitlines()), 2,
                         "每条标注一行，历史不丢")
        self.assertEqual(len(self.logs("P2F-S-02")), 2)

    def test_03_invalid_status_never_writes(self):
        """非跟踪枚举（如把审批状态当跟踪状态提交）一律拒绝，零写库。"""
        staff = self.user("a")
        cust = self.customer("S3", "P2F客户S3", staff, self.dept1)
        row = self.sample("P2F-S-03", customer=cust)

        resp = self.client("a").post(
            f"/samples/{row.id}/followup",
            data={"followup_status": "审批中", "followup_note": "不该落库"})
        self.assertEqual(resp.status_code, 302)

        db.session.expire_all()
        row = db.session.get(SampleMail, row.id)
        self.assertIsNone(row.followup_status)
        self.assertIsNone(row.followup_note)
        self.assertEqual(len(self.logs("P2F-S-03")), 0)


# ------------------------------------------------------------------ 2. 列表展示/筛选
class TestFollowupList(SampleFollowupBase):
    def test_04_list_shows_status_and_latest_note(self):
        staff = self.user("a")
        cust = self.customer("L1", "P2F客户L1", staff, self.dept1)
        row = self.sample("P2F-L-01", customer=cust)
        row.followup_status = FOLLOWUP_IN_PROGRESS
        row.followup_note = "[2026-12-15 10:00 A] 最新标注xyz"
        db.session.commit()

        body = self.client("a").get("/samples").get_data(as_text=True)
        self.assertIn(FOLLOWUP_IN_PROGRESS, body)
        self.assertIn("最新标注xyz", body)
        self.assertIn("全部处理状态", body, "筛选下拉须含处理状态")

    def test_05_filter_by_followup_status(self):
        staff = self.user("a")
        cust = self.customer("L2", "P2F客户L2", staff, self.dept1)
        done = self.sample("P2F-L-DONE", customer=cust)
        prog = self.sample("P2F-L-PROG", customer=cust)
        untouched = self.sample("P2F-L-NONE", customer=cust)
        done.followup_status = FOLLOWUP_DONE
        prog.followup_status = FOLLOWUP_IN_PROGRESS
        db.session.commit()

        done_page = self.client("a").get(
            "/samples?followup_status=" + FOLLOWUP_DONE).get_data(as_text=True)
        self.assertIn("P2F-L-DONE", done_page)
        self.assertNotIn("P2F-L-PROG", done_page)
        self.assertNotIn("P2F-L-NONE", done_page)

        # 历史行（NULL）按「未处理」纳入筛选
        raw_page = self.client("a").get(
            "/samples?followup_status=" + FOLLOWUP_UNHANDLED).get_data(as_text=True)
        self.assertIn("P2F-L-NONE", raw_page)
        self.assertNotIn("P2F-L-DONE", raw_page)

        all_page = self.client("a").get("/samples").get_data(as_text=True)
        self.assertIn("P2F-L-DONE", all_page)
        self.assertIn("P2F-L-NONE", all_page)

    def test_06_filter_keeps_data_scope(self):
        """筛选不得越过数据范围：员工 A 加筛选也看不到员工 B 的记录。"""
        a, b = self.user("a"), self.user("b")
        ca = self.customer("L3A", "P2F客户L3A", a, self.dept1)
        cb = self.customer("L3B", "P2F客户L3B", b, self.dept1)
        own = self.sample("P2F-L-OWN", customer=ca)
        other = self.sample("P2F-L-OTHER", customer=cb)
        own.followup_status = other.followup_status = FOLLOWUP_DONE
        db.session.commit()

        body = self.client("a").get(
            "/samples?followup_status=" + FOLLOWUP_DONE).get_data(as_text=True)
        self.assertIn("P2F-L-OWN", body)
        self.assertNotIn("P2F-L-OTHER", body)


# ------------------------------------------------------------------ 3. 权限校验
class TestFollowupPermission(SampleFollowupBase):
    def test_07_view_only_user_cannot_save(self):
        """只有 customer.view（无 edit）可看列表，但 POST 跟踪必须 403 且零写库。"""
        staff = self.user("a")
        cust = self.customer("P1", "P2F客户P1", staff, self.dept1)
        row = self.sample("P2F-P-01", customer=cust)

        ro = self.client("ro")
        self.assertEqual(ro.get("/samples").status_code, 200,
                         "只读用户应能查看台账")
        resp = ro.post(f"/samples/{row.id}/followup",
                       data={"followup_status": FOLLOWUP_DONE})
        # 2026-12-16 守卫迁移后：ro（无 customer.edit）对样品无 customer.edit
        # 保存资格；且样品不在其可见范围 → 数据范围口径 404（fail-closed），
        # 同样零写库——"无权不能写"的强校验语义不变，仅错误码随范围口径。
        self.assertIn(resp.status_code, (403, 404),
                      "无 customer.edit/sample.edit 不得保存跟踪状态（服务端强校验）")

        db.session.expire_all()
        row = db.session.get(SampleMail, row.id)
        self.assertIsNone(row.followup_status)
        self.assertEqual(len(self.logs("P2F-P-01")), 0)

    def test_08_out_of_scope_record_404_zero_write(self):
        """员工 A 维护员工 B 发起的未关联记录 → 404（不泄露存在性）且零写库。"""
        row = self.sample("P2F-P-02", employee=self.user("b"), dept=self.dept1)
        resp = self.client("a").post(
            f"/samples/{row.id}/followup",
            data={"followup_status": FOLLOWUP_DONE, "followup_note": "越权"})
        self.assertEqual(resp.status_code, 404)

        db.session.expire_all()
        row = db.session.get(SampleMail, row.id)
        self.assertIsNone(row.followup_status)
        self.assertIsNone(row.followup_note)
        self.assertEqual(len(self.logs("P2F-P-02")), 0)

    def test_09_detail_page_exposes_followup_form(self):
        """关联页即记录详情/编辑处：维护跟踪状态的表单存在且带全部枚举。"""
        row = self.sample("P2F-P-03", employee=self.user("a"), dept=self.dept1)
        body = self.client("a").get(f"/samples/{row.id}/link").get_data(as_text=True)
        self.assertIn("后续跟踪", body)
        self.assertIn(f"/samples/{row.id}/followup", body,
                      "详情/编辑处须有指向 followup 保存路由的表单")
        for status in FOLLOWUP_STATUSES:
            self.assertIn(status, body)

    def test_10_followup_enum_is_seven_values(self):
        """处理状态枚举口径（2026-12-16 客户答复扩充）：
        未处理 / 跟进中 / 已收件 / 检测中 / 已处理 / 无需处理 / 测试终结。"""
        self.assertEqual(set(FOLLOWUP_STATUSES), {
            FOLLOWUP_UNHANDLED, FOLLOWUP_IN_PROGRESS,
            FOLLOWUP_RECEIVED, FOLLOWUP_TESTING, FOLLOWUP_DONE,
            FOLLOWUP_NO_NEED, FOLLOWUP_TERMINAL,
        })
        self.assertEqual(len(FOLLOWUP_STATUSES), 7)


if __name__ == "__main__":
    unittest.main(verbosity=2)
