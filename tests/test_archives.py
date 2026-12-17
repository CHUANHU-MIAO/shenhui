"""档案管理工作台 + 部门经理/负责人联动测试。

覆盖：
1. 档案上传（复用字典维护的 archive_category）、列表、下载、生成下载链接与公开下载；
2. 数据范围：员工只看自己的、部门经理看本部门、总经理/超管看全部；越权下载 403；
3. 档案管理对全部部门开放（非销售部门员工也能访问/上传）；
4. 直接访问通用附件下载端点也按档案权限拦截；
5. 部门经理账号自动成为所属部门负责人；角色变更/停用自动解除；负责人页面指派同步角色。
"""
import io
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_archives")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from config import DEPT_MANAGER, STAFF, SUPER_ADMIN  # noqa: E402
from extensions import db  # noqa: E402
from models import (Archive, Attachment, Dept, FileShare, OpLog, Role, User)  # noqa: E402
from services import archive_service as archive_svc  # noqa: E402
from services import dept_leader_service as leader_svc  # noqa: E402


class ArchiveBase(unittest.TestCase):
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
        try:
            cls._cleanup()
            db.session.commit()
        finally:
            db.session.remove()
            cls._ctx.pop()

    @classmethod
    def _seed(cls):
        cls.roles = {r.name: r for r in Role.query.all()}
        def dept(name):
            row = Dept.query.filter_by(name=name).first()
            if row is None:
                row = Dept(name=name, sort=50, status="启用")
                db.session.add(row); db.session.commit()
            return row
        cls.d1 = dept("ARC销售一部")
        cls.d2 = dept("ARC技术部")
        def user(username, name, role_name, dept_row):
            row = User.query.filter_by(username=username).first()
            if row is None:
                row = User(username=username, real_name=name, dept_id=dept_row.id,
                           role_id=cls.roles[role_name].id, password_hash="x",
                           status="启用", must_change_password=False)
                db.session.add(row)
            row.role_id = cls.roles[role_name].id
            row.dept_id = dept_row.id
            row.status = "启用"
            row.must_change_password = False
            db.session.commit()
            return row
        cls.staff_a = user("arc_staff_a", "档案员工甲", STAFF, cls.d1)
        cls.staff_b = user("arc_staff_b", "档案员工乙", STAFF, cls.d1)
        cls.staff_d2 = user("arc_staff_c", "技术部员工", STAFF, cls.d2)
        cls.mgr1 = user("arc_mgr1", "档案一部经理", DEPT_MANAGER, cls.d1)
        cls.mgr2 = user("arc_mgr2", "档案二部经理", DEPT_MANAGER, cls.d2)
        cls.gm = user("arc_gm", "档案总经理", "总经理", cls.d1)
        cls.super_user = user("arc_super", "档案超管", SUPER_ADMIN, cls.d1)
        leader_svc.sync_all_existing()
        # 清理历史测试档案与关联附件/分享
        cls._cleanup()
        db.session.commit()

    @classmethod
    def _cleanup(cls):
        names = ["arc_staff_a", "arc_staff_b", "arc_staff_c", "arc_mgr1", "arc_mgr2",
                 "arc_gm", "arc_super"]
        user_ids = [u.id for u in User.query.filter(User.username.in_(names)).all()]
        archives = Archive.query.filter(Archive.owner_id.in_(user_ids)).all() if user_ids else []
        aids = [a.id for a in archives]
        if aids:
            att_ids = [a.id for a in Attachment.query.filter(
                Attachment.biz_type == "archive", Attachment.biz_id.in_(aids)).all()]
            if att_ids:
                FileShare.query.filter(FileShare.attachment_id.in_(att_ids)).delete(
                    synchronize_session=False)
                Attachment.query.filter(Attachment.id.in_(att_ids)).delete(
                    synchronize_session=False)
            Archive.query.filter(Archive.id.in_(aids)).delete(synchronize_session=False)

    def setUp(self):
        self._cleanup()
        db.session.commit()

    def login(self, user_id):
        from flask import g
        g.pop("_login_user", None)
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(user_id)
            sess["_fresh"] = True
        return client

    def upload(self, client, title):
        return client.post(
            "/archives/upload",
            data={
                "title": title,
                "category": "荣誉资质",
                "file": (io.BytesIO(b"archive-content"), "test.pdf"),
            },
            content_type="multipart/form-data",
        )

    def archive_of(self, title):
        return Archive.query.filter_by(title=title).order_by(Archive.id.desc()).first()


class TestArchiveWorkbench(ArchiveBase):
    def test_upload_download_share_public_link(self):
        client = self.login(self.staff_a.id)
        resp = self.upload(client, "员工甲档案")
        self.assertEqual(resp.status_code, 302)
        arc = self.archive_of("员工甲档案")
        self.assertIsNotNone(arc)
        self.assertEqual(arc.category, "荣誉资质")
        self.assertTrue(arc.archive_no.startswith("DA-"))
        att = archive_svc.active_attachment(arc)
        self.assertIsNotNone(att)

        body = client.get("/archives").get_data(as_text=True)
        self.assertIn("员工甲档案", body)
        self.assertIn("档案管理", body)

        dl = client.get(f"/archives/{arc.id}/download")
        self.assertEqual(dl.status_code, 200)
        self.assertEqual(dl.data, b"archive-content")

        share = client.post(f"/archives/{arc.id}/share",
                            data={"hours": "72", "passcode": "1234"})
        self.assertEqual(share.status_code, 302)
        row = FileShare.query.filter_by(attachment_id=att.id).first()
        self.assertIsNotNone(row)
        public = self.app.test_client().post(
            f"/a/{row.token}", data={"code": "1234"})
        self.assertEqual(public.status_code, 200)
        self.assertEqual(public.data, b"archive-content")
        wrong = self.app.test_client().post(
            f"/a/{row.token}", data={"code": "0000"})
        self.assertEqual(wrong.status_code, 403)

    def test_scope_staff_own_manager_dept_gm_all(self):
        self.upload(self.login(self.staff_a.id), "甲档案")
        self.upload(self.login(self.staff_b.id), "乙档案")
        self.upload(self.login(self.staff_d2.id), "技术部档案")
        a = self.archive_of("甲档案")
        b = self.archive_of("乙档案")
        t = self.archive_of("技术部档案")

        # 员工只看自己的
        body_a = self.login(self.staff_a.id).get("/archives").get_data(as_text=True)
        self.assertIn("甲档案", body_a)
        self.assertNotIn("乙档案", body_a)
        self.assertNotIn("技术部档案", body_a)
        self.assertEqual(self.login(self.staff_b.id).get(f"/archives/{a.id}/download").status_code, 403)
        att_a = archive_svc.active_attachment(a)
        self.assertEqual(
            self.login(self.staff_b.id).get(f"/attachment/{att_a.id}/download").status_code, 403)

        # 部门经理看本部门，不看其他部门
        body_m1 = self.login(self.mgr1.id).get("/archives").get_data(as_text=True)
        self.assertIn("甲档案", body_m1)
        self.assertIn("乙档案", body_m1)
        self.assertNotIn("技术部档案", body_m1)
        self.assertEqual(self.login(self.mgr2.id).get(f"/archives/{a.id}/download").status_code, 403)
        self.assertEqual(self.login(self.mgr1.id).get(f"/archives/{t.id}/download").status_code, 403)
        # 本部门经理可下载部门内他人档案
        self.assertEqual(self.login(self.mgr1.id).get(f"/archives/{a.id}/download").status_code, 200)

        # 总经理 / 超管看全部
        for u in (self.gm, self.super_user):
            body = self.login(u.id).get("/archives").get_data(as_text=True)
            self.assertIn("甲档案", body)
            self.assertIn("技术部档案", body)
            self.assertEqual(self.login(u.id).get(f"/archives/{t.id}/download").status_code, 200)

    def test_all_departments_open(self):
        client = self.login(self.staff_d2.id)
        body = client.get("/archives").get_data(as_text=True)
        self.assertEqual(client.get("/archives").status_code, 200)
        self.assertIn("上传档案", body)
        resp = self.upload(client, "非销售部门档案")
        self.assertEqual(resp.status_code, 302)
        self.assertIsNotNone(self.archive_of("非销售部门档案"))

    def test_file_center_and_library_actions_are_split(self):
        """资料管理只留替换/生成下载链接/作废；业务档案视图保留权限与下载。"""
        self.upload(self.login(self.staff_a.id), "动作分流档案")
        arc = self.archive_of("动作分流档案")
        mgr = self.login(self.mgr1.id)

        center = mgr.get("/archives").get_data(as_text=True)
        self.assertIn(f'action="/archives/{arc.id}/replace"', center)
        self.assertIn(">替换</summary>", center)
        self.assertIn(">生成下载链接</summary>", center)
        self.assertIn(">作废</button>", center)
        self.assertNotIn(f'href="/archives/{arc.id}/download"', center,
                         "资料管理不再提供直接下载（文件名也不应再是下载链接）")
        self.assertNotIn(f"/archives/{arc.id}/permissions?embed=1", center,
                         "资料管理不再提供权限调整入口")

        library = mgr.get("/archives/library").get_data(as_text=True)
        self.assertIn(f"/archives/{arc.id}/permissions?embed=1", library)
        self.assertIn(f'href="/archives/{arc.id}/download"', library)
        self.assertIn(">下载</a>", library)
        self.assertNotIn(f'action="/archives/{arc.id}/replace"', library)
        self.assertNotIn(f'action="/archives/{arc.id}/share"', library)
        self.assertNotIn(f'action="/archives/{arc.id}/delete"', library)

    def test_replace_file_keeps_record_and_revokes_old_links(self):
        owner = self.login(self.staff_a.id)
        self.upload(owner, "待替换档案")
        arc = self.archive_of("待替换档案")
        old_att = archive_svc.active_attachment(arc)
        before = (
            arc.archive_no, arc.visibility, arc.perm_download,
            arc.perm_edit, arc.visible_dept_ids, arc.visible_user_ids,
        )
        owner.post(f"/archives/{arc.id}/share", data={"hours": "72", "passcode": ""})
        old_share = FileShare.query.filter_by(attachment_id=old_att.id).order_by(
            FileShare.id.desc()).first()
        self.assertIsNotNone(old_share)

        # 缺文件不破坏当前档案
        missing = owner.post(f"/archives/{arc.id}/replace",
                             data={}, content_type="multipart/form-data")
        self.assertEqual(missing.status_code, 302)
        db.session.expire_all()
        self.assertEqual(archive_svc.active_attachment(arc).id, old_att.id)

        replaced = owner.post(
            f"/archives/{arc.id}/replace",
            data={"file": (io.BytesIO(b"new-archive-content"), "new-file.pdf")},
            content_type="multipart/form-data",
        )
        self.assertEqual(replaced.status_code, 302)
        db.session.expire_all()
        arc = db.session.get(Archive, arc.id)
        new_att = archive_svc.active_attachment(arc)
        self.assertNotEqual(new_att.id, old_att.id)
        self.assertEqual(new_att.original_name, "new-file.pdf")
        self.assertEqual(
            (arc.archive_no, arc.visibility, arc.perm_download,
             arc.perm_edit, arc.visible_dept_ids, arc.visible_user_ids),
            before,
            "替换文件不改档案编号、可见范围或权限",
        )
        old_row = db.session.get(Attachment, old_att.id)
        self.assertEqual(old_row.status, "deleted")
        old_share = db.session.get(FileShare, old_share.id)
        self.assertEqual(old_share.status, "已失效")

        dl = owner.get(f"/archives/{arc.id}/download")
        self.assertEqual(dl.status_code, 200)
        self.assertEqual(dl.data, b"new-archive-content")
        dl.close()
        old_link = self.app.test_client().post(f"/a/{old_share.token}", data={})
        self.assertNotEqual(old_link.status_code, 200)
        log = OpLog.query.filter_by(
            action="替换档案文件", object_id=arc.archive_no).order_by(
            OpLog.id.desc()).first()
        self.assertIsNotNone(log)
        self.assertIn("new-file.pdf", log.detail)

    def test_replace_requires_edit_permission(self):
        owner = self.login(self.staff_a.id)
        resp = owner.post(
            "/archives/upload",
            data={
                "title": "仅上传人可编辑档案", "category": "荣誉资质",
                "visibility": "all", "perm_edit": "private",
                "file": (io.BytesIO(b"original"), "original.pdf"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 302)
        arc = self.archive_of("仅上传人可编辑档案")
        old_att = archive_svc.active_attachment(arc)
        other = self.login(self.staff_b.id)
        forbidden = other.post(
            f"/archives/{arc.id}/replace",
            data={"file": (io.BytesIO(b"hacked"), "hacked.pdf")},
            content_type="multipart/form-data",
        )
        self.assertEqual(forbidden.status_code, 403)
        db.session.expire_all()
        self.assertEqual(archive_svc.active_attachment(arc).id, old_att.id)
        self.assertEqual(db.session.get(Attachment, old_att.id).status, "active")

    def test_invalid_category_and_delete(self):
        client = self.login(self.staff_a.id)
        bad = client.post("/archives/upload", data={
            "title": "非法类别", "category": "不存在的类别",
            "file": (io.BytesIO(b"x"), "x.pdf"),
        }, content_type="multipart/form-data")
        self.assertEqual(bad.status_code, 302)
        self.assertIsNone(self.archive_of("非法类别"))
        self.upload(client, "待作废档案")
        arc = self.archive_of("待作废档案")
        self.assertEqual(client.post(f"/archives/{arc.id}/delete").status_code, 302)
        db.session.expire_all()
        self.assertEqual(db.session.get(Archive, arc.id).status, "已作废")
        self.assertNotIn("待作废档案",
                         self.login(self.staff_a.id).get("/archives").get_data(as_text=True))

    def test_dictionary_has_archive_category(self):
        body = self.login(self.super_user.id).get("/settings/dictionary").get_data(as_text=True)
        self.assertIn("档案类别", body)


class TestDeptLeaderLinkage(ArchiveBase):
    def test_manager_role_syncs_dept_leader(self):
        # 现有 mgr1 是部门经理且已由 init_db / 联动同步为负责人
        db.session.expire_all()
        self.assertEqual(db.session.get(Dept, self.d1.id).leader_id, self.mgr1.id)
        self.assertEqual(db.session.get(Dept, self.d2.id).leader_id, self.mgr2.id)

        client = self.login(self.super_user.id)
        # 新建部门经理账号 → 自动成为部门负责人（幂等：残留的 ARC工程部 复用）
        dept = Dept.query.filter_by(name="ARC工程部").first()
        if dept is None:
            dept = Dept(name="ARC工程部", sort=60, status="启用")
            db.session.add(dept); db.session.commit()
        from models import Employee as _Emp, UserRole as _UR
        _old = User.query.filter_by(username="arc_newmgr").first()
        if _old is not None:
            _UR.query.filter_by(user_id=_old.id).delete()
            _Emp.query.filter_by(employee_no="arc_newmgr").delete()
            User.query.filter_by(username="arc_newmgr").delete()
            dept.leader_id = None
            db.session.commit()
        resp = client.post("/admin/users", data={
            "username": "arc_newmgr", "real_name": "新经理", "password": "123456",
            "dept_id": str(dept.id), "role_id": str(self.roles[DEPT_MANAGER].id),
        })
        self.assertEqual(resp.status_code, 302)
        new_mgr = User.query.filter_by(username="arc_newmgr").one()
        db.session.expire_all()
        self.assertEqual(db.session.get(Dept, dept.id).leader_id, new_mgr.id)

        # 角色改为员工 → 自动解除负责人
        client.post(f"/admin/users/{new_mgr.id}/edit", data={
            "real_name": "新经理", "email": "", "role_id": str(self.roles[STAFF].id),
            "dept_id": str(dept.id),
        })
        db.session.expire_all()
        self.assertIsNone(db.session.get(Dept, dept.id).leader_id)

        # 负责人页面指派员工 → 自动提升为部门经理
        client.post(f"/admin/depts/{dept.id}/leader",
                    data={"leader_id": str(self.staff_d2.id)})
        db.session.expire_all()
        self.assertEqual(db.session.get(Dept, dept.id).leader_id, self.staff_d2.id)
        self.assertEqual(db.session.get(User, self.staff_d2.id).role_id,
                         self.roles[DEPT_MANAGER].id)
        # 清理测试账号/部门（2026-12-16：建号即建档，先删档案与角色分配行再删账号）
        from models import Employee as _Emp, UserRole as _UR
        newmgr = User.query.filter_by(username="arc_newmgr").first()
        if newmgr is not None:
            _UR.query.filter_by(user_id=newmgr.id).delete()
            _Emp.query.filter_by(employee_no="arc_newmgr").delete()
            User.query.filter_by(username="arc_newmgr").delete()
        _UR.query.filter_by(user_id=self.staff_d2.id).delete()
        db.session.get(User, self.staff_d2.id).role_id = self.roles[STAFF].id
        dept.leader_id = None
        # 该部门矩阵行也引用 depts.id，一并清掉再删部门
        from models import Permission as _Perm
        _Perm.query.filter_by(dept_id=dept.id).delete()
        db.session.delete(dept)
        db.session.commit()


if __name__ == "__main__":
    unittest.main(verbosity=2)
