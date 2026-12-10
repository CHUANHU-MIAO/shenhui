"""测试环境隔离帮手（D25）：把每个测试文件钉死在自己的 runtime_* 库上。

背景（已复现的缺陷 D25）
------------------------
过去 17 个测试文件用 ``os.environ.setdefault("SHENHUI_DATA_DIR", ...)`` 指定
测试库，而 ``config.database_uri()`` 的口径是「显式 ``SHENHUI_DATABASE_URL``
优先，否则按 ``SHENHUI_DATA_DIR`` 目录名派生库名」。于是只要外层 shell 里已经
有这两个变量（例如刚跑完 alembic 探针）：

* ``setdefault`` 不会覆盖已在环境里的 ``SHENHUI_DATA_DIR``；
* ``SHENHUI_DATABASE_URL`` 更是直接接管连接串。

测试因此静默连到另一个库；夹具播种又是幂等的，第二次运行常常「通过」，
得到假绿。

本模块的约定
------------
1. ``SHENHUI_DATA_DIR`` 一律**硬赋值**，禁止 ``setdefault``；
2. 会改变连库 / 模块开关 / 部署环境判定的外部变量一律 ``pop`` 掉；
3. 必须在 ``import app`` / ``import config`` **之前**调用——``config.DATA_DIR``
   在模块导入时求值，晚一步设置就没用了。

用法（放在任何 ``import app`` / ``import config`` 之前）::

    import sys
    from pathlib import Path

    ROOT = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(ROOT / "shenhui_app"))
    sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env

    from _env import setup_env  # noqa: E402
    setup_env("runtime_ui_test")
"""
import os
from pathlib import Path

# 仓库根目录（tests/ 的上一级）
ROOT = Path(__file__).resolve().parent.parent

# 测试目录名前缀：只有以它开头的目录，config._test_database_name() 才会把目录名
# 当作库名；否则会回落到正式库名 shenhui。
DATA_DIR_PREFIX = "runtime_"

# 从外层 shell 继承、并能改变测试行为的环境变量：
#   SHENHUI_DATABASE_URL   —— 直接接管连接串，D25 的元凶
#   DATABASE_URL           —— config.database_uri() 里的旧别名，同样的接管效果
#   SHENHUI_CRM_SALES_DEPTS—— 销售部门白名单，改变可见数据范围
#   SHENHUI_CRM_ENABLED    —— 历史变量（开关已移除，保留了清理动作以防外部 shell 遗留）
#   SHENHUI_OFF_MODULES    —— 交付模块开关，会让路由 404
#   SHENHUI_ENV            —— 部署环境判定（prod/dev）
POLLUTING_VARS = (
    "SHENHUI_DATABASE_URL",
    "DATABASE_URL",
    "SHENHUI_CRM_ENABLED",
    "SHENHUI_CRM_SALES_DEPTS",
    "SHENHUI_OFF_MODULES",
    "SHENHUI_ENV",
)

# 显式连接串（keep_database_url=True 时保留的那两个）
DATABASE_URL_VARS = ("SHENHUI_DATABASE_URL", "DATABASE_URL")


def setup_env(data_dir_name, *, keep_database_url=False):
    """把测试环境钉死到指定 runtime_* 库，屏蔽外层 shell 的 SHENHUI_* 污染。

    data_dir_name
        ``runtime_*`` 目录名；``config._test_database_name()`` 用它派生 PG 库名。
        传入不以 ``runtime_`` 开头的名字会直接抛错——那样会派生到正式库
        ``shenhui``，测试就写脏主库了。
    keep_database_url
        默认 ``False``：连 ``SHENHUI_DATABASE_URL`` / ``DATABASE_URL`` 一起清掉。
        只有确实要自己对连接串负责的测试（``tests/test_db_backend.py`` 就是，
        它在用例内部硬赋值 ``SHENHUI_DATABASE_URL`` 验证 PG 后端）才用得到；
        即使传 ``True``，其余污染变量仍然会被清掉。
    """
    name = str(data_dir_name)
    if not name.startswith(DATA_DIR_PREFIX):
        raise ValueError(
            f"setup_env() 只接受 {DATA_DIR_PREFIX}* 目录名，收到 {name!r}。"
            f"非 {DATA_DIR_PREFIX} 前缀会派生出正式库 shenhui，禁止用于测试。")

    # 硬赋值：必须覆盖外层 shell 已有的值，不能 setdefault。
    os.environ["SHENHUI_DATA_DIR"] = str(ROOT / name)

    for var in POLLUTING_VARS:
        if keep_database_url and var in DATABASE_URL_VARS:
            continue
        os.environ.pop(var, None)
