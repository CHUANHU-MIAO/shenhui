"""D25 防回归：测试环境隔离（``tests/_env.py::setup_env``）。

两类断言：

1. **动态**：在故意污染的环境里（模拟"刚跑完 alembic 探针"的 shell），
   ``setup_env("runtime_env_isolation")`` 必须把 ``SHENHUI_DATA_DIR`` 硬覆盖到
   期望目录，并把 ``SHENHUI_DATABASE_URL`` 等能接管连库行为的变量清出环境。
2. **静态**：``tests/*.py`` 里不允许再出现 ``environ.setdefault("SHENHUI_DATA_DIR", ...)``
   这种写法——它不会覆盖外层 shell 已有的值，是本缺陷的根因。

本文件只断言环境变量与源码文本，**不建 app、不连数据库**：
断言本身不依赖任何库的状态，所以它不会因为库的问题而假绿。
"""
import ast
import os
import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS_DIR))  # 保证能 import _env

from _env import POLLUTING_VARS, ROOT, setup_env  # noqa: E402

# 期望被钉死的目录：_env.ROOT / 传入的目录名
DATA_DIR_NAME = "runtime_env_isolation"
EXPECTED_DATA_DIR = ROOT / DATA_DIR_NAME

# 故意污染用的假值：目录名刻意也用 runtime_ 前缀，证明 setup_env 是"硬覆盖"
# 而不是"只在没配过的时候兜底"。
WRONG_DATA_DIR = str(ROOT / "runtime_d25_deliberately_wrong")
WRONG_DATABASE_URL = "postgresql://postgres@127.0.0.1:5432/runtime_d25_deliberately_wrong"
WRONG_DATABASE_URL_ALIAS = "postgresql://postgres@127.0.0.1:5432/runtime_d25_alias_wrong"

# 源码扫描：setdefault("SHENHUI_DATA_DIR", ...) 的实际调用（注释/文档字符串不算）。
# 用 AST 而不是正则，避免本文件自己的说明文字、失败信息里的字符串被误判。
FORBIDDEN_SETDEFAULT_VAR = "SHENHUI_DATA_DIR"


def _find_forbidden_setdefault(path):
    """返回 ``path`` 里 setdefault("SHENHUI_DATA_DIR") 调用的行号与源码行。"""
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    lines = source.splitlines()
    hits = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr != "setdefault":
            continue
        if not node.args:
            continue
        first = node.args[0]
        if isinstance(first, ast.Constant) and first.value == FORBIDDEN_SETDEFAULT_VAR:
            hits.append((node.lineno, lines[node.lineno - 1].strip() if node.lineno <= len(lines) else ""))
    return hits


class SetupEnvIsolationTest(unittest.TestCase):
    """setup_env 必须硬赋值 DATA_DIR，并清掉会接管连库行为的环境变量。"""

    def setUp(self):
        self._saved = dict(os.environ)
        # 模拟被污染的 shell：D25 复现记录里就是这么导出的
        os.environ["SHENHUI_DATA_DIR"] = WRONG_DATA_DIR
        os.environ["SHENHUI_DATABASE_URL"] = WRONG_DATABASE_URL
        os.environ["DATABASE_URL"] = WRONG_DATABASE_URL_ALIAS
        os.environ["SHENHUI_CRM_ENABLED"] = "1"
        os.environ["SHENHUI_CRM_SALES_DEPTS"] = "11,22"
        os.environ["SHENHUI_OFF_MODULES"] = "supplier,employee"
        os.environ["SHENHUI_ENV"] = "prod"

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._saved)

    def test_polluted_env_is_pinned_to_own_dir(self):
        # 前提：污染确实生效了，否则下面的断言是假绿
        self.assertEqual(os.environ["SHENHUI_DATA_DIR"], WRONG_DATA_DIR)
        self.assertEqual(os.environ["SHENHUI_DATABASE_URL"], WRONG_DATABASE_URL)

        setup_env(DATA_DIR_NAME)

        self.assertEqual(os.environ["SHENHUI_DATA_DIR"], str(EXPECTED_DATA_DIR),
                         "setup_env 必须硬赋值 SHENHUI_DATA_DIR，不能沿用外部 shell 的值")
        self.assertNotEqual(os.environ["SHENHUI_DATA_DIR"], WRONG_DATA_DIR)
        self.assertNotIn("SHENHUI_DATABASE_URL", os.environ,
                         "SHENHUI_DATABASE_URL 优先于 DATA_DIR，必须被清出环境")

    def test_all_polluting_vars_cleared(self):
        setup_env(DATA_DIR_NAME)
        for var in POLLUTING_VARS:
            self.assertNotIn(var, os.environ, f"{var} 会改变测试行为，必须被 setup_env 清掉")

    def test_keep_database_url_keeps_only_the_explicit_url(self):
        # 例外开关：test_db_backend.py 要自己控制连接串时才用
        setup_env(DATA_DIR_NAME, keep_database_url=True)
        self.assertEqual(os.environ["SHENHUI_DATABASE_URL"], WRONG_DATABASE_URL)
        self.assertEqual(os.environ["SHENHUI_DATA_DIR"], str(EXPECTED_DATA_DIR))
        for var in POLLUTING_VARS:
            if var in ("SHENHUI_DATABASE_URL", "DATABASE_URL"):
                continue
            self.assertNotIn(var, os.environ, f"{var} 仍然必须被清掉")

    def test_non_runtime_dir_is_rejected(self):
        # 传非 runtime_ 前缀会派生出正式库 shenhui，必须直接拒绝
        with self.assertRaises(ValueError):
            setup_env("shenhui")
        self.assertEqual(os.environ["SHENHUI_DATA_DIR"], WRONG_DATA_DIR,
                         "被拒绝时不应产生任何副作用")


class NoSetdefaultDataDirTest(unittest.TestCase):
    """静态防线：任何 tests/*.py 都不许再用 setdefault 指定测试库。"""

    def test_no_file_uses_setdefault_for_data_dir(self):
        files = sorted(TESTS_DIR.glob("*.py"))
        self.assertGreaterEqual(len(files), 30,
                                f"只扫描到 {len(files)} 个文件，glob 可能没覆盖 tests/")

        offenders = []
        for path in files:
            for lineno, line in _find_forbidden_setdefault(path):
                offenders.append(f"  {path.name}:{lineno}: {line}")

        self.assertEqual(
            offenders, [],
            msg=(
                "\nD25 防回归失败：以下测试文件仍在用 "
                'environ.setdefault("SHENHUI_DATA_DIR", ...) 指定测试库。\n'
                "setdefault 不会覆盖外层 shell 已经导出的 SHENHUI_DATA_DIR，"
                "而 SHENHUI_DATABASE_URL 更会直接接管连接串——测试会静默跑在别的库上，\n"
                "夹具播种又是幂等的，第二次运行常常『通过』，得到假绿。\n"
                '改法：文件顶部、任何 import app/config 之前，调用'
                ' tests/_env.py 的 setup_env("runtime_xxx")。\n'
                "命中位置：\n" + "\n".join(offenders)
            ))


if __name__ == "__main__":
    unittest.main()
