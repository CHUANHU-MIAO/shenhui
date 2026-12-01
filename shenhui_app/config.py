"""配置：全部路径来自方案约定的 D:\\shenhui，可用环境变量覆盖以便迁移/测试。"""
import os
from datetime import timedelta
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("SHENHUI_DATA_DIR", r"D:\shenhui"))
INSTANCE_DIR = DATA_DIR / "instance"
UPLOAD_DIR = DATA_DIR / "uploads"
RECYCLE_DIR = DATA_DIR / "recycle"
BACKUP_DIR = DATA_DIR / "backup"
DB_PATH = INSTANCE_DIR / "system.db"

SUPER_ADMIN = "超级管理员"
# 权限矩阵只列已落地的模块。后期新增模块（如贡献文件）时在此追加 key、
# 在 app.py 的 grants 中给默认权限、在对应蓝图加 module_permission 装饰器即可。
MODULE_KEYS = ["contract", "expiry", "customer", "supplier", "dept", "employee", "seal"]
MODULE_LABELS = {
    "contract": "合同管理",
    "expiry": "时效档案",
    "customer": "客户维护",
    "supplier": "供应商维护",
    "dept": "部门与账号",
    "employee": "员工档案",
    "seal": "印章登记",
}
DEPT_ADMIN = "部门管理员"
# 只保留实际被校验的动作。
ACTION_KEYS = ["view", "edit"]
ACTION_LABELS = {"view": "查看", "edit": "编辑"}

# 企业可维护字典的分类 key 与默认项（init-db 只补缺失，不覆盖企业改过的值）
DICT_CATEGORIES = {
    "contract_type": "合同类型",
    "customer_type": "客户类型",
    "customer_level": "客户等级",
    "archive_category": "档案类别",
    "region": "地区",
}
DICT_DEFAULTS = {
    "contract_type": ["销售合同", "采购合同"],
    "customer_type": ["企业", "政府/事业单位", "个人", "其他"],
    "customer_level": ["A", "B", "C"],
    "archive_category": ["荣誉资质", "专利证书", "企业资质"],
    # 地区候选来自内置全国行政区划（data/regions.json，3393 条，/regions/search 检索），
    # 这里不再塞默认城市，避免与内置数据重复。管理员仍可在「后台 → 基础字典 → 地区」
    # 添加企业常用地区，搜索时会合并且排在前面；表单允许手输，历史自由文本不受影响。
    "region": [],
}
# 兼容旧代码引用
CATEGORY_DEFAULT = DICT_DEFAULTS["archive_category"]
CONTRACT_TYPES = DICT_DEFAULTS["contract_type"]
CUSTOMER_TYPES = DICT_DEFAULTS["customer_type"]

# 早期版本把 26 个常用城市写进字典表充当地区候选。现在候选来自内置全国区划
# （data/regions.json + /regions/search），init-db 会清掉与内置重复的这几条，
# 企业自己加的地区（以及"雄安新区"这类内置没有的）保持不动。
LEGACY_REGION_DEFAULTS = [
    "邯郸", "石家庄", "保定", "唐山", "廊坊", "沧州", "邢台", "衡水",
    "张家口", "承德", "秦皇岛", "雄安新区",
    "北京", "天津", "上海", "重庆",
    "太原", "济南", "郑州", "西安", "武汉", "南京", "杭州", "广州", "深圳", "成都",
]

ALLOWED_EXTENSIONS = {
    "pdf", "jpg", "jpeg", "png", "gif", "bmp", "tif", "tiff", "webp",
    "doc", "docx", "ppt", "pptx", "xls", "xlsx", "csv", "txt", "zip", "rar",
}


# ---------------------------------------------------------------- 交付模块开关
# 客户只买部分模块时，用环境变量关掉其余模块：导航隐藏、路由 404、权限判定直接无权，
# 表结构与源码保持完整（数据还在，日后加购只需改一个环境变量）。
#   SHENHUI_OFF_MODULES=supplier,employee,seal
#   SHENHUI_OFF_MODULES=employee,seal,file_library,assistant,lab
# 可用的 key：
#   contract expiry customer supplier dept employee seal   ← 权限矩阵里的模块
#   file_library（统一文件库） assistant（AI 助手） lab（扩展功能整组）← 无权限行，只做入口裁剪
# 也可写进 systemd 的 Environment= 或 start.sh，不建议让客户在界面里自行开关。
MODULE_OFF_ENV = "SHENHUI_OFF_MODULES"


def disabled_modules():
    raw = os.environ.get(MODULE_OFF_ENV) or ""
    return {
        item.strip()
        for item in raw.replace(";", ",").replace(" ", ",").split(",")
        if item.strip()
    }


def module_enabled(key):
    """模块是否在交付范围内（超管也不豁免）。"""
    return key not in disabled_modules()


def ensure_dirs():
    for d in (DATA_DIR, INSTANCE_DIR, UPLOAD_DIR, RECYCLE_DIR, BACKUP_DIR):
        d.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------- 数据库连接
# 正式环境（PostgreSQL）：
#   SHENHUI_DATABASE_URL=postgresql://shenhui:密码@127.0.0.1:5432/shenhui
# 本地开发 / 单元测试（不带环境变量时）：SQLite 文件库，零依赖即可跑起来。
# 生产模式下若没配 PG，启动直接报错，避免"以为在用 PG、其实在写本地文件"。
POSTGRES_PREFIXES = ("postgres://", "postgresql://", "postgresql+psycopg://",
                     "postgresql+psycopg2://")


def normalize_database_url(url):
    """把常见的 PG 连接串统一成 SQLAlchemy + psycopg3 的写法。"""
    url = (url or "").strip()
    if not url:
        return ""
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://"):]
    if url.startswith("postgresql+psycopg2://"):
        return "postgresql+psycopg://" + url[len("postgresql+psycopg2://"):]
    return url


def sqlite_uri():
    return "sqlite:///" + str(DB_PATH).replace("\\", "/")


def database_uri():
    """当前使用的数据库连接串（PG 优先，缺省回落 SQLite）。"""
    raw = os.environ.get("SHENHUI_DATABASE_URL") or os.environ.get("DATABASE_URL") or ""
    normalized = normalize_database_url(raw)
    return normalized or sqlite_uri()


def is_postgres(uri=None):
    return (uri or database_uri()).startswith("postgresql")


def app_env():
    """运行环境标记：prod 时强制要求 PostgreSQL。"""
    return (os.environ.get("SHENHUI_ENV") or "dev").strip().lower()


class Config:
    SECRET_KEY = os.environ.get("SHENHUI_SECRET_KEY", "shenhui-internal-platform-2026")
    SQLALCHEMY_DATABASE_URI = database_uri()
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    PERMANENT_SESSION_LIFETIME = timedelta(hours=8)
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    WTF_CSRF_ENABLED = True
    WTF_CSRF_TIME_LIMIT = None
    # 单次请求总体积上限（登记表单支持多文件上传，按单文件 20MB × 约 6 个预留）
    MAX_CONTENT_LENGTH = 120 * 1024 * 1024
    TEMPLATES_AUTO_RELOAD = True


if is_postgres(Config.SQLALCHEMY_DATABASE_URI):
    # PostgreSQL 连接池：预检断线、限制连接数，避免 waitress 8 线程打满数据库
    Config.SQLALCHEMY_ENGINE_OPTIONS = {
        "pool_pre_ping": True,
        "pool_size": 10,
        "max_overflow": 20,
        "pool_recycle": 1800,
    }


