"""数据库初始化、轻量迁移与权限播种。

从 app.py 拆出（阶段 1）：这些是启动/维护期的一次性任务，与请求处理无关。
对外保留 app.py 的兼容导出：init_db / migrate_columns / seed_department_permissions / app_context。
"""
import os

from config import (
    Config, ensure_dirs, MODULE_KEYS, ACTION_KEYS, DICT_DEFAULTS,
    SUPER_ADMIN, GENERAL_MANAGER, DEPT_MANAGER, STAFF, ROLE_SPECS, LEGACY_ROLES,
    DICT_CATEGORIES, LEGACY_REGION_DEFAULTS,
)
from extensions import db
from models import Dept, Role, Permission, DictItem, Setting, User, set_setting


def _columns(table):
    """取表的现有列名（SQLAlchemy Inspector，SQLite / PostgreSQL 通用）。"""
    from sqlalchemy import inspect

    inspector = inspect(db.engine)
    if not inspector.has_table(table):
        return set()
    return {col["name"] for col in inspector.get_columns(table)}


def _table_names():
    from sqlalchemy import inspect

    return set(inspect(db.engine).get_table_names())


def ensure_columns():
    """只补缺列，不做数据回填；启动时自检用。"""
    from sqlalchemy import text

    wanted = {
        "users": {
            "must_change_password": "BOOLEAN DEFAULT FALSE",
            # CRM 业务身份：与角色解耦，决定客户可见范围
            "is_dept_manager": "BOOLEAN DEFAULT FALSE",
            "is_general_manager": "BOOLEAN DEFAULT FALSE",
        },
        "attachments": {"uploader_name": "VARCHAR(64)"},
        "depts": {
            "dingtalk_dept_id": "VARCHAR(64)",
            # 部门类型：决定默认套哪套权限模板，不参与运行时判定。
            # 故意不带 DEFAULT：老库补列后留空，由 backfill_dept_types() 按部门名猜一次，
            # 之后用户手工选的「其他」不会被 init-db 反复改回去。
            "dept_type": "VARCHAR(16)",
        },
        "customers": {
            "owner_name": "VARCHAR(64)", "credit_code": "VARCHAR(32)",
            # CRM：私有/公共池、认领状态、最近进展日期
            "pool": "VARCHAR(16) DEFAULT 'private'",
            "customer_type": "VARCHAR(16)",
            "claim_status": "VARCHAR(16) DEFAULT ''",
            "last_followup_date": "DATE",
        },
        "customer_followups": {
            "owner_name": "VARCHAR(64)",
            # 软删除：老库补列时默认 active，历史记录全部视为有效
            "status": "VARCHAR(16) DEFAULT 'active'",
            "deleted_at": "TIMESTAMP", "deleted_name": "VARCHAR(64)",
        },
        "contracts": {
            "owner_name": "VARCHAR(64)", "extra_info": "TEXT",
            "supplier_id": "INTEGER", "party_snapshot": "TEXT",
            "snapshot_at": "TIMESTAMP", "snapshot_stale": "BOOLEAN DEFAULT FALSE",
        },
        "contract_status_logs": {"operator_name": "VARCHAR(64)"},
        "expiry_items": {"owner_name": "VARCHAR(64)", "apply_note": "TEXT",
                         "cert_no": "VARCHAR(64)", "holder": "VARCHAR(255)"},
        "suppliers": {
            "region": "VARCHAR(64)", "category": "VARCHAR(64)",
            "owner_id": "INTEGER", "owner_name": "VARCHAR(64)",
            "dept_id": "INTEGER", "remark": "TEXT", "data_source": "VARCHAR(16)",
        },
    }
    changed = False
    for table, cols_wanted in wanted.items():
        existing = _columns(table)
        if not existing:      # 表还不存在（老库缺表），交给 create_all 处理
            continue
        for col, ddl in cols_wanted.items():
            if col not in existing:
                db.session.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}"))
                changed = True
    if changed:
        db.session.commit()
    return changed


def ensure_schema():
    """启动自检：补齐缺表、缺列与视图，不动业务数据。

    一键启动只在库文件不存在时跑 init-db；老库换新版本后会缺新表
    （如 custom_fields），请求直接 500。这里每次启动做一次幂等自检。
    """
    db.create_all()
    ensure_columns()
    create_views()
    db.session.commit()


def migrate_columns():
    """完整轻量迁移：补列 + 历史数据回填 + 权限口径清洗。"""
    from sqlalchemy import text

    ensure_columns()

    # 权限表从"角色维度"迁移到"部门维度"：重建表，旧的角色权限语义作废。
    # 仅 SQLite 老库需要（PG 从空库建起，create_all 直接就是新结构）。
    if db.engine.dialect.name == "sqlite" and "dept_id" not in _columns("permissions"):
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
    if "grants" in _table_names():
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
        if not _columns(table):
            continue
        rows = db.session.execute(
            text(f"SELECT id, {id_col} FROM {table} WHERE {name_col} IS NULL AND {id_col} IS NOT NULL")
        ).fetchall()
        for row_id, uid in rows:
            if uid in users:
                db.session.execute(
                    text(f"UPDATE {table} SET {name_col} = :nm WHERE id = :rid"),
                    {"nm": users[uid], "rid": row_id},
                )
                filled = True
    if filled:
        db.session.commit()

    _backfill_contract_parties()
    _enforce_edit_requires_view()


def _enforce_edit_requires_view():
    """编辑必须建立在可查看之上：老库里 view 关闭却有 edit 的行，一律置为 False。

    矩阵界面已做联动、保存时也强制，这里负责把历史数据拉回一致口径。
    """
    if not _columns("permissions"):
        return 0
    view_ok = {
        (p.dept_id, p.module)
        for p in Permission.query.filter_by(action="view", allowed=True).all()
    }
    fixed = 0
    for p in Permission.query.filter(Permission.action != "view", Permission.allowed.is_(True)).all():
        if (p.dept_id, p.module) not in view_ok:
            p.allowed = False
            fixed += 1
    if fixed:
        db.session.commit()
    return fixed


def _backfill_contract_parties():
    """存量合同回填：按对方单位名称挂到客户/供应商档案，并补签约快照。

    只在缺关联/缺快照时执行，重复运行无副作用；匹配不上的保留文本写法，
    不自动建档（存量数据来历不明，建档交给人工或导入流程）。
    """
    from domain import masterdata
    from models import Contract, Customer, Supplier
    from services import masterdata_service

    customers = Customer.query.all()
    suppliers = Supplier.query.all()
    by_role = {
        masterdata.PARTY_CUSTOMER: {masterdata.name_key(c.name): c for c in customers},
        masterdata.PARTY_SUPPLIER: {masterdata.name_key(s.name): s for s in suppliers},
    }
    touched = 0
    for contract in Contract.query.all():
        role = masterdata.party_role(contract.type)
        if contract.customer_id is None and contract.supplier_id is None and contract.counterparty:
            key = masterdata.name_key(contract.counterparty)
            roles = [role] if role else [masterdata.PARTY_CUSTOMER, masterdata.PARTY_SUPPLIER]
            for candidate in roles:
                party = by_role[candidate].get(key)
                if party is None:
                    continue
                if candidate == masterdata.PARTY_CUSTOMER:
                    contract.customer_id = party.id
                else:
                    contract.supplier_id = party.id
                touched += 1
                break
        if masterdata_service.freeze_snapshot(contract):
            touched += 1
    if touched:
        db.session.commit()


def _drop_duplicate_region_dicts():
    """清掉早期写进字典、且内置全国区划里已经有的地区项。

    早期版本没有区划数据，把 26 个常用城市塞进字典当候选；现在候选由
    data/regions.json 提供，留着会出现"邯郸"和"邯郸市"两条并列。
    只处理这几条旧默认值，且只在内置数据里能找到对应条目时才删：
    "雄安新区"这类内置没有的保留，企业自己加的地区一律不动。
    """
    from services import region_service

    builtin_names = {row[0] for row in region_service._builtin()}
    if not builtin_names:
        return 0
    legacy = set(LEGACY_REGION_DEFAULTS)
    stale = []
    for item in DictItem.query.filter_by(category="region").all():
        value = (item.value or "").strip()
        if value not in legacy:
            continue
        # "邯郸" 对应内置的 "邯郸市"、"北京" 对应 "北京市"：前缀命中即视为重复
        if value in builtin_names or any(n.startswith(value) for n in builtin_names):
            stale.append(item)
    for item in stale:
        db.session.delete(item)
    return len(stale)


def normalize_roles():
    """把旧库的角色收敛成四个：超管 / 总经理 / 部门经理 / 员工。

    - 目标角色不存在时直接把旧角色改名（保留 id，用户外键不用动）
    - 目标角色已存在时，把旧角色的账号迁过去，再删旧角色
    - 旧账号原本靠布尔列标记的总经理/部门经理身份，归并前先升到对应角色，
      否则并成「员工」会把身份弄丢
    - 最后按角色回写 is_dept_manager / is_general_manager，
      让「找本部门经理」这类按布尔列查询的地方与角色保持一致
    """
    for name, remark in ROLE_SPECS:
        if not Role.query.filter_by(name=name).first():
            db.session.add(Role(name=name, remark=remark))
    db.session.flush()

    remarks = dict(ROLE_SPECS)
    gm_role = Role.query.filter_by(name=GENERAL_MANAGER).first()
    dm_role = Role.query.filter_by(name=DEPT_MANAGER).first()
    merged = 0
    for old, new in LEGACY_ROLES.items():
        legacy = Role.query.filter_by(name=old).first()
        if legacy is None:
            continue
        target = Role.query.filter_by(name=new).first()
        if target is None:
            legacy.name = new
            legacy.remark = remarks.get(new, legacy.remark)
            db.session.flush()
            continue
        if new == STAFF:
            for user in User.query.filter_by(role_id=legacy.id).all():
                if user.is_general_manager and gm_role is not None:
                    user.role_id = gm_role.id
                elif user.is_dept_manager and dm_role is not None:
                    user.role_id = dm_role.id
            db.session.flush()
        moved = User.query.filter_by(role_id=legacy.id).update(
            {"role_id": target.id}, synchronize_session=False
        )
        merged += moved
        db.session.delete(legacy)
        db.session.flush()

    for user in User.query.all():
        role_name = user.role.name if user.role else ""
        user.is_general_manager = role_name == GENERAL_MANAGER
        user.is_dept_manager = role_name == DEPT_MANAGER
    return merged


def backfill_dept_types():
    """老库补部门类型：只补空值，按部门名猜一次；用户设过的值不覆盖。"""
    from domain import dept_perms

    filled = 0
    for dept in Dept.query.filter(
        (Dept.dept_type.is_(None)) | (Dept.dept_type == "")
    ).all():
        dept.dept_type = dept_perms.infer_type(dept.name)
        filled += 1
    return filled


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


def _dialect_for(name):
    """按名称取方言对象；不依赖已有数据库连接（可离线生成建表脚本）。"""
    if name == "postgresql":
        from sqlalchemy.dialects import postgresql

        return postgresql.dialect()
    if name == "sqlite":
        from sqlalchemy.dialects import sqlite

        return sqlite.dialect()
    return db.engine.dialect


def export_schema_sql(dialect_name=None):
    """导出建表脚本，作为交付物之一（与 ORM 完全一致，按指定方言生成）。

    输出到 sql/schema.<dialect>.sql：PostgreSQL 部署看 schema.postgresql.sql，
    本地 SQLite 看 schema.sqlite.sql。视图也一并导出（DROP + CREATE）。
    dialect_name 为空时用当前连接方言；指定 postgresql 时**不需要**连上数据库。
    """
    from sqlalchemy.schema import CreateIndex, CreateTable

    from views.finance import VIEW_SQL

    dialect = _dialect_for(dialect_name)
    sql_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "sql")
    os.makedirs(sql_dir, exist_ok=True)
    sql_path = os.path.join(sql_dir, f"schema.{dialect.name}.sql")

    lines = [
        f"-- 金方砖综合业务管理平台 · {dialect.name} 建表脚本（由 models.py 自动生成）",
        "-- 初始化时执行：python app.py init-db（会自动建表并写入本文件）",
        "",
    ]
    for table in db.metadata.sorted_tables:
        lines.append(f"-- table: {table.name}")
        ddl = str(CreateTable(table).compile(dialect=dialect)).strip().rstrip(";")
        lines.append(ddl + ";")
        lines.append("")
        for index in sorted(table.indexes, key=lambda i: i.name or ""):
            lines.append(f"-- index: {index.name}")
            lines.append(str(CreateIndex(index).compile(dialect=dialect)).strip() + ";")
        if table.indexes:
            lines.append("")

    for name, ddl in VIEW_SQL.items():
        lines.append(f"-- view: {name}")
        lines.append(f"DROP VIEW IF EXISTS {name};")
        lines.append(ddl.strip() + ";")
        lines.append("")

    with open(sql_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return sql_path


def _export_schema_sql():
    """init-db 收尾调用：按当前连接方言导出。"""
    return export_schema_sql()


def init_db():
    """建表 + 初始化部门/角色/账号/权限/设置，并导出当前方言的建表脚本。"""
    ensure_dirs()
    db.create_all()
    migrate_columns()

    from domain import dept_perms

    dept_names = ["综合部", "生产部", "技术部", "工程部"]
    for i, name in enumerate(dept_names, 1):
        if not Dept.query.filter_by(name=name).first():
            db.session.add(Dept(name=name, sort=i,
                                dept_type=dept_perms.infer_type(name)))

    # 角色只有四个：超管 / 总经理 / 部门经理 / 员工（见 config.ROLE_SPECS）
    for name, remark in ROLE_SPECS:
        if not Role.query.filter_by(name=name).first():
            db.session.add(Role(name=name, remark=remark))
    db.session.flush()
    normalize_roles()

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

    _drop_duplicate_region_dicts()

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

    # 权限按部门授权：每个部门默认四个模块全部 view/edit，超管可逐格调整。
    # 部门类型只用于「新建部门套模板」与权限页的一键套用，这里不按类型收窄，
    # 避免老库升级后有人突然失去原本有的权限。
    backfill_dept_types()
    db.session.flush()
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
        # 加密方式：starttls（587）/ ssl（465）/ none（25，多数邮箱已禁用）
        # 留空时按端口推断，兼容老库；QQ / 163 选 ssl + 465
        "smtp_security": "",
        "mail_mode": "owner",
        "remind_enabled": "1",
        "last_backup_at": "",
        "backup_mirror": "",
        # AI 识别：OCR 接口（专用 Key）→ 对话 API（可填任意 OpenAI 兼容模型）
        "ai_enabled": "0",
        # 两项地址都可改；留空时回退到 DeepSeek 官方地址
        "ai_ocr_url": "https://api.deepseek.com/v1/tools/ocr",
        "ai_ocr_api_key": "",          # OCR 专用 Key（老库留空时回退到 ai_api_key）
        "ai_base_url": "https://api.deepseek.com",  # 官方 OpenAI 格式 Base URL
        "ai_api_key": "",              # 对话 API Key
        "ai_model": "deepseek-flash",  # 官方当前模型名
        "ai_timeout": "120",
        "ai_max_pages": "5",
        "ai_ocr_purpose": "text_recognition",
        "ai_ocr_timeout": "200",       # 官方总时长上限 180 秒，留余量
        # 以下留空 = 不传该参数，用接口默认值（第三方模型更兼容）
        "ai_temperature": "0",         # 字段抽取建议 0，对话建议 0.6
        "ai_max_tokens": "",           # 官方默认 8K（思考模式 64K）
        "ai_reasoning_effort": "",     # DeepSeek：none / low / high / max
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
