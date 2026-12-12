"""W3b 查重补齐专项回归（D29–D35）：表7-1 五维、两级处置、R4-3/R4-4、配置化。

覆盖验收清单（`docs/archive/W3b-查重补齐清单.md` 第五节）：
1. 归一边界四组样例（含"不判重"反例）；
2. 表7-1 五行维度各一条"命中"与"未命中"；
3. 已删除档案参与阻断（建档被拦 + 提示申请恢复）；
4. 认领入口守卫（对已存在档案发起认领 → 阻断级命中）；
5. R4-3：相似客户不填主体关系说明 → 拒绝；填了 → 落备注且详情可见；
6. R4-4：非管理员合并 → 403；管理员合并 → 进展/阶段流水/协办并入并标注来源；
7. 配置生效：改后缀清单 / 阈值 / 是否阻断无需改代码；
8. D35：导入预览的文件内税号查重与对库比对同口径。

环境隔离按 D25／tests/_env.py：``setup_env`` 硬赋值 ``SHENHUI_DATA_DIR`` 并清掉
外部连接串，且发生在 ``import app`` 之前。
"""
import io
import os
import sys
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shenhui_app"))
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env

from _env import setup_env  # noqa: E402

setup_env("runtime_w3b_dedup")
# 认领入口与公共池路由受 CRM 开关保护（blueprints/crm.py::_guard → 404），
# 走 HTTP 的认领用例必须在 import app 之前打开它。

from openpyxl import Workbook  # noqa: E402
from werkzeug.datastructures import MultiDict  # noqa: E402

from app import create_app, init_db  # noqa: E402
from blueprints.customers import FORM_FIELDS  # noqa: E402
from cli.db_init import seed_department_permissions  # noqa: E402
from domain.masterdata import name_key  # noqa: E402
from extensions import db  # noqa: E402
from models import (  # noqa: E402
    Customer, CustomerClaim, CustomerCoOwner, CustomerContact, CustomerFollowup,
    CustomerStageHistory, CustomerTransfer, Dept, OpLog, Role, Setting, User,
    set_setting,
)
from services import customer_service as svc  # noqa: E402
from utils import customer_duplicate as dup  # noqa: E402

PREFIX = "W3B"
DEPT_NAME = "W3B查重部"
STAFF_NAME = "W3B查重员工"
PHONE_A = "0310-88886666"
ADDR_NEAR = "河北省邯郸市复兴区建设大街1号"
ADDR_NEAR_MORE = "河北省邯郸市复兴区建设大街1号院"
ADDR_FAR = "河北省邯郸市丛台区人民路2号"
REGION = "邯郸"


def xlsx(rows):
    wb = Workbook()
    ws = wb.active
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def token_of(body):
    import re

    found = re.search(r'name="token" value="([^"]+)"', body)
    return found.group(1) if found else None


def form(name, **overrides):
    """模拟 ``form_data()`` 的产物（含联系人/关系说明等表单字段）。"""
    data = {key: "" for key in FORM_FIELDS}
    data.update({
        "owner_id": None,
        "dept_id": None,
        "also_supplier": False,
        "confirm": "",
        "__custom__": {},
        "type": "企业",
        "status": "合作中",
        "level": "B",
        "stage": "线索",
    })
    data.update(overrides)
    data["name"] = name
    return data


class W3bBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        with cls.app.app_context():
            init_db()
            role = Role.query.filter_by(name="员工").first()
            if role is None:
                role = Role(name="员工")
                db.session.add(role)
                db.session.commit()
            dept = Dept.query.filter_by(name=DEPT_NAME).first()
            if dept is None:
                dept = Dept(name=DEPT_NAME, dept_type="sales", sort=96)
                db.session.add(dept)
                db.session.commit()
            cls.dept_id = dept.id
            seed_department_permissions(cls.dept_id)

            staff = User.query.filter_by(username="w3b_staff").first()
            if staff is None:
                staff = User(username="w3b_staff", real_name=STAFF_NAME,
                             dept_id=cls.dept_id, role_id=role.id,
                             password_hash="x", status="启用")
                db.session.add(staff)
            staff.dept_id = cls.dept_id
            staff.must_change_password = False
            admin = User.query.filter_by(username="admin").first()
            if admin is not None:
                admin.must_change_password = False
            db.session.commit()
            cls.staff_id = staff.id
            cls.admin_id = admin.id if admin else None

    def setUp(self):
        with self.app.app_context():
            self._wipe()
            self._wipe_settings()

    @classmethod
    def _wipe(cls):
        ids = [c.id for c in Customer.query.filter(
            Customer.name.like(PREFIX + "%")).all()]
        if ids:
            # 认领链路会留下认领单与归属流水，先清子表再删客户（外键约束）
            CustomerClaim.query.filter(
                CustomerClaim.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerTransfer.query.filter(
                CustomerTransfer.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerCoOwner.query.filter(
                CustomerCoOwner.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerStageHistory.query.filter(
                CustomerStageHistory.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerFollowup.query.filter(
                CustomerFollowup.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerContact.query.filter(
                CustomerContact.customer_id.in_(ids)).delete(synchronize_session=False)
            Customer.query.filter(Customer.id.in_(ids)).delete(synchronize_session=False)
        OpLog.query.delete(synchronize_session=False)
        db.session.commit()

    @classmethod
    def _wipe_settings(cls):
        """配置类是全局的：清掉本文件用过的键，避免污染同库其它用例。"""
        for row in Setting.query.filter(Setting.key.like("crm_dup_%")).all():
            db.session.delete(row)
        db.session.commit()

    # ------------------------------------------------------------ helpers

    def _actor(self, admin=False):
        return db.session.get(User, self.admin_id if admin else self.staff_id)

    def _seed(self, name, actor=None, **overrides):
        actor = actor or self._actor()
        customer, _n, _e = svc.create_customer(form(name, **overrides), actor)
        return customer

    def _soft_delete(self, customer):
        """D17 的软删写入路径尚未落地，探针里直接置位（与部分唯一索引口径一致）。"""
        customer.is_deleted = True
        customer.deleted_at = datetime.now()
        db.session.commit()

    def _client(self, admin=False):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(self.admin_id if admin else self.staff_id)
            sess["_fresh"] = True
        return client

    def _set_setting(self, key, value):
        set_setting(key, value)
        db.session.commit()

    def _detect(self, name, **fields):
        payload = {"type": "企业", "name": name}
        payload.update(fields)
        return dup.detect(payload)


# ---------------------------------------------------------------- 1. 归一边界

class TestNameBoundaries(W3bBase):
    def test_01_suffix_and_group_are_duplicates(self):
        """「W3B申辉有限公司」vs「W3B申辉集团」必须判重（D29 核心回归）。"""
        with self.app.app_context():
            self._seed(PREFIX + "申辉有限公司")
            hits = self._detect(PREFIX + "申辉集团")
            self.assertTrue(hits, "去除后缀（有限公司/集团）后必须精确相等")
            self.assertEqual(hits[0]["dimension"], dup.DIM_NAME)

    def test_02_region_prefix_is_kept(self):
        """「W3B河北申辉」vs「W3B河北申辉有限公司」判重。"""
        with self.app.app_context():
            self._seed(PREFIX + "河北申辉有限公司")
            self.assertTrue(self._detect(PREFIX + "河北申辉"))

    def test_03_does_not_over_merge(self):
        """反例：「W3B申辉」vs「W3B申辉科技」**不**判重（防过度收窄）。"""
        with self.app.app_context():
            self._seed(PREFIX + "申辉")
            self.assertFalse(self._detect(PREFIX + "申辉科技"))
            self.assertEqual(name_key(PREFIX + "申辉科技"), PREFIX + "申辉科技")

    def test_04_bracket_forms_are_not_weird(self):
        """括号处理不产生怪异结果：「上海（集团）公司」≡「上海集团有限公司」。"""
        with self.app.app_context():
            self._seed(PREFIX + "上海（集团）公司")
            self.assertTrue(self._detect(PREFIX + "上海集团有限公司"),
                            "去括号字符 + 去后缀后应等价")
            self.assertTrue(self._detect(PREFIX + "上海(集团)公司"))


# ---------------------------------------------------------------- 2. 表7-1 五维

class TestTable71Dimensions(W3bBase):
    def test_01_name_hit_and_miss(self):
        """第一行 企业名称：归一后精确比对 → 阻断新增。"""
        with self.app.app_context():
            self._seed(PREFIX + "名称甲有限公司")
            hit = self._detect(PREFIX + "名称甲集团")
            self.assertTrue(hit)
            self.assertEqual(hit[0]["dimension"], dup.DIM_NAME)
            self.assertEqual(list(self._detect(PREFIX + "名称乙有限公司")), [])

    def test_02_tax_no_hit_and_miss(self):
        """第二行 企业税号：精确比对 → 阻断新增，且与名称无关。"""
        with self.app.app_context():
            self._seed(PREFIX + "税号甲", credit_code="91130400W3B0001X")
            hit = self._detect(PREFIX + "完全不同名字", tax_no=" 91130400w3b0001x ")
            self.assertTrue(hit)
            self.assertEqual(hit[0]["dimension"], dup.DIM_TAX_NO)
            self.assertEqual(
                list(self._detect(PREFIX + "完全不同名字", tax_no="91130400W3B0009X")), [])

    def test_03_phone_is_warning_hit_and_miss(self):
        """第三行 联系电话：标准化后精确比对 → **提示确认**（不阻断，企业也参与）。"""
        with self.app.app_context():
            self._seed(PREFIX + "电话甲", contact_phone=PHONE_A)
            hit = self._detect(PREFIX + "电话乙", phone="031088886666")
            self.assertEqual(list(hit), [], "电话是提示级，不应进入阻断列表")
            self.assertTrue(hit.warnings, "同号码必须给出提示")
            self.assertEqual(hit.warnings[0]["dimension"], dup.DIM_PHONE)
            miss = self._detect(PREFIX + "电话乙", phone="0310-99999999")
            self.assertFalse(miss.warnings)

    def test_04_address_similarity_warning_hit_and_miss(self):
        """第四行 企业地址：三元组相似度 → 提示确认（候选集由地区+名称首字收窄）。"""
        with self.app.app_context():
            self._seed(PREFIX + "邯郸机械甲", address=ADDR_NEAR, region=REGION)
            hit = self._detect(PREFIX + "邯郸机械乙有限公司",
                               address=ADDR_NEAR_MORE, region=REGION)
            self.assertEqual(list(hit), [])
            self.assertTrue(hit.warnings, "相似地址必须给出提示")
            self.assertEqual(hit.warnings[0]["dimension"], dup.DIM_ADDRESS)
            miss = self._detect(PREFIX + "邯郸机械丙",
                                address=ADDR_FAR, region=REGION)
            self.assertFalse(miss.warnings, "同地区但地址不同（0.24 < 阈值）不应提示")
            # 候选集由地区收窄：跨地区候选不参与比对
            self.assertFalse(self._detect(PREFIX + "邯郸机械丁",
                                          address=ADDR_NEAR, region="北京").warnings)

    def test_05_pool_and_deleted_hit_and_miss(self):
        """第五行 公共池与已删除：名称/税号比对 → 阻断新增（D33）。"""
        with self.app.app_context():
            public = self._seed(PREFIX + "池内甲")
            public.dept_id = None
            public.pool_status = "public"
            db.session.commit()
            hit = self._detect(PREFIX + "池内甲")
            self.assertTrue(hit)
            self.assertEqual(hit[0]["pool_status"], "public")

            deleted = self._seed(PREFIX + "已删甲有限公司")
            deleted.is_deleted = True
            db.session.commit()
            gone = self._detect(PREFIX + "已删甲集团")
            self.assertTrue(gone)
            self.assertTrue(gone[0]["is_deleted"])
            self.assertFalse(self._detect(PREFIX + "根本没建过"))
            # 反向：公共池/已删除不参与"地址相似度"提示（提示级只看有效档案）
            self.assertFalse(
                self._detect(PREFIX + "已删甲集团", address=ADDR_NEAR, region=REGION)
                .warnings)

    def test_06_trigram_similarity_is_symmetric_and_bounded(self):
        self.assertAlmostEqual(
            dup.trigram_similarity(ADDR_NEAR, ADDR_NEAR_MORE),
            dup.trigram_similarity(ADDR_NEAR_MORE, ADDR_NEAR))
        self.assertEqual(dup.trigram_similarity(ADDR_NEAR, ADDR_NEAR), 1.0)
        self.assertLess(dup.trigram_similarity(ADDR_NEAR, ADDR_FAR), 0.5)
        self.assertEqual(dup.trigram_similarity("", ADDR_NEAR), 0.0)


# ---------------------------------------------------------------- 3. 已删除阻断

class TestSoftDeletedBlocksEntry(W3bBase):
    def test_01_deleted_customer_blocks_new_archive_end_to_end(self):
        with self.app.app_context():
            created = self._seed(PREFIX + "软删端到端")
            self._soft_delete(created)
            before = Customer.query.filter(
                Customer.name.like(PREFIX + "%")).count()
        resp = self._client().post("/customers/new", data={
            "name": PREFIX + "软删端到端", "type": "企业", "stage": "线索",
            "status": "合作中", "level": "B",
        })
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn("申请恢复", body)
        with self.app.app_context():
            after = Customer.query.filter(Customer.name.like(PREFIX + "%")).count()
        self.assertEqual(after, before, "已删除档案命中的重复建档不允许落库")


# ---------------------------------------------------------------- 4. 认领入口守卫

class TestClaimEntryGuard(W3bBase):
    def test_01_claim_guard_blocks_duplicate_archive(self):
        """认领入口用的守卫：目标客户与（含已删除的）既有档案归一后相同 → 阻断。

        场景可达性：``std_name`` 唯一索引是 ``is_deleted = false`` 的部分索引，
        所以"公共池客户的归一键与一份**已删除**档案相同"在库里是合法状态
        （历史数据、导入、规则变更后都可能出现），认领它才会造出重复记录。
        这里直接建模型来构造该状态（服务层建档会被 D33 的守卫自己拦下）。
        """
        with self.app.app_context():
            stale = self._seed(PREFIX + "认领甲有限公司")
            self._soft_delete(stale)
            public = Customer(
                customer_no="KH-W3B-9001", name=PREFIX + "认领甲集团",
                type="企业", stage="线索", pool_status="public")
            db.session.add(public)
            db.session.commit()
            public_id = public.id

            public = db.session.get(Customer, public_id)
            hit = dup.claim_blockers(public)
            self.assertTrue(hit, "认领会造出与已删除档案重复的记录，必须阻断")
            self.assertEqual(hit[0]["customer_no"], stale.customer_no)
            self.assertTrue(hit[0]["is_deleted"])

            unique = self._seed(PREFIX + "认领乙")
            self.assertEqual(list(dup.claim_blockers(unique)), [])

    def test_02_claim_route_is_blocked_without_any_write(self):
        """D32 端到端：认领路由命中查重 → 被拦，claim_status 不变、无认领单新增。"""
        with self.app.app_context():
            stale = self._seed(PREFIX + "认领甲有限公司")
            self._soft_delete(stale)
            public = Customer(
                customer_no="KH-W3B-9002", name=PREFIX + "认领甲集团",
                type="企业", stage="线索", pool_status="public")
            db.session.add(public)
            db.session.commit()
            pid = public.id
            before_status = db.session.get(Customer, pid).claim_status
            before_claims = CustomerClaim.query.count()
        resp = self._client().post(f"/crm/public/{pid}/claim", data={"reason": "测试认领理由", "followup_plan": "测试跟进计划"}, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("疑似重复客户", resp.get_data(as_text=True))
        with self.app.app_context():
            row = db.session.get(Customer, pid)
            self.assertEqual(row.claim_status, before_status, "被拦时不得改写认领状态")
            self.assertEqual(row.pool_status, "public")
            self.assertEqual(CustomerClaim.query.count(), before_claims,
                             "被拦时不得新增认领单")

    def test_03_claim_route_still_works_for_non_duplicate(self):
        """反向：不重复的公共池客户照常生成认领单（没有把认领入口整体打死）。"""
        with self.app.app_context():
            public = Customer(
                customer_no="KH-W3B-9003", name=PREFIX + "认领丙",
                type="企业", stage="线索", pool_status="public")
            db.session.add(public)
            db.session.commit()
            pid = public.id
            before_claims = CustomerClaim.query.count()
        resp = self._client().post(f"/crm/public/{pid}/claim", data={"reason": "测试认领理由", "followup_plan": "测试跟进计划"}, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("疑似重复客户", resp.get_data(as_text=True))
        with self.app.app_context():
            self.assertEqual(CustomerClaim.query.count(), before_claims + 1)
            self.assertEqual(db.session.get(Customer, pid).claim_status, "待审批")


# ---------------------------------------------------------------- 5. R4-3

class TestRelationNote(W3bBase):
    def test_01_similar_without_note_is_rejected(self):
        with self.app.app_context():
            self._seed(PREFIX + "关系甲", contact_phone=PHONE_A)
            with self.assertRaises(svc.ValidationError) as ctx:
                self._seed(PREFIX + "关系乙", contact_phone="031088886666")
            message = ctx.exception.message
            self.assertIn("主体关系说明", message)
            self.assertIn("R4-3", message)
            self.assertIsNone(Customer.query.filter_by(name=PREFIX + "关系乙").first())

    def test_02_note_is_saved_to_remark_and_visible_in_detail(self):
        note = "同一集团下属不同法人主体，采购与开票主体不同"
        with self.app.app_context():
            self._seed(PREFIX + "关系甲", contact_phone=PHONE_A)
            created = self._seed(PREFIX + "关系乙", contact_phone="031088886666",
                                 relation_note=note, remark="原有备注")
            self.assertIn("原有备注", created.remark, "不得覆盖用户原有备注")
            self.assertIn(note, created.remark)
            self.assertIn(svc.RELATION_NOTE_PREFIX, created.remark)
            self.assertTrue(OpLog.query.filter_by(action="主体关系说明").count())
            cid = created.id
        body = self._client().get(f"/customers/{cid}").get_data(as_text=True)
        self.assertIn("主体关系说明", body)
        self.assertIn(note, body)


# ---------------------------------------------------------------- 6. R4-4 合并

class TestMerge(W3bBase):
    def _setup_pair(self):
        primary = self._seed(PREFIX + "合并主记录")
        secondary = self._seed(PREFIX + "合并从记录")
        actor = self._actor()
        # R5-1（W5a 校订）：三项必填由服务端强制；原夹具缺 way/next_at 且内容只有
        # 6 字，编码的是 D49 旧宽松行为。补齐后合入断言不变（合并后仍能看到来源标记）。
        svc.add_followup(secondary, MultiDict({
            "follow_date": "2026-11-01", "next_at": "2026-11-08",
            "way": "电话", "owner_id": str(actor.id),
            "content": "从记录的进展：合并前的原客户维护记录",
        }), actor)
        db.session.add(CustomerStageHistory(
            customer_id=secondary.id, from_stage="线索", to_stage="意向",
            source="manual", created_at=datetime.now()))
        db.session.add(CustomerCoOwner(
            customer_id=secondary.id, user_id=self.admin_id, status="active",
            added_at=datetime.now()))
        db.session.commit()
        return primary, secondary

    def test_01_non_admin_gets_403(self):
        with self.app.app_context():
            primary, secondary = self._setup_pair()
            pid, sid = primary.id, secondary.id
        resp = self._client().post(f"/customers/{pid}/merge",
                                   data={"secondary_id": sid})
        self.assertEqual(resp.status_code, 403)
        with self.app.app_context():
            self.assertFalse(db.session.get(Customer, sid).is_deleted, "非管理员不得合并")

    def test_02_admin_merge_moves_children_and_marks_source(self):
        with self.app.app_context():
            primary, secondary = self._setup_pair()
            pid, sid = primary.id, secondary.id
            secondary_no = secondary.customer_no

        resp = self._client(admin=True).post(
            f"/customers/{pid}/merge",
            data={"secondary_id": sid, "reason": "重复建档，合并保留主记录",
                  "confirm": "1"})
        self.assertEqual(resp.status_code, 302)

        with self.app.app_context():
            primary = db.session.get(Customer, pid)
            secondary = db.session.get(Customer, sid)
            self.assertTrue(secondary.is_deleted, "从记录逻辑删除（保留历史）")
            self.assertIn(secondary_no, primary.remark)
            self.assertIn("合并来源", primary.remark)

            followups = CustomerFollowup.query.filter_by(customer_id=pid).all()
            self.assertEqual(len(followups), 1)
            self.assertIn(secondary_no, followups[0].content)
            self.assertIn("合并来源", followups[0].content)

            history = CustomerStageHistory.query.filter_by(customer_id=pid).all()
            self.assertEqual(len(history), 1)
            self.assertEqual(history[0].source, "merge")
            self.assertIn(secondary_no, history[0].reason)

            coowners = CustomerCoOwner.query.filter_by(
                customer_id=pid, status="active").all()
            self.assertEqual([row.user_id for row in coowners], [self.admin_id])
            self.assertEqual(
                CustomerCoOwner.query.filter_by(customer_id=sid, status="active").count(), 0)
            self.assertTrue(OpLog.query.filter_by(action="合并客户").count())
            log = OpLog.query.filter_by(action="合并客户").first()
            self.assertIn(secondary_no, log.detail or "")


# ---------------------------------------------------------------- 7. 配置生效

class TestConfigTakesEffect(W3bBase):
    def test_01_suffix_list_setting_changes_dedup_without_code_change(self):
        with self.app.app_context():
            self._seed(PREFIX + "配置甲")
            self.assertFalse(self._detect(PREFIX + "配置甲科技"),
                             "默认后缀清单不含「科技」")
            self._set_setting("crm_dup_name_suffixes", "科技")
            hit = self._detect(PREFIX + "配置甲科技")
            self.assertTrue(hit, "改后缀清单后无需改代码即生效")
            self._set_setting("crm_dup_name_suffixes", "")
            self._set_setting("crm_dup_strip_brackets", "0")
            self.assertFalse(
                self._detect(PREFIX + "配置甲（集团）"),
                "关掉去括号后（后缀清单为空）不再等价")
            self._set_setting("crm_dup_strip_brackets", "1")
            self.assertTrue(
                self._detect(PREFIX + "配置甲有限公司"),
                "空后缀配置 = 恢复默认清单（fail-safe，不静默取消后缀归一）")
            self._set_setting("crm_dup_name_suffixes", "集团")
            self.assertTrue(
                self._detect(PREFIX + "配置甲（集团）集团"),
                "后缀清单可用设置项任意调整（迭代剥离）")

    def test_02_block_switch_downgrades_to_warning(self):
        with self.app.app_context():
            self._seed(PREFIX + "阻断开关甲")
            self.assertTrue(self._detect(PREFIX + "阻断开关甲"), "默认阻断")
            self._set_setting("crm_dup_block_name", "0")
            result = self._detect(PREFIX + "阻断开关甲")
            self.assertEqual(list(result), [], "关掉阻断后不再进 blockers")
            self.assertTrue(result.warnings, "降级为提示而不是静默放行")
            self.assertEqual(result.warnings[0]["dimension"], dup.DIM_NAME)

    def test_03_address_threshold_setting(self):
        with self.app.app_context():
            self._seed(PREFIX + "阈值甲", address=ADDR_NEAR, region=REGION)
            self.assertTrue(self._detect(PREFIX + "阈值乙",
                                         address=ADDR_NEAR_MORE, region=REGION).warnings)
            self._set_setting("crm_dup_address_threshold", "1.0")
            self.assertFalse(self._detect(PREFIX + "阈值乙",
                                          address=ADDR_NEAR_MORE, region=REGION).warnings,
                             "阈值提高后近似地址不再提示（配置即生效）")


# ---------------------------------------------------------------- 8. D35 导入预览

class TestImportPreviewKeys(W3bBase):
    def _upload(self, rows):
        return self._client().post(
            "/customers/import", data={"file": (xlsx(rows), "w3b.xlsx")},
            content_type="multipart/form-data")

    def test_01_same_file_tax_no_case_difference_is_flagged_in_preview(self):
        """D35：同一文件内两行税号仅大小写不同 → 预览即标红第二行。"""
        rows = [
            ["客户名称", "统一社会信用代码"],
            [PREFIX + "导入甲", "91130400W3B0001X"],
            [PREFIX + "导入乙", "91130400w3b0001x"],
        ]
        body = self._upload(rows).get_data(as_text=True)
        self.assertIn("文件内信用代码 91130400w3b0001x 与第 2 行重复", body)
        self.assertEqual(body.count("row-bad"), 1, "只有第二行（文件第 3 行）被标红")
        self.assertIn("开始导入 1 条", body, "第一行仍可导入，不因个别重复中断整批")
        self.assertIsNotNone(token_of(body), "预览页仍应给出确认 token")

    def test_02_deleted_archive_is_flagged_in_preview(self):
        with self.app.app_context():
            stale = self._seed(PREFIX + "导入已删")
            self._soft_delete(stale)
        rows = [["客户名称", "统一社会信用代码"], [PREFIX + "导入已删", ""]]
        body = self._upload(rows).get_data(as_text=True)
        self.assertIn("已删除", body)
        self.assertIn("申请恢复", body)


# ---------------------------------------------------------------- 9. 配置界面（§7.3）

class TestSettingsPageWiring(W3bBase):
    """§7.3：规则参数可在**配置界面**调整（不只是能写 settings 表）。"""

    DUP_KEYS = (
        "crm_dup_name_suffixes", "crm_dup_strip_brackets",
        "crm_dup_block_name", "crm_dup_block_tax_no",
        "crm_dup_block_pool_deleted", "crm_dup_address_threshold",
        "crm_dup_scan_limit", "crm_dup_relation_note_required",
    )

    def test_01_admin_saves_dup_rules_and_they_take_effect(self):
        with self.app.app_context():
            self._seed(PREFIX + "页面配置甲")
            self.assertFalse(self._detect(PREFIX + "页面配置甲科技"),
                             "默认后缀清单不含「科技」")
        client = self._client(admin=True)
        body = client.get("/settings/crm").get_data(as_text=True)
        for marker in self.DUP_KEYS:
            self.assertIn(f'name="{marker}"', body, marker)

        resp = client.post("/settings/save", data={
            "section": "crm",
            "crm_dup_name_suffixes": "科技",
            "crm_dup_address_threshold": "0.95",
            "crm_dup_block_name": "1",
        })
        self.assertEqual(resp.status_code, 302)
        with self.app.app_context():
            self.assertEqual(
                db.session.get(Setting, "crm_dup_name_suffixes").value, "科技")
            self.assertEqual(
                db.session.get(Setting, "crm_dup_address_threshold").value, "0.95")
            self.assertTrue(self._detect(PREFIX + "页面配置甲科技"),
                            "从设置页保存后运行期立即生效（无需改代码/重启）")

    def test_02_page_shows_effective_defaults_when_unset(self):
        """未配置时页面回填的是生效默认值（不在模板里硬编码规则常量）。"""
        body = self._client(admin=True).get("/settings/crm").get_data(as_text=True)
        self.assertIn("有限公司", body, "默认后缀清单应出现在页面上")
        self.assertIn("0.70", body, "默认地址阈值应出现在页面上")


if __name__ == "__main__":
    unittest.main()
