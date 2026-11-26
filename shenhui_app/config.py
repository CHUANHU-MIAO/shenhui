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
MODULE_KEYS = ["contract", "expiry", "customer", "dept"]
MODULE_LABELS = {
    "contract": "合同管理",
    "expiry": "时效档案",
    "customer": "客户维护",
    "dept": "部门与账号",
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
}
DICT_DEFAULTS = {
    "contract_type": ["销售合同", "采购合同"],
    "customer_type": ["企业", "政府/事业单位", "个人", "其他"],
    "customer_level": ["A", "B", "C"],
    "archive_category": ["荣誉资质", "专利证书", "企业资质"],
}
# 兼容旧代码引用
CATEGORY_DEFAULT = DICT_DEFAULTS["archive_category"]
CONTRACT_TYPES = DICT_DEFAULTS["contract_type"]
CUSTOMER_TYPES = DICT_DEFAULTS["customer_type"]

ALLOWED_EXTENSIONS = {
    "pdf", "jpg", "jpeg", "png", "gif", "bmp", "tif", "tiff", "webp",
    "doc", "docx", "ppt", "pptx", "xls", "xlsx", "csv", "txt", "zip", "rar",
}


def ensure_dirs():
    for d in (DATA_DIR, INSTANCE_DIR, UPLOAD_DIR, RECYCLE_DIR, BACKUP_DIR):
        d.mkdir(parents=True, exist_ok=True)


class Config:
    SECRET_KEY = os.environ.get("SHENHUI_SECRET_KEY", "shenhui-internal-platform-2026")
    SQLALCHEMY_DATABASE_URI = "sqlite:///" + str(DB_PATH).replace("\\", "/")
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    PERMANENT_SESSION_LIFETIME = timedelta(hours=8)
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    WTF_CSRF_ENABLED = True
    WTF_CSRF_TIME_LIMIT = None
    # 单次请求总体积上限（登记表单支持多文件上传，按单文件 20MB × 约 6 个预留）
    MAX_CONTENT_LENGTH = 120 * 1024 * 1024
    TEMPLATES_AUTO_RELOAD = True
    # 免登录演示模式：SHENHUI_NO_LOGIN=1 时访问即自动以 admin 身份进入工作台。
    # 生产部署保持默认关闭（0），演示副本由 demo_launcher.py 自动置为 1。
    # 演示副本（DEMO_MODE=1）在此基础上支持退出登录并从账号选择页切换部门账号；
    # 仅手工设置 NO_LOGIN 而无 DEMO_MODE 时，仍是旧行为：不出现登录页、不显示退出入口。
    NO_LOGIN = os.environ.get("SHENHUI_NO_LOGIN", "0").strip().lower() in {"1", "true", "yes", "on"}

