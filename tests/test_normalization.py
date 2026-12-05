"""名称/税号归一（D15 + D29）交叉验证：运行期口径 与 迁移回填口径必须一致。

不连数据库：本文件只验证纯函数边界，以及"迁移不再用 SQL 复刻归一规则"
这一事实（源码级断言）。真正的数据库回填验证由 0005 的三态探针另行执行。

两条口径
--------
1. **D15（口径等价性）**：``0002`` 过去用 PostgreSQL 表达式回填 ``std_name`` /
   ``tax_no``，在 C locale 下与 Python 不等价：
   - ``[[:space:]]`` 只认 ASCII，U+001C–U+001F / U+0085 / U+1680 /
     U+2028 / U+2029 / U+00A0 会被保留，而 Python ``\\s`` 会删除；
   - ``btrim(x)`` 默认只去 U+0020，tab / 换行会残留；
   - ``upper('ß')`` 在 C locale 保持不变，Python 得 ``SS``。
   修法是把回填改成调用 ``domain.masterdata.name_key`` / ``tax_no_key``。

2. **D29（表7-1 归一补齐）**：企业名称「去除括号、空格、后缀（有限公司、集团）
   后精确比对」，所以现口径是
   NFKC → 去空白 → 去边缘标点 → **去括号字符** → **去后缀** → 去边缘标点。
   本文件锁定这套规则及其边界（含"不判重"的反例）。

本文件在 D29 之前断言的是旧口径（不去括号/后缀），因此下面这些断言按新规则
重写；每一处都标注了"原断言 → 新断言"的原因，避免把旧错误口径锁进测试。
"""
import sys
import unicodedata
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shenhui_app"))

from domain.masterdata import (  # noqa: E402
    DEFAULT_NAME_SUFFIXES, name_key, name_key_with, resolve_name_rules, tax_no_key,
)
from models import _canonical_tax_no  # noqa: E402

VERSIONS = ROOT / "shenhui_app" / "migrations" / "versions"

# Python 的 \s（str.isspace）认为空白、但 C locale 的 [[:space:]] 不认的字符。
# 注意 U+00A0 会先被 NFKC 归一成普通空格，因此它不构成 std_name 的口径差异。
UNICODE_ONLY_SPACES = (
    "\u001c",  # INFORMATION SEPARATOR FOUR
    "\u001d",
    "\u001e",
    "\u001f",
    "\u0085",  # NEXT LINE
    "\u1680",  # OGHAM SPACE MARK
    "\u2028",  # LINE SEPARATOR
    "\u2029",  # PARAGRAPH SEPARATOR
    "\u00a0",  # NO-BREAK SPACE（NFKC → U+0020，旧 SQL 也能去掉）
)
ASCII_SPACES = ("\t", "\n", "\r", "\v", "\f", " ")
SPACES = ASCII_SPACES + ("\u3000",) + UNICODE_ONLY_SPACES

# 旧 SQL 的 [[:space:]] 在 C locale 下确实会漏掉的字符（去掉会被 NFKC 折叠的 U+00A0）。
SQL_DIVERGENT_SPACES = tuple(
    ch for ch in UNICODE_ONLY_SPACES if ch != "\u00a0"
)

# 无后缀词，用来单独验证"空白/标点"这一层——否则「测试公司」会被 D29 的后缀
# 规则再剥成「测试」，断言就测不到空白处理了。
PLAIN = "测试"
PLAIN_SUFFIX = "机械"


def _legacy_sql_std_name(value):
    """模拟旧 0002 的 SQL 回填（C locale + btrim 只去 U+0020）。

    仅用于证明"旧口径确实不等价"，不代表任何现行实现。
    """
    text = unicodedata.normalize("NFKC", value or "")
    # [[:space:]　]：C locale 只匹配 ASCII 空白，外加显式写出的 U+3000
    text = "".join(ch for ch in text if ch not in ASCII_SPACES and ch != "\u3000")
    return text.strip("，,。.;；、")


def _legacy_sql_tax_no(value):
    """模拟旧 0002 的 SQL 回填：upper(btrim(...))，C locale 不做 ß→SS。"""
    return (value or "").strip(" ") or None


def _read_revision(filename):
    return (VERSIONS / filename).read_text(encoding="utf-8")


class NameKeyTest(unittest.TestCase):
    def test_removes_all_unicode_whitespace(self):
        # 原断言：name_key("测试" + space + "公司") == "测试公司"。
        # 为什么改：D29 之后「公司」是后缀，会被剥掉，断言测不到空白处理本身。
        # 新断言：改用无后缀词，逐字符验证空白删除；并加一条"带后缀也删空白"。
        for space in SPACES:
            with self.subTest(space=space.encode("unicode_escape")):
                self.assertEqual(
                    name_key(PLAIN + space + PLAIN_SUFFIX), PLAIN + PLAIN_SUFFIX,
                    "name_key 必须删除所有 Unicode 空白（含 C locale 不认的）",
                )
                self.assertEqual(name_key(PLAIN + space + "有限公司"), PLAIN)

    def test_nfkc_fullwidth_to_halfwidth(self):
        # 原断言：name_key("（测试）") == "(测试)"。D29 起括号是"要去掉"的字符，
        # 全角括号 NFKC 成半角后被删除，所以新预期是括号内文字本身。
        self.assertEqual(name_key("ＡＢＣ　１２３"), "ABC123")
        self.assertEqual(name_key("（测试）公司"), "测试")

    def test_strips_edge_punctuation_only(self):
        # 原断言：name_key("，测试公司。") == "测试公司"。
        # 为什么改：同上，「公司」后缀被剥；且"中国，公司"剥掉后缀后露出边缘逗号，
        # 二次去边缘标点后是「中国」。中间标点仍保留（这是原测试的要点）。
        self.assertEqual(name_key("，" + PLAIN + PLAIN_SUFFIX + "。"), PLAIN + PLAIN_SUFFIX)
        self.assertEqual(name_key("；" + PLAIN + PLAIN_SUFFIX + "、"), PLAIN + PLAIN_SUFFIX)
        self.assertEqual(name_key("中国，机械"), "中国,机械", "中间标点应保留")
        self.assertEqual(name_key("中国，公司"), "中国", "后缀剥掉后露出的边缘标点要再去一次")

    def test_empty_inputs(self):
        self.assertEqual(name_key(None), "")
        self.assertEqual(name_key(""), "")
        self.assertEqual(name_key(" \t\n\u3000 "), "")

    def test_does_not_casefold(self):
        # name_key 不做大小写折叠（大写转换是 tax_no_key 的职责）
        self.assertEqual(name_key("ß"), "ß")


class NameSuffixRulesTest(unittest.TestCase):
    """D29 / 表7-1：去括号、去后缀后的精确比对（四个边界样例 + 反例）。"""

    def test_suffixes_and_group_are_equivalent(self):
        # 表7-1 的核心回归：「申辉有限公司」与「申辉集团」必须判重
        self.assertEqual(name_key("申辉有限公司"), "申辉")
        self.assertEqual(name_key("申辉集团"), "申辉")
        self.assertEqual(name_key("申辉集团有限公司"), "申辉")
        self.assertEqual(name_key("申辉有限责任公司"), "申辉")
        self.assertEqual(name_key("申辉股份有限公司"), "申辉")
        self.assertEqual(
            name_key("申辉有限公司"), name_key("申辉集团"),
            "表7-1：去除后缀（有限公司、集团）后应精确相等",
        )

    def test_region_prefix_is_kept(self):
        # 「河北申辉」与「河北申辉有限公司」判重：后缀剥掉后两者都是「河北申辉」
        self.assertEqual(name_key("河北申辉"), name_key("河北申辉有限公司"))
        self.assertEqual(name_key("河北申辉有限公司"), "河北申辉")

    def test_does_not_over_merge_distinct_business_names(self):
        # 反例（防过度收窄）：「申辉」与「申辉科技」不是同一主体
        self.assertNotEqual(name_key("申辉"), name_key("申辉科技"))
        self.assertEqual(name_key("申辉科技"), "申辉科技")
        # 后缀只从末尾剥，中间出现的"科技/集团"不参与
        self.assertEqual(name_key("申辉科技集团"), "申辉科技")

    def test_brackets_are_removed_but_content_kept(self):
        # 「上海（集团）公司」不能产生怪异结果：括号字符去掉 → 上海集团公司
        # → 依次剥掉「公司」「集团」→ 「上海」
        self.assertEqual(name_key("上海（集团）公司"), "上海")
        self.assertEqual(name_key("上海（集团）有限公司"), "上海")
        self.assertEqual(name_key("上海集团有限公司"), "上海")
        # 括号内容保留，避免把不同分支压成同一个键（过度收窄）
        self.assertNotEqual(
            name_key("中建八局（北京）分公司"), name_key("中建八局（上海）分公司"))
        self.assertEqual(name_key("中建八局（北京）分公司"), "中建八局北京分")
        # 半角括号同样处理
        self.assertEqual(name_key("上海(集团)公司"), name_key("上海（集团）公司"))

    def test_pure_suffix_name_is_not_emptied(self):
        # 剥到空串会让所有纯后缀名互相判重，必须保留至少一个字符
        for raw in ("集团有限公司", "有限公司", "集团", "公司", "（集团）"):
            with self.subTest(raw=raw):
                self.assertNotEqual(name_key(raw), "")
        self.assertEqual(name_key("集团有限公司"), "集团")

    def test_rules_are_configurable(self):
        # §7.3：后缀清单与"是否去括号"是配置，不是硬编码
        self.assertEqual(
            name_key_with("申辉有限公司", suffixes=(), strip_brackets=False),
            "申辉有限公司", "关掉后缀规则即回到 pre-0005 口径（downgrade 用）")
        self.assertEqual(
            name_key_with("申辉集团有限公司", suffixes=(), strip_brackets=False),
            "申辉集团有限公司")
        self.assertEqual(
            name_key_with("上海（集团）公司", suffixes=(), strip_brackets=False),
            "上海(集团)公司")
        configured = resolve_name_rules("有限公司,集团", False)
        self.assertEqual(configured["suffixes"], ("有限公司", "集团"))
        self.assertFalse(configured["strip_brackets"])
        self.assertTrue(DEFAULT_NAME_SUFFIXES)
        self.assertIn("有限公司", DEFAULT_NAME_SUFFIXES)


class TaxNoKeyTest(unittest.TestCase):
    def test_none_and_blank(self):
        for value in (None, "", "   ", "\t\n", "\u3000", "\u00a0\u2028"):
            with self.subTest(value=repr(value)):
                self.assertIsNone(tax_no_key(value))

    def test_strip_and_upper(self):
        self.assertEqual(tax_no_key(" ab-123 "), "AB-123")
        self.assertEqual(tax_no_key("\u00a0x\u2028"), "X")
        self.assertEqual(tax_no_key("ß"), "SS", "Unicode upper：ß → SS")
        self.assertEqual(tax_no_key("straße"), "STRASSE")

    def test_no_nfkc_by_design(self):
        # 与现有 _canonical_tax_no 等价：只 strip + upper，不做 NFKC
        self.assertEqual(tax_no_key("ａｂｃ"), "ＡＢＣ")

    def test_model_wrapper_delegates(self):
        for value in (None, "", " 123abc ", "ß"):
            with self.subTest(value=repr(value)):
                self.assertEqual(_canonical_tax_no(value), tax_no_key(value))


class LegacySqlDivergenceTest(unittest.TestCase):
    """证明旧 SQL 口径与 Python 口径不同——这正是 D15 的根因。"""

    def test_std_name_keeps_unicode_only_spaces(self):
        for space in SQL_DIVERGENT_SPACES:
            with self.subTest(space=space.encode("unicode_escape")):
                raw = PLAIN + space + PLAIN_SUFFIX
                self.assertEqual(name_key(raw), PLAIN + PLAIN_SUFFIX)
                self.assertNotEqual(
                    _legacy_sql_std_name(raw), PLAIN + PLAIN_SUFFIX,
                    "旧 SQL 应保留该字符（差异必须真实存在）",
                )

    def test_tax_no_upper_differs(self):
        self.assertEqual(tax_no_key("ß"), "SS")
        self.assertEqual(_legacy_sql_tax_no("ß"), "ß")
        self.assertNotEqual(_legacy_sql_tax_no("ß"), tax_no_key("ß"))

    def test_tax_no_btrim_keeps_tab_and_newline(self):
        # btrim 默认只去 U+0020：tab / 换行会残留（D15 的第二个差异）
        raw = "\t AB \n"
        self.assertEqual(_legacy_sql_tax_no(raw), "\t AB \n")
        self.assertEqual(tax_no_key(raw), "AB")

    def test_nfkc_folds_nbsp_so_no_divergence(self):
        raw = PLAIN + "\u00a0" + PLAIN_SUFFIX
        self.assertEqual(_legacy_sql_std_name(raw), PLAIN + PLAIN_SUFFIX)
        self.assertEqual(name_key(raw), PLAIN + PLAIN_SUFFIX)


class MigrationSourceTest(unittest.TestCase):
    """源码级守卫：迁移回填必须复用 Python 函数，不得再写 SQL 归一。"""

    def test_0002_backfill_uses_domain_helpers(self):
        source = _read_revision("0002_customer_core_v13.py")
        self.assertIn(
            "from domain.masterdata import name_key, tax_no_key", source
        )
        self.assertIn("_backfill_customer_keys", source)
        self.assertNotIn("regexp_replace", source, "std_name 不得再用 SQL 归一")
        self.assertNotIn("upper(btrim", source, "tax_no 不得再用 SQL 归一")

    def test_0002_revision_order_unchanged(self):
        source = _read_revision("0002_customer_core_v13.py")
        self.assertIn('revision: str = "0002_customer_core_v13"', source)
        self.assertIn(
            'down_revision: Union[str, None] = "0001_baseline_current_schema"',
            source,
        )

    def test_0003_audit_matches_index_predicate(self):
        source = _read_revision("0003_customer_integrity.py")
        audit_sql = source.split("DUPLICATE_AUDIT_SQL", 1)[1]
        # 审计与索引谓词统一为 tax_no IS NOT NULL（空串在回填时已转 NULL）
        self.assertIn("AND tax_no IS NOT NULL", audit_sql)
        self.assertIn("is_deleted = false AND tax_no IS NOT NULL", source)
        self.assertNotIn("btrim", audit_sql, "审计 SQL 不得再出现 btrim 口径")

    def test_0003_revision_order_unchanged(self):
        source = _read_revision("0003_customer_integrity.py")
        self.assertIn('revision: str = "0003_customer_integrity"', source)
        self.assertIn(
            'down_revision: Union[str, None] = "0002_customer_core_v13"',
            source,
        )

    def test_0005_recomputes_std_name_in_python_and_audits_before_index(self):
        """D29：0005 必须用 Python 口径重算、先审计重复、再建索引。"""
        source = _read_revision("0005_customer_name_key.py")
        self.assertIn(
            'revision: str = "0005_customer_name_key"', source)
        self.assertIn(
            'down_revision: Union[str, None] = "0004_customer_pool_semantics"',
            source,
        )
        self.assertIn("from domain.masterdata import", source)
        self.assertIn("name_key_with", source, "0005 必须复用 Python 归一函数")
        self.assertIn("DUPLICATE_AUDIT_SQL", source)
        self.assertIn("is_deleted = false", source)
        # 顺序：重算 → 审计 → 建索引（审计在建索引之前，fail-closed）
        self.assertLess(
            source.index("_recompute_std_names(bind"),
            source.index("bind.execute(sa.text(DUPLICATE_AUDIT_SQL))"),
        )
        self.assertLess(
            source.index("bind.execute(sa.text(DUPLICATE_AUDIT_SQL))"),
            source.rindex("_recreate_std_name_index()"),
        )
        # 不得在 SQL 里复刻归一（D15 的教训）
        for forbidden in ("regexp_replace", "upper(btrim", "replace(std_name"):
            self.assertNotIn(forbidden, source)


if __name__ == "__main__":
    unittest.main()
