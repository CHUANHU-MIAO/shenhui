"""客户查重（D20 / A3）与关键字段二次确认（A4）回归测试。

覆盖：
1. D20：完全模拟 ``form_data()`` 产出的字典（只有 type、没有 customer_type）
   调用录入链路，重复客户必须被查出并给业务提示（而非 500 / 23505）；
2. 归一一致性：``detect`` 用的名称归一结果与 ``domain.masterdata.name_key``
   逐字符一致（含 U+2028 / U+2029 / U+0085 / U+1680 / 全角空格 / 全角标点）；
3. ``tax_no`` 为空的多条客户不互相误判重复；税号比对走 ``tax_no_key``；
4. 逻辑删除的档案**仍参与阻断**（V1.3 表7-1 第五行，D33 修复后有意翻转，见 D36）；
5. A4：名称/税号/归属变更未确认时不落库，确认后写一条含操作人与前后值的日志；
6. A5：导入预览按 std_name/tax_no 标红重复行，写库 IntegrityError 回读冲突对象；
7. A6：列表补阶段与停滞天数（停滞天数复用 health 服务，批量取避免 N+1）。

环境隔离按 D25／tests/_env.py 约定：SHENHUI_DATA_DIR 硬赋值、外部连接串 pop，
都发生在 ``import app`` 之前。
"""
import io
import os
import re
import sys
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
os.environ["SHENHUI_DATA_DIR"] = str(ROOT / "runtime_dup_test")
os.environ.pop("SHENHUI_DATABASE_URL", None)
os.environ.pop("DATABASE_URL", None)
sys.path.insert(0, str(ROOT / "shenhui_app"))

from openpyxl import Workbook  # noqa: E402
from werkzeug.datastructures import MultiDict  # noqa: E402

from app import create_app, init_db  # noqa: E402
from blueprints.customers import FORM_FIELDS  # noqa: E402
from cli.db_init import seed_department_permissions  # noqa: E402
from domain.masterdata import name_key  # noqa: E402
from extensions import db  # noqa: E402
from models import Customer, CustomerCoOwner, CustomerContact, CustomerFollowup, Dept, OpLog, Role, User  # noqa: E402
from services import customer_import_service as import_svc  # noqa: E402
from services import customer_service as svc  # noqa: E402
from utils import customer_duplicate as dup  # noqa: E402

NAME_PRE = "查重测试"
DEPT_NAME = "查重测试部"
USER_NAME = "查重测试员工"
CODE_SEED = "91130400DUPTEST01X"


def form_like(name, **overrides):
    """完全模拟 ``form_data()`` 的产物（D20 复现用）。

    - 键来自 ``blueprints.customers.FORM_FIELDS``；owner_id / dept_id 为 int|None；
    - 带 also_supplier 与 confirm 两个布尔/标记键、带 ``__custom__``；
    - **没有 customer_type**（表单本来就不提交它，这正是 D20 的成因）。
    """
    data = {key: "" for key in FORM_FIELDS}
    data["owner_id"] = None
    data["dept_id"] = None
    data["also_supplier"] = False
    data["confirm"] = ""
    data["__custom__"] = {}
    data.update(overrides)
    data["name"] = name
    return data


def xlsx(rows):
    wb = Workbook()
    ws = wb.active
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


class DupBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        with cls.app.app_context():
            init_db()
            cls.role = Role.query.filter_by(name="员工").first() or Role(name="员工")
            db.session.add(cls.role)
            db.session.commit()

            dept = Dept.query.filter_by(name=DEPT_NAME).first()
            if dept is None:
                dept = Dept(name=DEPT_NAME, dept_type="sales", sort=97)
                db.session.add(dept)
                db.session.commit()
            cls.dept_id = dept.id
            seed_department_permissions(cls.dept_id)

            user = User.query.filter_by(username="dup_staff").first()
            if user is None:
                user = User(username="dup_staff", real_name=USER_NAME,
                            dept_id=cls.dept_id, role_id=cls.role.id,
                            password_hash="x", status="启用")
                db.session.add(user)
            user.dept_id = cls.dept_id
            user.must_change_password = False
            db.session.commit()
            cls.staff_id = user.id

    def setUp(self):
        with self.app.app_context():
            self._wipe()

    @classmethod
    def _wipe(cls):
        ids = [c.id for c in Customer.query.filter(
            Customer.name.like(NAME_PRE + "%")).all()]
        if ids:
            CustomerCoOwner.query.filter(
                CustomerCoOwner.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerContact.query.filter(
                CustomerContact.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerFollowup.query.filter(
                CustomerFollowup.customer_id.in_(ids)).delete(synchronize_session=False)
            Customer.query.filter(
                Customer.id.in_(ids)).delete(synchronize_session=False)
        OpLog.query.delete(synchronize_session=False)
        db.session.commit()

    def _actor(self):
        return db.session.get(User, self.staff_id)

    def _client(self):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(self.staff_id)
            sess["_fresh"] = True
        return client

    def _seed(self, name, **kwargs):
        """按录入链路建档（保证 std_name/tax_no 与线上同源）。

        W5a 校订（B1）：建档即判「成交」不再是绕过 R1-6 的旁路 —— 本夹具在
        ``stage='成交'`` 时自动补上成交日期与判定依据，各用例断言语义不变。
        """
        data = form_like(name, type="企业", status="合作中", level="B", stage="线索")
        for key, value in kwargs.items():
            data[key] = value
        if data.get("stage") == "成交":
            # form_like 会为 FORM_FIELDS 里每个键填空串，故这里按"空则补"处理
            data["deal_date"] = data.get("deal_date") or "2026-11-20"
            data["basis"] = data.get("basis") or "已签合同"
        customer, _n, _e = svc.create_customer(data, self._actor())
        return customer


# ---------------------------------------------------------------- 归一一致性（A3）

class TestNormalization(DupBase):
    def test_01_normalize_name_is_name_key(self):
        """detect 的归一结果必须逐字符等于 domain.masterdata.name_key。"""
        samples = [
            "申辉　测试公司",          # U+3000 全角空格
            "申辉\u2028测试公司",       # LINE SEPARATOR
            "申辉\u2029测试公司",       # PARAGRAPH SEPARATOR
            "申辉\u0085测试公司",       # NEL
            "申辉\u1680测试公司",       # OGHAM SPACE MARK
            "申辉\t测试\n公司",
            "申辉测试公司，",           # 全角逗号结尾
            "申辉测试公司;",            # 半角分号结尾（name_key 提取时保留？）
            "申辉（测试）公司",
            "",
        ]
        for sample in samples:
            self.assertEqual(dup.normalize_name(sample), name_key(sample), sample)

    def test_02_synonym_names_are_detected(self):
        """同义写法（U+2028 / 全角空格 / 尾部全角标点）都能命中同一客户。"""
        with self.app.app_context():
            self._seed(NAME_PRE + "同义公司")
            for variant in (
                NAME_PRE + "同义\u2028公司",
                NAME_PRE + "同义\u3000公司",
                NAME_PRE + "同义公司，",
                " " + NAME_PRE + "同义公司 ",
            ):
                hits = dup.detect({"type": "企业", "name": variant})
                self.assertTrue(hits, f"同义写法应命中：{variant!r}")
                self.assertEqual(hits[0]["name"], NAME_PRE + "同义公司")


# ---------------------------------------------------------------- D20：录入查重

class TestFormPathDuplicate(DupBase):
    def test_01_form_dict_has_type_but_no_customer_type(self):
        """复现前提：表单产出的字典只有 type，没有 customer_type。"""
        data = form_like(NAME_PRE + "链路公司", type="企业")
        self.assertIn("type", data)
        self.assertNotIn("customer_type", data)

    def test_02_detect_hits_on_pure_form_dict(self):
        """D20 回归：照 form_data() 的字典调用 detect，必须命中而不是 []。

        D36：**D20 的判别由本条承担**——它用 ``form_like``（只有 ``type``、
        没有 ``customer_type``）构造字典并断言必须命中；一旦退回"只读
        customer_type"的实现，这条就会变红。test_01 仅作夹具形状守卫。
        """
        with self.app.app_context():
            created = self._seed(NAME_PRE + "链路公司")
            hits = dup.detect(form_like(NAME_PRE + "链路公司", type="企业"))
            self.assertTrue(hits, "录入链路的查重不能形同虚设")
            self.assertEqual(hits[0]["customer_no"], created.customer_no)

    def test_03_create_raises_business_prompt(self):
        """重复建档给「疑似重复客户：X（KH-xx）」业务提示，不是 23505。"""
        with self.app.app_context():
            self._seed(NAME_PRE + "链路公司")
            with self.assertRaises(svc.ValidationError) as ctx:
                svc.create_customer(
                    form_like(NAME_PRE + "链路\u2028公司", type="企业"), self._actor())
            message = ctx.exception.message
            self.assertIn("疑似重复客户", message)
            self.assertRegex(message, r"KH-[\w\-]+")
            self.assertNotIn("23505", message)

    def test_04_integrity_error_falls_back_to_business_prompt(self):
        """并发窗口里 detect 漏判、撞上唯一索引时，也必须回读冲突对象。"""
        with self.app.app_context():
            self._seed(NAME_PRE + "链路公司")
            real_detect = dup.detect

            def fake_detect(data, exclude_id=None, limit=20):
                # 第一次（预检，limit=20）故意漏判；兜底回读（limit=1）走真实查重
                if limit == 1:
                    return real_detect(data, exclude_id=exclude_id, limit=1)
                return []

            with mock.patch.object(dup, "detect", new=fake_detect):
                with self.assertRaises(svc.ValidationError) as ctx:
                    svc.create_customer(
                        form_like(NAME_PRE + "链路公司", type="企业"), self._actor())
            self.assertIn("疑似重复客户", ctx.exception.message)

    def test_05_route_post_returns_business_prompt_not_500(self):
        """端到端：同义名称重复建档 → 200 + 业务提示，不是 500。"""
        with self.app.app_context():
            self._seed(NAME_PRE + "链路公司")
            before = Customer.query.filter(Customer.name.like(NAME_PRE + "%")).count()
        client = self._client()
        resp = client.post("/customers/new", data={
            "customer_no": "", "name": NAME_PRE + "链路\u3000公司",
            "type": "企业", "stage": "线索", "status": "合作中", "level": "B",
        })
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn("疑似重复客户", body)
        with self.app.app_context():
            after = Customer.query.filter(Customer.name.like(NAME_PRE + "%")).count()
        self.assertEqual(after, before, "重复行不允许落库")

    def test_06_soft_deleted_customer_still_blocks(self):
        """D36 有意翻转 + D33：逻辑删除的档案**仍参与阻断**（表7-1 第五行）。

        原断言 ``assertFalse(dup.detect(...))``（"软删不参与查重"）与表7-1
        「公共池**与已删除**｜名称与税号比对｜**阻断新增**｜提示从公共池认领或
        申请恢复」方向相反，等于把错误行为锁进测试。新断言：命中且标记
        ``is_deleted``，建档被拦并给出"申请恢复"指引。
        """
        with self.app.app_context():
            created = self._seed(NAME_PRE + "软删公司")
            created.is_deleted = True
            db.session.commit()
            hits = dup.detect(form_like(NAME_PRE + "软删公司", type="企业"))
            self.assertTrue(hits, "已删除档案必须参与阻断（V1.3 表7-1）")
            self.assertEqual(hits[0]["customer_no"], created.customer_no)
            self.assertTrue(hits[0]["is_deleted"])
            with self.assertRaises(svc.ValidationError) as ctx:
                svc.create_customer(
                    form_like(NAME_PRE + "软删公司", type="企业"), self._actor())
            self.assertIn("申请恢复", ctx.exception.message)

    def test_07_form_renders_v13_fields(self):
        """TC-P0-03-007：录入表单必须能录 stage / tax_no / region_code。"""
        body = self._client().get("/customers/new").get_data(as_text=True)
        for marker in ('name="stage"', 'name="tax_no"', 'name="region_code"'):
            self.assertIn(marker, body, marker)
        for stage in svc.CUSTOMER_STAGES:
            self.assertIn(f'value="{stage}"', body, stage)
        # std_name / pool_status 是服务端派生字段，表单里不出现输入项
        self.assertNotIn('name="std_name"', body)
        self.assertNotIn('name="pool_status"', body)

    def test_08_v13_fields_persist_and_derived_are_server_side(self):
        """TC-P0-03-007：三字段落库；std_name / pool_status 不接受表单直接输入。

        W5a 校订（B1）：建档即判「成交」同样是"标记成交"，R1-6 要求同时给
        成交日期与判定依据，故补 `deal_date` / `basis`；本用例意图（表单字段
        可落库、派生字段服务端说了算）不变，另加一条 last_deal_date 断言。
        """
        resp = self._client().post("/customers/new", data={
            "name": NAME_PRE + "字段落库", "type": "企业",
            "stage": "成交", "tax_no": " 9113abcd ", "region_code": "130400",
            "credit_code": "", "std_name": "黑客改名", "pool_status": "public",
            "deal_date": "2026-11-20", "basis": "已签合同",
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            row = Customer.query.filter_by(name=NAME_PRE + "字段落库").first()
            self.assertIsNotNone(row)
            self.assertEqual(row.stage, "成交")
            self.assertEqual(row.last_deal_date, date(2026, 11, 20),
                             "R1-6：建档成交必须写成交日期")
            self.assertEqual(row.tax_no, "9113ABCD")
            self.assertEqual(row.region_code, "130400")
            self.assertEqual(row.std_name, name_key(NAME_PRE + "字段落库"))
            self.assertEqual(row.pool_status, "private")


# ---------------------------------------------------------------- tax_no（A3）

class TestTaxNoKeys(DupBase):
    def test_01_empty_tax_no_rows_do_not_collide(self):
        """tax_no 为空的多条客户不互相误判重复（部分唯一索引 tax_no IS NOT NULL）。"""
        with self.app.app_context():
            self._seed(NAME_PRE + "空税甲")
            self._seed(NAME_PRE + "空税乙")
            hits = dup.detect(form_like(NAME_PRE + "空税丙", type="企业"))
            self.assertEqual(hits, [], "空税号且名称不同的客户不应互相判重")

    def test_02_tax_no_matches_case_insensitively(self):
        """税号比对走 tax_no_key（去空白转大写），与模型/迁移同源。"""
        with self.app.app_context():
            created = self._seed(NAME_PRE + "税号公司", credit_code=CODE_SEED)
            hits = dup.detect({
                "type": "企业", "name": NAME_PRE + "完全不同名字",
                "tax_no": " " + CODE_SEED.lower() + " ",
            })
            self.assertTrue(hits)
            self.assertEqual(hits[0]["customer_no"], created.customer_no)

    def test_03_tax_no_is_probed_independently_of_credit_code(self):
        """D36 判别性修复：种一条 ``tax_no`` 与 ``credit_code`` **不同**的记录，
        **仅用 ``tax_no``** 探测，命中才说明查重走的是 ``tax_no`` 口径。

        原断言：只给 ``credit_code`` 探测也命中——但夹具同时种了
        ``credit_code``（模型钩子会据此派生同值 ``tax_no``），所以就算退回比对
        ``credit_code`` 也能通过，不具判别性。
        """
        with self.app.app_context():
            other_code = "91130400DUPTEST02Y"
            # 新税号口径：企业客户税号必须与信用代码派生一致（服务端强制），
            # 「税号≠信用代码」的记录现在只会出现在政府/事业单位等保留差异的
            # 类型上；查重本身仍是全类型按 tax_no 列探测，判别性不变。
            created = self._seed(NAME_PRE + "税号独立", type="政府/事业单位",
                                 tax_no=other_code)
            hits = dup.detect({
                "type": "企业", "name": NAME_PRE + "另一个名字",
                "tax_no": " " + other_code.lower() + " ",
            })
            self.assertTrue(hits, "仅用 tax_no 探测也必须命中")
            self.assertEqual(hits[0]["customer_no"], created.customer_no)
            # 反向判别：库里比对字段是 tax_no，用 credit_code 探测不应命中
            self.assertFalse(dup.detect({
                "type": "企业", "name": NAME_PRE + "另一个名字",
                "credit_code": CODE_SEED,
            }))


# ---------------------------------------------------------------- A4：二次确认与留痕

class TestKeyFieldConfirmation(DupBase):
    def _client_post_edit(self, cid, **fields):
        # 与真实编辑表单一致：责任人/归属部门默认回填当前值（否则会被判成"归属变更"）
        payload = {
            "customer_no": "", "name": "", "credit_code": "", "tax_no": "",
            "type": "企业", "stage": "线索", "industry": "", "region": "",
            "region_code": "", "level": "B", "status": "合作中",
            "owner_id": str(self.staff_id), "dept_id": str(self.dept_id),
            "address": "旧地址", "remark": "",
        }
        payload.update(fields)
        return self._client().post(f"/customers/{cid}/edit", data=payload)

    def test_01_key_change_needs_confirm_then_writes_audit(self):
        """名称变更未确认不落库；确认后落库并写一条含操作人与前后值的日志。"""
        with self.app.app_context():
            customer = self._seed(NAME_PRE + "留痕公司")
            cid, old_no = customer.id, customer.customer_no

        # 1) 未确认：200 + 提示，名称不变，无关键字段日志
        resp = self._client_post_edit(cid, name=NAME_PRE + "留痕公司（改名）")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn("二次确认", body)
        with self.app.app_context():
            self.assertEqual(db.session.get(Customer, cid).name, NAME_PRE + "留痕公司")
            self.assertEqual(OpLog.query.filter_by(action="关键字段变更").count(), 0)

        # 2) 确认：名称落库，日志含操作人与前后值
        resp = self._client_post_edit(
            cid, name=NAME_PRE + "留痕公司（改名）", **{"confirm": "1"})
        self.assertEqual(resp.status_code, 302)
        with self.app.app_context():
            row = db.session.get(Customer, cid)
            self.assertEqual(row.name, NAME_PRE + "留痕公司（改名）")
            self.assertEqual(row.std_name, name_key(NAME_PRE + "留痕公司（改名）"))
            log = OpLog.query.filter_by(action="关键字段变更").order_by(OpLog.id.desc()).first()
            self.assertIsNotNone(log, "关键字段变更必须留痕")
            self.assertEqual(log.operator, USER_NAME)
            self.assertIn(USER_NAME, log.detail or "")
            self.assertIn(NAME_PRE + "留痕公司", log.detail or "")
            self.assertIn("→", log.detail or "")
            self.assertEqual(log.object_id, old_no)

    def test_02_general_edit_does_not_need_confirm(self):
        """一般字段（地址）直改，不触发二次确认，也不写关键字段日志。"""
        with self.app.app_context():
            customer = self._seed(NAME_PRE + "一般字段")
            cid = customer.id
        resp = self._client_post_edit(cid, name=NAME_PRE + "一般字段", address="新地址")
        self.assertEqual(resp.status_code, 302)
        with self.app.app_context():
            self.assertEqual(db.session.get(Customer, cid).address, "新地址")
            self.assertEqual(OpLog.query.filter_by(action="关键字段变更").count(), 0)

    def test_03_direct_service_call_without_marker_still_applies(self):
        """旧调用方（脚本/测试）不带 confirm 键时行为不变（兼容 masterdata_flow）。"""
        with self.app.app_context():
            customer = self._seed(NAME_PRE + "旧调用")
            cid = customer.id
            svc.update_customer(db.session.get(Customer, cid),
                                {"name": NAME_PRE + "旧调用（更名）"}, self._actor())
            self.assertEqual(db.session.get(Customer, cid).name, NAME_PRE + "旧调用（更名）")

    def test_04_rename_to_existing_name_is_business_prompt(self):
        """改名撞已有档案：给出业务提示，不落库、不写关键字段日志。"""
        with self.app.app_context():
            self._seed(NAME_PRE + "目标公司")
            customer = self._seed(NAME_PRE + "待改名公司")
            cid = customer.id
        resp = self._client_post_edit(cid, name=NAME_PRE + "目标公司", **{"confirm": "1"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("疑似重复客户", resp.get_data(as_text=True))
        with self.app.app_context():
            self.assertEqual(db.session.get(Customer, cid).name, NAME_PRE + "待改名公司")

    def test_05_derived_fields_are_not_form_inputs(self):
        """std_name / pool_status 由服务端派生，不接受直接输入（TC-P0-03-007）。"""
        with self.app.app_context():
            customer = self._seed(NAME_PRE + "派生字段")
            cid = customer.id
        payload = {
            "name": NAME_PRE + "派生字段", "type": "企业", "stage": "线索",
            "status": "合作中", "level": "B",
            "owner_id": str(self.staff_id), "dept_id": str(self.dept_id),
            "std_name": "黑客改名", "pool_status": "public",
        }
        resp = self._client().post(f"/customers/{cid}/edit", data=payload)
        self.assertEqual(resp.status_code, 302)
        with self.app.app_context():
            row = db.session.get(Customer, cid)
            self.assertEqual(row.std_name, name_key(NAME_PRE + "派生字段"))
            self.assertEqual(row.pool_status, "private")


# ---------------------------------------------------------------- A6：阶段与停滞天数

class TestListColumns(DupBase):
    def test_01_list_shows_stage_and_stale_days(self):
        with self.app.app_context():
            actor = self._actor()
            stale = self._seed(NAME_PRE + "停滞公司", stage="成交")
            # R5-1（W5a 校订）：三项必填由服务端强制；原夹具缺 way/next_at 且内容
            # 只有 4 字，编码的是 D49 旧宽松行为。补齐后本用例的断言不变
            # （停滞天数仍按 follow_date=13 天前 计算）。
            svc.add_followup(stale, MultiDict({
                "follow_date": (date.today() - timedelta(days=13)).isoformat(),
                "next_at": date.today().isoformat(),
                "way": "电话",
                "owner_id": str(actor.id),
                "content": "电话跟进：与客户确认了报价口径",
            }), actor)
            self._seed(NAME_PRE + "无进展公司", stage="意向")
            days = svc.stale_days_map([stale])
            self.assertEqual(days.get(stale.id), 13)
        body = self._client().get("/customers").get_data(as_text=True)
        self.assertIn("阶段", body)
        self.assertIn("停滞天数", body)
        self.assertIn("成交", body)
        self.assertIn("13 天", body)

    def test_02_stale_days_none_without_followup(self):
        """没有有效进展时不触发逐行查库，口径与 days_since_followup 一致（None）。"""
        with self.app.app_context():
            customer = self._seed(NAME_PRE + "无进展口径")
            self.assertIsNone(svc.stale_days_map([customer]).get(customer.id))

    def test_03_invalid_stage_is_rejected(self):
        """阶段非法值被拒且保持原值（TC-P0-06-001）。"""
        with self.app.app_context():
            customer = self._seed(NAME_PRE + "阶段校验", stage="意向")
            cid = customer.id
        resp = self._client().post(f"/customers/{cid}/edit", data={
            "name": NAME_PRE + "阶段校验", "type": "企业", "stage": "狐狸",
            "status": "合作中", "level": "B",
            "owner_id": str(self.staff_id), "dept_id": str(self.dept_id),
        })
        self.assertEqual(resp.status_code, 200)
        self.assertIn("不在允许范围", resp.get_data(as_text=True))
        with self.app.app_context():
            self.assertEqual(db.session.get(Customer, cid).stage, "意向")

    def test_04_six_stages_are_accepted(self):
        """六值都可写入（线索/意向/成交/流失/停业/无效）。"""
        with self.app.app_context():
            for index, stage in enumerate(svc.CUSTOMER_STAGES):
                row = self._seed(f"{NAME_PRE}阶段{index}", stage=stage)
                self.assertEqual(row.stage, stage)
            self.assertEqual(
                svc.CUSTOMER_STAGES, ("线索", "意向", "成交", "流失", "停业", "无效"))


# ---------------------------------------------------------------- A5：导入查重

class TestImportDuplicate(DupBase):
    def _upload(self, rows):
        return self._client().post(
            "/customers/import",
            data={"file": (xlsx(rows), "dup.xlsx")},
            content_type="multipart/form-data")

    @staticmethod
    def _token(body):
        found = re.search(r'name="token" value="([^"]+)"', body)
        return found.group(1) if found else None

    def test_01_preview_flags_std_name_and_tax_no_duplicates(self):
        with self.app.app_context():
            seeded = self._seed(NAME_PRE + "导入甲", credit_code=CODE_SEED)
            seeded_no = seeded.customer_no
        rows = [
            ["客户名称", "统一社会信用代码"],
            [NAME_PRE + "导入甲\u2028", ""],                    # 行2：名称归一重复
            [NAME_PRE + "导入乙", CODE_SEED],                   # 行3：税号/信用代码重复
            [NAME_PRE + "导入丙", ""],                          # 行4：可导入
        ]
        body = self._upload(rows).get_data(as_text=True)
        self.assertIn("导入预览", body)
        self.assertIn("名称归一后与已有客户", body)
        self.assertIn("税号归一后与已有客户", body)
        self.assertIn(seeded_no, body)
        self.assertIn("可导入", body)

    def test_02_confirm_skips_duplicates_with_reasons(self):
        with self.app.app_context():
            self._seed(NAME_PRE + "导入甲", credit_code=CODE_SEED)
            before = Customer.query.filter(Customer.name.like(NAME_PRE + "%")).count()
        rows = [
            ["客户名称", "统一社会信用代码"],
            [NAME_PRE + "导入甲", ""],
            [NAME_PRE + "导入乙", CODE_SEED],
            [NAME_PRE + "导入丙", ""],
        ]
        # 预览与确认必须用同一个 client：token 存在 session 里
        client = self._client()
        token = self._token(client.post(
            "/customers/import",
            data={"file": (xlsx(rows), "dup.xlsx")},
            content_type="multipart/form-data").get_data(as_text=True))
        self.assertIsNotNone(token)
        result = client.post("/customers/import/confirm", data={"token": token})
        body = result.get_data(as_text=True)
        self.assertIn("成功导入", body)
        self.assertIn("第 2 行", body)
        self.assertIn("第 3 行", body)
        self.assertIn("重复", body)
        with self.app.app_context():
            after = Customer.query.filter(Customer.name.like(NAME_PRE + "%")).count()
            self.assertEqual(after, before + 1, "只允许写入 1 行新客户")
            self.assertIsNone(Customer.query.filter_by(name=NAME_PRE + "导入乙").first())

    def test_03_integrity_error_reports_conflicting_customer(self):
        """写库阶段 IntegrityError 后回读冲突对象，给「与 KH-xx 重复」明细。"""
        with self.app.app_context():
            seeded = self._seed(NAME_PRE + "导入甲", credit_code=CODE_SEED)
            seeded_no = seeded.customer_no
        preview = {
            "filename": "manual.xlsx",
            "items": [{
                "line": 2,
                "name": NAME_PRE + "导入甲",
                "data": {"name": NAME_PRE + "导入甲", "type": "企业",
                         "level": "B", "status": "合作中"},
                "custom": {},
                "errors": [],
                "warnings": [],
            }],
        }
        # 把"写库前再查一次"的映射清空，强制走 IntegrityError 回读分支
        with self.app.app_context():
            with mock.patch.object(import_svc, "_existing_key_maps", return_value=({}, {})):
                ok, skipped, errors = import_svc.commit_preview(preview, self._actor())
        self.assertEqual(ok, 0)
        self.assertEqual(skipped, 1)
        self.assertTrue(any("重复" in e for e in errors), errors)
        self.assertTrue(any(seeded_no in e for e in errors), errors)


# ---------------------------------------------------------------- 协办标识（列表）

class TestCoownerBadge(DupBase):
    def test_01_list_marks_coowned_customer(self):
        with self.app.app_context():
            customer = self._seed(NAME_PRE + "协办公司")
            db.session.add(CustomerCoOwner(
                customer_id=customer.id, user_id=self.staff_id, status="active",
                added_at=datetime.now(),
            ))
            db.session.commit()
        body = self._client().get("/customers").get_data(as_text=True)
        self.assertIn("协办", body)


if __name__ == "__main__":
    unittest.main()
