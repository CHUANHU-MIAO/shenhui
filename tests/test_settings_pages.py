"""系统设置二级页、分区保存、邮件加密方式与 AI 可填参数验证。"""
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_settings_test")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import OpLog, Role, User, get_setting, set_setting  # noqa: E402
from utils import ai_ocr  # noqa: E402
from utils import mailer  # noqa: E402


class SettingsPagesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        with cls.app.app_context():
            init_db()
            admin = User.query.filter_by(username="admin").first()
            admin.must_change_password = False
            cls.admin_id = admin.id
            db.session.commit()
        cls.client = cls.app.test_client()
        with cls.client.session_transaction() as sess:
            sess["_user_id"] = str(cls.admin_id)
            sess["_fresh"] = True

    def test_tabs_render(self):
        cases = {
            "/settings": "邮件设置",
            "/settings/ai": "AI 设置",
            "/settings/api": "数据接口设置",
            "/settings/crm": "客户维护设置",
            "/settings/dingtalk": "钉钉集成设置",
            "/settings/basic": "基础设置",
            "/settings/dictionary": "字典维护",
        }
        for path, title in cases.items():
            with self.subTest(path=path):
                resp = self.client.get(path)
                self.assertEqual(resp.status_code, 200, path)
                html = resp.get_data(as_text=True)
                self.assertIn(title, html)
                self.assertIn("settings-tabs", html)
                self.assertIn("邮件设置", html)
                self.assertIn("字典维护", html)

    def test_operation_log_is_second_level_without_param_tabs(self):
        resp = self.client.get("/settings/logs")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("操作日志", html)
        self.assertNotIn("最近操作", html)
        self.assertNotIn('aria-label="系统参数页签"', html)

    def test_permission_children_are_top_tabs_not_sidebar(self):
        for path, label in (
            ("/admin", "账号管理"),
            ("/admin/roles", "角色管理"),
            ("/admin/grants", "成员授权"),
            ("/admin/permission-logs", "权限审计"),
        ):
            with self.subTest(path=path):
                resp = self.client.get(path)
                self.assertEqual(resp.status_code, 200, path)
                html = resp.get_data(as_text=True)
                self.assertIn('aria-label="权限设置页签"', html)
                self.assertRegex(
                    html,
                    rf'class="stab active"[^>]*>{label}<',
                    f"{label} 应为当前页签",
                )
                self.assertIn("数据授权 <small>暂不启用</small>", html)
                self.assertNotIn("界面开通", html,
                                 "界面开通与角色管理重复，已合并，不应再作为入口出现")
                sidebar = html.split('<aside class="sidebar">', 1)[1].split(
                    "</aside>", 1)[0]
                for child in ("账号管理", "角色管理", "成员授权", "权限审计"):
                    self.assertNotIn(
                        f'<span class="tx">{child}</span>', sidebar,
                        f"系统设置左侧不应再出现三级入口：{child}",
                    )

    def test_interface_page_redirects_to_role_management(self):
        with self.app.app_context():
            role = Role.query.order_by(Role.id).first()
            self.assertIsNotNone(role)
            rid = role.id
        resp = self.client.get(f"/admin/interface?role_id={rid}")
        self.assertEqual(resp.status_code, 302)
        loc = resp.headers.get("Location", "")
        self.assertIn("/admin/roles", loc)
        self.assertIn(f"role_id={rid}", loc)

    def test_role_create_get_redirects_and_post_creates_role(self):
        """旧页面/书签的 GET 不再 405；正式提交走 POST 并在页内展开表单。"""
        resp = self.client.get("/admin/roles/create")
        self.assertEqual(resp.status_code, 302)
        loc = resp.headers.get("Location", "")
        self.assertIn("/admin/roles", loc)
        self.assertIn("new=1", loc)
        page = self.client.get(loc)
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        match = re.search(r'<form id="roleAddForm"[^>]*>', html)
        self.assertIsNotNone(match)
        self.assertIn('method="post"', match.group(0))
        self.assertNotIn(" hidden", match.group(0))
        self.assertIn("data-no-ajax", match.group(0))

        name = "测试业务助理角色"
        created = self.client.post("/admin/roles/create", data={
            "name": name, "remark": "回归角色", "copy_from": "",
        })
        self.assertEqual(created.status_code, 302)
        self.assertIn("/admin/roles?role_id=", created.headers.get("Location", ""))
        with self.app.app_context():
            role = Role.query.filter_by(name=name).first()
            self.assertIsNotNone(role)
            from services import role_permission_service as rp_svc
            rp_svc.delete_role(role.id, actor="测试")
            db.session.commit()

    def test_member_roles_drawer_separates_permanent_and_temp(self):
        with self.app.app_context():
            admin = User.query.filter_by(username="admin").first()
            self.assertIsNotNone(admin)
            uid = admin.id
        resp = self.client.get(f"/admin/grants/{uid}/roles?embed=1")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn('name="embed" value="1"', html)
        self.assertIn("永久角色", html)
        self.assertIn("临时授权", html)
        self.assertIn("保存永久角色", html)
        self.assertIn("增加临时授权", html)
        for role_name in ("超级管理员", "总经理", "部门经理", "员工"):
            self.assertIn(role_name, html)
        self.assertIn("管理身份", html)
        self.assertRegex(html, r'<input type="checkbox" name="role_ids" value="\d+" checked>')

        grants = self.client.get("/admin/grants").get_data(as_text=True)
        self.assertIn("角色授权", grants)
        self.assertIn(f"/admin/grants/{uid}/roles?embed=1", grants)
        self.assertNotIn('name="role_ids"', grants,
                         "成员清单不应再把角色表单直接塞在表格行里")
        self.assertNotIn('name="temp_role_id"', grants)

    def test_fields_module_switches_by_top_tabs(self):
        customer = self.client.get("/customers/fields")
        self.assertEqual(customer.status_code, 200)
        html = customer.get_data(as_text=True)
        self.assertIn('aria-label="字段管理业务模块"', html)
        self.assertRegex(html, r'class="stab active"[^>]*>客户档案<')
        self.assertRegex(html, r'class="stab "[^>]*>供应商管理<')
        self.assertNotIn('<a href="/customers" class="active">', html,
                         "字段管理页不应把资料管理→客户管理标成当前项")

        supplier = self.client.get("/suppliers/fields")
        self.assertEqual(supplier.status_code, 200)
        html = supplier.get_data(as_text=True)
        self.assertRegex(html, r'class="stab active"[^>]*>供应商管理<')

    def test_server_renders_at_most_one_open_nav_group(self):
        """首次加载与异步换页同一手风琴口径：页面只展开当前所属一级组。"""
        cases = {
            "/workbench": [],
            "/workbench?tab=approvals": ["todo"],
            "/workbench?tab=todo": ["todo"],
            "/crm/recycle": ["todo"],
            "/crm/public": ["biz"],
            "/settings": ["settings"],
            "/customers/maintenance": ["biz"],
            "/customers/fields": ["settings"],
            "/suppliers/fields": ["settings"],
            "/admin/roles": ["settings"],
            "/admin/departments": ["data"],
        }
        for path, expected in cases.items():
            with self.subTest(path=path):
                resp = self.client.get(path)
                self.assertEqual(resp.status_code, 200, path)
                html = resp.get_data(as_text=True)
                sidebar = html.split('<aside class="sidebar">', 1)[1].split(
                    "</aside>", 1)[0]
                expanded = re.findall(
                    r'data-nav-toggle="([^"]+)"[^>]*aria-expanded="true"',
                    sidebar,
                )
                self.assertEqual(expanded, expected,
                                 f"{path} 应只展开当前一级导航组")

        todo_html = self.client.get("/workbench?tab=todo").get_data(as_text=True)
        self.assertIn('<a href="/workbench?tab=todo" class="active">', todo_html,
                      "待办计划必须高亮并展开待办中心")
        self.assertNotIn('<a href="/workbench" class="active">', todo_html,
                         "待办计划不应把首页标成当前项")
        recycle_html = self.client.get("/crm/recycle").get_data(as_text=True)
        self.assertIn('<a href="/crm/recycle" class="active">', recycle_html)
        self.assertNotIn('<a href="/crm/public" class="active">', recycle_html,
                         "回收复核不应再展开业务管理组")

    def test_customer_maintenance_belongs_to_business_group(self):
        """客户维护虽复用客户列表，但归属业务管理，不能错标到资料管理。"""
        resp = self.client.get("/customers/maintenance")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        sidebar = html.split('<aside class="sidebar">', 1)[1].split(
            "</aside>", 1)[0]
        self.assertIn('<a href="/customers/maintenance" class="active">', sidebar)
        self.assertNotIn('<a href="/customers" class="active">', sidebar)
        self.assertIn('data-nav-toggle="biz" aria-expanded="true"', sidebar)
        self.assertIn('data-nav-toggle="data" aria-expanded="false"', sidebar)

    def test_sidebar_subnav_collapses_by_default(self):
        """只有系统设置带二级导航：默认收起，进入设置页或点击父项才展开。"""
        html = self.client.get("/workbench").get_data(as_text=True)
        self.assertIn('data-nav-toggle="settings" aria-expanded="false"', html)
        match = re.search(
            r'data-nav-toggle="settings".*?<div class="subnav"([^>]*)>', html, re.S)
        self.assertIsNotNone(match)
        self.assertIn("hidden", match.group(1))

        html = self.client.get("/settings/ai").get_data(as_text=True)
        self.assertIn('data-nav-toggle="settings" aria-expanded="true"', html)
        match = re.search(
            r'data-nav-toggle="settings".*?<div class="subnav"([^>]*)>', html, re.S)
        self.assertIsNotNone(match)
        self.assertNotIn("hidden", match.group(1))

    def test_async_ui_asset_loaded(self):
        """站内跳转由异步层接管，静态资源必须随页面一起交付。"""
        html = self.client.get("/workbench").get_data(as_text=True)
        self.assertIn("async-ui.js", html)
        asset = ROOT / "shenhui_app" / "static" / "js" / "async-ui.js"
        self.assertTrue(asset.exists())
        source = asset.read_text(encoding="utf-8")
        self.assertIn("shNavigate", source)
        self.assertIn("sh:page", source)

    def test_save_one_section_keeps_others(self):
        with self.app.app_context():
            set_setting("ai_model", "keep-me")
            set_setting("smtp_host", "keep-smtp")
            db.session.commit()
        resp = self.client.post("/settings/save", data={
            "section": "mail", "smtp_host": "smtp.qq.com", "smtp_port": "465",
            "smtp_security": "ssl",
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            self.assertEqual(get_setting("smtp_host"), "smtp.qq.com")
            self.assertEqual(get_setting("ai_model"), "keep-me")
            self.assertEqual(get_setting("smtp_use_tls"), "0")

        resp = self.client.post("/settings/save", data={
            "section": "ai", "ai_model": "deepseek-flash", "ai_temperature": "0.2",
            "ai_reasoning_effort": "none", "ai_ocr_url": "https://ocr.example.com/v1/tools/ocr",
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            self.assertEqual(get_setting("ai_model"), "deepseek-flash")
            self.assertEqual(get_setting("smtp_host"), "smtp.qq.com")
            self.assertEqual(get_setting("ai_temperature"), "0.2")

    def test_notification_email_toggle_saved_without_expiry_reminder_ui(self):
        with self.app.app_context():
            set_setting("notification_email_enabled", "0")
            db.session.commit()
        html = self.client.get("/settings/mail").get_data(as_text=True)
        self.assertIn('name="notification_email_enabled"', html)
        self.assertRegex(html, r'<option value="0" selected>关闭（只发站内待办）</option>')
        self.assertNotIn("到期提醒", html)
        for field in ("remind_enabled", "remind_w1", "remind_w2", "remind_at", "mail_mode"):
            self.assertNotIn(f'name="{field}"', html)

        resp = self.client.post("/settings/save", data={
            "section": "mail", "notification_email_enabled": "1",
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            self.assertEqual(get_setting("notification_email_enabled"), "1")
        # 复位，避免影响其它用例
        with self.app.app_context():
            set_setting("notification_email_enabled", "0")
            db.session.commit()

    def test_invalid_section_rejected(self):
        resp = self.client.post("/settings/save", data={"section": "__all__", "unit_name": "x"})
        self.assertEqual(resp.status_code, 400)

    def test_test_mail_uses_smtp(self):
        result = {"ok": True, "message": "发送成功（ssl / 465）"}
        with patch("blueprints.settings.send_mail",
                   return_value=(True, result["message"])) as mock:
            resp = self.client.post("/settings/test-mail", data={"recipient": "a@example.com"},
                                    follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        mock.assert_called_once()
        self.assertEqual(mock.call_args.args[2], "a@example.com")
        with self.app.app_context():
            log = OpLog.query.filter_by(action="测试邮件").order_by(OpLog.id.desc()).first()
            self.assertIn("发送成功", log.detail)

    def test_test_ai_stays_on_ai_tab(self):
        stub = {
            "ok": True, "message": "两段都通", "model": "deepseek-flash", "url": "x", "ocr_url": "y",
            "chat": {"ok": True}, "ocr": {"ok": True},
        }
        with patch("utils.ai_ocr.test_connection", return_value=stub):
            resp = self.client.post("/settings/test-ai", follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("两段都通", resp.get_data(as_text=True))
        self.assertIn("AI 设置", resp.get_data(as_text=True))

    def test_crm_section_keeps_multi_depts(self):
        """多选部门合成逗号串；同一次保存不会清掉别的分区。"""
        with self.app.app_context():
            from models import Dept
            prev_depts = get_setting("crm_sales_depts", "")
            prev_days = get_setting("crm_stale_days", "180")
            set_setting("unit_name", "别动我")
            # 部门名唯一，重复跑测试要复用已有行
            depts = []
            for name in ("CRM设置测试A", "CRM设置测试B"):
                d = Dept.query.filter_by(name=name).first() or Dept(name=name)
                if d.id is None:
                    db.session.add(d)
                depts.append(d)
            db.session.commit()
            ids = [str(d.id) for d in depts]
        try:
            resp = self.client.post("/settings/save", data={
                "section": "crm", "crm_stale_days": "150",
                "crm_sales_depts": [ids[0], ids[1]],
            }, follow_redirects=True)
            self.assertEqual(resp.status_code, 200)
            with self.app.app_context():
                self.assertEqual(get_setting("crm_stale_days"), "150")
                self.assertEqual(get_setting("crm_sales_depts"), ",".join(ids))
                self.assertEqual(get_setting("unit_name"), "别动我")
            # 取消全部勾选 = 清空白名单（不是"没提交"）
            self.client.post("/settings/save", data={
                "section": "crm", "crm_stale_days": "150",
            }, follow_redirects=True)
            with self.app.app_context():
                self.assertEqual(get_setting("crm_sales_depts"), "")
        finally:
            # 这个库可能和其他测试文件共用，跑完把白名单还原，别把别的用例挡在门外
            with self.app.app_context():
                set_setting("crm_sales_depts", prev_depts)
                set_setting("crm_stale_days", prev_days)
                db.session.commit()

    def test_crm_switch_and_claim_window_removed(self):
        """crm_enabled 开关与「认领后成交窗口」已移出设置页。

        2026-12-10 客户裁定：① 数据范围统一走新权限体系，不再提供
        「四级可见/旧数据范围」开关；② 认领后成交窗口改为看板筛选（claim_window），
        不再由系统设置维护。设置页必须收敛到只剩「本期」窗口。
        """
        html = self.client.get("/settings/crm").get_data(as_text=True)
        self.assertNotIn('name="crm_enabled"', html)
        self.assertNotIn('name="crm_claim_deal_window_days"', html)
        self.assertIn('name="crm_stats_period_days"', html)

    def test_health_rule_configuration_removed_from_settings(self):
        """健康度规则卡已迁到维护看板，设置页不再暴露任何 health_* 控件。"""
        html = self.client.get("/settings/crm").get_data(as_text=True)
        self.assertNotIn("健康度模型", html)
        self.assertNotIn("健康度跟进频次窗口", html)
        for name in (
            "health_weight_followup_freq", "health_weight_stale_days",
            "health_weight_stage", "health_weight_deal",
            "health_followup_target", "health_deal_window_days",
            "health_stale_full_days", "health_stale_half_days",
            "health_stale_zero_days", "health_level_healthy",
            "health_level_attention", "health_level_warning",
        ):
            self.assertNotIn(f'name="{name}"', html)

    def test_dingtalk_section_rejects_bad_field_map(self):
        """字段映射写错 JSON 时不覆盖原值，页面不 500。"""
        self.client.post("/settings/save", data={
            "section": "dingtalk", "dingtalk_app_key": "ding-key",
            "dingtalk_form_field_map": '{"样品名称": "sample_name"}',
        }, follow_redirects=True)
        with self.app.app_context():
            good = get_setting("dingtalk_form_field_map")
            self.assertIn("sample_name", good)
        resp = self.client.post("/settings/save", data={
            "section": "dingtalk", "dingtalk_form_field_map": "{ 这不是 JSON",
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            self.assertEqual(get_setting("dingtalk_form_field_map"), good)
        # 密码留空不清空
        with self.app.app_context():
            set_setting("dingtalk_app_secret", "sec-keep")
            db.session.commit()
        self.client.post("/settings/save", data={
            "section": "dingtalk", "dingtalk_app_secret": "",
        }, follow_redirects=True)
        with self.app.app_context():
            self.assertEqual(get_setting("dingtalk_app_secret"), "sec-keep")


class MailSecurityTest(unittest.TestCase):
    def test_port_and_legacy_compat(self):
        values = {"smtp_security": "", "smtp_use_tls": "0"}
        with patch.object(mailer, "get_setting", side_effect=lambda k, d=None: values.get(k, d)):
            self.assertEqual(mailer.smtp_security("smtp.qq.com", 465), "ssl")
            self.assertEqual(mailer.smtp_security("smtp.qq.com", 587), "starttls")
            self.assertEqual(mailer.smtp_security("smtp.qq.com", 25), "none")
            values["smtp_use_tls"] = "1"
            self.assertEqual(mailer.smtp_security("smtp.qq.com", 25), "starttls")
        with patch.object(mailer, "get_setting", side_effect=lambda k, d=None: {"smtp_security": "ssl"}.get(k, d)):
            self.assertEqual(mailer.smtp_security("smtp.qq.com", 587), "ssl")

    def test_closed_connection_hint(self):
        hint = mailer._mail_error_hint(
            ConnectionError("Connection unexpectedly closed"), "none", 25)
        self.assertIn("加密方式与端口不匹配", hint)
        self.assertIn("465", hint)


class AiFillableConfigTest(unittest.TestCase):
    def setUp(self):
        self.values = {
            "ai_enabled": "1", "ai_base_url": "https://api.deepseek.com",
            "ai_api_key": "K", "ai_model": "deepseek-flash", "ai_timeout": "120",
            "ai_max_pages": "5", "ai_ocr_purpose": "text_recognition",
            "ai_ocr_api_key": "OCR", "ai_ocr_url": "https://ocr.example.com/v1/tools/ocr",
            "ai_ocr_timeout": "240", "ai_temperature": "0.2", "ai_max_tokens": "4096",
            "ai_reasoning_effort": "none",
        }
        self.orig = ai_ocr.get_setting
        ai_ocr.get_setting = lambda key, default=None: self.values.get(key, default)

    def tearDown(self):
        ai_ocr.get_setting = self.orig

    def test_all_fields_read(self):
        cfg = ai_ocr.ai_config()
        self.assertEqual(cfg["temperature"], 0.2)
        self.assertEqual(cfg["max_tokens"], 4096)
        self.assertEqual(cfg["reasoning_effort"], "none")
        ocr = ai_ocr.ocr_config()
        self.assertEqual(ocr["url"], "https://ocr.example.com/v1/tools/ocr")
        self.assertEqual(ocr["timeout"], 240)

    def test_payload_build(self):
        payload = ai_ocr.build_chat_payload(ai_ocr.ai_config(), [{"role": "user", "content": "hi"}])
        self.assertEqual(payload["temperature"], 0.2)
        self.assertEqual(payload["max_tokens"], 4096)
        self.assertEqual(payload["reasoning_effort"], "none")
        self.assertEqual(payload["model"], "deepseek-flash")

    def test_blank_optional_fields_not_sent(self):
        for key in ("ai_temperature", "ai_max_tokens", "ai_reasoning_effort"):
            self.values[key] = ""
        payload = ai_ocr.build_chat_payload(ai_ocr.ai_config(), [])
        self.assertNotIn("temperature", payload)
        self.assertNotIn("max_tokens", payload)
        self.assertNotIn("reasoning_effort", payload)


if __name__ == "__main__":
    unittest.main()
