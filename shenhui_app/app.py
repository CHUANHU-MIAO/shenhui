"""申辉精化综合业务管理平台 · 应用入口（组装层）。

六层架构（阶段 1 起）：
    blueprints   表现层：路由只接参数、调服务、返响应
    services     应用服务层：编排完整用例
    domain       领域层：纯业务规则，不碰数据库/HTTP
    repositories 数据仓库层：封装数据存取
    models       数据层：ORM + 视图
横切：decorators/scope/audit/config/ai_ocr；web/context/errors 表现层公共件。

启动：python app.py            （waitress，8 线程）
初始化：python app.py init-db
提醒：  python -m jobs.reminder_job
备份：  python -m jobs.backup_job
"""
import os
import sys

import click
from flask import Flask, render_template

from config import Config, ensure_dirs, is_postgres, database_uri
from extensions import db, login_manager, csrf
from models import User


def create_app(config_class=Config):
    ensure_dirs()
    # 未显式配置 SHENHUI_DATABASE_URL 时，按当前 SHENHUI_DATA_DIR 动态解析库名：
    # 测试文件各自设了不同 DATA_DIR（runtime_*），需连各自独立的 PG 库才能互不污染；
    # Config 类属性在 import 时就固化了，必须在 create_app 时重算。
    # 显式配置了连接串（含生产）时，以配置为准，不受 DATA_DIR 影响。
    import os
    raw = os.environ.get("SHENHUI_DATABASE_URL") or os.environ.get("DATABASE_URL") or ""
    if not raw.strip() and config_class is Config:
        Config.SQLALCHEMY_DATABASE_URI = database_uri()
    # 所有环境只允许 PostgreSQL，避免非目标方言悄悄进入运行路径。
    if not is_postgres(config_class.SQLALCHEMY_DATABASE_URI):
        raise RuntimeError(
            "本系统仅支持 PostgreSQL，请配置 PostgreSQL 连接串：\n"
            "  SHENHUI_DATABASE_URL=postgresql://用户:密码@127.0.0.1:5432/shenhui"
        )
    app = Flask(__name__)
    app.config.from_object(config_class)

    db.init_app(app)
    login_manager.init_app(app)
    csrf.init_app(app)

    @login_manager.user_loader
    def load_user(user_id):
        return db.session.get(User, int(user_id))

    # ---- 表现层：注册蓝图 ----
    from blueprints.auth import bp as auth_bp
    from blueprints.dashboard import bp as dashboard_bp
    from blueprints.contracts import bp as contracts_bp
    from blueprints.expiry import bp as expiry_bp
    from blueprints.customers import bp as customers_bp
    from blueprints.suppliers import bp as suppliers_bp
    from blueprints.admin import bp as admin_bp
    from blueprints.handover import bp as handover_bp
    from blueprints.settings import bp as settings_bp
    from blueprints.receivables import bp as receivables_bp
    from blueprints.assistant import bp as assistant_bp
    from blueprints.employees import bp as employees_bp
    from blueprints.file_library import bp as file_library_bp
    from blueprints.api import bp as api_bp
    from blueprints.regions import bp as regions_bp
    from blueprints.search import bp as search_bp
    from blueprints.custom_fields import bp as custom_fields_bp
    from blueprints.crm import bp as crm_bp
    # 通用附件端点（下载/预览/作废）：不随任何业务模块的交付开关关闭，见 D90
    from blueprints.attachments import bp as attachments_bp

    for bp in (
        auth_bp, dashboard_bp, contracts_bp, expiry_bp,
        customers_bp, suppliers_bp, admin_bp, settings_bp, receivables_bp, assistant_bp,
        employees_bp, file_library_bp, handover_bp, api_bp, regions_bp, search_bp,
        custom_fields_bp, crm_bp, attachments_bp,
    ):
        app.register_blueprint(bp)

    # ---- 表现层公共件：上下文、错误页 ----
    from web.context import inject_common
    from web.errors import register_errors

    app.context_processor(inject_common)
    register_errors(app)

    # ---- 请求钩子：首登强制改密、抽屉跳转 ----
    from web.hooks import register_hooks
    register_hooks(app)

    # ---- 传输层优化：gzip + 静态资源强缓存 ----
    from web.perf import register_perf
    register_perf(app)

    # ---- CLI 命令 ----
    from cli.commands import register_commands
    register_commands(app)

    return app


# ---------------------------------------------------------------- 兼容导出
# 历史调用点：tests / blueprints/admin.py 从 app 导入这些名字。
from cli.db_init import (  # noqa: E402,F401
    app_context, init_db, migrate_columns, normalize_roles, seed_department_permissions,
)


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(__file__))
    from server import main
    main()
