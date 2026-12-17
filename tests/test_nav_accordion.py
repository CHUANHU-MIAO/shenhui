"""左侧导航手风琴交互回归（2026-12-17）。

背景：全站异步换页后只同步了第一个一级导航组的展开状态，导致展开业务管理后
切到资料管理子项时只有业务管理被自动折叠，其他组保留手动展开状态，交互不一致。
统一口径：任意时刻最多展开当前一级导航组；异步换页前后端同一口径。
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE = ROOT / "shenhui_app" / "templates" / "base.html"
ASYNC_UI = ROOT / "shenhui_app" / "static" / "js" / "async-ui.js"
CONTEXT = ROOT / "shenhui_app" / "web" / "context.py"


class NavAccordionContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = BASE.read_text(encoding="utf-8")
        cls.async_ui = ASYNC_UI.read_text(encoding="utf-8")
        cls.context = CONTEXT.read_text(encoding="utf-8")

    def test_click_expands_only_one_group(self):
        source = self.base
        self.assertIn("querySelectorAll('.sidebar nav [data-nav-toggle]')", source)
        self.assertIn("otherSub.setAttribute('hidden', '')", source)
        self.assertIn("other.setAttribute('aria-expanded', 'false')", source)

    def test_spa_nav_sync_updates_every_group(self):
        source = self.async_ui
        self.assertIn("freshNav.querySelectorAll('[data-nav-toggle]')", source)
        self.assertIn("nav.querySelectorAll('[data-nav-toggle]')", source)
        self.assertIn("toggle.classList.toggle('active'", source)
        self.assertNotIn("var toggle = nav.querySelector('[data-nav-toggle]');", source)
        self.assertNotIn("var sub = nav.querySelector('.subnav');", source)

    def test_async_ui_asset_version_bumped(self):
        match = re.search(r'"js/async-ui\.js":\s*"([^"]+)"', self.context)
        self.assertIsNotNone(match)
        self.assertNotEqual(match.group(1), "20261210a",
                            "改了 async-ui.js 必须刷新静态资源版本，避免强缓存旧脚本")


if __name__ == "__main__":
    unittest.main()
