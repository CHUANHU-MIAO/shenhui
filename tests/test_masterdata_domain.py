"""主数据域规则单元测试：角色判定、名称归一、完备度、签约快照。"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shenhui_app"))

from domain import masterdata  # noqa: E402


class FakeParty:
    def __init__(self, **kw):
        self.name = ""
        self.credit_code = None
        self.address = None
        self.contact = None
        self.phone = None
        self.region = None
        self.contacts = []
        for key, value in kw.items():
            setattr(self, key, value)


class PartyRoleTest(unittest.TestCase):
    def test_sales_contract_maps_to_customer(self):
        self.assertEqual(masterdata.party_role("销售合同"), masterdata.PARTY_CUSTOMER)

    def test_purchase_contract_maps_to_supplier(self):
        self.assertEqual(masterdata.party_role("采购合同"), masterdata.PARTY_SUPPLIER)

    def test_unknown_type_has_no_role(self):
        self.assertIsNone(masterdata.party_role("框架协议"))
        self.assertIsNone(masterdata.party_role(""))


class NameMatchTest(unittest.TestCase):
    def test_name_key_normalizes_width_and_space(self):
        # 原断言编码的是 D29 **之前**的旧口径（只去空白/标点、保留括号与后缀）。
        # V1.3 表7-1 要求「去除括号、空格、后缀（有限公司、集团）后精确比对」，
        # 故新预期为「河北鑫奥」：去空白 → 去括号字符 → 去后缀「有限公司」。
        self.assertEqual(
            masterdata.name_key(" 河北鑫奥（集团） 有限公司 "),
            "河北鑫奥",
        )

    def test_same_name_with_different_width(self):
        self.assertTrue(masterdata.same_party_name(
            "河北鑫奥（集团）有限公司", "河北鑫奥(集团)有限公司"))

    def test_short_name_containment_rejected(self):
        # 两个字的简称不做包含匹配，避免"中建"吃掉"中建八局"
        self.assertFalse(masterdata.same_party_name("中建", "中建八局"))

    def test_containment_matches_when_long_enough(self):
        # 简称至少 6 个字才做包含匹配（「河北申辉精化」是 6 字）
        self.assertTrue(masterdata.same_party_name(
            "河北申辉精化有限公司", "河北申辉精化"))

    def test_split_multiple_parties(self):
        self.assertEqual(
            masterdata.split_party_names("甲公司，乙公司、丙公司"), ["甲公司", "乙公司", "丙公司"])
        self.assertEqual(masterdata.split_party_names(""), [])


class CompletenessTest(unittest.TestCase):
    def test_customer_missing_fields(self):
        party = FakeParty(name="甲", credit_code="91110000X", region="邯郸")
        # 缺地址 + 无联系人
        self.assertEqual(masterdata.missing_fields("customer", party), ["address", "contact"])
        self.assertIn("地址", masterdata.missing_labels("customer", party))

    def test_customer_complete_with_contact_list(self):
        party = FakeParty(name="甲", credit_code="91110000X", region="邯郸", address="某路 1 号")
        party.contacts = [object()]
        self.assertTrue(masterdata.is_complete("customer", party))

    def test_supplier_requires_contact_and_phone(self):
        party = FakeParty(name="乙", credit_code="91110000Y", region="邯郸", address="某路 2 号")
        self.assertEqual(masterdata.missing_fields("supplier", party), ["contact", "phone"])

    def test_none_party_reports_everything(self):
        self.assertTrue(masterdata.missing_fields("supplier", None))


class SnapshotTest(unittest.TestCase):
    def test_snapshot_freezes_identity_fields(self):
        party = FakeParty(name="甲", credit_code="91110000X", region="邯郸", address="某路 1 号")
        snap = masterdata.build_snapshot(masterdata.PARTY_CUSTOMER, party)
        self.assertEqual(snap["name"], "甲")
        self.assertEqual(snap["role"], masterdata.PARTY_CUSTOMER)
        self.assertIn("captured_at", snap)

    def test_snapshot_roundtrip(self):
        party = FakeParty(name="甲", credit_code="91110000X")
        text = masterdata.dump_snapshot(masterdata.build_snapshot("customer", party))
        loaded = masterdata.load_snapshot(text)
        self.assertEqual(loaded["name"], "甲")

    def test_load_snapshot_tolerates_garbage(self):
        self.assertEqual(masterdata.load_snapshot("not-json"), {})
        self.assertEqual(masterdata.load_snapshot(None), {})


if __name__ == "__main__":
    unittest.main()
