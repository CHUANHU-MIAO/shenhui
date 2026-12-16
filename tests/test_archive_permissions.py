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


if __name__ == "__main__":
    unittest.main()
