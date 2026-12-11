"""客户批量导入异步任务：进度、权限、失败明细与孤儿恢复。"""
import io
import re
import sys
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_d11_import")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from openpyxl import Workbook  # noqa: E402

from app import create_app, init_db  # noqa: E402
from cli.db_init import seed_department_permissions  # noqa: E402
from extensions import db  # noqa: E402
from models import Customer, CustomerImportJob, Dept, Role, User  # noqa: E402
from services import customer_import_job_service as job_svc  # noqa: E402
from services import customer_import_service as import_svc  # noqa: E402

DEPT_NAME = "D11异步导入测试部"
USER_A = "d11_import_a"
USER_B = "d11_import_b"
NAME_PREFIX = "D11异步导入客户"


def _xlsx(rows):
    workbook = Workbook()
    sheet = workbook.active
    for row in rows:
        sheet.append(row)
    stream = io.BytesIO()
    workbook.save(stream)
    stream.seek(0)
    return stream


class ImportAsyncTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        with cls.app.app_context():
            init_db()
            role = Role.query.filter_by(name="员工").first()
            if role is None:
                role = Role(name="员工")
                db.session.add(role)
                db.session.flush()

            dept = Dept.query.filter_by(name=DEPT_NAME).first()
            if dept is None:
                dept = Dept(name=DEPT_NAME, dept_type="sales", sort=119)
                db.session.add(dept)
                db.session.flush()
            seed_department_permissions(dept.id)

            users = {}
            for username, real_name in (
                (USER_A, "D11导入员工甲"),
                (USER_B, "D11导入员工乙"),
            ):
                user = User.query.filter_by(username=username).first()
                if user is None:
                    user = User(
                        username=username,
                        real_name=real_name,
                        dept_id=dept.id,
                        role_id=role.id,
                        password_hash="x",
                        status="启用",
                        must_change_password=False,
                    )
                    db.session.add(user)
                else:
                    user.real_name = real_name
                    user.dept_id = dept.id
                    user.role_id = role.id
                    user.status = "启用"
                    user.must_change_password = False
                users[username] = user
            db.session.commit()
            cls.user_ids = {name: user.id for name, user in users.items()}
            admin = User.query.filter_by(username="admin").first()
            admin.must_change_password = False
            db.session.commit()
            cls.admin_id = admin.id
            cls._wipe()

    @classmethod
    def _wipe(cls):
        # 本文件独占 runtime_d11_import；清理全部任务也避免联合运行时，
        # 旧测试文件因 config 已导入而复用本库时继承陈旧活跃任务。
        job_ids = [
            row.id for row in CustomerImportJob.query.with_entities(
                CustomerImportJob.id).all()
        ]
        CustomerImportJob.query.delete(synchronize_session=False)
        Customer.query.filter(
            Customer.name.like(NAME_PREFIX + "%")
        ).delete(synchronize_session=False)
        db.session.commit()
        for job_id in job_ids:
            job_svc._drop_staged_preview(job_id)

    def setUp(self):
        with self.app.app_context():
            self._wipe()
            self.actor = db.session.get(User, self.user_ids[USER_A])
            self.other = db.session.get(User, self.user_ids[USER_B])
        self.sequence = 0

    def _client(self, username):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["_user_id"] = str(self.user_ids[username])
            session["_fresh"] = True
        return client

    def _name(self, suffix):
        self.sequence += 1
        return f"{NAME_PREFIX}{suffix}{self.sequence:03d}"

    def _preview(self, rows):
        data = [
            ["客户名称", "统一社会信用代码", "负责人"],
        ] + rows
        raw = _xlsx(data).getvalue()
        with self.app.app_context():
            actor = db.session.get(User, self.user_ids[USER_A])
            return import_svc.build_preview(
                raw, "d11-customers.xlsx", actor,
            )

    def _wait_for_job(self, job_id, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.app.app_context():
                job = db.session.get(CustomerImportJob, job_id)
                if job is not None and job.status in job_svc.TERMINAL_STATUSES:
                    actor = db.session.get(User, job.user_id)
                    return job_svc.status_for(job, actor)
            time.sleep(0.05)
        self.fail(f"job {job_id} did not finish in {timeout}s")

    def test_01_background_job_completes_with_progress(self):
        names = [self._name("批次") for _ in range(12)]
        preview = self._preview([
            [name, f"91130400D11ASYNC{i:04d}X", "D11导入员工甲"]
            for i, name in enumerate(names, 1)
        ])
        with self.app.app_context():
            actor = db.session.get(User, self.user_ids[USER_A])
            job = job_svc.create_job(preview, actor)
            job_id = job.id
            job_svc.start_job(job_id, self.app)

        status = self._wait_for_job(job_id)
        self.assertEqual(status["status"], "succeeded")
        self.assertEqual(status["total_rows"], 12)
        self.assertEqual(status["processed_rows"], 12)
        self.assertEqual(status["success_rows"], 12)
        self.assertEqual(status["failed_rows"], 0)
        self.assertEqual(status["progress"], 100)
        self.assertEqual(status["errors"], [])

        with self.app.app_context():
            count = Customer.query.filter(
                Customer.name.in_(names)
            ).count()
            self.assertEqual(count, 12)

        response = self._client(USER_A).get(
            f"/customers/import/jobs/{job_id}?format=json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["success_rows"], 12)
        self.assertEqual(
            self._client(USER_A).get("/customers/import/jobs").status_code,
            200,
        )

    def test_02_duplicate_active_job_is_rejected(self):
        name = self._name("重复提交")
        preview = self._preview([
            [name, "91130400D11DUP0001X", "D11导入员工甲"],
        ])
        with self.app.app_context():
            actor = db.session.get(User, self.user_ids[USER_A])
            first = job_svc.create_job(preview, actor)
            first_id = first.id
            with self.assertRaises(job_svc.ImportJobConflict) as raised:
                job_svc.create_job(preview, actor)
            self.assertEqual(raised.exception.job_id, first_id)
            self.assertEqual(CustomerImportJob.query.filter_by(
                user_id=actor.id).count(), 1)
            job_svc.fail_job(first_id, "测试清理")

    def test_03_other_user_cannot_view_job(self):
        name = self._name("越权")
        preview = self._preview([
            [name, "91130400D11AUTH001X", "D11导入员工甲"],
        ])
        with self.app.app_context():
            actor = db.session.get(User, self.user_ids[USER_A])
            job = job_svc.create_job(preview, actor)
            job_id = job.id

        owner = self._client(USER_A).get(f"/customers/import/jobs/{job_id}")
        self.assertEqual(owner.status_code, 200)
        denied = self._client(USER_B).get(f"/customers/import/jobs/{job_id}")
        self.assertEqual(denied.status_code, 403)
        admin_client = self.app.test_client()
        with admin_client.session_transaction() as session:
            session["_user_id"] = str(self.admin_id)
            session["_fresh"] = True
        self.assertEqual(
            admin_client.get(f"/customers/import/jobs/{job_id}").status_code,
            200,
        )

        with self.app.app_context():
            job_svc.fail_job(job_id, "测试清理")

    def test_04_failed_rows_are_written_to_errors_json(self):
        good_name = self._name("成功")
        preview = self._preview([
            [good_name, "91130400D11MIX0001X", "D11导入员工甲"],
            ["", "91130400D11MIX0002X", "D11导入员工甲"],
        ])
        with self.app.app_context():
            actor = db.session.get(User, self.user_ids[USER_A])
            job = job_svc.create_job(preview, actor)
            job_id = job.id
            job_svc.run_job(job_id, self.app)

        status = self._wait_for_job(job_id, timeout=1)
        self.assertEqual(status["processed_rows"], 2)
        self.assertEqual(status["success_rows"], 1)
        self.assertEqual(status["failed_rows"], 1)
        self.assertEqual(status["status"], "succeeded")
        self.assertTrue(status["errors"])
        self.assertIn("客户名称为空", status["errors"][0])
        with self.app.app_context():
            stored = db.session.get(CustomerImportJob, job_id)
            self.assertIn("客户名称为空", stored.errors_json)
            self.assertIsNotNone(Customer.query.filter_by(name=good_name).first())

    def test_05_expired_or_missing_preview_does_not_create_job(self):
        client = self._client(USER_A)
        name = self._name("预览失效")
        upload = client.post(
            "/customers/import",
            data={"file": (
                _xlsx([
                    ["客户名称", "统一社会信用代码"],
                    [name, "91130400D11OLD0001X"],
                ]),
                "expired.xlsx",
            )},
            content_type="multipart/form-data",
        )
        token = re.search(
            r'name="token" value="([^"]+)"',
            upload.get_data(as_text=True),
        ).group(1)
        with self.app.app_context():
            before = CustomerImportJob.query.count()
            import_svc.drop_preview(token)

        expired = client.post(
            "/customers/import/confirm",
            data={"token": token},
            follow_redirects=True,
        )
        self.assertIn("预览已过期", expired.get_data(as_text=True))
        missing = client.post(
            "/customers/import/confirm",
            data={},
            follow_redirects=True,
        )
        self.assertIn("预览已失效", missing.get_data(as_text=True))
        with self.app.app_context():
            self.assertEqual(CustomerImportJob.query.count(), before)

    def test_06_recover_orphans_only_times_out_running_jobs(self):
        old = datetime.now() - timedelta(hours=3)
        recent = datetime.now() - timedelta(minutes=10)
        with self.app.app_context():
            jobs = [
                CustomerImportJob(
                    user_id=self.user_ids[USER_A],
                    filename="old-running.xlsx",
                    status="running",
                    total_rows=10,
                    processed_rows=3,
                    started_at=old,
                    created_at=old,
                    errors_json="[]",
                ),
                CustomerImportJob(
                    user_id=self.user_ids[USER_A],
                    filename="recent-running.xlsx",
                    status="running",
                    total_rows=10,
                    processed_rows=2,
                    started_at=recent,
                    created_at=recent,
                    errors_json="[]",
                ),
                CustomerImportJob(
                    user_id=self.user_ids[USER_B],
                    filename="old-queued.xlsx",
                    status="queued",
                    total_rows=10,
                    created_at=old,
                    errors_json="[]",
                ),
            ]
            db.session.add_all(jobs)
            db.session.commit()
            old_id, recent_id, queued_id = [job.id for job in jobs]

            self.assertEqual(job_svc.recover_orphans(), 1)
            self.assertEqual(
                db.session.get(CustomerImportJob, old_id).status, "failed")
            self.assertEqual(
                db.session.get(CustomerImportJob, recent_id).status, "running")
            self.assertEqual(
                db.session.get(CustomerImportJob, queued_id).status, "queued")
            self.assertIsNotNone(
                db.session.get(CustomerImportJob, old_id).finished_at)


if __name__ == "__main__":
    unittest.main()
