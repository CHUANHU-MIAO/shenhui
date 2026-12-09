"""W7 / D58：客户健康度全配置化 + 只读智能体工具白名单（V1.3 §12）。

覆盖：
1. 健康度权重/阈值/分级/停滞三段全部读 ``health_rule_config``，**改配置即生效**；
2. 本部门配置覆盖全局默认；
3. 智能体工具白名单严格 = V1.3 §12.3 的 6 个（命名逐条一致）；
4. 每个工具取数越权返回空、公共池仅名称+地区；
5. ``create_todo`` 需显式确认、仅写本人 ``notification_logs``；不执行写业务动作；
6. 入口 ``agent.customer_agent`` 授权点校验（§12.5）；
7. 设置页暴露健康度配置控件。

使用独立 PostgreSQL 库 runtime_w7_health_agent。
"""
import sys
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_w7_health_agent")
import os  # noqa: E402

os.environ["SHENHUI_CRM_ENABLED"] = "1"
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import (Customer, CustomerFollowup, Dept, HealthRuleConfig,  # noqa: E402
                    NotificationLog, Permission, PermissionGrant, Role, User)
from services import ai_gateway  # noqa: E402
from services import crm_agent_service as agent  # noqa: E402
from services import customer_health_service as health  # noqa: E402
from utils.context_factory import build_permission_context  # noqa: E402

NO = "W7-"


class W7Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        cls._ctx = cls.app.app_context()
        cls._ctx.push()
        init_db()
        cls._seed()

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        cls._ctx.pop()

    @classmethod
    def _seed(cls):
        def role(name):
            row = Role.query.filter_by(name=name).first()
            if not row:
                row = Role(name=name)
                db.session.add(row)
                db.session.commit()
            return row

        cls.r_staff = role("W7员工")
        cls.r_mgr = role("部门经理")
        cls.r_gm = role("总经理")
        cls.r_super = role("超级管理员")

        cls.dept_a = cls._dept("W7销售一部", sort=93)
        cls.dept_b = cls._dept("W7销售二部", sort=94)
        for d in (cls.dept_a, cls.dept_b):
            for act in ("view", "edit"):
                if not Permission.query.filter_by(
                        dept_id=d.id, module="customer", action=act).first():
                    db.session.add(Permission(
                        dept_id=d.id, module="customer", action=act, allowed=True))
        db.session.commit()

        def user(username, name, rid, dept):
            row = User.query.filter_by(username=username).first()
            if not row:
                row = User(username=username, real_name=name, password_hash="x",
                           must_change_password=False)
                db.session.add(row)
            row.real_name = name
            row.role_id = rid
            row.dept_id = dept.id if dept else None
            row.status = "启用"
            row.must_change_password = False
            db.session.commit()
            return row

        cls.staff_a = user("w7_staff_a", "W7员工甲", cls.r_staff.id, cls.dept_a)
        cls.staff_b = user("w7_staff_b", "W7员工乙", cls.r_staff.id, cls.dept_b)
        cls.manager = user("w7_manager", "W7经理甲", cls.r_mgr.id, cls.dept_a)
        cls.gm = user("w7_gm", "W7总经理", cls.r_gm.id, cls.dept_a)
        cls.super = user("w7_super", "W7管理员", cls.r_super.id, cls.dept_a)

    @classmethod
    def _dept(cls, name, sort=90):
        row = Dept.query.filter_by(name=name).first()
        if not row:
            row = Dept(name=name, sort=sort)
            db.session.add(row)
            db.session.commit()
        return row

    def setUp(self):
        db.session.rollback()
        # 清掉本文件建的客户 + 健康度配置行，保证用例间不串味
        cids = [c.id for c in Customer.query.filter(
            Customer.customer_no.like(NO + "%")).all()]
        if cids:
            CustomerFollowup.query.filter(
                CustomerFollowup.customer_id.in_(cids)).delete(synchronize_session=False)
            Customer.query.filter(Customer.id.in_(cids)).delete(synchronize_session=False)
        HealthRuleConfig.query.delete()
        PermissionGrant.query.delete()          # 授权点跨用例不残留
        NotificationLog.query.filter(
            NotificationLog.event == "agent_todo").delete(synchronize_session=False)
        db.session.commit()

    def customer(self, no, name, *, stage="线索", owner=None, dept=None,
                 followup_days_ago=None, deal_days_ago=None,
                 pool_status="private"):
        row = Customer.query.filter_by(customer_no=NO + no).first()
        if not row:
            row = Customer(customer_no=NO + no, name=name, std_name=name)
            db.session.add(row)
            db.session.flush()
        row.name = name
        row.std_name = name
        row.stage = stage
        row.pool_status = pool_status
        owner = db.session.get(User, owner.id) if owner is not None else None
        row.owner_id = owner.id if owner else None
        row.owner_name = owner.real_name if owner else None
        row.dept_id = dept.id if dept is not None else (owner.dept_id if owner else None)
        row.created_at = datetime.now() - timedelta(days=400)
        row.last_deal_date = (None if deal_days_ago is None
                              else (date.today() - timedelta(days=deal_days_ago)))
        db.session.commit()
        if followup_days_ago is not None:
            db.session.add(CustomerFollowup(
                customer_id=row.id,
                follow_date=(date.today() - timedelta(days=followup_days_ago)),
                way="电话", content="W7 探针进展内容不少于十个字。", status="active"))
            db.session.commit()
        db.session.expire_all()
        return db.session.get(Customer, row.id)


# ============================================================ 1. 健康度配置化

class TestHealthConfigurable(W7Base):
    def test_defaults_match_confirmed_values(self):
        """客户确认的默认值：权重 40/25/20/15，分级 80/60/40。"""
        cfg = health.health_config()
        self.assertEqual(cfg["weights"]["followup_freq"], 40)
        self.assertEqual(cfg["weights"]["stale_days"], 25)
        self.assertEqual(cfg["weights"]["stage"], 20)
        self.assertEqual(cfg["weights"]["deal"], 15)
        self.assertEqual(tuple(cfg["levels"]), (80.0, 60.0, 40.0))

    def test_weight_change_changes_score_without_code_change(self):
        """改一个权重 → 评分随之变化，且**无需改代码**（只写配置行）。"""
        c = self.customer("H001", "权重客户", owner=self.staff_a,
                          followup_days_ago=40)  # 40 天无进展
        before, _ = health.health_score(c)

        # 只写一行配置：把「停滞天数」权重从 25 改成 0
        db.session.add(HealthRuleConfig(
            dept_id=None, dimension="stale_days", weight=0,
            threshold=None, level_boundary=None))
        db.session.commit()

        after, _ = health.health_score(c)
        self.assertLess(after, before, "停滞天数权重改 0 后评分应下降")
        # 计算过程完全由配置驱动：读回配置确认生效
        self.assertEqual(health.health_config()["weights"]["stale_days"], 0)

    def test_threshold_change_changes_level(self):
        """改分级阈值 → 等级重新归类（这是「改配置即生效」的最直观验证）。"""
        c = self.customer("H002", "分级客户", owner=self.staff_a,
                          stage="成交", followup_days_ago=1, deal_days_ago=1)
        score, level = health.health_score(c)
        self.assertLess(score, 80, f"前置：该客户分数应低于健康线，实际 {score}")

        # 把「健康」阈值降到 score 之下 → 同一客户无需改代码即升为「健康」
        db.session.add(HealthRuleConfig(
            dept_id=None, dimension="level", weight=0,
            threshold=None, level_boundary=f"{score},60,40"))
        db.session.commit()
        score2, level2 = health.health_score(c)
        self.assertEqual(level2, "健康", "阈值下调后同一客户应升级")
        self.assertEqual(score, score2, "评分本身不变，只是分级边界变了")

    def test_stale_bands_change_changes_freshness(self):
        """改「停滞三段」→ 新鲜度维度得分变化。"""
        c = self.customer("H003", "停滞三段客户", owner=self.staff_a,
                          followup_days_ago=45)
        before, _ = health.health_score(c)
        # 把三段改成 1/2/3：45 天已超归零 → 停滞维度归零
        db.session.add(HealthRuleConfig(
            dept_id=None, dimension="stale_days", weight=25,
            threshold=None, level_boundary="1,2,3"))
        db.session.commit()
        after, _ = health.health_score(c)
        self.assertLess(after, before, "三段收紧后停滞维度应扣更多分")

    def test_dept_override_beats_global(self):
        """按部门覆盖全局默认（表已有 dept_id 维度，§12.4）。"""
        db.session.add(HealthRuleConfig(
            dept_id=None, dimension="stage", weight=20,
            threshold=None, level_boundary=None))
        db.session.add(HealthRuleConfig(
            dept_id=self.dept_a.id, dimension="stage", weight=0,
            threshold=None, level_boundary=None))
        db.session.commit()
        self.assertEqual(health.health_config(self.dept_a.id)["weights"]["stage"], 0)
        self.assertEqual(health.health_config(self.dept_b.id)["weights"]["stage"], 20)
        self.assertEqual(health.health_config()["weights"]["stage"], 20)

    def test_save_health_config_writes_rows_and_logs(self):
        """设置页保存路径：写 health_rule_config 行并留痕（§12.4）。"""
        from models import OpLog

        ok = health.save_health_config(
            {"health_weight_stale_days": "30", "health_level_healthy": "85",
             "health_stale_full_days": "5", "health_stale_half_days": "20",
             "health_stale_zero_days": "50"},
            updated_by=self.super.id)
        self.assertTrue(ok)
        db.session.commit()
        cfg = health.health_config()
        self.assertEqual(cfg["weights"]["stale_days"], 30)
        self.assertEqual(cfg["levels"][0], 85)
        self.assertEqual(tuple(cfg["stale_bands"]), (5.0, 20.0, 50.0))
        log = OpLog.query.filter_by(action="调整健康度参数").order_by(
            OpLog.id.desc()).first()
        self.assertIsNotNone(log, "调整健康度参数必须写操作日志")

    def test_no_hardcoded_days_in_service_source(self):
        """服务源码不得再出现硬编码 90（D58 的根治点）。"""
        src = (ROOT / "shenhui_app" / "services"
               / "customer_health_service.py").read_text(encoding="utf-8")
        self.assertNotIn("timedelta(days=90)", src)


# ============================================================ 2. 工具白名单

class TestAgentWhitelist(W7Base):
    def _tools(self, ctx):
        ai_gateway.TOOLS.clear()
        with agent._isolated_tools():
            agent._register_tools(ctx)
            return list(ai_gateway.TOOLS)

    def test_exact_six_tools(self):
        ctx = build_permission_context(self.staff_a)
        names = self._tools(ctx)
        self.assertEqual(sorted(names), sorted([
            "search_customers", "get_customer_detail", "list_followups",
            "stats_by_dimension", "health_score", "create_todo"]))

    def test_old_names_gone(self):
        ctx = build_permission_context(self.staff_a)
        names = set(self._tools(ctx))
        for old in ("query_customers", "customer_health", "public_customers",
                    "stale_customers"):
            self.assertNotIn(old, names)

    def test_search_scope_isolation(self):
        """越权客户不出现在结果中（与列表同一套数据范围）。"""
        self.customer("A001", "甲的客户", owner=self.staff_a)
        self.customer("A002", "乙的客户", owner=self.staff_b)
        with self.app.test_request_context("/"):
            from flask_login import login_user
            login_user(self.staff_a)
            ctx = build_permission_context(self.staff_a)
            ai_gateway.TOOLS.clear()
            with agent._isolated_tools():
                agent._register_tools(ctx)
                result = ai_gateway.invoke_tool("search_customers", {})
        names = {x["名称"] for x in result["items"]}
        self.assertIn("甲的客户", names)
        self.assertNotIn("乙的客户", names)

    def test_get_customer_detail_denied_returns_empty(self):
        """越权取详情：返回空（不抛错、不暴露记录是否存在）。"""
        c = self.customer("A003", "乙的私有客户", owner=self.staff_b)
        ctx = build_permission_context(self.staff_a)
        ai_gateway.TOOLS.clear()
        with agent._isolated_tools():
            agent._register_tools(ctx)
            result = ai_gateway.invoke_tool(
                "get_customer_detail", {"customer_id": c.id})
        self.assertFalse(result.get("found"))
        self.assertNotIn("地址", str(result))

    def test_public_pool_only_name_and_region(self):
        """公共池客户：详情/检索都只回名称+地区（§5.1）。"""
        c = self.customer("A004", "公共池客户", owner=None,
                          pool_status="public")
        ctx = build_permission_context(self.staff_a)
        ai_gateway.TOOLS.clear()
        with agent._isolated_tools():
            agent._register_tools(ctx)
            detail = ai_gateway.invoke_tool(
                "get_customer_detail", {"customer_id": c.id})
        self.assertTrue(detail.get("found"))
        self.assertTrue(detail.get("masked"))
        self.assertEqual(set(detail["customer"].keys()), {"名称", "地区"})

    def test_stats_dimension_whitelist(self):
        """stats 维度白名单：非法维度返回空，固定维度可用。"""
        self.customer("A005", "统计客户", owner=self.staff_a)
        ctx = build_permission_context(self.staff_a)
        ai_gateway.TOOLS.clear()
        with agent._isolated_tools():
            agent._register_tools(ctx)
            bad = ai_gateway.invoke_tool("stats_by_dimension",
                                         {"dimension": "password"})
            self.assertEqual(bad["items"], [])
            ok = ai_gateway.invoke_tool("stats_by_dimension",
                                        {"dimension": "stage"})
        self.assertEqual(ok["dimension"], "stage")
        self.assertTrue(any(i["数量"] >= 1 for i in ok["items"]))

    def test_no_write_tool_beyond_create_todo(self):
        """白名单里除 create_todo 外没有任何写操作工具（无移交/释放/删除）。"""
        ctx = build_permission_context(self.staff_a)
        names = self._tools(ctx)
        suspicious = ("transfer", "release", "lock", "delete", "batch",
                      "update", "remove", "transfer_customer")
        for n in names:
            if n == "create_todo":
                continue
            self.assertFalse(any(s in n.lower() for s in suspicious),
                             f"白名单不应含写操作工具：{n}")


# ============================================================ 3. create_todo

class TestCreateTodo(W7Base):
    def _create(self, args):
        with self.app.test_request_context("/"):
            from flask_login import login_user
            login_user(self.staff_a)
            ctx = build_permission_context(self.staff_a)
            ai_gateway.TOOLS.clear()
            with agent._isolated_tools():
                agent._register_tools(ctx)
                return ai_gateway.invoke_tool("create_todo", args)

    def test_requires_confirmation(self):
        result = self._create({"title": "回访客户"})
        self.assertFalse(result["created"])
        self.assertEqual(NotificationLog.query.filter_by(event="agent_todo").count(), 0)

    def test_writes_only_self_pending_inapp_and_email_copy(self):
        result = self._create({"title": "回访客户", "confirm": True,
                               "customer_no": NO + "T001"})
        self.assertTrue(result["created"])
        rows = NotificationLog.query.filter_by(event="agent_todo").all()
        by_channel = {row.channel: row for row in rows}
        self.assertEqual(set(by_channel), {"inapp", "email"},
                         "站内待办 + 邮件提醒副本各一条（V1.3 create_todo 同步邮件）")
        for row in by_channel.values():
            self.assertEqual(row.user_id, self.staff_a.id, "只能写本人待办")
            self.assertEqual(row.status, "pending")

    def test_does_not_execute_business_writes(self):
        """create_todo 不得改动任何客户归属/池状态。"""
        c = self.customer("T002", "待办客户", owner=self.staff_a)
        before = (c.owner_id, c.pool_status, c.stage)
        self._create({"title": "跟进", "confirm": True, "customer_no": NO + "T002"})
        c2 = db.session.get(Customer, c.id)
        self.assertEqual((c2.owner_id, c2.pool_status, c2.stage), before)


# ============================================================ 4. 授权点

class TestAgentAuthorization(W7Base):
    def test_manager_and_gm_authorized_by_default(self):
        self.assertTrue(agent.agent_authorized(build_permission_context(self.manager)))
        self.assertTrue(agent.agent_authorized(build_permission_context(self.gm)))
        self.assertTrue(agent.agent_authorized(build_permission_context(self.super)))

    def test_staff_needs_explicit_grant(self):
        self.assertFalse(agent.agent_authorized(build_permission_context(self.staff_a)))

    def test_staff_grant_enables(self):
        from models import PermissionGrant

        db.session.add(PermissionGrant(
            subject_type="user", subject_id=self.staff_a.id,
            permission_code=agent.AGENT_GRANT, enabled=True))
        db.session.commit()
        self.assertTrue(agent.agent_authorized(
            build_permission_context(self.staff_a)))

    def test_staff_unauthorized_page_403(self):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(self.staff_a.id)
            sess["_fresh"] = True
        self.assertEqual(client.get("/crm/assistant").status_code, 403)

    def test_chat_rejects_unauthorized_without_model_call(self):
        from unittest.mock import patch

        from utils.ai_ocr import AiError
        with self.app.test_request_context("/"):
            from flask_login import login_user
            login_user(self.staff_a)
            with patch.object(ai_gateway, "chat") as mock_chat:
                with self.assertRaises(AiError):
                    agent.chat("你好")
                mock_chat.assert_not_called()


# ============================================================ 5. 设置页

class TestSettingsPage(W7Base):
    def test_health_controls_present(self):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(self.super.id)
            sess["_fresh"] = True
        html = client.get("/settings/crm").get_data(as_text=True)
        for name in ("health_weight_followup_freq", "health_weight_stale_days",
                     "health_weight_stage", "health_weight_deal",
                     "health_followup_target", "health_deal_window_days",
                     "health_stale_full_days", "health_stale_half_days",
                     "health_stale_zero_days", "health_level_healthy",
                     "health_level_attention", "health_level_warning"):
            self.assertIn(f'name="{name}"', html, f"设置页缺少健康度控件 {name}")

    def test_settings_save_writes_config_and_takes_effect(self):
        """端到端：设置页 POST → health_rule_config 落库 → 评分随之变化（改完即生效）。"""
        from flask import g

        c = self.customer("S001", "设置保存客户", owner=self.staff_a,
                          followup_days_ago=40)
        before, _ = health.health_score(c)

        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(self.super.id)
            sess["_fresh"] = True
        resp = client.post("/settings/save", data={
            "section": "crm", "crm_enabled": "1",
            "health_weight_stale_days": "0",   # 停滞天数权重改 0
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)

        # 行确实写进了 health_rule_config（不是 system_settings）
        row = HealthRuleConfig.query.filter_by(
            dept_id=None, dimension="stale_days").first()
        self.assertIsNotNone(row, "保存后应写入 health_rule_config")
        self.assertEqual(float(row.weight), 0)

        g._settings_cache = None
        db.session.expire_all()
        after, _ = health.health_score(db.session.get(Customer, c.id))
        self.assertLess(after, before, "改配置后评分应变化，无需改代码/重启")


if __name__ == "__main__":
    unittest.main()
