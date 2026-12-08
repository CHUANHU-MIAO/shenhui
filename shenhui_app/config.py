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

# 角色只有四个：身份决定「能看谁的数据」，模块权限仍由部门矩阵决定。
SUPER_ADMIN = "超级管理员"
GENERAL_MANAGER = "总经理"
DEPT_MANAGER = "部门经理"
STAFF = "员工"

# 角色定义与适用说明（init-db 按此建档；旧库的五个角色会被归并到这里）
ROLE_SPECS = [
    (SUPER_ADMIN, "全部模块全部权限，不受权限矩阵限制"),
    (GENERAL_MANAGER, "全部销售部门客户，可锁定公共池客户、跨部门移交"),
    (DEPT_MANAGER, "本部门客户与账号，可审批认领、部门内移交"),
    (STAFF, "本人名下客户，按所在部门权限矩阵使用模块"),
]
# 旧角色 → 新角色：部门管理员并入部门经理，合同经办/普通成员/只读访客统一为员工
LEGACY_ROLES = {
    "部门管理员": DEPT_MANAGER,
    "普通成员": STAFF,
    "合同经办": STAFF,
    "只读访客": STAFF,
}

# 权限矩阵只列已落地的模块。后期新增模块（如贡献文件）时在此追加 key、
# 在 app.py 的 grants 中给默认权限、在对应蓝图加 module_permission 装饰器即可。
MODULE_KEYS = ["contract", "expiry", "customer", "supplier", "dept", "employee"]
MODULE_LABELS = {
    "contract": "合同管理",
    "expiry": "时效档案",
    "customer": "客户维护",
    "supplier": "供应商维护",
    "dept": "部门与账号",
    "employee": "员工档案",
}
# 只保留实际被校验的动作。
ACTION_KEYS = ["view", "edit"]
ACTION_LABELS = {"view": "查看", "edit": "编辑"}

# ---------------------------------------------------------------------------
# 部门类型 + 权限模板
#
# 部门类型只是「默认给哪套权限」的分类标签，不参与任何运行时判定（判定仍看
# Permission 表）。作用是把「十几个部门 × 12 个勾」的重复劳动压成一次选择：
# 新部门建档时选类型 → 自动套模板；改过权限的老部门点「按类型套用」即可复位。
#
# 模板值统一写成 (view, edit)：「编辑从属于查看」，view 为 False 时 edit 必须为 False。
DEPT_TYPE_LABELS = {
    "general": "综合管理",
    "sales": "销售",
    "finance": "财务",
    "tech": "技术",
    "other": "其他",
}
DEPT_TYPE_HINTS = {
    "general": "全模块可查可改，含部门与账号管理",
    "sales": "客户与合同可改，本级账号可管，其余只读",
    "finance": "合同、收款与时效可改，本级账号可管，客户只读",
    "tech": "时效文件可改，本级账号可管，合同客户只读",
    "other": "默认只读，按需单独放开",
}
# 模块 → (查看, 编辑)。未列出的模块视为（不可查看、不可编辑）。
DEPT_TYPE_TEMPLATES = {
    "general": {m: (True, True) for m in MODULE_KEYS},
    # 注意 dept 模块必须给 view+edit：部门经理只有拿到「部门与账号」权限
    # 才能管本部门账号；普通员工仍被角色判定挡住（account_admin_required），
    # 导航项也按角色隐藏，不会因此看到管理入口。
    "sales": {
        "contract": (True, True),
        "customer": (True, True),
        "expiry": (True, False),
        "supplier": (True, False),
        "employee": (True, False),
        "dept": (True, True),
    },
    "finance": {
        "contract": (True, True),
        "expiry": (True, True),
        "supplier": (True, True),
        "customer": (True, False),
        "employee": (True, False),
        "dept": (True, True),
    },
    "tech": {
        "expiry": (True, True),
        "contract": (True, False),
        "supplier": (True, False),
        "customer": (True, False),
        "dept": (True, True),
    },
    "other": {m: (True, False) for m in MODULE_KEYS},
}
DEFAULT_DEPT_TYPE = "other"
# 老库升级时按部门名猜一次类型，猜不中落 other（只影响默认模板，不锁死）
DEPT_TYPE_KEYWORDS = [
    ("sales", ("销售", "市场", "业务", "商务", "客户")),
    ("finance", ("财务", "会计", "资金", "结算")),
    ("tech", ("技术", "研发", "工程", "质检", "生产")),
    ("general", ("综合", "行政", "人事", "办公", "总经办", "管理")),
]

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
#   SHENHUI_OFF_MODULES=supplier,employee
#   SHENHUI_OFF_MODULES=file_library
# 可用的 key：
#   contract expiry customer supplier dept employee   ← 权限矩阵里的模块
#   file_library（统一文件库） assistant（AI 助手）← 无权限行，只做入口裁剪
#   sample（样品快递台账）← 无权限行，权限挂在 customer 上（V1.3 §11 只读接入，
#                           不单独设 view/edit 动作集），这里只登记入口裁剪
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


# ---------------------------------------------------------------- CRM 配置
# 销售部门白名单：客户维护模块一期只对销售部门开放。
# 优先读环境变量 SHENHUI_CRM_SALES_DEPTS（逗号分隔的部门 ID），
# 未配置时读系统设置 crm_sales_depts。两者都为空 = 不限制（兼容过渡期）。
CRM_SALES_DEPTS_ENV = "SHENHUI_CRM_SALES_DEPTS"
# CRM 分级可见开关：默认关闭，保持存量系统"本部门∪本人"的旧口径；
# 客户上线私有/公共客户池时显式打开（环境变量 SHENHUI_CRM_ENABLED=1 或系统设置 crm_enabled=1）。
CRM_ENABLED_ENV = "SHENHUI_CRM_ENABLED"


def crm_enabled():
    """是否启用 CRM 四级可见/公共池/流转模式。"""
    raw = os.environ.get(CRM_ENABLED_ENV)
    if raw is None:
        try:
            from models import get_setting
            raw = get_setting("crm_enabled", "0")
        except Exception:
            raw = "0"
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def crm_sales_dept_ids():
    """销售部门 ID 集合；空集合表示不限制。"""
    raw = os.environ.get(CRM_SALES_DEPTS_ENV)
    if raw is None:
        try:
            from models import get_setting
            raw = get_setting("crm_sales_depts", "")
        except Exception:
            raw = ""
    ids = set()
    for token in (raw or "").replace(" ", ",").replace(";", ",").split(","):
        token = token.strip()
        if token.isdigit():
            ids.add(int(token))
    return ids


# V1.3 R5-3：进展停滞阈值「默认 30 天，可配置」。
# 注意与表 4-3 的**阶段期限**（线索 90 / 意向 180 / 成交复购 180）区分开：
# 180 是「意向阶段进入回收候选」的期限，不是停滞阈值（D23 曾把两者混为一谈）。
CRM_STALE_DAYS_DEFAULT = 30
# D58：健康度「跟进频次」的近 N 天窗口（原先硬编码 90，违反 AGENTS §2.7）。
CRM_FOLLOWUP_RECENT_DAYS_DEFAULT = 90
# §5.4 复核环节：「延长跟进最长 180 天且只可续一次」——上限可配置。
CRM_RECYCLE_EXTEND_MAX_DAYS_DEFAULT = 180


def _positive_int_setting(key, default):
    """读一个正整数系统设置：未配置/非法/非正数一律 fail-safe 回默认值。

    阈值类参数统一走这里，避免每个 key 各写一遍解析（AGENTS §2.7 配置优先）。
    """
    try:
        from models import get_setting
        value = get_setting(key, str(default))
        days = int(str(value).strip())
        return days if days > 0 else default
    except Exception:
        return default


def crm_stale_days():
    """R5-3 进展停滞阈值天数：默认 30，可在系统设置 ``crm_stale_days`` 调整。"""
    return _positive_int_setting("crm_stale_days", CRM_STALE_DAYS_DEFAULT)


def crm_followup_recent_days():
    """健康度「跟进频次」统计窗口天数（默认 90，设置键 ``crm_followup_recent_days``）。"""
    return _positive_int_setting(
        "crm_followup_recent_days", CRM_FOLLOWUP_RECENT_DAYS_DEFAULT)


def crm_recycle_extend_max_days():
    """回收候选「延长跟进」单次最长天数（默认 180，键 ``crm_recycle_extend_max_days``）。"""
    return _positive_int_setting(
        "crm_recycle_extend_max_days", CRM_RECYCLE_EXTEND_MAX_DAYS_DEFAULT)


def crm_stage_deadline_days(stage):
    """V1.3 表 4-3 阶段默认停留期限（天）：线索 90 / 意向 180 / 成交复购 180。

    三个值都是**配置项**（键见 ``domain.customer.STAGE_DEADLINE_SETTING_KEYS``），
    未配置取基线默认值；不在期限表内的阶段（流失/停业/无效）返回 ``None``。
    非法值 fail-safe 回默认（与停滞阈值同一口径）。
    """
    from domain.customer import STAGE_DEADLINE_DEFAULTS, STAGE_DEADLINE_SETTING_KEYS

    key = STAGE_DEADLINE_SETTING_KEYS.get((stage or "").strip())
    if key is None:
        return None
    return _positive_int_setting(key, STAGE_DEADLINE_DEFAULTS[(stage or "").strip()])


def ensure_dirs():
    for d in (DATA_DIR, INSTANCE_DIR, UPLOAD_DIR, RECYCLE_DIR, BACKUP_DIR):
        d.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------- 数据库连接
# 全环境统一 PostgreSQL：
#   显式配置：SHENHUI_DATABASE_URL=postgresql://用户:密码@127.0.0.1:5432/shenhui
#   未配置时：默认连本机 127.0.0.1:5432 的 shenhui 库（免安装 zip 版同机部署）。
# 单元测试靠 SHENHUI_DATA_DIR 目录名派生独立的 *_test 库，避免污染开发库。
# 数据库方言、金额类型、ILIKE、视图与并发均以 PostgreSQL 为准。
POSTGRES_PREFIXES = ("postgres://", "postgresql://", "postgresql+psycopg://",
                     "postgresql+psycopg2://")
DEFAULT_PG_HOST = "127.0.0.1"
DEFAULT_PG_PORT = 5432
DEFAULT_PG_USER = "postgres"
DEFAULT_PG_DB = "shenhui"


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


def _test_database_name():
    """测试库隔离：DATA_DIR 目录名以 runtime_ 开头时，库名 = 该目录名。

    这样每个测试文件使用独立 PostgreSQL 库。
    默认 D:\\shenhui 等非测试目录仍连正式库名 shenhui。
    """
    name = DATA_DIR.name
    if name.startswith("runtime_"):
        return name.lower()
    return DEFAULT_PG_DB


def _pg_host():
    return (os.environ.get("SHENHUI_PG_HOST") or "").strip() or DEFAULT_PG_HOST


def _pg_port():
    """端口：允许用 SHENHUI_PG_PORT 覆盖（与一键启动/部署脚本启动 PG 时用的端口保持一致）。

    2026-12-06（D95）：此前 `SHENHUI_PG_PORT` 只影响启动脚本给 pg_ctl 的 `-p`，
    应用连接串仍是写死的 5432，于是"改端口启动"必然连不上。
    """
    raw = (os.environ.get("SHENHUI_PG_PORT") or "").strip()
    return int(raw) if raw.isdigit() else DEFAULT_PG_PORT


def _pg_user():
    return (os.environ.get("SHENHUI_PG_USER") or "").strip() or DEFAULT_PG_USER


def database_uri():
    """当前使用的数据库连接串：显式配置优先，否则连本机 PG。"""
    raw = os.environ.get("SHENHUI_DATABASE_URL") or os.environ.get("DATABASE_URL") or ""
    normalized = normalize_database_url(raw)
    if normalized:
        return normalized
    db = _test_database_name()
    return (f"postgresql+psycopg://{_pg_user()}@{_pg_host()}:"
            f"{_pg_port()}/{db}")


def is_postgres(uri=None):
    return (uri or database_uri()).startswith("postgresql")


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
    # 模板热重载只在开发时开：开着等于每次渲染都 stat 一遍模板文件，
    # 生产（waitress）没有任何收益。需要改模板即时生效时设 SHENHUI_DEBUG=1。
    DEBUG = os.environ.get("SHENHUI_DEBUG") == "1"
    TEMPLATES_AUTO_RELOAD = DEBUG
    # 静态资源 7 天强缓存：模板里靠 ?v= 手写版本号，改样式时 bump 一下即可
    SEND_FILE_MAX_AGE_DEFAULT = 7 * 24 * 3600


# PostgreSQL 连接池：预检断线、限制连接数，避免 waitress 8 线程打满数据库
Config.SQLALCHEMY_ENGINE_OPTIONS = {
    "pool_pre_ping": True,
    "pool_size": 10,
    "max_overflow": 20,
    "pool_recycle": 1800,
    # 连接超时：主机不可达/防火墙丢包时不要让启动脚本无限卡住（D93）。
    # 默认 5 秒，可用 SHENHUI_DB_CONNECT_TIMEOUT 覆盖。
    # gssencmode=disable：libpq 默认先尝试 GSS 加密协商，某些 Windows 环境
    # （无域、SSPI 异常或安全软件拦截）会在这一步一直等到超时，表现成
    # 「connection timeout expired」；本系统都用 trust/scram 密码认证，
    # 不需要 GSS 加密。需要时可用 SHENHUI_DB_GSSENCMODE=prefer 恢复。
    "connect_args": {
        "connect_timeout": int(os.environ.get("SHENHUI_DB_CONNECT_TIMEOUT", "5") or 5),
        "gssencmode": os.environ.get("SHENHUI_DB_GSSENCMODE", "disable"),
    },
}


