"""数据库初始化、轻量迁移与权限播种。

从 app.py 拆出（阶段 1）：这些是启动/维护期的一次性任务，与请求处理无关。
对外保留 app.py 的兼容导出：init_db / migrate_columns / seed_department_permissions / app_context。
"""
import os

from config import (
    Config, ensure_dirs, MODULE_KEYS, ACTION_KEYS, DICT_DEFAULTS,
    SUPER_ADMIN, DICT_CATEGORIES,
)
from extensions import db
from models import Dept, Role, Permission, DictItem, Setting, User, set_setting


def migrate_columns():
    """轻量迁移：老库缺列时补列，不重建表、不丢数据。"""
    from sqlalchemy import text

    wanted = {
        "users": {"must_change_password": "BOOLEAN DEFAULT 0"},
        "attachments": {"uploader_name": "VARCHAR(64)"},
        "customers": {"owner_name": "VARCHAR(64)", "credit_code": "VARCHAR(32)"},
        "customer_followups": {"owner_name": "VARCHAR(64)"},
        "contracts": {"owner_name": "VARCHAR(64)", "extra_info": "TEXT"},
        "contract_status_logs": {"operator_name": "VARCHAR(64)"},
        "expiry_items": {"owner_name": "VARCHAR(64)", "apply_note": "TEXT",
                         "cert_no": "VARCHAR(64)", "holder": "VARCHAR(255)"},
    }
    changed = False
    for table, cols_wanted in wanted.items():
        existing = {
            r[1] for r in db.session.execute(
                text(f"PRAGMA table_info({table})")
            ).fetchall()
        }
        for col, ddl in cols_wanted.items():
            if col not in existing:
                db.session.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}"))
                changed = True
    if changed:
        db.session.commit()

    # 权限表从"角色维度"迁移到"部门维度"：重建表，旧的角色权限语义作废
    cols = {
        r[1] for r in db.session.execute(text("PRAGMA table_info(permissions)")).fetchall()
    }
    if "dept_id" not in cols:
        db.session.execute(text("""
            CREATE TABLE permissions_new (
                id INTEGER PRIMARY KEY,
                dept_id INTEGER,
                role_id INTEGER,
                module VARCHAR(32) NOT NULL,
                action VARCHAR(16) NOT NULL,
                allowed BOOLEAN DEFAULT 0,
                CONSTRAINT uq_dept_module_action UNIQUE (dept_id, module, action)
            )
        """))
        db.session.execute(text("DROP TABLE permissions"))
        db.session.execute(text("ALTER TABLE permissions_new RENAME TO permissions"))
        db.session.commit()

    # 跨部门授权功能已移除：删除历史 grants 表（确认无业务数据）
    tables = {
        r[0] for r in db.session.execute(
            text("SELECT name FROM sqlite_master WHERE type='table'")
        ).fetchall()
    }
    if "grants" in tables:
        db.session.execute(text("DROP TABLE grants"))
        db.session.commit()

    # 回填姓名快照：老记录只有 id 时，按当前用户姓名补齐
    users = {u.id: u.real_name for u in User.query.all()}
    pairs = [
        ("attachments", "uploader_id", "uploader_name"),
        ("customers", "owner_id", "owner_name"),
        ("customer_followups", "owner_id", "owner_name"),
        ("contracts", "owner_id", "owner_name"),
        ("contract_status_logs", "operator_id", "operator_name"),
        ("expiry_items", "owner_id", "owner_name"),
    ]
    filled = False
    for table, id_col, name_col in pairs:
        rows = db.session.execute(
            text(f"SELECT rowid, {id_col} FROM {table} WHERE {name_col} IS NULL AND {id_col} IS NOT NULL")
        ).fetchall()
        for rowid, uid in rows:
            if uid in users:
                db.session.execute(
                    text(f"UPDATE {table} SET {name_col} = :nm WHERE rowid = :rid"),
                    {"nm": users[uid], "rid": rowid},
                )
                filled = True
    if filled:
        db.session.commit()


def seed_department_permissions(dept_id=None, defaults=None):
    """为部门生成权限矩阵行（已存在则不覆盖）。defaults 可指定各模块允许的动作。"""
    depts = [db.session.get(Dept, dept_id)] if dept_id else Dept.query.all()
    defaults = defaults or {}
    added = 0
    for dept in depts:
        if dept is None:
            continue
        for module in MODULE_KEYS:
            for action in ACTION_KEYS:
                if Permission.query.filter_by(
                    dept_id=dept.id, module=module, action=action
                ).first() is not None:
                    continue
                allowed = defaults.get(module, {}).get(action, True)
                db.session.add(
                    Permission(
                        dept_id=dept.id, module=module, action=action, allowed=allowed
                    )
                )
                added += 1
    return added


def _export_schema_sql():
    """导出建表脚本，作为交付物之一（与 ORM 完全一致）。"""
    from sqlalchemy import text

    sql_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "sql", "schema.sql")
    os.makedirs(os.path.dirname(sql_path), exist_ok=True)
    lines = [
        "-- 金方砖综合业务管理平台 · SQLite 建表脚本（由 models.py 自动生成）",
        "-- 初始化时执行：python app.py init-db（会自动建表并写入本文件）",
        "",
    ]
    with app_context():
        rows = db.session.execute(
            text("SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL "
                 "AND name NOT LIKE 'sqlite_%' ORDER BY type DESC, name")
        ).fetchall()
        for _type, name, sql in rows:
            lines.append(f"-- {_type}: {name}")
            lines.append(sql + ";")
            lines.append("")
    with open(sql_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


def init_db():
    """建表 + 初始化部门/角色/账号/权限/设置，并生成 schema.sql。"""
    ensure_dirs()
    db.create_all()
    migrate_columns()

    dept_names = ["综合部", "生产部", "技术部", "工程部"]
    for i, name in enumerate(dept_names, 1):
        if not Dept.query.filter_by(name=name).first():
            db.session.add(Dept(name=name, sort=i))

    role_matrix = {
        SUPER_ADMIN: "全部模块全部权限",
        "部门管理员": "本部门合同/时效/客户读写 + 本部门账号管理",
        "合同经办": "合同读写，时效与客户只读",
        "普通成员": "三模块只读",
        "只读访客": "三模块只读",
    }
    for name, remark in role_matrix.items():
        if not Role.query.filter_by(name=name).first():
            db.session.add(Role(name=name, remark=remark))
    db.session.flush()

    # 字典默认项：只补不存在的，不覆盖企业已经改过的显示名/排序/状态
    for category, values in DICT_DEFAULTS.items():
        for i, value in enumerate(values, 1):
            if not DictItem.query.filter_by(category=category, value=value).first():
                db.session.add(
                    DictItem(category=category, label=value, value=value, sort=i)
                )

    # 合同类型收口为「销售合同 / 采购合同」两项：停用其余历史项（不删除，历史合同仍按文本显示）
    _ct_allowed = set(DICT_DEFAULTS.get("contract_type", []))
    for it in DictItem.query.filter_by(category="contract_type").all():
        if it.value not in _ct_allowed:
            it.status = "停用"
        else:
            it.status = "启用"

    admin = User.query.filter_by(username="admin").first()
    if admin is None:
        admin = User(
            username="admin",
            real_name="系统管理员",
            role_id=Role.query.filter_by(name=SUPER_ADMIN).first().id,
            dept_id=Dept.query.filter_by(name="综合部").first().id,
            email="",
        )
        admin.set_password("123456")
        admin.must_change_password = True
        db.session.add(admin)
    db.session.flush()

    # 清理已下线模块/动作的历史权限记录（旧库从 8 模块 3 动作裁剪而来）
    Permission.query.filter(
        ~Permission.module.in_(MODULE_KEYS) | ~Permission.action.in_(ACTION_KEYS)
    ).delete(synchronize_session=False)

    # 权限按部门授权：每个部门默认四个模块全部 view/edit，超管可逐格调整
    seed_department_permissions()

    defaults = {
        "unit_name": "金方砖",
        "system_name": "综合业务管理平台",
        "remind_w1": "10",
        "remind_w2": "3",
        "remind_at": "09:00",
        "backup_at": "02:00",
        "attachment_max_mb": "20",
        "smtp_host": "",
        "smtp_port": "25",
        "smtp_user": "",
        "smtp_password": "",
        "smtp_use_tls": "0",
        "mail_mode": "owner",
        "remind_enabled": "1",
        "last_backup_at": "",
        "backup_mirror": "",
        # AI 识别：OCR 接口（固定 DeepSeek，专用 Key）→ 对话 API（可填任意兼容模型）
        "ai_enabled": "0",
        "ai_ocr_api_key": "",          # OCR 专用 Key（老库留空时回退到 ai_api_key）
        "ai_base_url": "https://api.deepseek.com/v1",  # 对话 API 地址
        "ai_api_key": "",              # 对话 API Key
        "ai_model": "deepseek-chat",   # 对话模型名
        "ai_timeout": "120",
        "ai_max_pages": "5",
        "ai_ocr_purpose": "text_recognition",
    }
    for key, value in defaults.items():
        if db.session.get(Setting, key) is None:
            set_setting(key, value)

    db.session.commit()
    create_views()
    db.session.commit()
    _export_schema_sql()


def create_views():
    """阶段 5：重建实时汇总视图（缺依赖表时自动跳过）。"""
    from views import create_views as _create
    return _create()


def app_context():
    from app import create_app
    return create_app().app_context()
