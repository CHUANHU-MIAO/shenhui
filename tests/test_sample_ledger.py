"""W6-B / T2 样品快递台账与客户关联验收测试（V1.3 第十一章）。

覆盖八道验收门（每条都有可判别断言，不做「跑通即通过」）：

1. 幂等 upsert：同一 ``process_instance_id`` 重复投递只落一条；来源更新时间前进时
   **更新**（不是 skip），更新时间不前进才 skip，明细不重复。
2. 客户自动匹配：按名称模糊 + 地区线索命中唯一候选，回写 ``customer_id`` 与冗余
   ``customer_name``；匹配不上仍落库，``link_status='未关联'``，缺字段留空并标注。
3. 人工关联：``/samples/<sid>/link`` 回写客户与状态、写 ``op_logs``；不存在/越权
   客户一律拒绝且零写库。
4. 数据范围：台账列表与关联接口共用 ``customer_query``；员工/经理/总经理三身份；
   公共池客户任何身份都不得出现在台账。
5. 历史回溯：未跑通 / 已撤销 / 已终止的实例不纳入历史回溯；增量通道则照常落库。
6. 同步可靠性（D79）：单条失败不推进游标，下次重跑会重新拉取失败实例。
7. 7 天对账：生成 ``sample_reconcile_logs``；缺失条目列出，服务层与
   ``/samples/reconcile/<lid>/retry`` 都能补拉清零。
8. 交付开关：``SHENHUI_OFF_MODULES`` 含 ``sample`` 时 ``/samples`` 404，客户详情
   的寄样区块同步消失。

用独立库 ``runtime_t2_samples``（先 ``python scripts/create_test_dbs.py`` 建库）。
"""
import io
import json
import os
import sys
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

# 禁止 setdefault：setup_env 硬赋值库目录，并清掉外层 shell 的污染变量。
setup_env("runtime_t2_samples")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from config import SUPER_ADMIN  # noqa: E402
from domain import sample as rules  # noqa: E402
from domain.masterdata import name_key  # noqa: E402
from extensions import db  # noqa: E402
from sqlalchemy import inspect, text  # noqa: E402
from models import (Customer, Dept, ExternalIdMap, OpLog, Permission,  # noqa: E402
                    Role, SampleExpressItem, SampleMail, SampleReconcileLog,
                    SyncCheckpoint, SyncLog, User, set_setting)
from migrations import versioning  # noqa: E402
from services import dingtalk_client as client  # noqa: E402
from services import dingtalk_sync_service as svc  # noqa: E402
from services import sample_service  # noqa: E402
from utils.context_factory import build_permission_context  # noqa: E402
from utils.customer_duplicate import normalize_region  # noqa: E402

DEPT1 = "T2销售一部"
DEPT2 = "T2销售二部"
U_STAFF_A = "t2_staff_a"
U_STAFF_B = "t2_staff_b"
U_MANAGER = "t2_manager"
U_GM = "t2_gm"
PROC = "PROC-T2"

_APP = None
_CTX = None
_USERS = {}
_DEPTS = {}
_ROLES = {}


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
        db.session.commit()
    else:
        # 幂等自愈：重复跑不要被上一轮的脏身份影响
        user.real_name = real_name
        user.dept_id = dept.id
        user.role_id = role.id
        user.status = "启用"
        user.must_change_password = False
        db.session.commit()
    return user


def _seed_common():
    """角色/部门/账号/部门权限 + 同步设置，全部幂等。"""
    global _USERS, _DEPTS, _ROLES
    _ROLES = {
        "staff": _ensure_role("员工"),
        "manager": _ensure_role("部门经理"),
        "gm": _ensure_role("总经理"),
        "super": _ensure_role(SUPER_ADMIN),
    }
    _DEPTS = {
        "d1": _ensure_dept(DEPT1, 71),
        "d2": _ensure_dept(DEPT2, 72),
    }
    for dept in _DEPTS.values():
        for action in ("view", "edit"):
            if not Permission.query.filter_by(
                    dept_id=dept.id, module="customer", action=action).first():
                db.session.add(Permission(dept_id=dept.id, module="customer",
                                          action=action, allowed=True))
    # 2026-12-16：样品守卫从 customer 迁到 sample（角色绑定口径）——
    # 夹具给业务角色补 sample 绑定（等价于在角色管理里发布过样品权限），
    # 保持「本用例验证数据范围而非权限开关」的原意。
    from models import RolePermission as _RP
    for role in _ROLES.values():
        for action in ("view", "edit"):
            row = _RP.query.filter_by(role_id=role.id, module="sample",
                                      action=action).first()
            if row is None:
                row = _RP(role_id=role.id, module="sample", action=action)
                db.session.add(row)
            row.allowed = True
    db.session.commit()

    _USERS = {
        "a": _ensure_user(U_STAFF_A, "T2员工A", _DEPTS["d1"], _ROLES["staff"]),
        "b": _ensure_user(U_STAFF_B, "T2员工B", _DEPTS["d1"], _ROLES["staff"]),
        "manager": _ensure_user(U_MANAGER, "T2经理", _DEPTS["d1"], _ROLES["manager"]),
        "gm": _ensure_user(U_GM, "T2总经理", _DEPTS["d2"], _ROLES["gm"]),
    }
    # 停掉销售部门白名单（空 = 不限制），避免设置残留收窄范围
    set_setting("crm_sales_depts", "")
    set_setting("dingtalk_sample_process_code", PROC)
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


class SampleLedgerBase(unittest.TestCase):
    """每个用例前清空样品域数据与 T2-* 客户，保证断言是「本轮唯一」。"""

    @classmethod
    def setUpClass(cls):
        cls.app = _APP

    def setUp(self):
        db.session.rollback()
        # 子表先删，避免 FK；外部映射/游标/日志一起清，避免幂等假绿
        SampleExpressItem.query.delete()
        SampleMail.query.delete()
        SampleReconcileLog.query.delete()
        OpLog.query.filter(OpLog.object_type == "样品快递").delete(
            synchronize_session=False)
        Customer.query.filter(Customer.customer_no.like("T2-%")).delete(
            synchronize_session=False)
        ExternalIdMap.query.filter_by(source="dingtalk").delete(
            synchronize_session=False)
        SyncCheckpoint.query.filter_by(source="dingtalk").delete(
            synchronize_session=False)
        SyncLog.query.filter_by(source="dingtalk").delete(
            synchronize_session=False)
        db.session.commit()
        # 申请人外部 ID → 本地员工，未匹配时 employee_id 为空会看不到未关联队列
        db.session.add(ExternalIdMap(
            source="dingtalk", external_id="u-t2-staff-a",
            biz_type="employee", biz_id=_USERS["a"].id))
        db.session.commit()

    # ---------------------------------------------------------------- 助手
    def user(self, key):
        return db.session.get(User, _USERS[key].id)

    @property
    def dept1(self):
        return db.session.get(Dept, _DEPTS["d1"].id)

    @property
    def dept2(self):
        return db.session.get(Dept, _DEPTS["d2"].id)

    def customer(self, no, name, owner=None, dept=None, pool_status="private",
                 region="", region_code=""):
        row = Customer(
            customer_no="T2-" + no, name=name, std_name=name_key(name),
            owner_id=owner.id if owner else None,
            owner_name=owner.real_name if owner else None,
            dept_id=dept.id if dept else None,
            pool_status=pool_status, stage="线索", status="合作中",
            region=region, region_code=region_code,
            address="测试地址",
        )
        db.session.add(row)
        db.session.commit()
        return db.session.get(Customer, row.id)

    def sample(self, instance_id, *, customer=None, employee=None, dept=None,
               link_status=None, approval_status="已通过", started_at=None,
               item_name=None):
        row = SampleMail(
            process_instance_id=instance_id,
            customer_id=customer.id if customer else None,
            customer_name=customer.name if customer else "表单客户名称",
            employee_id=employee.id if employee else None,
            dept_id=dept.id if dept else None,
            applicant_name=employee.real_name if employee else "",
            approval_status=approval_status,
            link_status=link_status or (
                rules.LINK_MATCHED if customer else rules.LINK_UNMATCHED),
            started_at=started_at or datetime.now(),
        )
        db.session.add(row)
        db.session.flush()
        if item_name:
            db.session.add(SampleExpressItem(
                express_id=row.id, product_name=item_name, qty=1, unit="瓶"))
        db.session.commit()
        return db.session.get(SampleMail, row.id)

    def detail(self, *, customer_name="T2-测试客户", status="COMPLETED",
               created=None, updated=None, tracking="SF-1001", carrier="顺丰",
               receiver="张三", phone="13800001111",
               address="河北省邯郸市丛台区人民路1号", items=None,
               applicant="T2员工A", originator="u-t2-staff-a"):
        created = created or datetime(2026, 12, 8, 9, 0, 0)
        updated = updated or created + timedelta(hours=1)
        if items is None:
            items = [{"样品名称": "样品A", "数量": "2", "单位": "瓶"}]
        components = [
            {"name": "客户名称", "value": customer_name},
            {"name": "申请人", "value": applicant},
            {"name": "寄样明细", "value": items},
            {"name": "收件人", "value": receiver},
            {"name": "联系电话", "value": phone},
            {"name": "收件地址", "value": address},
            {"name": "快递单号", "value": tracking},
            {"name": "承运商", "value": carrier},
        ]
        return {
            "title": "样品快递申请",
            "status": status,
            "originatorUserId": originator,
            "createTime": int(created.timestamp() * 1000),
            "updateTime": int(updated.timestamp() * 1000),
            "finishTime": (int(updated.timestamp() * 1000)
                           if status == "COMPLETED" else None),
            "form_component_values": components,
        }

    def client(self, user_key):
        """登录为指定员工；清掉 g 上缓存的 current_user（D11 同类坑）。"""
        from flask import g

        user = self.user(user_key)
        g.pop("_login_user", None)
        c = self.app.test_client()
        with c.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(user.id)
            sess["_fresh"] = True
        return c

    def ids(self, ctx, **filters):
        rows = sample_service.ledger_query(ctx, filters).with_entities(
            SampleMail.process_instance_id).all()
        return {row[0] for row in rows}

    def ctx(self, user_key):
        return build_permission_context(self.user(user_key))


# ------------------------------------------------------------------ 1. 幂等 upsert
class TestIdempotentUpsert(SampleLedgerBase):
    def test_01_repeat_delivery_updates_single_row(self):
        """同一实例重复投递：只落一条，且更新时间前进时字段/状态被更新。"""
        base = datetime(2026, 12, 8, 9, 0, 0)
        first = self.detail(
            status="RUNNING", created=base, updated=base + timedelta(hours=1),
            tracking="SF-OLD",
            items=[{"样品名称": "样品A", "数量": "1", "单位": "瓶"}])
        second = self.detail(
            status="COMPLETED", created=base, updated=base + timedelta(hours=3),
            tracking="SF-NEW",
            items=[{"样品名称": "样品B", "数量": "2", "单位": "盒"},
                   {"样品名称": "样品C", "数量": "3.5", "单位": "kg"}])

        out1 = svc._save_sample_mail("T2-I-001", first, PROC)
        out2 = svc._save_sample_mail("T2-I-001", second, PROC)
        db.session.commit()

        self.assertEqual(out1, "inserted", "首次投递必须新增")
        self.assertEqual(out2, "updated", "更新时间前进必须更新，不能 skip")
        rows = SampleMail.query.filter_by(process_instance_id="T2-I-001").all()
        self.assertEqual(len(rows), 1, "同一实例 ID 只能有一条记录")
        row = rows[0]
        self.assertEqual(row.approval_status, rules.APPROVAL_APPROVED)
        self.assertEqual(row.tracking_no, "SF-NEW")
        self.assertEqual(row.dingtalk_status, "COMPLETED")
        self.assertEqual(
            row.source_updated_at,
            datetime.fromtimestamp(int((base + timedelta(hours=3)).timestamp())))
        self.assertEqual([it.product_name for it in row.items],
                         ["样品B", "样品C"], "更新时应重建明细，不能累加旧明细")
        self.assertEqual(len(ExternalIdMap.query.filter_by(
            source="dingtalk", external_id="T2-I-001").all()), 1)

    def test_02_same_event_skipped_without_duplicate(self):
        """来源更新时间不前进 = 真正重复事件：skip，字段不被覆盖，仍只一条。"""
        base = datetime(2026, 12, 8, 9, 0, 0)
        first = self.detail(customer_name="T2-重复事件客户", created=base,
                            updated=base + timedelta(hours=2), tracking="SF-1")
        same = self.detail(customer_name="T2-重复事件客户", created=base,
                           updated=base + timedelta(hours=2), tracking="SF-2")
        self.assertEqual(svc._save_sample_mail("T2-I-002", first, PROC), "inserted")
        self.assertEqual(svc._save_sample_mail("T2-I-002", same, PROC), "skipped")
        db.session.commit()
        rows = SampleMail.query.filter_by(process_instance_id="T2-I-002").all()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].tracking_no, "SF-1", "重复事件不得覆盖已有字段")


# ------------------------------------------------------------------ 2. 客户匹配
class TestCustomerMatch(SampleLedgerBase):
    def test_03_name_and_region_matches_right_candidate(self):
        """P2-02 新口径：名称/地址不再参与弱口径自动挂接——无法唯一命中即
        未关联，由人工纠正（旧口径曾用地址地区收窄，已按 P2-02 移除）。"""
        # 名称都包含「T2-重名医药」，std_name 不同（唯一索引允许）
        self.customer("M-001", "T2-重名医药邯郸", self.user("a"), self.dept1,
                      region="河北省 邯郸市")
        qd = self.customer("M-002", "T2-重名医药青岛", self.user("b"), self.dept1,
                           region="山东省 青岛市")

        detail = self.detail(customer_name="T2-重名医药",
                             address="山东省青岛市市南区香港中路8号")
        svc._save_sample_mail("T2-M-001", detail, PROC)
        db.session.commit()

        row = SampleMail.query.filter_by(process_instance_id="T2-M-001").one()
        self.assertIsNone(row.customer_id, "无法唯一命中不得自动挂接（不猜）")
        self.assertEqual(row.link_status, rules.LINK_UNMATCHED)
        self.assertTrue((row.field_missing or "").strip(),
                        "未关联原因应写入 field_missing 标注")
        # 人工可纠正：按青岛客户手动关联后与台账口径一致
        sample_service.link_sample(row, qd, operator="测试员",
                                   basis="人工确认青岛客户")
        self.assertEqual(row.customer_id, qd.id)
        self.assertEqual(row.link_status, rules.LINK_MATCHED)

    def test_04_unmatched_record_persisted_with_blank_fields(self):
        """匹配不上：仍落库、标未关联；必填字段留空并写 field_missing，不阻断。"""
        detail = self.detail(customer_name="T2-查无此客户",
                             receiver="", phone="", address="", tracking="",
                             carrier="")
        svc._save_sample_mail("T2-M-002", detail, PROC)
        db.session.commit()

        row = SampleMail.query.filter_by(process_instance_id="T2-M-002").one()
        self.assertIsNone(row.customer_id)
        self.assertEqual(row.customer_name, "T2-查无此客户",
                         "未关联时仍要保留表单客户名称供人工检索")
        self.assertEqual(row.link_status, rules.LINK_UNMATCHED)
        self.assertIn(row.receiver, (None, ""), "缺字段允许留空（空串等价于未填）")
        self.assertIn("收件人", row.field_missing)
        self.assertIn("收件地址", row.field_missing)


# ------------------------------------------------------------------ 3. 人工关联
class TestManualLink(SampleLedgerBase):
    def test_05_manual_link_route_writes_customer_and_oplog(self):
        staff = self.user("a")
        target = self.customer("L-001", "T2人工关联客户", staff, self.dept1)
        row = self.sample("T2-L-001", employee=staff, dept=self.dept1)

        resp = self.client("a").post(
            f"/samples/{row.id}/link", data={"customer_id": str(target.id)})
        self.assertEqual(resp.status_code, 302, resp.get_data(as_text=True)[:200])

        db.session.expire_all()
        row = db.session.get(SampleMail, row.id)
        self.assertEqual(row.customer_id, target.id)
        self.assertEqual(row.customer_name, target.name)
        self.assertEqual(row.link_status, rules.LINK_MATCHED)

        logs = OpLog.query.filter_by(object_type="样品快递",
                                     object_id="T2-L-001").all()
        self.assertEqual(len(logs), 1, "关联必须写且只写一条 op_logs")
        self.assertEqual(logs[0].action, "人工关联")
        self.assertEqual(logs[0].operator, staff.real_name)
        self.assertIn(target.name, logs[0].detail)

    def test_06_link_nonexistent_customer_rejected_zero_write(self):
        staff = self.user("a")
        row = self.sample("T2-L-002", employee=staff, dept=self.dept1)
        resp = self.client("a").post(
            f"/samples/{row.id}/link", data={"customer_id": "999999"})
        self.assertEqual(resp.status_code, 404)

        db.session.expire_all()
        row = db.session.get(SampleMail, row.id)
        self.assertIsNone(row.customer_id, "不存在的客户不得留下任何关联")
        self.assertEqual(row.link_status, rules.LINK_UNMATCHED)
        self.assertEqual(OpLog.query.filter_by(
            object_type="样品快递", object_id="T2-L-002").count(), 0,
            "被拒绝的关联不得写 op_logs")

    def test_07_link_out_of_scope_customer_403_zero_write(self):
        """员工 A 把记录关联到员工 B 的客户：403，字段与日志都不变。"""
        row = self.sample("T2-L-003", employee=self.user("a"), dept=self.dept1)
        other = self.customer("L-003", "T2他人客户", self.user("b"), self.dept1)

        resp = self.client("a").post(
            f"/samples/{row.id}/link", data={"customer_id": str(other.id)})
        self.assertEqual(resp.status_code, 403)

        db.session.expire_all()
        row = db.session.get(SampleMail, row.id)
        self.assertIsNone(row.customer_id)
        self.assertEqual(OpLog.query.filter_by(
            object_type="样品快递", object_id="T2-L-003").count(), 0)


# ------------------------------------------------------------------ 4. 数据范围
class TestDataScope(SampleLedgerBase):
    def seed_scope_rows(self):
        a, b = self.user("a"), self.user("b")
        c_own = self.customer("S-001", "T2员工A客户", a, self.dept1)
        c_other = self.customer("S-002", "T2员工B客户", b, self.dept1)
        c_dept2 = self.customer("S-003", "T2二部客户", self.user("gm"), self.dept2)
        c_public = self.customer("S-004", "T2公共池客户", None, None,
                                 pool_status="public")
        return {
            "own": self.sample("T2-S-OWN", customer=c_own),
            "other": self.sample("T2-S-OTHER", customer=c_other),
            "dept2": self.sample("T2-S-DEPT2", customer=c_dept2),
            "public": self.sample("T2-S-PUB", customer=c_public),
            "u_own": self.sample("T2-S-UOWN", employee=a, dept=self.dept1),
            "u_other": self.sample("T2-S-UOTHER", employee=b, dept=self.dept1),
        }

    def test_08_staff_scope_hides_others_and_public_pool(self):
        rows = self.seed_scope_rows()
        visible = self.ids(self.ctx("a"))
        self.assertEqual(visible, {"T2-S-OWN", "T2-S-UOWN"},
                         "员工只能看到本人客户关联 + 本人发起的未关联记录")
        for hidden in ("T2-S-OTHER", "T2-S-DEPT2", "T2-S-PUB", "T2-S-UOTHER"):
            self.assertNotIn(hidden, visible)

        body = self.client("a").get("/samples").get_data(as_text=True)
        self.assertIn("T2-S-OWN", body)
        self.assertIn("T2-S-UOWN", body)
        self.assertNotIn("T2-S-OTHER", body)
        self.assertNotIn("T2-S-PUB", body, "公共池客户不得出现在员工台账")

    def test_09_manager_and_gm_scope(self):
        self.seed_scope_rows()
        manager_visible = self.ids(self.ctx("manager"))
        self.assertEqual(
            manager_visible,
            {"T2-S-OWN", "T2-S-OTHER", "T2-S-UOWN", "T2-S-UOTHER"},
            "部门经理看本部门客户关联与本部门发起的未关联记录")
        self.assertNotIn("T2-S-DEPT2", manager_visible)
        self.assertNotIn("T2-S-PUB", manager_visible)

        gm_visible = self.ids(self.ctx("gm"))
        self.assertEqual(
            gm_visible,
            {"T2-S-OWN", "T2-S-OTHER", "T2-S-DEPT2", "T2-S-UOWN", "T2-S-UOTHER"},
            "总经理看全部私有客户与全部未关联记录")
        self.assertNotIn("T2-S-PUB", gm_visible, "公共池客户不得混入台账")

    def test_10_link_route_uses_same_scope(self):
        rows = self.seed_scope_rows()
        # 员工 A 打开员工 B 的记录 → 404（不泄露存在性）
        resp = self.client("a").get(f"/samples/{rows['other'].id}/link")
        self.assertEqual(resp.status_code, 404)
        # 员工 A 打开公共池客户的记录 → 同样 404
        self.assertEqual(
            self.client("a").get(f"/samples/{rows['public'].id}/link").status_code,
            404)
        # 总经理能看到二部记录并进入关联页
        self.assertEqual(
            self.client("gm").get(f"/samples/{rows['dept2'].id}/link").status_code,
            200)


# ------------------------------------------------------------------ 5. 历史回溯
class TestHistoryBacktrack(SampleLedgerBase):
    def test_11_history_excludes_unfinished_cancelled_terminated(self):
        details = {
            "T2-H-OK": self.detail(status="COMPLETED", customer_name="T2-回溯客户"),
            "T2-H-RUN": self.detail(status="RUNNING", customer_name="T2-回溯客户"),
            "T2-H-CANCEL": self.detail(status="CANCELED", customer_name="T2-回溯客户"),
            "T2-H-TERM": self.detail(status="TERMINATED", customer_name="T2-回溯客户"),
        }

        def fake_detail(instance_id):
            return details[instance_id]

        with patch.object(svc, "_fetch_window_ids",
                          return_value=list(details)), \
                patch.object(client, "fetch_instance_detail", side_effect=fake_detail):
            total = svc.sync_approval_history(process_code=PROC, days=1)

        db.session.expire_all()
        ids = {r.process_instance_id for r in SampleMail.query.all()}
        self.assertEqual(ids, {"T2-H-OK"}, "撤销/终止/审批中不得进入历史回溯")
        self.assertEqual(total, 1)
        self.assertEqual(
            db.session.get(SampleMail, SampleMail.query.filter_by(
                process_instance_id="T2-H-OK").one().id).approval_status,
            rules.APPROVAL_APPROVED)
        cursor = svc._cursor(svc.HISTORY_JOB)
        self.assertTrue(cursor, "成功片必须推进游标")
        self.assertIsNotNone(SyncCheckpoint.query.filter_by(
            source="dingtalk", job=svc.HISTORY_JOB).first())

    def test_12_incremental_keeps_cancelled_instance(self):
        """增量通道不套历史回溯过滤：撤销实例也要落库（L880-881）。"""
        detail = self.detail(status="CANCELED", customer_name="T2-增量客户")
        with patch.object(svc, "_fetch_window_ids", return_value=["T2-H-INC"]), \
                patch.object(client, "fetch_instance_detail", return_value=detail):
            svc.sync_approval_incremental()

        db.session.expire_all()
        row = SampleMail.query.filter_by(process_instance_id="T2-H-INC").one()
        self.assertEqual(row.approval_status, rules.APPROVAL_CANCELLED)
        self.assertEqual(row.dingtalk_status, "CANCELED")


# ------------------------------------------------------------------ 6. 失败游标
class TestCursorReliability(SampleLedgerBase):
    def test_13_failure_does_not_advance_cursor_and_retry_refetches(self):
        ok = self.detail(customer_name="T2-游标客户", tracking="SF-OK")
        bad = self.detail(customer_name="T2-游标客户", tracking="SF-BAD")

        def fake_first(instance_id):
            if instance_id == "T2-F-BAD":
                raise RuntimeError("模拟单条详情拉取失败")
            return ok

        with patch.object(svc, "_fetch_window_ids",
                          return_value=["T2-F-OK", "T2-F-BAD"]), \
                patch.object(client, "fetch_instance_detail", side_effect=fake_first):
            svc.sync_approval_history(process_code=PROC, days=1)

        db.session.expire_all()
        self.assertTrue(SampleMail.query.filter_by(
            process_instance_id="T2-F-OK").first(), "同批成功条目必须落库")
        self.assertIsNone(SampleMail.query.filter_by(
            process_instance_id="T2-F-BAD").first())
        self.assertEqual(svc._cursor(svc.HISTORY_JOB), "",
                         "单条失败时游标不得推进（D79）")
        self.assertIsNone(SyncCheckpoint.query.filter_by(
            source="dingtalk", job=svc.HISTORY_JOB).first())

        # 第二次：失败实例恢复，必须被重新拉取并推进游标
        with patch.object(svc, "_fetch_window_ids",
                          return_value=["T2-F-OK", "T2-F-BAD"]), \
                patch.object(client, "fetch_instance_detail",
                             side_effect=lambda iid: bad if iid == "T2-F-BAD" else ok):
            svc.sync_approval_history(process_code=PROC, days=1)

        db.session.expire_all()
        self.assertIsNotNone(SampleMail.query.filter_by(
            process_instance_id="T2-F-BAD").first(),
            "游标未推进，重跑必须重新拉取失败实例")
        self.assertTrue(svc._cursor(svc.HISTORY_JOB), "全部成功后游标才推进")


# ------------------------------------------------------------------ 7. 7 天对账
class TestReconcile(SampleLedgerBase):
    def _local(self, iid="T2-RC-LOCAL"):
        return self.sample(iid, started_at=datetime.now() - timedelta(hours=1))

    def test_14_reconcile_fills_missing_and_writes_log(self):
        self._local()
        remote = ["T2-RC-LOCAL", "T2-RC-MISSING"]
        with patch.object(svc, "_fetch_window_ids", return_value=remote), \
                patch.object(client, "fetch_instance_detail",
                             side_effect=lambda iid: self.detail(
                                 customer_name="T2-对账客户")):
            log = svc.reconcile_recent(7, process_code=PROC)

        db.session.expire_all()
        self.assertIsNotNone(log.id)
        self.assertEqual(SampleReconcileLog.query.count(), 1,
                         "对账任务必须生成 sample_reconcile_logs 记录")
        self.assertEqual(log.remote_count, 2)
        self.assertEqual(log.filled_count, 1)
        self.assertEqual(log.missing_count, 0)
        self.assertEqual(log.status, "成功")
        self.assertIsNotNone(SampleMail.query.filter_by(
            process_instance_id="T2-RC-MISSING").first(), "缺失实例应自动补拉")

    def test_15a_dry_run_lists_missing_without_autofill(self):
        """auto_fill=False（只看差异）时也必须列出缺失，不能记成 0。"""
        self._local()
        remote = ["T2-RC-LOCAL", "T2-RC-DRY"]
        fetched = []

        def must_not_fetch(instance_id):
            fetched.append(instance_id)
            raise AssertionError("auto_fill=False 不应拉取详情")

        with patch.object(svc, "_fetch_window_ids", return_value=remote), \
                patch.object(client, "fetch_instance_detail",
                             side_effect=must_not_fetch):
            log = svc.reconcile_recent(7, auto_fill=False, process_code=PROC)

        db.session.expire_all()
        self.assertEqual(fetched, [], "只看差异不得触发补拉")
        self.assertEqual(log.filled_count, 0)
        self.assertEqual(log.missing_count, 1)
        self.assertEqual(json.loads(log.missing_ids), ["T2-RC-DRY"])
        self.assertIsNone(SampleMail.query.filter_by(
            process_instance_id="T2-RC-DRY").first())

    def test_15_reconcile_lists_missing_and_retry_clears(self):
        self._local()
        remote = ["T2-RC-LOCAL", "T2-RC-BAD"]

        def fail(instance_id):
            raise RuntimeError("模拟补拉失败")

        with patch.object(svc, "_fetch_window_ids", return_value=remote), \
                patch.object(client, "fetch_instance_detail", side_effect=fail):
            log = svc.reconcile_recent(7, process_code=PROC)

        db.session.expire_all()
        self.assertEqual(log.missing_count, 1)
        self.assertEqual(log.failed_count, 1)
        self.assertEqual(log.status, "部分失败")
        self.assertEqual(json.loads(log.missing_ids), ["T2-RC-BAD"],
                         "仍缺失实例必须列出，供人工重试")

        with patch.object(client, "fetch_instance_detail",
                          side_effect=lambda iid: self.detail(
                              customer_name="T2-对账客户")):
            log = svc.retry_reconcile(log.id)

        db.session.expire_all()
        self.assertEqual(log.retry_count, 1)
        self.assertEqual(log.filled_count, 1)
        self.assertEqual(log.missing_count, 0)
        self.assertEqual(log.status, "成功")
        self.assertIsNotNone(SampleMail.query.filter_by(
            process_instance_id="T2-RC-BAD").first())
        self.assertEqual(SampleReconcileLog.query.count(), 1,
                         "重试更新原记录，不应新增一条对账日志")

    def test_16_retry_route_and_permissions(self):
        log = SampleReconcileLog(
            window_start=datetime.now() - timedelta(days=7),
            window_end=datetime.now() + timedelta(hours=1),
            days=7, remote_count=1, local_count=0, filled_count=0,
            missing_count=1, failed_count=1, status="部分失败",
            missing_ids=json.dumps(["T2-RC-ROUTE"], ensure_ascii=False),
        )
        db.session.add(log)
        db.session.commit()

        # 员工无权看对账页，更不能重试
        self.assertEqual(self.client("a").get("/samples/reconcile").status_code, 403)
        self.assertEqual(self.client("a").post(
            f"/samples/reconcile/{log.id}/retry").status_code, 403)

        # 总经理可看可重试，补拉后缺失清零
        self.assertEqual(self.client("gm").get("/samples/reconcile").status_code, 200)
        with patch.object(client, "fetch_instance_detail",
                          side_effect=lambda iid: self.detail(
                              customer_name="T2-对账客户")):
            resp = self.client("gm").post(f"/samples/reconcile/{log.id}/retry")
        self.assertEqual(resp.status_code, 302)

        db.session.expire_all()
        log = db.session.get(SampleReconcileLog, log.id)
        self.assertEqual(log.retry_count, 1)
        self.assertEqual(log.missing_count, 0)
        self.assertEqual(log.status, "成功")
        self.assertIsNotNone(SampleMail.query.filter_by(
            process_instance_id="T2-RC-ROUTE").first())


# ------------------------------------------------------------------ 8. 交付开关
class TestDeliverySwitch(SampleLedgerBase):
    def _seed_visible_sample(self):
        staff = self.user("a")
        customer = self.customer("D-001", "T2交付范围客户", staff, self.dept1)
        self.sample("T2-DELIVERY-001", customer=customer, item_name="T2交付样品")
        return customer

    def test_17_samples_route_404_when_module_off(self):
        customer = self._seed_visible_sample()
        c = self.client("gm")
        self.assertEqual(c.get("/samples").status_code, 200)

        saved = os.environ.get("SHENHUI_OFF_MODULES")
        os.environ["SHENHUI_OFF_MODULES"] = "sample"
        try:
            self.assertEqual(c.get("/samples").status_code, 404,
                             "交付开关关闭 sample 后 /samples 必须 404")
            self.assertEqual(c.get(f"/samples/{SampleMail.query.one().id}/link")
                             .status_code, 404)
            body = c.get(f"/customers/{customer.id}").get_data(as_text=True)
            self.assertNotIn("历史寄样记录", body,
                             "交付开关关闭后客户详情寄样区块必须消失")
            self.assertNotIn("/samples/", body, "不得残留已关闭模块的链接")
        finally:
            if saved is None:
                os.environ.pop("SHENHUI_OFF_MODULES", None)
            else:
                os.environ["SHENHUI_OFF_MODULES"] = saved

        # 开关恢复后页面与区块回来（证明 404 是开关导致，不是路由缺失）
        self.assertEqual(c.get("/samples").status_code, 200)
        self.assertIn("历史寄样记录",
                      c.get(f"/customers/{customer.id}").get_data(as_text=True))

    def test_18_customer_detail_block_shows_when_enabled(self):
        customer = self._seed_visible_sample()
        body = self.client("gm").get(f"/customers/{customer.id}").get_data(
            as_text=True)
        self.assertIn("历史寄样记录", body)
        self.assertIn("T2交付样品", body, "区块应展示该客户的历史寄样明细")


# ------------------------------------------------------------------ 9. CLI 入口
class TestReconcileJobCli(unittest.TestCase):
    def test_19_reconcile_job_cli_dispatch(self):
        from jobs import sample_reconcile_job as job

        fake_log = SimpleNamespace(
            id=7, status="成功",
            window_start=datetime(2026, 12, 1, 0, 0),
            window_end=datetime(2026, 12, 8, 0, 0),
            remote_count=3, filled_count=1, missing_count=0,
            unmatched_count=1, missing_field_count=0,
        )
        calls = {}

        def fake_reconcile(days):
            calls["days"] = days
            return fake_log

        def fake_retry(log_id):
            calls["retry"] = log_id
            return fake_log

        with patch.object(job.svc, "reconcile_recent", side_effect=fake_reconcile), \
                patch.object(job.svc, "retry_reconcile", side_effect=fake_retry), \
                patch.object(job, "create_app", return_value=_APP):
            text = job.run(days=3)
            self.assertIn("对账#7", text)
            self.assertEqual(calls["days"], 3)

            buf = io.StringIO()
            with redirect_stdout(buf):
                code = job.main(["--days", "5", "--retry", "12"])
            self.assertEqual(code, 0)
            self.assertEqual(calls["retry"], 12)
            self.assertIn("对账#7", buf.getvalue())

    def test_20_no_apscheduler_dependency(self):
        """调度底座未定：本波只提供 CLI，不引入 APScheduler 进程内定时器。"""
        from jobs import sample_reconcile_job as job

        source = Path(job.__file__).read_text(encoding="utf-8").lower()
        # 注释里说明「不引入 APScheduler」是允许的，禁的是真的导入/起调度器
        self.assertNotIn("import apscheduler", source)
        self.assertNotIn("from apscheduler", source)
        self.assertNotIn("backgroundscheduler(", source)
        self.assertIn("__main__", source)


# ------------------------------------------------------------------ 页面烟测
class TestLedgerPageSmoke(SampleLedgerBase):
    def test_21_page_rows_filter_and_counts(self):
        staff = self.user("a")
        c = self.customer("P-001", "T2页面客户", staff, self.dept1)
        linked = self.sample("T2-PAGE-LINKED", customer=c)
        unlinked = self.sample("T2-PAGE-UNLINKED", employee=staff, dept=self.dept1)
        self.sample("T2-PAGE-HIDDEN", employee=self.user("b"), dept=self.dept1)

        page = self.client("a").get("/samples").get_data(as_text=True)
        self.assertIn("样品快递台账", page)
        self.assertIn("共 <b class=\"num\">2</b> 条", page, "台账总行数应为 2（第 3 条越范围）")
        self.assertIn("未关联队列 1", page)
        self.assertIn("T2-PAGE-LINKED", page)
        self.assertIn("T2-PAGE-UNLINKED", page)
        self.assertNotIn("T2-PAGE-HIDDEN", page)
        self.assertIn("未关联队列", page)

        unlinked_page = self.client("a").get(
            "/samples?link_status=" + rules.LINK_UNMATCHED).get_data(as_text=True)
        self.assertIn("T2-PAGE-UNLINKED", unlinked_page)
        self.assertNotIn("T2-PAGE-LINKED", unlinked_page,
                         "未关联队列筛选必须生效")

        # 状态筛选走服务层同一查询
        with patch.object(sample_service, "ledger_query",
                          wraps=sample_service.ledger_query) as wrapped:
            self.client("a").get("/samples?status=" + rules.APPROVAL_APPROVED)
            self.assertTrue(wrapped.called, "台账列表必须走统一 ledger_query")


# ------------------------------------------------------------------ 迁移证据
class TestMigrationSchema(SampleLedgerBase):
    def test_22_migration_0009_applied_and_schema_present(self):
        """init_db 在空库上走 Alembic；0009 的列/表/索引必须真的落库。"""
        version = db.session.execute(
            text("SELECT version_num FROM alembic_version")).scalar()
        self.assertEqual(version, versioning.HEAD_REVISION,
                         "空库必须由 Alembic 升到当前 head（本波含 0009）")

        inspector = inspect(db.engine)
        columns = {c["name"] for c in inspector.get_columns("sample_mails")}
        for name in ("customer_id", "customer_name", "applicant_name",
                     "applicant_dept", "approval_status", "link_status",
                     "field_missing", "started_at", "finished_at",
                     "source_updated_at"):
            self.assertIn(name, columns, f"0009 列缺失：{name}")
        tables = set(inspector.get_table_names())
        self.assertIn("sample_express_items", tables)
        self.assertIn("sample_reconcile_logs", tables)
        indexes = {i["name"] for i in inspector.get_indexes("sample_mails")}
        self.assertIn("ix_sample_mails_link_status", indexes)
        self.assertIn("ix_sample_mails_started_at", indexes)


if __name__ == "__main__":
    unittest.main(verbosity=2)
