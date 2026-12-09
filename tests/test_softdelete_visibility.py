"""软删可见性收口验收（AGENTS §2.8 / §5.9；D17 读路径家族）。

本文件锁定「已逻辑删除的客户（``is_deleted=True``）在十条读路径全部不可见」，
并保留一条**反例**：已删除客户**仍**参与建复查重阻断（表 7-1「公共池与已删除
→ 阻断新增」，W3b 已定口径，删除入口不得破坏它）。

为什么直接置 ``is_deleted`` 而不调用删除路由
--------------------------------------------
删除写路径（``soft_delete_customer()`` + 详情页入口）由**另一任务**并行开发，
本任务只做「读路径收口」，所以造数一律直接置 ``is_deleted=True`` /
``deleted_at``，**不 import 任何删除路由/服务**，避免两侧互相依赖、互相覆盖。

覆盖的十条读路径（对应任务书清单）
----------------------------------
1. 客户列表            ``GET /customers``
2. 客户详情            ``GET /customers/<id>`` → 404
3. 全局搜索            ``GET /search``
4. 首页看板            ``GET /``
5. 客户导出            ``GET /customers/export``
6. 只读接口            ``GET /api/v1/customers``
7. 移交候选            ``customer_transfer_service._owned_private_customer_ids``
8. 离职交接候选        ``handover_service.handover_candidates`` + ``/admin/offboard``
9. 客户关联搜索        ``customer_relation_service.search_customers``
10. 合同对方选择       ``repositories.contract_repo.all_customers``

外加反例：``customer_duplicate.detect`` 仍把已删除客户判为阻断命中。

修复点（本波改动）
------------------
* ``repositories/contract_repo.py::all_customers`` 补 ``is_deleted`` 过滤；
* ``services/party_service.py::_find_customer`` 两处匹配补 ``is_deleted`` 过滤。
其余路径在 W2/W4/W6 已陆续收口，这里用同一份夹具一次性钉住十条，防回退。
"""
import io
import sys
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

# 库已建好，勿改名、勿建库（config._test_database_name() 按 runtime_* 目录名派生库名）
setup_env("runtime_w12_softdelete")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from openpyxl import load_workbook  # noqa: E402

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from domain import masterdata  # noqa: E402
from models import Contract, Customer, ContractStatusLog, Role, User, set_setting  # noqa: E402
from repositories import contract_repo, customer_repo  # noqa: E402
from services import customer_relation_service as relation_svc  # noqa: E402
from services import customer_transfer_service as flow  # noqa: E402
from services import handover_service  # noqa: E402
from services import masterdata_service  # noqa: E402
from services import party_service  # noqa: E402
from utils import customer_duplicate as dup  # noqa: E402
from utils.context_factory import build_permission_context  # noqa: E402

# 造数用的编号 / 名称前缀（可重跑：setUpClass 先按前缀清理）
ALIVE_NO = "W12SD-ALIVE-0001"
DEL_NO = "W12SD-DELETED-0001"
LEAVE_NO = "W12SD-LEAVE-0001"
LEAVE_DEL_NO = "W12SD-LEAVE-DEL-0001"
ALIVE_NAME = "W12软删存活客户甲"
DEL_NAME = "W12软删已删除客户乙"
LEAVE_NAME = "W12软删离职持有客户丙"
LEAVE_DEL_NAME = "W12软删离职已删除客户丁"
PREFIX = (ALIVE_NO, DEL_NO, LEAVE_NO, LEAVE_DEL_NO)
TOKEN = "shk_w12_softdelete_token_0001"


class SoftDeleteVisibilityTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        with cls.app.app_context():
            init_db()
            cls._seed()

        cls.client = cls.app.test_client()
        with cls.client.session_transaction() as sess:
            sess["_user_id"] = str(cls.admin_id)
            sess["_fresh"] = True

    # ------------------------------------------------------------ 造数
    @classmethod
    def _seed(cls):
        from models import Dept

        admin = User.query.filter_by(username="admin").first()
        admin.must_change_password = False

        # 离职/持有客户的主体：一个普通员工，名下挂存活 + 已删除两条客户
        dept = Dept.query.filter_by(name="W12软删测试部").first()
        if dept is None:
            dept = Dept(name="W12软删测试部", sort=95)
            db.session.add(dept)
            db.session.commit()
        staff_role = Role.query.filter_by(name="员工").first()
        leave = User.query.filter_by(username="w12sd_leave").first()
        if leave is None:
            leave = User(username="w12sd_leave", real_name="软删离职员工",
                         dept_id=dept.id, role_id=staff_role.id if staff_role else None,
                         password_hash="x", status="启用", must_change_password=False)
            db.session.add(leave)
        leave.dept_id = dept.id
        leave.status = "启用"
        leave.must_change_password = False
        db.session.commit()

        # 幂等清理旧夹具（按编号前缀）
        for row in Customer.query.filter(Customer.customer_no.in_(PREFIX)).all():
            db.session.delete(row)
        # 合同直提用例的残留（上一轮若中途失败会留下合同，状态流水随级联删除）
        for row in Contract.query.filter(
            Contract.name.like("W12直接提交已删客户合同-%")
        ).all():
            db.session.delete(row)
        db.session.commit()

        def make(no, name, owner, deleted):
            c = Customer(
                customer_no=no, name=name,
                owner_id=owner.id, owner_name=owner.real_name,
                dept_id=owner.dept_id, status="合作中", level="B",
                region="邯郸", credit_code="", address="",
            )
            if deleted:
                # 直接置位，不依赖删除路由（另一任务并行开发）
                c.is_deleted = True
                c.deleted_at = date.today()
            db.session.add(c)
            db.session.commit()
            return c

        alive = make(ALIVE_NO, ALIVE_NAME, admin, deleted=False)
        deleted = make(DEL_NO, DEL_NAME, admin, deleted=True)
        leave_alive = make(LEAVE_NO, LEAVE_NAME, leave, deleted=False)

        # 再给离职员工挂一条已删除客户，供「移交候选 / 离职交接候选」断言
        leave_deleted = Customer(
            customer_no=LEAVE_DEL_NO, name=LEAVE_DEL_NAME,
            owner_id=leave.id, owner_name=leave.real_name, dept_id=leave.dept_id,
            status="合作中", level="B", region="邯郸",
        )
        leave_deleted.is_deleted = True
        leave_deleted.deleted_at = date.today()
        db.session.add(leave_deleted)
        db.session.commit()

        # 只读接口开关 + 令牌
        set_setting("api_enabled", "1")
        set_setting("api_token", TOKEN)
        db.session.commit()

        cls.admin_id = admin.id
        cls.dept_id = admin.dept_id
        cls.leave_id = leave.id
        cls.alive_id = alive.id
        cls.deleted_id = deleted.id
        cls.leave_alive_id = leave_alive.id
        cls.leave_deleted_id = leave_deleted.id
        cls.leave_name = leave.real_name

    # ------------------------------------------------------------ 断言 1：列表
    def test_01_customer_list_hides_deleted(self):
        body = self.client.get("/customers").get_data(as_text=True)
        self.assertIn(ALIVE_NAME, body, "存活客户应出现在列表里（证明列表非空）")
        self.assertNotIn(DEL_NAME, body, "已删除客户不得出现在 /customers 列表")

    # ------------------------------------------------------------ 断言 2：详情 404
    def test_02_customer_detail_404_for_deleted(self):
        self.assertEqual(self.client.get(f"/customers/{self.deleted_id}").status_code, 404,
                         "已删除客户详情应 404")
        # 反证：存活客户详情可打开
        self.assertEqual(self.client.get(f"/customers/{self.alive_id}").status_code, 200)

    # ------------------------------------------------------------ 断言 3：全局搜索
    def test_03_global_search_hides_deleted(self):
        resp = self.client.get("/search", query_string={"q": "W12软删"})
        self.assertEqual(resp.status_code, 200)
        hits = resp.get_json()["data"]
        ids = {h["url"] for h in hits if h["type"] == "customer"}
        self.assertIn(f"/customers/{self.alive_id}", ids, "存活客户应可被搜到")
        self.assertNotIn(f"/customers/{self.deleted_id}", ids,
                         "已删除客户不得出现在全局搜索结果")

    # ------------------------------------------------------------ 断言 4：首页看板
    def test_04_dashboard_hides_deleted(self):
        body = self.client.get("/").get_data(as_text=True)
        self.assertNotIn(DEL_NAME, body, "已删除客户不得出现在首页看板")

    # ------------------------------------------------------------ 断言 5：导出
    def test_05_export_hides_deleted(self):
        resp = self.client.get("/customers/export")
        self.assertEqual(resp.status_code, 200)
        wb = load_workbook(io.BytesIO(resp.data), read_only=True, data_only=True)
        values = set()
        for ws in wb.worksheets:
            for row in ws.iter_rows(values_only=True):
                for cell in row:
                    if cell is not None:
                        values.add(str(cell))
        wb.close()
        self.assertIn(ALIVE_NO, values, "存活客户应出现在导出文件里")
        self.assertNotIn(DEL_NO, values, "已删除客户不得出现在 /customers/export 导出")

    # ------------------------------------------------------------ 断言 6：只读接口
    def test_06_api_hides_deleted(self):
        resp = self.client.get("/api/v1/customers",
                               headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(resp.status_code, 200)
        payload = resp.get_json()
        ids = {row["id"] for row in payload["data"]}
        self.assertNotIn(self.deleted_id, ids,
                         "已删除客户不得出现在 /api/v1/customers（TC-P0-02-007）")

    # ------------------------------------------------------------ 断言 7：移交候选
    def test_07_transfer_candidates_hide_deleted(self):
        with self.app.app_context():
            leave = db.session.get(User, self.leave_id)
            ids = flow._owned_private_customer_ids(leave)
            self.assertIn(self.leave_alive_id, ids, "存活客户应在移交候选里")
            self.assertNotIn(self.leave_deleted_id, ids,
                             "已删除客户不得进入移交候选（batch_transfer 口径）")

    # ------------------------------------------------------------ 断言 8：离职交接候选
    def test_08_handover_candidates_hide_deleted(self):
        with self.app.app_context():
            leave = db.session.get(User, self.leave_id)
            rows = handover_service.handover_candidates(leave)
            cand_ids = {item["customer"].id for item in rows}
            self.assertIn(self.leave_alive_id, cand_ids, "存活客户应在离职交接候选里")
            self.assertNotIn(self.leave_deleted_id, cand_ids,
                             "已删除客户不得进入离职交接候选")

        # 页面级：离职处置页也不得渲染出已删除客户名
        body = self.client.get(f"/admin/offboard?uid={self.leave_id}").get_data(as_text=True)
        self.assertIn(self.leave_name, body)  # 页头显示离职人，证明页面已渲染
        self.assertIn(LEAVE_NAME, body, "存活客户应出现在离职处置页待交接清单")
        self.assertNotIn(LEAVE_DEL_NAME, body,
                         "已删除客户不得出现在离职处置页")

    # ------------------------------------------------------------ 断言 9：关联搜索
    def test_09_relation_search_hides_deleted(self):
        with self.app.app_context():
            admin = db.session.get(User, self.admin_id)
            ctx = build_permission_context(admin)
            rows = relation_svc.search_customers(ctx, "W12软删")
            ids = {r.id for r in rows}
            self.assertNotIn(self.deleted_id, ids,
                             "已删除客户不得出现在客户关联搜索结果")

    # ------------------------------------------------------------ 断言 10：合同对方选择
    def test_10_contract_party_picker_hides_deleted(self):
        with self.app.app_context():
            ids = {c.id for c in contract_repo.all_customers()}
            self.assertIn(self.alive_id, ids,
                          "存活客户应出现在合同对方（客户档案）下拉里")
            self.assertNotIn(self.deleted_id, ids,
                             "已删除客户不得出现在合同对方选择（all_customers）")

    # ------------------------------------------------------------ 反例：查重仍阻断
    def test_11_deleted_still_blocks_dedup(self):
        """反例（锁 W3b 口径）：已删除客户仍参与建复查重阻断（表 7-1）。"""
        with self.app.app_context():
            dupes = dup.detect({"name": DEL_NAME, "customer_type": "enterprise"})
            hit_ids = {item["id"] for item in dupes}
            self.assertIn(self.deleted_id, hit_ids,
                          "已删除客户仍须参与查重阻断（已删除档案命中 → 阻断新增）")
            self.assertTrue(dup.is_duplicate(
                {"name": DEL_NAME, "customer_type": "enterprise"}),
                "is_duplicate 对已删除同名客户仍应为 True")
            # 且提示里带「已删除」维度线索，指向「申请恢复」而不是笼统重复
            first = dupes[0]
            self.assertTrue(first.get("is_deleted"),
                            "命中摘要应标注 is_deleted，供上层提示「申请恢复」")

    # ------------------------------------------------------------ 附带：双身份匹配
    def test_12_party_match_ignores_deleted(self):
        """客户/供应商双身份匹配不得命中已删除客户（``party_service._find_customer``）。

        对称反向断言：**只**把已删除客户造进库，名称归一后 ``_find_customer``
        必须返回 ``None``（而不是把供应商关联挂到一条已删除客户上）。
        """
        with self.app.app_context():
            self.assertIsNone(party_service._find_customer("", DEL_NAME),
                              "已删除客户不得被双身份匹配命中（名称归一）")
            self.assertIsNotNone(party_service._find_customer("", ALIVE_NAME),
                                 "存活客户应能被双身份匹配命中（证明匹配逻辑本身有效）")


    # ------------------------------------------------------------ 残留收口：主数据名称索引
    def test_13_name_index_and_match_party_hide_deleted(self):
        """合同登记/OCR 所用名称索引与主体匹配均不得命中已删除客户。"""
        with self.app.app_context():
            ids = {customer_id for customer_id, _name in customer_repo.name_index()}
            self.assertIn(self.alive_id, ids, "存活客户应保留在名称索引中")
            self.assertNotIn(self.deleted_id, ids,
                             "已删除客户不得进入名称索引")
            self.assertIsNone(
                masterdata_service.match_party(masterdata.PARTY_CUSTOMER, DEL_NAME),
                "已删除客户不得被合同登记/OCR 的对方主体匹配命中",
            )
            matched = masterdata_service.match_party(
                masterdata.PARTY_CUSTOMER, ALIVE_NAME)
            self.assertIsNotNone(matched, "存活客户应能正常匹配")
            self.assertEqual(matched.id, self.alive_id)

    # ------------------------------------------------------------ 残留收口：交接计数
    def test_14_handover_counts_exclude_deleted_customers(self):
        """离职交接预览的客户数与 pending_total 均排除已删除客户。"""
        with self.app.app_context():
            leave = db.session.get(User, self.leave_id)
            all_count = Customer.query.filter_by(owner_id=leave.id).count()
            active_count = Customer.query.filter(
                Customer.owner_id == leave.id,
                Customer.is_deleted.is_(False),
            ).count()
            summary = handover_service.counts(leave.id)
            expected_total = (
                summary["contracts"] + active_count
                + summary["expiry"] + summary["followups"]
            )
            self.assertGreater(all_count, active_count,
                               "造数应包含至少一条已删除客户")
            self.assertEqual(summary["customers"], active_count,
                             "交接计数的客户数不得包含已删除客户")
            self.assertEqual(handover_service.pending_total(leave.id), expected_total,
                             "pending_total 不得计入已删除客户")

    # ------------------------------------------------------------ 残留收口：合同直提
    def test_15_contract_post_with_deleted_customer_is_rejected_without_writes(self):
        """直接 POST 已删除 customer_id 时必须业务拒绝，且合同、客户、状态流水零写库。"""
        with self.app.app_context():
            before = (
                Contract.query.count(),
                Customer.query.count(),
                ContractStatusLog.query.count(),
            )

        for contract_type in ("销售合同", ""):
            contract_name = f"W12直接提交已删客户合同-{contract_type or '空类型'}"
            resp = self.client.post("/contracts/new", data={
                "name": contract_name,
                "type": contract_type,
                "customer_id": str(self.deleted_id),
                "counterparty": "",
                "amount": "1000.00",
            })
            body = resp.get_data(as_text=True)
            self.assertEqual(resp.status_code, 200)
            self.assertIn("所选客户已删除", body,
                          "页面应给出已删除客户的业务提示")

        with self.app.app_context():
            after = (
                Contract.query.count(),
                Customer.query.count(),
                ContractStatusLog.query.count(),
            )
            self.assertEqual(after, before,
                             "合同登记拒绝后不得产生合同、客户或状态流水")
            self.assertIsNone(Contract.query.filter(
                Contract.name.like("W12直接提交已删客户合同-%")
            ).first())


if __name__ == "__main__":
    unittest.main()
