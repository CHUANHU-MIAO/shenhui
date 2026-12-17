"""档案按档案可见范围 + 动作级权限测试（2026-12-16 需求批次 §三-1）。

覆盖：
1. 默认 baseline 沿用角色基线（员工仅本人、部门经理本部门）——既有行为零收窄；
2. visibility=all 全公司可读、download 单独收紧为 private；
3. visibility=specified 指定人员/部门可读；
4. 各动作（下载/删除/分享）独立作用域生效；
5. 管理身份调整权限走服务端校验并写操作日志，员工不可自行放宽。
"""
import io
import unittest

from tests.test_archives import ArchiveBase
from extensions import db
from models import Archive, OpLog

from services import archive_service as svc


class TestArchiveGranularPermissions(ArchiveBase):
    def _upload_with(self, client, title, **extra):
        data = {
            "title": title,
            "category": "荣誉资质",
            "file": (io.BytesIO(b"content"), "t.pdf"),
        }
        data.update(extra)
        return client.post(
            "/archives/upload", data=data, content_type="multipart/form-data"
        )

    def test_default_baseline_keeps_role_scope(self):
        client = self.login(self.staff_a.id)
        self._upload_with(client, "基线档案")
        arc = self.archive_of("基线档案")
        self.assertEqual(arc.visibility, "baseline")
        self.assertEqual(arc.perm_download, "inherit")
        # 同部门员工不可见/不可下载（旧口径）
        self.assertEqual(
            self.login(self.staff_b.id).get(f"/archives/{arc.id}/download").status_code,
            403,
        )
        # 本部门经理可见
        self.assertEqual(
            self.login(self.mgr1.id).get(f"/archives/{arc.id}/download").status_code,
            200,
        )

    def test_visibility_all_with_private_download(self):
        client = self.login(self.staff_a.id)
        self._upload_with(
            client, "全公司可读", visibility="all", perm_download="private"
        )
        arc = self.archive_of("全公司可读")
        # 列表对其他员工可见（查看继承 visibility=all）
        html = self.login(self.staff_d2.id).get("/archives").get_data(as_text=True)
        self.assertIn("全公司可读", html)
        # 下载被单独收紧为仅本人 → 其他员工 403，本人 200
        self.assertEqual(
            self.login(self.staff_d2.id).get(f"/archives/{arc.id}/download").status_code,
            403,
        )
        self.assertEqual(
            self.login(self.staff_a.id).get(f"/archives/{arc.id}/download").status_code,
            200,
        )

    def test_visibility_specified_user_and_dept(self):
        client = self.login(self.staff_a.id)
        self._upload_with(
            client,
            "指定范围档案",
            visibility="specified",
            visible_dept_ids=str(self.d2.id),
            visible_user_ids=str(self.staff_b.id),
        )
        arc = self.archive_of("指定范围档案")
        self.assertEqual(
            self.login(self.staff_b.id).get(f"/archives/{arc.id}/download").status_code,
            200,
        )
        self.assertEqual(
            self.login(self.staff_d2.id).get(f"/archives/{arc.id}/download").status_code,
            200,
        )
        self.assertEqual(
            self.login(self.gm.id).get(f"/archives/{arc.id}/download").status_code, 200
        )

    def test_action_scopes_delete_and_share(self):
        client = self.login(self.staff_a.id)
        self._upload_with(
            client,
            "动作分离档案",
            visibility="all",
            perm_delete="private",
            perm_share="private",
        )
        arc = self.archive_of("动作分离档案")
        other = self.login(self.staff_d2.id)
        # 其他员工可查看/下载（继承 all）
        self.assertEqual(other.get(f"/archives/{arc.id}/download").status_code, 200)
        # 但删除/生成链接被收紧为仅本人 → 403
        self.assertEqual(
            other.post(f"/archives/{arc.id}/delete").status_code, 403
        )
        self.assertEqual(
            other.post(f"/archives/{arc.id}/share", data={"hours": "0"}).status_code,
            403,
        )

    def test_permission_adjust_server_side_and_audit(self):
        client = self.login(self.staff_a.id)
        self._upload_with(client, "待调整权限")
        arc = self.archive_of("待调整权限")
        # 员工本人不能自行放宽（仅管理身份可调整）
        resp = client.post(
            f"/archives/{arc.id}/permissions", data={"visibility": "all"}
        )
        self.assertEqual(resp.status_code, 403)
        # 部门经理可调整
        mgr = self.login(self.mgr1.id)
        resp = mgr.post(
            f"/archives/{arc.id}/permissions",
            data={"visibility": "all", "perm_download": "all"},
        )
        self.assertEqual(resp.status_code, 302)
        db.session.expire_all()
        arc = db.session.get(Archive, arc.id)
        self.assertEqual(arc.visibility, "all")
        self.assertEqual(arc.perm_download, "all")
        log = OpLog.query.filter_by(action="调整档案权限").order_by(
            OpLog.id.desc()).first()
        self.assertIsNotNone(log)
        self.assertIn("待调整权限", log.detail or "")

    def test_action_scope_cannot_exceed_visibility(self):
        """动作权限只能等于或小于可见范围；上传和修改都在服务端拦截。"""
        client = self.login(self.staff_a.id)
        resp = self._upload_with(
            client, "越权下载档案", visibility="dept", perm_download="all"
        )
        self.assertEqual(resp.status_code, 302)
        self.assertIsNone(Archive.query.filter_by(title="越权下载档案").first())

        self._upload_with(client, "合法待修改档案")
        arc = self.archive_of("合法待修改档案")
        before = (arc.visibility, arc.perm_download)
        mgr = self.login(self.mgr1.id)
        resp = mgr.post(
            f"/archives/{arc.id}/permissions",
            data={"visibility": "dept", "perm_download": "all"},
        )
        self.assertEqual(resp.status_code, 302)
        db.session.expire_all()
        arc = db.session.get(Archive, arc.id)
        self.assertEqual((arc.visibility, arc.perm_download), before,
                         "非法组合不得落库")

        # 合法收窄: 本部门可见 + 下载仅上传人；查看权限由可见范围决定，不再单独接受。
        resp = mgr.post(
            f"/archives/{arc.id}/permissions",
            data={"visibility": "dept", "perm_download": "private",
                  "perm_view": "all"},
        )
        self.assertEqual(resp.status_code, 302)
        db.session.expire_all()
        arc = db.session.get(Archive, arc.id)
        self.assertEqual(arc.visibility, "dept")
        self.assertEqual(arc.perm_download, "private")
        self.assertEqual(arc.perm_view, "inherit")

    def test_specified_lists_only_saved_for_specified_visibility(self):
        """切换到本部门/全公司后不保留隐藏的指定部门名单。"""
        client = self.login(self.staff_a.id)
        self._upload_with(
            client, "清理残留指定部门", visibility="dept",
            visible_dept_ids=str(self.d2.id), visible_user_ids=str(self.staff_b.id),
        )
        arc = self.archive_of("清理残留指定部门")
        self.assertIsNone(arc.visible_dept_ids)
        self.assertIsNone(arc.visible_user_ids)

        # 指定范围必须有指定对象，否则拒绝
        resp = self._upload_with(client, "空指定范围", visibility="specified")
        self.assertEqual(resp.status_code, 302)
        self.assertIsNone(Archive.query.filter_by(title="空指定范围").first())

    def test_legacy_broader_action_is_capped(self):
        """历史脏数据“可见=本部门、下载=全公司”运行时按 fail-closed 处理。"""
        client = self.login(self.staff_a.id)
        self._upload_with(client, "历史越权数据", visibility="dept")
        arc = self.archive_of("历史越权数据")
        arc.visibility = "dept"
        arc.perm_download = "all"
        db.session.commit()
        # 其他部门员工不能利用历史脏值下载
        self.assertFalse(svc.can(arc, self.staff_d2, "download"))
        self.assertIsNone(
            svc.visible_query(self.staff_d2, "download")
            .filter(Archive.id == arc.id).first()
        )
        # 上传人本人仍按基线/可见范围可下载
        self.assertTrue(svc.can(arc, self.staff_a, "download"))

        # 重新进权限抽屉时显示为合法收窄值（仅本人），保存后落库修正
        mgr = self.login(self.mgr1.id)
        page = mgr.get(f"/archives/{arc.id}/permissions?embed=1")
        self.assertEqual(page.status_code, 200)
        self.assertIn('data-archive-perm-form', page.get_data(as_text=True))
        resp = mgr.post(
            f"/archives/{arc.id}/permissions",
            data={"visibility": "dept", "perm_download": "private"},
        )
        self.assertEqual(resp.status_code, 302)
        db.session.expire_all()
        self.assertEqual(db.session.get(Archive, arc.id).perm_download, "private")

    def test_permission_editor_is_drawer_not_inline_table(self):
        """列表不再把竖排权限表单塞进单元格；点击权限打开独立抽屉表单。"""
        client = self.login(self.staff_a.id)
        self._upload_with(client, "抽屉权限档案")
        arc = self.archive_of("抽屉权限档案")
        mgr = self.login(self.mgr1.id)

        center_html = mgr.get("/archives").get_data(as_text=True)
        self.assertNotIn(f'action="/archives/{arc.id}/permissions"', center_html,
                         "列表单元格不应再内嵌权限表单")
        self.assertNotIn("保存权限", center_html,
                         "列表页不应再出现内嵌的权限保存按钮")
        self.assertNotIn(f"/archives/{arc.id}/permissions?embed=1", center_html,
                         "权限调整只保留在业务管理的档案视图")
        self.assertIn("archivePermRules", center_html)
        self.assertIn("archive-permissions.js", center_html)

        list_html = mgr.get("/archives/library").get_data(as_text=True)
        self.assertNotIn(f'action="/archives/{arc.id}/permissions"', list_html,
                         "列表单元格不应再内嵌权限表单")
        self.assertNotIn("保存权限", list_html,
                         "列表页不应再出现内嵌的权限保存按钮")
        self.assertIn(f"/archives/{arc.id}/permissions?embed=1", list_html)

        editor = mgr.get(f"/archives/{arc.id}/permissions?embed=1")
        self.assertEqual(editor.status_code, 200)
        body = editor.get_data(as_text=True)
        self.assertIn('data-archive-perm-form', body)
        self.assertIn('data-perm-visibility', body)
        self.assertIn("archivePermRules", body)
        self.assertIn("archive-permissions.js", body)
        self.assertIn('name="perm_download"', body)
        self.assertNotIn('name="perm_view"', body,
                         "查看由可见范围控制，不再重复设置")
        # 员工不能打开管理型权限编辑
        self.assertEqual(
            self.login(self.staff_a.id).get(
                f"/archives/{arc.id}/permissions?embed=1").status_code,
            403,
        )

    def test_generic_attachment_download_respects_archive_action(self):
        """通用附件下载端点也必须服从档案 perm_download。"""
        client = self.login(self.staff_a.id)
        self._upload_with(
            client, "附件下载动作", visibility="all", perm_download="private"
        )
        arc = self.archive_of("附件下载动作")
        att = svc.active_attachment(arc)
        self.assertIsNotNone(att)
        other = self.login(self.staff_d2.id)
        self.assertEqual(other.get(f"/archives/{arc.id}/download").status_code, 403)
        self.assertEqual(other.get(f"/attachment/{att.id}/download").status_code, 403)
        owner = self.login(self.staff_a.id)
        self.assertEqual(owner.get(f"/attachment/{att.id}/download").status_code, 200)

    def test_action_scope_options_are_bounded(self):
        """前端选项数据只允许更小作用域，不包含超范围选项。"""
        self.assertEqual(
            [value for value, _label in svc.action_scope_options("dept")],
            ["inherit", "private"],
        )
        self.assertEqual(
            [value for value, _label in svc.action_scope_options("all")],
            ["inherit", "dept", "private"],
        )
        self.assertEqual(
            [value for value, _label in svc.action_scope_options("specified")],
            ["inherit", "private"],
        )
        self.assertEqual(
            [value for value, _label in svc.action_scope_options("baseline")],
            ["inherit"],
        )


if __name__ == "__main__":
    unittest.main()
