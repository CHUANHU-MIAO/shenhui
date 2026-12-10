"""移动端 / 窄屏响应式适配（≤768px）的资产契约。

只验证"适配层"本身，不依赖数据库与业务路由，因此可以脱离 PostgreSQL 独立运行：
1. base.html 用 asset_url('css/responsive.css') 引入，且排在 theme.css 之后；
2. responsive.css 存在，含 768px 断点与四类页面（骨架 / 客户列表 / 客户 360 /
   今日工作台 / 设置页）的关键选择器；
3. 覆盖页面级 CSS 的选择器提高了特异性（页面级样式在 body 内后加载，
   同特异性会被压回去）；
4. 没有 !important 滥用、花括号配平、Jinja 语法仍可解析；
5. 业务模板零改动：响应式相关 class 不在业务模板里新增。

运行：
    python -m unittest tests.test_mobile_responsive -v
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE = ROOT / "shenhui_app" / "templates" / "base.html"
CSS = ROOT / "shenhui_app" / "static" / "css" / "responsive.css"

# 业务模板（响应式适配不得改动其 DOM）
BUSINESS_TEMPLATES = (
    "customer_list.html",
    "customer_detail.html",
    "workbench.html",
)


class MobileResponsiveAssetsTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.base = BASE.read_text(encoding="utf-8")
        cls.css = CSS.read_text(encoding="utf-8")

    # ------------------------------------------------------------ 资源接入

    def test_01_base_links_responsive_css_via_asset_url(self):
        """base.html 用 asset_url 引入 responsive.css，且只引入一次。"""
        self.assertIn("asset_url('css/responsive.css')", self.base)
        self.assertEqual(
            self.base.count("css/responsive.css"), 1,
            "responsive.css 只应在 base.html 出现一次")
        self.assertRegex(
            self.base,
            r'<link rel="stylesheet" href="\{\{\s*asset_url\(\'css/responsive\.css\'\)\s*\}\}">')

    def test_02_responsive_css_loaded_after_theme(self):
        """responsive.css 必须在 theme.css 之后加载，才能覆盖主题默认值。"""
        theme_at = self.base.index("css/theme.css")
        resp_at = self.base.index("css/responsive.css")
        self.assertLess(theme_at, resp_at)

    def test_03_link_inside_head(self):
        """新增的 link 在 <head> 内，不能落到 body 里。"""
        head = self.base.split("<head>", 1)[1].split("</head>", 1)[0]
        self.assertIn("css/responsive.css", head)

    def test_04_css_file_exists(self):
        self.assertTrue(CSS.exists(), "static/css/responsive.css 未创建")
        self.assertGreater(len(self.css.strip()), 500, "responsive.css 内容过少")

    # ------------------------------------------------------------ 断点与选择器

    def test_05_has_768_breakpoint(self):
        """核心断点固定为 max-width: 768px（允许空格差异）。"""
        self.assertRegex(self.css, r"@media\s*\(max-width:\s*768px\)")

    def test_06_shell_selectors(self):
        """骨架：侧栏抽屉 + 顶栏 + 主内容单列。"""
        for token in (
            ".sidebar",
            "translateX(-100%)",
            ".navtoggle:checked ~ .sidebar",
            ".navmask",
            ".burger",
            ".topbar",
            ".main",
            ".content",
        ):
            self.assertIn(token, self.css, token)

    def test_07_customer_list_selectors(self):
        """客户列表：筛选换行、表格横滑、批量条吸底、操作列不换行。"""
        for token in (
            ".cl-filter-bar",
            ".cl-stage-strip",
            ".cl-saved-head",
            ".cl-bulk-bar",
            "position: fixed",
            "bottom: calc(8px + env(safe-area-inset-bottom, 0px))",
            ".cl-table",
            "min-width: 1040px",
            "white-space: nowrap",
        ):
            self.assertIn(token, self.css, token)

    def test_08_customer_360_selectors(self):
        """客户 360：动作栏纵向排列、主栅格单列、时间线折行。"""
        for token in (
            ".c360-page .c360-actionbar",
            ".c360-page .c360-meta-strip",
            ".c360-page .c360-actions",
            ".c360-page .c360-grid",
            "grid-template-columns: minmax(0, 1fr)",
            ".c360-page .c360-timeline",
            "overflow-wrap: anywhere",
        ):
            self.assertIn(token, self.css, token)

    def test_09_workbench_selectors(self):
        """今日工作台：数字卡一列、四页签横滑。"""
        for token in (
            ".wb-stats",
            ".wb-tabs",
            "flex-wrap: nowrap",
            "overflow-x: auto",
            "body .wb-tabs",
            ".wb-inline",
        ):
            self.assertIn(token, self.css, token)

    def test_10_settings_selectors(self):
        """设置页：表单栅格单列、吸底保存条不遮挡内容。"""
        for token in (
            ".form-grid.cols-4",
            ".settings-savebar",
            ".card-tools",
        ):
            self.assertIn(token, self.css, token)

    def test_11_touch_targets(self):
        """触控目标：按钮最小高度 32px，表单控件不缩小。"""
        self.assertIn("min-height: 32px", self.css)
        self.assertIn("min-height: 36px", self.css)
        self.assertIn(".btn.sm", self.css)

    # ------------------------------------------------------------ 具体性

    def test_12_page_level_css_overridden_with_higher_specificity(self):
        """页面级 CSS 在 body 内后加载，覆盖时必须提高特异性。"""
        for selector in (
            ".c360-page .c360-grid",
            ".c360-page .c360-actionbar",
            ".content .cl-bulk-bar",
            ".content .cl-table",
            "body .wb-tabs",
            ".settings-savebar",
        ):
            self.assertIn(selector, self.css, selector)

    # ------------------------------------------------------------ 规范

    def test_13_no_important_abuse(self):
        """去掉注释后不应出现 !important（注释里只做说明）。"""
        code = re.sub(r"/\*.*?\*/", "", self.css, flags=re.S)
        self.assertNotIn("!important", code, "适配层不应使用 !important")

    def test_14_braces_balanced(self):
        self.assertEqual(self.css.count("{"), self.css.count("}"),
                         "responsive.css 花括号不配对")

    def test_15_jinja_template_still_parses(self):
        """改过 base.html 后，Jinja 语法必须仍可解析。"""
        import jinja2
        jinja2.Environment().parse(self.base)

    # ------------------------------------------------------------ 范围约束

    def test_16_business_templates_have_no_new_responsive_hooks(self):
        """只允许改 base.html：业务模板里不应出现响应式专用 class。"""
        templates_dir = ROOT / "shenhui_app" / "templates"
        for name in BUSINESS_TEMPLATES:
            source = (templates_dir / name).read_text(encoding="utf-8")
            self.assertNotIn("responsive.css", source, name)
            self.assertNotIn("mobile-only", source, name)
            self.assertNotIn("m-only", source, name)

    def test_17_css_scope_is_mobile_only(self):
        """顶层只允许 @media 块，桌面端不因本文件改变布局。"""
        code = re.sub(r"/\*.*?\*/", "", self.css, flags=re.S).strip()
        media_count = 0
        while code:
            match = re.match(r"\s*@media[^{]+\{", code)
            self.assertIsNotNone(
                match, f"存在媒体查询外的规则：{code[:120]}")
            depth = 0
            end = None
            for index in range(match.end() - 1, len(code)):
                char = code[index]
                if char == "{":
                    depth += 1
                elif char == "}":
                    depth -= 1
                    if depth == 0:
                        end = index
                        break
            self.assertIsNotNone(end, "媒体查询块未闭合")
            code = code[end + 1:].strip()
            media_count += 1
        self.assertGreaterEqual(media_count, 1, "至少应有一个 @media 断点")



if __name__ == "__main__":
    unittest.main()
