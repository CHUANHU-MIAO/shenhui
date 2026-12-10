"""未保存修改守卫的前端契约测试。

这是纯前端能力，不新增接口或数据库结构；测试直接核对模板加载顺序与脚本中的
触发、排除和 async-ui 协作逻辑，避免为了静态 JS 启动一套测试数据库。
"""
import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
BASE_TEMPLATE = ROOT / "shenhui_app" / "templates" / "base.html"
GUARD_SCRIPT = ROOT / "shenhui_app" / "static" / "js" / "unsaved-guard.js"


class UnsavedGuardTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.base = BASE_TEMPLATE.read_text(encoding="utf-8")
        cls.script = GUARD_SCRIPT.read_text(encoding="utf-8")

    def test_01_base_loads_guard_before_async_ui(self):
        guard = "{{ asset_url('js/unsaved-guard.js') }}"
        async_ui = "{{ asset_url('js/async-ui.js') }}"
        self.assertIn(guard, self.base)
        self.assertIn(async_ui, self.base)
        self.assertLess(
            self.base.index(guard),
            self.base.index(async_ui),
            "守卫必须先于 async-ui 执行，才能注册 capture 监听",
        )
        self.assertIn('src="{{ asset_url(\'js/unsaved-guard.js\') }}" defer', self.base)

    def test_02_script_tracks_dirty_and_confirms_once(self):
        self.assertIn("dirtyForms", self.script)
        self.assertIn("document.addEventListener('input', markDirty, true)", self.script)
        self.assertIn("document.addEventListener('change', markDirty, true)", self.script)
        self.assertIn("window.confirm('有未保存的修改，确定离开？')", self.script)
        self.assertIn("document.addEventListener('click'", self.script)
        self.assertIn("}, true);", self.script)
        self.assertIn("stopImmediatePropagation", self.script)

    def test_03_script_is_compatible_with_async_ui(self):
        self.assertIn("window.shNavigate", self.script)
        self.assertIn("__shUnsavedGuard", self.script)
        self.assertIn("document.addEventListener('sh:page'", self.script)
        self.assertIn("confirmLeave(document)", self.script)
        self.assertIn("iframe", self.script)

    def test_04_only_post_forms_are_guarded(self):
        self.assertRegex(
            self.script,
            re.compile(r"formMethod\(form\)\s*===\s*'post'"),
            "无 method 的 GET 筛选表单必须被排除",
        )
        self.assertIn("String(form.method", self.script)

    def test_05_opt_out_and_dialog_controls_are_covered(self):
        self.assertIn("data-no-unsaved-guard", self.script)
        self.assertIn("closest('[data-no-unsaved-guard]')", self.script)
        self.assertIn("[data-dialog-close], .sh-x", self.script)
        self.assertIn("addEventListener('cancel'", self.script)
        self.assertIn("addEventListener('beforeunload'", self.script)


if __name__ == "__main__":
    unittest.main()
