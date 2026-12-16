"""P2-02 钉钉样品审批自动匹配客户单测。

覆盖：
* 纯规则：表单字段兼容提取、税号 > 编号 > 标准名称优先级、唯一命中、
  多候选不挂接、空字段不挂接（不依赖数据库）；
* 服务落库：税号精确匹配、名称归一匹配、多候选未关联、空字段未关联；
* 历史补关联：对未关联记录重跑匹配（retry_match_unlinked）。

不实际调用钉钉 API：直接构造 detail 调 ``_save_sample_mail``。
"""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_p2_sample_match")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from domain import sample as rules  # noqa: E402
from extensions import db  # noqa: E402
from models import Customer, OpLog, SampleMail  # noqa: E402
from services import dingtalk_sync_service as sync  # noqa: E402
from services import sample_service as svc  # noqa: E402

NO = "P2MATCH"  # 测试客户编号前缀，便于清理


class _FakeCustomer:
    """纯规则测试用的候选替身（决策函数只按数量判定，不访问业务属性）。"""

    def __init__(self, cid, name):
        self.id = cid
        self.name = name


class TestDomainMatching(unittest.TestCase):
    """纯领域规则：无需 Flask / 数据库上下文。"""

    def test_extract_from_component_values(self):
        detail = {"form_component_values": [
            {"name": "客户名称", "value": "  河北申辉科技有限公司  "},
            {"label": "统一社会信用代码", "value": " 91310000MA1FL0X123 "},
            {"name": "客户编号", "value": " KH001 "},
        ]}
        ids = rules.extract_customer_identifiers(detail)
        self.assertEqual(ids["customer_name"], "河北申辉科技有限公司")
        self.assertEqual(ids["customer_tax_no"], "91310000MA1FL0X123")
        self.assertEqual(ids["customer_no"], "KH001")

    def test_extract_from_json_string_and_alias_keys(self):
        raw = json.dumps({
            "customerName": "测试公司",
            "taxNo": "T-001",
            "客户编号": "C-001",
        }, ensure_ascii=False)
        ids = rules.extract_customer_identifiers(raw)
        self.assertEqual(ids, {
            "customer_name": "测试公司",
            "customer_tax_no": "T-001",
            "customer_no": "C-001",
        })

    def test_extract_broken_json_returns_empty(self):
        self.assertEqual(
            rules.extract_customer_identifiers("{not json"),
            rules.empty_customer_identifiers(),
        )

    def test_tax_no_unique_wins_over_name(self):
        tax_hit, name_hit = _FakeCustomer(1, "税号客户"), _FakeCustomer(2, "同名客户")
        res = rules.decide_customer_match(
            {"tax_no": "91310000MA1FL0X123", "name_std": "申辉"},
            tax_hits=[tax_hit], name_hits=[name_hit])
        self.assertTrue(res["matched"])
        self.assertIs(res["customer"], tax_hit)
        self.assertEqual(res["basis"], rules.MATCH_BASIS_TAX_NO)

    def test_name_std_unique_match(self):
        hit = _FakeCustomer(3, "申辉科技")
        res = rules.decide_customer_match(
            {"name_std": "申辉科技"}, name_hits=[hit])
        self.assertTrue(res["matched"])
        self.assertIs(res["customer"], hit)
        self.assertEqual(res["basis"], rules.MATCH_BASIS_NAME)

    def test_multi_candidates_not_linked(self):
        res = rules.decide_customer_match(
            {"name_std": "申辉"},
            name_hits=[_FakeCustomer(1, "A"), _FakeCustomer(2, "B")])
        self.assertFalse(res["matched"])
        self.assertIsNone(res["customer"])
        self.assertIn("多个候选", res["reason"])

    def test_empty_fields_not_linked(self):
        res = rules.decide_customer_match({})
        self.assertFalse(res["matched"])
        self.assertIn("为空", res["reason"])

    def test_no_hit_not_linked(self):
        res = rules.decide_customer_match(
            {"tax_no": "X", "customer_no": "Y", "name_std": "Z"},
            tax_hits=[], customer_no_hits=[], name_hits=[])
        self.assertFalse(res["matched"])
        self.assertIn("均未匹配", res["reason"])


class TestSampleAutoMatchDB(unittest.TestCase):
    """服务落库：需要 PostgreSQL（init_db 会自建 runtime 测试库）。"""

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["TESTING"] = True
        with cls.app.app_context():
            init_db()
            cls._clean()

    @staticmethod
    def _clean():
        SampleMail.query.delete()
        OpLog.query.delete()
        Customer.query.filter(Customer.customer_no.like(f"{NO}%")).delete(
            synchronize_session=False)
        db.session.commit()

    def setUp(self):
        with self.app.app_context():
            self._clean()

    def _add_customer(self, name, tax_no="", customer_no=""):
        cust = Customer(
            customer_no=customer_no or f"{NO}-{name}",
            name=name,
            tax_no=tax_no or None,
        )
        db.session.add(cust)
        db.session.flush()
        return cust

    @staticmethod
    def _detail(*components):
        return {"form_component_values": list(components), "status": "COMPLETED"}

    @staticmethod
    def _comp(label, value):
        return {"name": label, "value": value}

    def _mail(self, instance_id):
        return SampleMail.query.filter_by(process_instance_id=instance_id).one()

    def test_sync_auto_match_by_tax_no(self):
        """表单里的统一社会信用代码精确命中客户税号 → 自动关联并留依据。"""
        with self.app.app_context():
            cust = self._add_customer(
                "P2MATCH税号客户", tax_no="91310000MA1FL0X999",
                customer_no="P2MATCH-TAX-001")
            detail = self._detail(
                self._comp("客户名称", "一个完全不相干的名字"),
                self._comp("统一社会信用代码", "91310000MA1FL0X999"),
            )
            self.assertEqual(sync._save_sample_mail("P2-INST-TAX", detail, "PROC-P2"), "inserted")
            mail = self._mail("P2-INST-TAX")
            self.assertEqual(mail.customer_id, cust.id)
            self.assertEqual(mail.link_status, rules.LINK_MATCHED)
            # 底座代理新增字段，字段尚未合并时用 getattr 兼容
            if hasattr(mail, "customer_tax_no"):
                self.assertEqual(mail.customer_tax_no, "91310000MA1FL0X999")
            log = OpLog.query.filter_by(
                action="自动关联", object_id="P2-INST-TAX").first()
            self.assertIsNotNone(log)
            self.assertIn(rules.MATCH_BASIS_TAX_NO, log.detail)

    def test_sync_auto_match_by_std_name(self):
        """名称归一后命中 std_name（括号/后缀差异不影响）→ 自动关联。"""
        with self.app.app_context():
            cust = self._add_customer(
                "P2MATCH申辉科技（集团）有限公司", customer_no="P2MATCH-NAME-001")
            detail = self._detail(
                self._comp("客户名称", "P2MATCH申辉科技有限公司"))
            sync._save_sample_mail("P2-INST-NAME", detail, "PROC-P2")
            mail = self._mail("P2-INST-NAME")
            self.assertEqual(mail.customer_id, cust.id)
            self.assertEqual(mail.link_status, rules.LINK_MATCHED)
            log = OpLog.query.filter_by(
                action="自动关联", object_id="P2-INST-NAME").first()
            self.assertIsNotNone(log)
            self.assertIn(rules.MATCH_BASIS_NAME, log.detail)

    def test_sync_unmatched_when_no_customer(self):
        """没有任何客户可匹配 → 未关联，原因写入字段标注。"""
        with self.app.app_context():
            detail = self._detail(
                self._comp("客户名称", "P2MATCH孤立的客户名称"))
            sync._save_sample_mail("P2-INST-NONE", detail, "PROC-P2")
            mail = self._mail("P2-INST-NONE")
            self.assertIsNone(mail.customer_id)
            self.assertEqual(mail.link_status, rules.LINK_UNMATCHED)
            self.assertIn("客户匹配", mail.field_missing or "")

    def test_sync_multi_candidate_not_linked(self):
        """名称命中多个候选 → 不挂接，保持未关联并记录多候选原因。"""
        original = svc.find_by_name_std
        svc.find_by_name_std = lambda key: [
            _FakeCustomer(1, "候选A"), _FakeCustomer(2, "候选B")]
        try:
            with self.app.app_context():
                detail = self._detail(
                    self._comp("客户名称", "P2MATCH多候选客户"))
                sync._save_sample_mail("P2-INST-MULTI", detail, "PROC-P2")
                mail = self._mail("P2-INST-MULTI")
                self.assertIsNone(mail.customer_id)
                self.assertEqual(mail.link_status, rules.LINK_UNMATCHED)
                self.assertIn("多个候选", mail.field_missing or "")
        finally:
            svc.find_by_name_std = original

    def test_backfill_relinks_history(self):
        """历史未关联记录重跑匹配：raw_form 税号命中 → 补关联并留痕。"""
        with self.app.app_context():
            cust = self._add_customer(
                "P2MATCH补关联客户", tax_no="91310000MA1FL0X777",
                customer_no="P2MATCH-BACK-001")
            raw = json.dumps({"form_component_values": [
                self._comp("统一社会信用代码", "91310000MA1FL0X777"),
                self._comp("客户名称", "历史名称"),
            ]}, ensure_ascii=False)
            mail = SampleMail(
                process_instance_id="P2-INST-BACK", status="待确认",
                customer_id=None, link_status=rules.LINK_UNMATCHED,
                customer_name="历史名称", raw_form=raw, field_missing="客户匹配：旧原因")
            db.session.add(mail)
            db.session.commit()

            stat = svc.retry_match_unlinked(operator="测试管理员")
            self.assertGreaterEqual(stat["linked"], 1)
            db.session.expire_all()
            mail = self._mail("P2-INST-BACK")
            self.assertEqual(mail.customer_id, cust.id)
            self.assertEqual(mail.link_status, rules.LINK_MATCHED)
            self.assertNotIn("客户匹配", mail.field_missing or "")
            log = OpLog.query.filter_by(
                action="自动关联", object_id="P2-INST-BACK").first()
            self.assertIsNotNone(log)
            self.assertIn("测试管理员", log.operator)


if __name__ == "__main__":
    unittest.main(verbosity=2)
