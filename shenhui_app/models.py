"""数据模型：底座表 + 首期三业务表 + 通用附件表。
业务数据入库，实体文件入盘；附件通过 biz_type/biz_id 与业务解耦。
"""
from datetime import date, datetime

from flask_login import UserMixin
from sqlalchemy import event, inspect
from werkzeug.security import check_password_hash  # 兼容导出

from extensions import db
from config import DEPT_MANAGER, SUPER_ADMIN, module_enabled
from utils import money
from utils.password import hash_password, verify_password

# 账号状态三态（R6-1 / R6-8，V1.3 §九）。
# 在职 = 启用（沿用旧字面量，兼容既有登录/权限判定）；冻结 = 可由复核恢复；
# 停用 = 离职/移除后的终态。只有「启用」能登录。
USER_STATUS_ACTIVE = "启用"
USER_STATUS_FROZEN = "冻结"
USER_STATUS_DISABLED = "停用"
USER_STATUSES = (USER_STATUS_ACTIVE, USER_STATUS_FROZEN, USER_STATUS_DISABLED)

# 业务板块（C1 / 施工单 0010，客户 2026-12-08 裁定）：
#   「板块从各个部门的数据里来，销售部添加国内、国外的标签，分类统计就行了」。
# 因此板块**挂在部门上**（``depts.segment``），客户表冗余一份（``customers.segment``）
# 以便按板块聚合与过滤公共池；客户不手工选板块，只随归属部门同步。
# 取值先固定三值（未分类是兜底值，不是业务板块），可配置留待客户确认（待确认项 2）。
SEGMENT_DOMESTIC = "国内"
SEGMENT_FOREIGN = "国外"
SEGMENT_UNCLASSIFIED = "未分类"
SEGMENT_VALUES = (SEGMENT_DOMESTIC, SEGMENT_FOREIGN, SEGMENT_UNCLASSIFIED)
# 部门可以主动打标签的取值（「未分类」只能作为兜底/清空值）
SEGMENT_LABELS = (SEGMENT_DOMESTIC, SEGMENT_FOREIGN)


class Money(db.TypeDecorator):
    """金额列类型：PostgreSQL numeric(14,2)，读写统一量化到分。"""

    impl = db.Numeric(14, 2)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return money.to_decimal(value)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return money.to_decimal(value)


# ---------------------------------------------------------------- 设置

class Setting(db.Model):
    __tablename__ = "settings"
    key = db.Column(db.String(64), primary_key=True)
    value = db.Column(db.Text)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)


def _settings_map():
    """取本次请求内的 settings 全量缓存（键数很少，一次查询换掉上百次单键查询）。

    请求结束 g 自动回收，不会读陈旧配置。
    """
    from flask import g

    cache = getattr(g, "_settings_cache", None)
    if cache is None:
        cache = {row.key: row.value for row in Setting.query.all()}
        g._settings_cache = cache
    return cache


def get_setting(key, default=None):
    try:
        cache = _settings_map()
    except RuntimeError:
        # 无应用上下文（如独立脚本直接调用）时退回单键查询
        try:
            row = Setting.query.filter_by(key=key).first()
        except RuntimeError:
            return default
        if row is None or row.value is None:
            return default
        return row.value
    value = cache.get(key)
    return default if value is None else value


def set_setting(key, value):
    row = db.session.get(Setting, key)
    if row is None:
        row = Setting(key=key, value=str(value) if value is not None else None)
        db.session.add(row)
    else:
        row.value = str(value) if value is not None else None
    # 同请求内后续读取拿到新值，不要用旧缓存
    try:
        from flask import g
        g._settings_cache = None
    except RuntimeError:
        pass
    return row


# ---------------------------------------------------------------- 底座

class Dept(db.Model):
    __tablename__ = "depts"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(64), nullable=False, unique=True)
    parent_id = db.Column(db.Integer, db.ForeignKey("depts.id"), nullable=True)
    sort = db.Column(db.Integer, default=0)
    status = db.Column(db.String(16), default="启用")
    dingtalk_dept_id = db.Column(db.String(64), index=True)  # 钉钉部门 ID（组织同步幂等键）
    # 部门类型（general/sales/finance/tech/other）：只决定默认套哪套权限模板，
    # 不参与运行时判定；改成别的类型不会自动改权限，需在权限页显式套用。
    dept_type = db.Column(db.String(16), default="other")
    # 业务板块（C1 / 施工单 0010）：国内 / 国外 / 未分类（兜底）。只有
    # ``dept_type='sales'`` 的部门可打标签，入口在 CRM 设置页；客户板块从这里派生。
    segment = db.Column(
        db.String(16), nullable=False, default=SEGMENT_UNCLASSIFIED,
        server_default=db.text("'未分类'"), index=True,
    )
    # 部门负责人（PK-03 / 施工包-权限与数据范围 §PK-03）：外键指向 users.id，可空。
    # **一个部门一个负责人**（``leader_id`` 单值列，客户 2026-12-08 裁定）：不再建
    # 「多负责人」关联表。用途只有一个——「我负责的部门及子部门」数据范围档
    # （PK-06）从 ``dept.leader_id`` 推导，**不是**从 ``user.dept_id`` 推导。
    # 维护入口见 ``blueprints/admin.py`` 的 ``set_dept_leader``：仅总经理与超管可改，
    # 每次变更写 ``op_logs``。列可空：未指派负责人时该部门不进入任何人的
    # 「我负责的部门」范围（fail-closed，不猜）。
    leader_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True,
                          index=True)
    # 职能简介（P2-01）：部门职责的文字说明，可空；旧库由 0026 迁移补列。
    function_desc = db.Column(db.Text)

    children = db.relationship("Dept", remote_side=[id], backref="parent")
    # 显式 foreign_keys：depts ↔ users 之间还有 users.dept_id / users.frozen_dept_id
    # 两条反向外键路径，不指定会报 AmbiguousForeignKeysError。
    leader = db.relationship("User", foreign_keys=[leader_id])


class Role(db.Model):
    __tablename__ = "roles"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(64), nullable=False, unique=True)
    status = db.Column(db.String(16), default="启用")
    remark = db.Column(db.String(255))


class DictItem(db.Model):
    """企业可维护的下拉字典：contract_type/customer_type/customer_level/archive_category。"""
    __tablename__ = "dict_items"
    __table_args__ = (
        db.UniqueConstraint("category", "value", name="uq_dict_category_value"),
    )
    id = db.Column(db.Integer, primary_key=True)
    category = db.Column(db.String(32), nullable=False, index=True)
    label = db.Column(db.String(64), nullable=False)
    value = db.Column(db.String(64), nullable=False)
    sort = db.Column(db.Integer, default=0)
    status = db.Column(db.String(16), default="启用")


class User(db.Model, UserMixin):
    __tablename__ = "users"
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(64), nullable=False, unique=True, index=True)
    real_name = db.Column(db.String(64), nullable=False)
    dept_id = db.Column(db.Integer, db.ForeignKey("depts.id"))
    role_id = db.Column(db.Integer, db.ForeignKey("roles.id"))
    email = db.Column(db.String(128))
    password_hash = db.Column(db.String(255), nullable=False)
    must_change_password = db.Column(db.Boolean, default=False)
    status = db.Column(db.String(16), default=USER_STATUS_ACTIVE)
    # R6-1 / D72：会话纪元。停用/冻结/恢复时自增，登录时把当时的值写进会话；
    # ``load_user`` 回查 status 与会话纪元，值不一致即判定会话失效——已登录的
    # cookie 立刻失效，而不是"下次登录才生效"。默认 0，非空。
    session_epoch = db.Column(
        db.Integer, nullable=False, default=0, server_default=db.text("0"),
    )
    # V1.3 §2.5：连续登录失败计数与临时锁定截止时间。计数在成功登录时清零；
    # 锁定到期后允许重试，正确口令会立即清空两项。
    failed_login_count = db.Column(
        db.Integer, nullable=False, default=0, server_default=db.text("0"),
    )
    locked_until = db.Column(db.DateTime, nullable=True)
    # R6-8 / D74：冻结时的角色与授权快照。冻结（离职/移除）时记录，复核恢复时
    # 按此原样复原，避免冻结期间角色/授权被改后恢复成"错身"。
    frozen_role_id = db.Column(db.Integer, db.ForeignKey("roles.id"))
    frozen_dept_id = db.Column(db.Integer, db.ForeignKey("depts.id"))
    frozen_grants = db.Column(db.Text)  # JSON：冻结时该用户有效联系授权点编码列表
    frozen_at = db.Column(db.DateTime)
    # CRM 业务身份：由角色的名字决定（总经理 / 部门经理 / 员工），这两个布尔列
    # 保留为旧库兼容与查询索引（如“找本部门经理”），init-db 会按角色回写。
    # 超管看全部；总经理看全部销售部门；部门经理看本部门；员工只看自己。
    # 仅供兼容与历史查询，新代码不得读取（PK-08，2026-12-08）：判定一律走
    # `domain.context.role_of` 的角色口径或 `depts.leader_id`（PK-03）。
    is_dept_manager = db.Column(db.Boolean, default=False)
    is_general_manager = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.now)
    # 工号（P2-06）：用户侧工号，可空、带索引；与 employees.employee_no 分属两表。
    employee_no = db.Column(db.String(32), index=True)

    dept = db.relationship("Dept", foreign_keys=[dept_id])
    role = db.relationship("Role", foreign_keys=[role_id])
    frozen_role = db.relationship("Role", foreign_keys=[frozen_role_id])
    frozen_dept = db.relationship("Dept", foreign_keys=[frozen_dept_id])

    def set_password(self, password):
        self.password_hash = hash_password(password)

    def check_password(self, password):
        ok, needs_rehash = verify_password(self.password_hash, password)
        if ok and needs_rehash:
            # 由登录/改密路由现有的提交事务持久化，旧哈希不会在模型层另起事务。
            self.password_hash = hash_password(password)
        return ok

    @property
    def is_dept_admin(self):
        """部门经理（旧称部门管理员）：可看本部门账号，能否增删改另由矩阵 dept:edit 决定。"""
        return bool(self.role and self.role.name == DEPT_MANAGER)

    @property
    def can_login(self):
        """只有「启用」（在职）账号允许登录；冻结/停用一律禁止（R6-1/R6-8）。"""
        return (self.status or USER_STATUS_ACTIVE) == USER_STATUS_ACTIVE

    def bump_session_epoch(self):
        """会话纪元 +1：让所有已签发的登录 cookie 立刻失效（R6-1/D72）。"""
        self.session_epoch = int(self.session_epoch or 0) + 1
        return self.session_epoch

    def effective_role_ids(self, now=None):
        """生效角色 id 集：user_roles 启用且未过期的行 ∪ 主角色回退。

        权威判定源是 ``user_roles``；表内无有效行的用户回退 ``role_id``
        （兼容历史数据）。多角色权限取并集，由 ``has_permission`` 实现。
        """
        now = now or datetime.now()
        ids: list[int] = []
        has_rows = False
        for ur in UserRole.query.filter_by(user_id=self.id).all():
            has_rows = True
            if not ur.enabled:
                continue
            if ur.expires_at is not None and ur.expires_at < now:
                continue
            if ur.role_id not in ids:
                ids.append(ur.role_id)
        # user_roles 已有任何行（即使全过期/停用）即视为权威分配，不回退主角色；
        # 完全没有分配行的历史用户才回退 role_id（迁移兼容）。
        if not ids and not has_rows and self.role_id:
            ids.append(self.role_id)
        return ids

    def has_role_assignment(self):
        """是否有过任何显式角色分配行（user_roles）。

        一旦有分配行，``has_permission`` 不再回退旧部门矩阵——显式分配
        即使全部过期/停用，也按「无生效角色」处理，杜绝"空白角色意外
        继承部门矩阵权限"（最小权限）。
        """
        return db.session.query(UserRole.id).filter_by(
            user_id=self.id).first() is not None

    def has_effective_role(self, name, now=None):
        """生效角色中是否包含指定角色名（鉴权统一口径，含主角色回退）。"""
        ids = self.effective_role_ids(now)
        if not ids:
            return False
        return bool(db.session.query(Role.id).filter(
            Role.id.in_(ids), Role.name == name).first() is not None)

    def has_permission(self, module, action="view"):
        """权限判定（角色模型，2026-12-16 评审修复版）。

        - 模块关停（SHENHUI_OFF_MODULES）对所有人无权，超管不豁免；
        - **超管直通只认可生效角色中包含超级管理员**——临时超管过期后
          即时失效，不因主角色名残留而放行；
        - 编辑必须建立在查看之上：view 未开时 edit 一律视为无权；
        - 判定源：``role_permissions``——用户**全部生效角色**（user_roles
          启用且未过期，并集口径）中任一角色 allowed=True 即有权；
        - 用户存在显式角色分配行（user_roles）但当前无生效角色（全部
          过期/停用）→ 按「无权限」处理，**不回退旧矩阵**；
        - 仅当用户从无任何分配行（真正未迁移的历史数据）才回退旧矩阵。
        """
        if not module_enabled(module):
            return False
        role_ids = self.effective_role_ids()
        if role_ids and self.has_effective_role(SUPER_ADMIN):
            return True
        if action != "view" and not self.has_permission(module, "view"):
            return False
        if role_ids:
            rows = RolePermission.query.filter(
                RolePermission.role_id.in_(role_ids),
                RolePermission.module == module,
            ).all()
            if rows:
                return any(r.allowed and r.action == action for r in rows)
        if self.has_role_assignment():
            # 显式分配存在但无生效角色（过期/停用）→ 最小权限，不回退
            return False
        # 回退：从无分配行（迁移前旧数据/旧夹具）→ 旧部门矩阵口径
        p = Permission.query.filter_by(
            dept_id=self.dept_id, module=module, action=action, allowed=True
        ).first()
        return p is not None


@event.listens_for(User.status, "set")
def _bump_session_epoch_on_status_change(target, value, oldvalue, initiator):
    """账号状态变更（启用↔冻结↔停用）即自增会话纪元（R6-1/D72）。

    任何入口（管理员路由、组织同步、服务层）改 ``status`` 都会触发，已登录的
    cookie 下一次请求即被 ``load_user`` 判为失效——不再依赖"在各路由里各写一遍"。
    仅在**值确实变化**时自增：夹具里同值写 ``status="启用"`` 不会误增纪元。
    """
    if isinstance(oldvalue, str) and isinstance(value, str) and value != oldvalue:
        target.session_epoch = int(target.session_epoch or 0) + 1


class Permission(db.Model):
    """权限矩阵：部门 × 模块 × 动作。role_id 保留仅为兼容旧库，不再参与判定。

    【2026-12-16 退役判定】运行时判定已切换为角色模型（RolePermission），
    本表仅在「用户角色尚无任何角色绑定行」时作为回退口径（见 User.has_permission）。
    表与历史数据保留不删（AGENTS §5），后台不再提供矩阵编辑界面。
    """
    __tablename__ = "permissions"
    __table_args__ = (
        db.UniqueConstraint("dept_id", "module", "action", name="uq_dept_module_action"),
    )
    id = db.Column(db.Integer, primary_key=True)
    dept_id = db.Column(db.Integer, db.ForeignKey("depts.id"), nullable=True)
    role_id = db.Column(db.Integer, db.ForeignKey("roles.id"), nullable=True)
    module = db.Column(db.String(32), nullable=False)
    action = db.Column(db.String(16), nullable=False)
    allowed = db.Column(db.Boolean, default=False)

    role = db.relationship("Role")


class RolePermission(db.Model):
    """角色 × 模块 × 动作 权限绑定：``has_permission`` 的判定源（2026-12-16 起）。

    对齐 GoodJob 口径：**权限的唯一配置点是角色**——角色管理页逐项配置并
    「发布权限」；界面开通按模块整开/整关；系统预设角色的基础权限为保护基线
    （不可关闭，提示复制角色后调整）。部门矩阵退役为本表的回退口径。
    """
    __tablename__ = "role_permissions"
    __table_args__ = (
        db.UniqueConstraint("role_id", "module", "action", name="uq_role_module_action"),
    )
    id = db.Column(db.Integer, primary_key=True)
    role_id = db.Column(db.Integer, db.ForeignKey("roles.id"), nullable=False, index=True)
    module = db.Column(db.String(32), nullable=False)
    action = db.Column(db.String(16), nullable=False)
    allowed = db.Column(db.Boolean, default=False, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)
    updated_by = db.Column(db.String(64))

    role = db.relationship("Role")


class UserRole(db.Model):
    """成员 ↔ 角色多对多分配（GoodJob 式「成员授权」，2026-12-16 起）。

    一个成员可同时持有多个角色，权限取**并集**；``User.role_id`` 保留为
    「主角色」（显示兼容与旧代码回退），本表是**权威判定源**：表为空的
    用户回退主角色（兼容历史数据）。临时授权必须填原因与截止时间
    （GoodJob 口径），过期行自动失效。
    """
    __tablename__ = "user_roles"
    __table_args__ = (
        db.UniqueConstraint("user_id", "role_id", name="uq_user_roles_user_role"),
    )
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"),
                        nullable=False, index=True)
    role_id = db.Column(db.Integer, db.ForeignKey("roles.id"), nullable=False, index=True)
    enabled = db.Column(db.Boolean, default=True, nullable=False)
    reason = db.Column(db.String(128))
    expires_at = db.Column(db.DateTime)
    assigned_by = db.Column(db.String(64))
    created_at = db.Column(db.DateTime, default=datetime.now)

    role = db.relationship("Role")


class PermissionGrant(db.Model):
    """授权点：按角色、部门或个人三层粒度开关功能。

    权限码治理（PK-02 / 施工包-权限与数据范围-V1.3 §PK-02）
    ------------------------------------------------------
    - **唯一性**：同一主体（角色/部门/个人）+ 同一权限码只有一行
      （``uq_permission_grant_subject``，由 0002 建立、0012 幂等复核）。
      这条约束是"权限码在库里唯一"的等价落地：`permissions` 表是
      **部门 × 模块 × 动作矩阵**（同一权限码按部门重复出现是合法的），
      不能承载 ``UNIQUE(code)``；权限码真正落库的地方只有本表。
    - **格式**：``ck_permission_grants_code_format`` 限定 ``模块.动作[.范围]``
      （小写 + 下划线，2～3 段），与 `domain.context.CODE_PATTERN` 逐字同源；
      0012 迁移用原生幂等 SQL 建同一条约束。格式合法 ≠ 已登记：判定权限
      永远走 `domain.context.is_valid_code` 的闭集白名单。
    """
    __tablename__ = "permission_grants"
    __table_args__ = (
        db.UniqueConstraint(
            "subject_type", "subject_id", "permission_code",
            name="uq_permission_grant_subject",
        ),
        db.CheckConstraint(
            r"permission_code ~ '^[a-z_]+(\.[a-z_]+){1,2}$'",
            name="ck_permission_grants_code_format",
        ),
        db.Index("ix_permission_grants_code", "permission_code"),
    )
    id = db.Column(db.Integer, primary_key=True)
    subject_type = db.Column(db.String(16), nullable=False)  # role / dept / user
    subject_id = db.Column(db.Integer, nullable=False)
    permission_code = db.Column(db.String(64), nullable=False)
    enabled = db.Column(db.Boolean, nullable=False, default=True)
    expire_at = db.Column(db.DateTime)
    granted_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)
    updated_at = db.Column(
        db.DateTime, default=datetime.now, onupdate=datetime.now
    )

    grantor = db.relationship("User")


class OpLog(db.Model):
    __tablename__ = "op_logs"
    id = db.Column(db.Integer, primary_key=True)
    operator = db.Column(db.String(64), default="系统")
    action = db.Column(db.String(32), nullable=False)
    object_type = db.Column(db.String(32))
    object_id = db.Column(db.String(64))
    detail = db.Column(db.Text)
    ip = db.Column(db.String(64))
    result = db.Column(db.String(16), default="成功")
    created_at = db.Column(db.DateTime, default=datetime.now, index=True)


class ExportLog(db.Model):
    """客户及业务数据导出审计日志，保留 180 天。"""
    __tablename__ = "export_logs"
    __table_args__ = (
        db.Index("ix_export_logs_user_created", "user_id", "created_at"),
    )
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id"), nullable=False
    )
    module = db.Column(db.String(32), nullable=False)
    filter_snapshot = db.Column(db.Text)
    field_scope = db.Column(db.Text)
    row_count = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)

    user = db.relationship("User")


class NotificationLog(db.Model):
    """站内/邮件通知发送日志，支撑重试、已读状态与漏发排查。

    ``channel='inapp'`` 的行本身即待办；``read_at IS NULL`` 表示未读。
    ``channel='email'`` 的行为发送队列/副本，不使用 ``read_at``。
    """
    __tablename__ = "notification_logs"
    __table_args__ = (
        db.Index("ix_notification_logs_user_sent", "user_id", "sent_at"),
        db.Index("ix_notification_logs_user_read", "user_id", "read_at"),
    )
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id"), nullable=False
    )
    channel = db.Column(db.String(16), nullable=False)  # inapp / email
    event = db.Column(db.String(32), nullable=False)
    object_type = db.Column(db.String(32))
    object_id = db.Column(db.String(64))
    status = db.Column(db.String(16), nullable=False, default="pending", index=True)
    sent_at = db.Column(db.DateTime)
    read_at = db.Column(db.DateTime)  # inapp 已读时间；NULL = 未读
    error_message = db.Column(db.Text)
    retry_count = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)

    user = db.relationship("User")


class HealthRuleConfig(db.Model):
    """客户健康度维度规则，可按部门覆盖全局默认值。

    ``dimension`` 是稳定代码，``metric`` 决定评分算法；同一指标可配置多条维度，
    例如两个不同窗口的“重点客户跟进”和“常规客户跟进”。``level`` 行不是评分
    维度，只承载四级分级边界。
    """
    __tablename__ = "health_rule_config"
    __table_args__ = (
        db.UniqueConstraint(
            "dept_id", "dimension", name="uq_health_rule_dept_dimension"
        ),
    )
    id = db.Column(db.Integer, primary_key=True)
    dept_id = db.Column(db.Integer, db.ForeignKey("depts.id"), index=True)
    dimension = db.Column(db.String(32), nullable=False)
    label = db.Column(db.String(64))
    metric = db.Column(db.String(32))
    params = db.Column(db.Text)
    enabled = db.Column(
        db.Boolean, nullable=False, default=True, server_default=db.text("true")
    )
    sort = db.Column(
        db.Integer, nullable=False, default=0, server_default=db.text("0")
    )
    weight = db.Column(db.Numeric(8, 2), nullable=False)
    threshold = db.Column(db.Numeric(8, 2))
    level_boundary = db.Column(db.String(64))
    updated_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)
    updated_at = db.Column(
        db.DateTime, default=datetime.now, onupdate=datetime.now
    )

    dept = db.relationship("Dept")
    updater = db.relationship("User")


class CustomerHealthScore(db.Model):
    """客户健康度每日快照。

    每日任务只为未删除客户写入一条自然日快照。同日重跑覆盖当天行，历史日期
    行不被改写；配置调整只影响之后生成的快照。``config_json`` 保存该客户当时
    实际使用的部门/全局配置，``dimensions_json`` 保存逐维得分、权重和参数。
    """
    __tablename__ = "customer_health_scores"
    __table_args__ = (
        db.UniqueConstraint(
            "customer_id", "calc_date",
            name="uq_customer_health_scores_customer_date",
        ),
        db.Index(
            "ix_customer_health_scores_customer_date",
            "customer_id", "calc_date",
        ),
        db.Index(
            "ix_customer_health_scores_date_level",
            "calc_date", "level",
        ),
    )
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(
        db.Integer,
        db.ForeignKey(
            "customers.id",
            name="fk_customer_health_scores_customer_id",
        ),
        nullable=False,
    )
    score = db.Column(db.Integer, nullable=False)
    level = db.Column(db.String(16), nullable=False)
    dimensions_json = db.Column(db.Text, nullable=False)
    config_json = db.Column(db.Text, nullable=False)
    calc_date = db.Column(db.Date, nullable=False)
    calculated_at = db.Column(
        db.DateTime, nullable=False, default=datetime.now
    )

    customer = db.relationship("Customer")


class CustomerImportJob(db.Model):
    """客户 Excel 批量落库任务。

    任务只记录执行状态和计数；预览内容在任务创建时单独暂存，避免把大 JSON
    放进任务表。``errors_json`` 保存最多 200 条逐行失败原因。
    """
    __tablename__ = "customer_import_jobs"
    __table_args__ = (
        db.Index(
            "ix_customer_import_jobs_user_created",
            "user_id", "created_at",
        ),
        db.Index(
            "ix_customer_import_jobs_status_created",
            "status", "created_at",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey(
            "users.id", name="fk_customer_import_jobs_user_id",
        ),
        nullable=False,
    )
    filename = db.Column(db.String(255))
    status = db.Column(
        db.String(16), nullable=False, default="queued",
        server_default=db.text("'queued'"),
    )
    total_rows = db.Column(
        db.Integer, nullable=False, default=0, server_default=db.text("0"),
    )
    processed_rows = db.Column(
        db.Integer, nullable=False, default=0, server_default=db.text("0"),
    )
    success_rows = db.Column(
        db.Integer, nullable=False, default=0, server_default=db.text("0"),
    )
    failed_rows = db.Column(
        db.Integer, nullable=False, default=0, server_default=db.text("0"),
    )
    errors_json = db.Column(db.Text)
    created_at = db.Column(
        db.DateTime, nullable=False, default=datetime.now,
        server_default=db.func.now(),
    )
    started_at = db.Column(db.DateTime)
    finished_at = db.Column(db.DateTime)

    user = db.relationship("User")


class Attachment(db.Model):
    __tablename__ = "attachments"
    id = db.Column(db.Integer, primary_key=True)
    biz_type = db.Column(db.String(32), nullable=False, index=True)
    biz_id = db.Column(db.Integer, nullable=False)
    original_name = db.Column(db.String(255), nullable=False)
    # 附件简称（P2-12）：可空，列表/看板展示用的短名称。
    short_label = db.Column(db.String(64))
    storage_path = db.Column(db.String(500), nullable=False)
    size = db.Column(db.Integer, default=0)
    mime = db.Column(db.String(128))
    uploader_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    uploader_name = db.Column(db.String(64))
    status = db.Column(db.String(16), default="active")
    created_at = db.Column(db.DateTime, default=datetime.now)

    uploader = db.relationship("User")


# ---------------------------------------------------------------- 客户维护

class Customer(db.Model):
    __tablename__ = "customers"
    __table_args__ = (
        db.CheckConstraint(
            "pool_status = 'private' OR dept_id IS NULL",
            name="ck_customers_pool_status_dept",
        ),
        db.Index(
            "ix_customers_scope",
            "pool_status", "dept_id", "owner_id", "stage",
        ),
        db.Index("ix_customers_region_stage", "region_code", "stage"),
        db.Index(
            "ux_customers_std_name_active",
            "std_name",
            unique=True,
            postgresql_where=db.text("is_deleted = false"),
        ),
        db.Index(
            "ux_customers_tax_no_active",
            "tax_no",
            unique=True,
            postgresql_where=db.text("is_deleted = false AND tax_no IS NOT NULL"),
        ),
    )
    id = db.Column(db.Integer, primary_key=True)
    customer_no = db.Column(db.String(32), nullable=False, unique=True, index=True)
    name = db.Column(db.String(255), nullable=False)
    std_name = db.Column(db.String(255), nullable=False)
    tax_no = db.Column(db.String(32))
    credit_code = db.Column(db.String(32))
    type = db.Column(db.String(32))
    industry = db.Column(db.String(64))
    region = db.Column(db.String(64))
    region_code = db.Column(db.String(32))
    # 市场维度（0029，2026-12-16）：国内 / 国际。录入时按地区自动判国内，
    # 勾选「登记为国际客户」强制国际；国际客户可填国家/地区（地图世界模式聚合用）。
    market = db.Column(db.String(8), nullable=False, server_default="国内",
                       default="国内")
    country = db.Column(db.String(64))
    level = db.Column(db.String(16))
    status = db.Column(db.String(16), default="合作中")
    stage = db.Column(
        db.String(16), nullable=False, default="线索",
        server_default=db.text("'线索'"), index=True,
    )
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    owner_name = db.Column(db.String(64))
    dept_id = db.Column(db.Integer, db.ForeignKey("depts.id"))
    # 业务板块（C1 / 施工单 0010）：与 ``dept_id`` **同源、同事务**同步——
    # 建档/导入/认领/移交/离职交接凡改 dept_id 的地方，同一行 segment 一起改
    # （唯一入口 ``sync_customer_segment``）；释放/锁定只清 dept_id、**不清**本列，
    # 公共池客户仍要能按国内/国外分区。未分类是兜底值（迁移不猜，见 0010）。
    segment = db.Column(
        db.String(16), nullable=False, default=SEGMENT_UNCLASSIFIED,
        server_default=db.text("'未分类'"), index=True,
    )
    address = db.Column(db.String(255))
    remark = db.Column(db.Text)
    # 池状态（V1.3 §5.4/§5.5）：pool_status 是唯一权威，三值 private/public/locked。
    # 旧 pool 只保留 private/public 二值语义，由 before_insert/before_update
    # 从 pool_status 单向双写（locked → public），供仍在读 customer.pool 的老调用方
    # 兼容（AGENTS §6.4：新增字段 + 回填 + 双写/兼容读取，不删旧列）。
    pool = db.Column(db.String(16), default="private", index=True)
    pool_status = db.Column(
        db.String(16), nullable=False,
        server_default=db.text("'private'"), index=True,
    )
    customer_type = db.Column(db.String(16))
    # 认领审批状态：只存 domain.customer_pool 的固定枚举
    # （"" / 待审批 / 已通过 / 已驳回），权威枚举在 CustomerClaim.status；
    # 绝不再承载「总经理锁定」（历史字面量由 normalize_claim_status 转写为
    # pool_status='locked'）。
    claim_status = db.Column(db.String(16), default="")
    # 产品大类（0032，2026-12-16 客户答复 §三-10）：仅作客户池/列表**筛分选项**，
    # 不是成交统计口径（成交口径待合同功能上线后再映射）。值为自由分类文本。
    product_category = db.Column(db.String(64), index=True)
    # 释放原因：表 5-4 的字典编码（domain.customer_pool.RELEASE_REASONS），
    # 不允许自由文本；分区由该编码归类映射，不落物理表（§5.6）。
    release_reason = db.Column(db.String(32))
    # 最近一次释放进入公共池的时间。历史行不回填；锁定/解锁不清，
    # 认领通过转私有后也保留，供历史查询与 R2-10 冷却期判定。
    released_at = db.Column(db.DateTime)
    last_followup_date = db.Column(db.Date)
    last_followup_at = db.Column(db.DateTime)
    last_deal_date = db.Column(db.Date)
    is_deleted = db.Column(
        db.Boolean, nullable=False, default=False,
        server_default=db.false(), index=True,
    )
    deleted_at = db.Column(db.DateTime)
    created_by_id = db.Column(
        db.Integer, db.ForeignKey("users.id"), nullable=True, index=True
    )
    created_at = db.Column(db.DateTime, default=datetime.now)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)

    owner = db.relationship("User", foreign_keys=[owner_id])
    creator = db.relationship("User", foreign_keys=[created_by_id])
    dept = db.relationship("Dept")
    contacts = db.relationship(
        "CustomerContact", back_populates="customer", cascade="all, delete-orphan"
    )
    followups = db.relationship(
        "CustomerFollowup", back_populates="customer", cascade="all, delete-orphan"
    )
    followup_plans = db.relationship(
        "CustomerFollowupPlan", back_populates="customer",
        cascade="all, delete-orphan",
    )
    co_owners = db.relationship(
        "CustomerCoOwner", back_populates="customer", cascade="all, delete-orphan"
    )
    stage_history = db.relationship(
        "CustomerStageHistory", back_populates="customer",
        cascade="all, delete-orphan", order_by="CustomerStageHistory.created_at",
    )
    recycle_candidates = db.relationship(
        "CustomerRecycleCandidate", back_populates="customer",
        cascade="all, delete-orphan", order_by="CustomerRecycleCandidate.created_at",
    )
    # 历史寄样记录（V1.3 §11.5 L911-913「客户详情页按客户 ID 拉取历史寄样记录」）。
    # viewonly=True：样品数据是**只读接入**（L850-851 本系统不发起/不审批），
    # 这条关系只用于客户详情页展示，不参与 flush、不会在客户删除时回写 FK。
    # 排序在读取侧用 id 倒序表达「最新在前」，与台账页口径一致。
    sample_mails = db.relationship(
        "SampleMail", viewonly=True,
        order_by="SampleMail.id.desc()",
    )


def _canonical_tax_no(value):
    """兼容旧调用点：税号口径统一由 domain.masterdata.tax_no_key 提供。"""
    from domain.masterdata import tax_no_key

    return tax_no_key(value)


# ------------------------------------------------------------------ 业务板块
#
# C1 / 施工单 0010：板块唯一来源是**部门**；客户表的 ``segment`` 只是冗余副本，
# 只允许通过下面两个函数写入，避免五个同步点各写一份口径（AGENTS §7.1）。

def normalize_segment(value, default=SEGMENT_UNCLASSIFIED):
    """板块取值归一：只认 国内 / 国外 / 未分类，其余（含 None/空串）回兜底值。

    不抛异常是刻意的：老库行、被手工改脏的行都应退化为「未分类」而不是让页面 500。
    """
    if isinstance(value, str):
        text = value.strip()
        if text in SEGMENT_VALUES:
            return text
    return default


def segment_of_dept(dept):
    """部门对象 → 板块取值（未打标签/无部门 → 未分类）。"""
    return normalize_segment(getattr(dept, "segment", None))


def segment_of_dept_id(dept_id):
    """部门 ID → 板块取值（同上；无部门/查无此部门 → 未分类）。"""
    if not dept_id:
        return SEGMENT_UNCLASSIFIED
    dept = db.session.get(Dept, dept_id)
    return segment_of_dept(dept)


_UNSET = object()


def sync_customer_segment(customer, dept_id=_UNSET):
    """把客户的板块同步成其归属部门的板块（**与 dept_id 同事务**写入）。

    施工单 0010 §二.4 的一句话口径：凡是要改 ``dept_id`` 的地方，同一行
    ``segment`` 一起改。五个同步点（建档 / 导入 / 认领 / 移交 / 离职交接）都调
    本函数，口径不复制。

    释放、锁定只清 ``dept_id``、**不清** ``segment``：公共池客户仍要能按国内/国外
    分区（施工单 §一「释放 / 锁定」一行），所以那两条路径**不调用**本函数。
    """
    target = customer.dept_id if dept_id is _UNSET else dept_id
    customer.segment = segment_of_dept_id(target)
    return customer.segment


@event.listens_for(Customer.pool_status, "set")
def _mark_pool_status_explicit(target, value, oldvalue, initiator):
    """记录"调用方显式赋过 pool_status"（**同值赋值也算**）。

    ``attrs.pool_status.history`` 分辨不出"显式写回原值"和"根本没写"——同值赋值
    不产生 history。而 A2 的兼容路径必须在同一次写入里给出优先级：显式
    ``pool_status`` 永远压过旧 ``pool``。这里用 ``InstanceState.info`` 记一个
    一次性标记，两个 flush 钩子消费后立即 pop。

    钩子内部的赋值（``_assign_pool_status``）带 ``pool_status_internal`` 标记，
    不会被误记成调用方显式写入。
    """
    state = inspect(target)
    if state.info.get("pool_status_internal"):
        return
    state.info["pool_status_explicit"] = True


def _assign_pool_status(target, status):
    """钩子内部写 pool_status：不标记为"调用方显式写入"。"""
    state = inspect(target)
    state.info["pool_status_internal"] = True
    try:
        target.pool_status = status
    finally:
        state.info.pop("pool_status_internal", None)


@event.listens_for(Customer, "before_insert")
def _fill_customer_v13_fields(mapper, connection, target):
    """V1.3 字段双写：新库写入只认 pool_status，旧 pool 单向跟随。

    旧调用方（脚本 / 老夹具）只给 ``credit_code`` / ``pool`` 时在这里换算一次：
    ``pool_status`` 为空（或非法）**且本次没有显式赋值**才回落到旧 ``pool`` 口径；
    显式给了 ``pool_status``（哪怕与旧 ``pool`` 冲突）一律以它为准，绝不反向覆盖
    （D5 的共同根因）。
    """
    from domain.customer_pool import (legacy_pool_value, normalize_claim_status,
                                      normalize_pool_status,
                                      pool_status_from_legacy_pool)
    from domain.masterdata import name_key

    target.std_name = name_key(target.name)
    target.tax_no = _canonical_tax_no(target.tax_no or target.credit_code)
    target.stage = target.stage or "线索"
    state = inspect(target)
    explicit = state.info.pop("pool_status_explicit", False)
    status = normalize_pool_status(target.pool_status)
    if status is None or not explicit:
        # 未显式给 pool_status（或给了非法值）：按旧 pool 口径换算
        status = pool_status_from_legacy_pool(target.pool)
    clean_claim, forced_status = normalize_claim_status(target.claim_status)
    target.claim_status = clean_claim
    if forced_status and not explicit:
        # 历史「总经理锁定」字面量：声明了 pool_status 时以显式值为准，绝不覆盖；
        # 字面量本身仍被上面的清理动作抹掉（永远落不了库）
        status = forced_status
    _assign_pool_status(target, status)
    target.pool = legacy_pool_value(status)
    if target.is_deleted is None:
        target.is_deleted = False


@event.listens_for(Customer, "before_update")
def _sync_customer_v13_fields(mapper, connection, target):
    """名称/税号归一 + pool_status 权威的双写兼容。

    方向是单向的（§5.4/§5.5）：

    * 本次 flush 显式赋过 ``pool_status`` → 它是权威，旧 ``pool`` 跟随它，
      即使旧 ``pool`` 同批写了别的值（显式权威压过旧字段）；
    * 只改了旧 ``pool``（老代码 / 老夹具唯一的写法）→ 接受这一次旧口径输入，
      换算进 ``pool_status``（过渡性兼容路径，不是反向覆盖）；
    * 读到 ``claim_status='总经理锁定'`` 历史字面量 → 一律抹成 ``''``（库里旧行在
      改任何其它字段时也清），并且**只有在本批没有显式 ``pool_status`` 时**才把这次
      写入判为 locked；显式 ``pool_status`` 优先，绝不被字面量覆盖。
    """
    from domain.customer_pool import (legacy_pool_value, normalize_claim_status,
                                      normalize_pool_status,
                                      pool_status_from_legacy_pool)
    from domain.masterdata import name_key

    target.std_name = name_key(target.name)
    target.tax_no = _canonical_tax_no(target.tax_no or target.credit_code)
    state = inspect(target)
    explicit = state.info.pop("pool_status_explicit", False)
    status = normalize_pool_status(target.pool_status)
    if explicit and status is not None:
        pass  # 显式权威值：原样采纳
    elif status is None or state.attrs.pool.history.has_changes():
        # 旧调用方只写 pool（或 pool_status 空/非法）：接受旧口径输入
        status = pool_status_from_legacy_pool(target.pool)
    clean_claim, forced_status = normalize_claim_status(target.claim_status)
    if forced_status:
        # 只要读到历史字面量就必须抹掉（库里的旧行在改任何其它字段时也要清），
        # 但显式给了 pool_status 时，字面量不再改 pool_status。
        target.claim_status = clean_claim
        if not explicit:
            status = forced_status
    _assign_pool_status(target, status)
    target.pool = legacy_pool_value(status)


class CustomerContact(db.Model):
    __tablename__ = "customer_contacts"
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey("customers.id"), nullable=False)
    name = db.Column(db.String(64), nullable=False)
    position = db.Column(db.String(64))
    phone = db.Column(db.String(64))
    email = db.Column(db.String(128))
    is_primary = db.Column(db.Boolean, default=False)
    # 2026-12-16 需求批次：联系人微信与其他联系方式（0032）
    wechat = db.Column(db.String(64))
    other_contact = db.Column(db.String(255))

    customer = db.relationship("Customer", back_populates="contacts")


class CustomerFollowup(db.Model):
    """客户进展记录（V1.3 §八 R5-1/R5-2/R5-5 与 §14 目标字段）。

    §14 目标字段：``id、customer_id、user_id、way、content、next_at、created_at、
    corrected_from``，并建 ``(customer_id, created_at)`` 联合索引（B-8.1）。

    AGENTS §6.4「新增字段 + 回填 + 双写/兼容读取」：旧字段
    （``follow_date`` / ``next_date`` / ``owner_id`` / ``owner_name`` / ``status``）
    **保留不删**，新写入同时维护新旧两套：
      * ``user_id`` 记录**实际提交人**（R5-2；旧 ``owner_id`` 同步写成同一人，
        老读取方看到的口径因此与填写人一致）；
      * ``next_at`` 是「下次跟进时间」（DateTime），旧 ``next_date`` 写它的日期部分；
      * ``corrected_from`` 指向被更正的原始记录，``correction_reason`` 存更正原因
        （R5-5：更正保留原内容与更正原因，原记录不被改写、不物理删除）。
    """

    __tablename__ = "customer_followups"
    __table_args__ = (
        db.Index(
            "ix_customer_followups_customer_created", "customer_id", "created_at"
        ),
    )
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey("customers.id"), nullable=False)
    follow_date = db.Column(db.Date, nullable=False)
    way = db.Column(db.String(32))
    content = db.Column(db.Text)
    next_date = db.Column(db.Date)
    # §14/B-8.1：下次跟进时间的权威列（DateTime）；next_date 保留兼容读取
    next_at = db.Column(db.DateTime)
    # R5-2/§14：实际提交人（不可由表单任选他人）
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), index=True)
    # R5-5/§14：更正链（指向被更正的原始记录）+ 更正原因
    corrected_from = db.Column(
        db.Integer, db.ForeignKey("customer_followups.id"), index=True
    )
    correction_reason = db.Column(db.Text)
    # 旧字段：owner_id / owner_name 是历史「填写人」口径，保留供老读取方兼容
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    owner_name = db.Column(db.String(64))
    # 软删除：跟进是客户关系的痕迹，误删要能查回来，不物理删除
    status = db.Column(db.String(16), default="active")     # active / deleted
    deleted_at = db.Column(db.DateTime)
    deleted_name = db.Column(db.String(64))
    created_at = db.Column(db.DateTime, default=datetime.now)

    customer = db.relationship("Customer", back_populates="followups")
    # user_id 加入后本表有两个指向 users.id 的外键，必须显式指定，否则 ORM 歧义报错
    owner = db.relationship("User", foreign_keys=[owner_id])
    user = db.relationship("User", foreign_keys=[user_id])


class CustomerFollowupPlan(db.Model):
    """客户跟进计划：计划创建、完成、结果沉淀与下次行动计划。"""

    __tablename__ = "customer_followup_plans"
    __table_args__ = (
        db.Index(
            "ix_customer_followup_plans_customer_status",
            "customer_id", "status",
        ),
        db.Index(
            "ix_customer_followup_plans_owner_plan_date",
            "owner_id", "plan_date",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(
        db.Integer, db.ForeignKey("customers.id"), nullable=False
    )
    plan_date = db.Column(db.Date, nullable=False)
    way = db.Column(db.String(32))
    note = db.Column(db.Text)
    owner_id = db.Column(
        db.Integer, db.ForeignKey("users.id"), nullable=False
    )
    status = db.Column(
        db.String(16), nullable=False, default="planned",
        server_default=db.text("'planned'"),
    )
    completed_at = db.Column(db.DateTime)
    result = db.Column(db.Text)
    next_action = db.Column(db.Text)
    created_by_id = db.Column(
        db.Integer, db.ForeignKey("users.id"), nullable=False
    )
    created_at = db.Column(
        db.DateTime, nullable=False, default=datetime.now,
        server_default=db.func.now(),
    )
    updated_at = db.Column(
        db.DateTime, nullable=False, default=datetime.now,
        onupdate=datetime.now, server_default=db.func.now(),
    )

    customer = db.relationship("Customer", back_populates="followup_plans")
    owner = db.relationship("User", foreign_keys=[owner_id])
    creator = db.relationship("User", foreign_keys=[created_by_id])


class CustomerCoOwner(db.Model):
    """客户协办关系：一名客户可有 0～5 名有效协办人。"""
    __tablename__ = "customer_co_owners"
    __table_args__ = (
        db.Index(
            "ux_customer_co_owners_active",
            "customer_id", "user_id",
            unique=True,
            postgresql_where=db.text("status = 'active'"),
        ),
        db.Index("ix_customer_co_owners_user_status", "user_id", "status"),
    )
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(
        db.Integer, db.ForeignKey("customers.id"), nullable=False, index=True
    )
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id"), nullable=False, index=True
    )
    status = db.Column(db.String(16), nullable=False, default="active", index=True)
    added_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    added_at = db.Column(db.DateTime, nullable=False, default=datetime.now)
    removed_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    removed_at = db.Column(db.DateTime)

    customer = db.relationship("Customer", back_populates="co_owners")
    user = db.relationship("User", foreign_keys=[user_id])
    adder = db.relationship("User", foreign_keys=[added_by])
    remover = db.relationship("User", foreign_keys=[removed_by])


class CustomerStageHistory(db.Model):
    """客户阶段流水：只追加，记录变动前后阶段与来源。"""
    __tablename__ = "customer_stage_history"
    __table_args__ = (
        db.Index(
            "ix_customer_stage_history_customer_created",
            "customer_id", "created_at",
        ),
    )
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(
        db.Integer, db.ForeignKey("customers.id"), nullable=False
    )
    from_stage = db.Column(db.String(16))
    to_stage = db.Column(db.String(16), nullable=False)
    source = db.Column(db.String(16), nullable=False, default="manual")
    operator_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    operator_name = db.Column(db.String(64))
    reason = db.Column(db.Text)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)

    customer = db.relationship("Customer", back_populates="stage_history")
    operator = db.relationship("User")


class CustomerRecycleCandidate(db.Model):
    """无成交客户回收候选：定时生成，人工复核释放、延期或改派。"""
    __tablename__ = "customer_recycle_candidates"
    __table_args__ = (
        db.Index(
            "ix_customer_recycle_candidates_customer_review_due",
            "customer_id", "review_result", "due_at",
        ),
    )
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(
        db.Integer, db.ForeignKey("customers.id"), nullable=False, index=True
    )
    trigger_type = db.Column(db.String(32), nullable=False)
    due_at = db.Column(db.DateTime)
    review_result = db.Column(
        db.String(16), nullable=False, default="pending", index=True
    )
    reviewer_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    reviewer_name = db.Column(db.String(64))
    reviewed_at = db.Column(db.DateTime)
    new_deadline = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)

    customer = db.relationship("Customer", back_populates="recycle_candidates")
    reviewer = db.relationship("User")


# ---------------------------------------------------------------- 供应商

class Supplier(db.Model):
    """供应商主数据：采购合同的对方主体，与客户档案同构（唯一数据源）。"""
    __tablename__ = "suppliers"
    __table_args__ = (
        db.UniqueConstraint("supplier_no", name="uq_supplier_no"),
    )
    id = db.Column(db.Integer, primary_key=True)
    supplier_no = db.Column(db.String(32), nullable=False, index=True)
    name = db.Column(db.String(255), nullable=False)
    credit_code = db.Column(db.String(32))
    contact = db.Column(db.String(64))
    phone = db.Column(db.String(64))
    address = db.Column(db.String(255))
    region = db.Column(db.String(64))
    category = db.Column(db.String(64))
    status = db.Column(db.String(16), default="合作中")
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    owner_name = db.Column(db.String(64))
    dept_id = db.Column(db.Integer, db.ForeignKey("depts.id"))
    remark = db.Column(db.Text)
    # 建档来源：手工 / 合同识别 / 合同导入，便于追溯自动建档的记录
    data_source = db.Column(db.String(16), default="手工")
    created_at = db.Column(db.DateTime, default=datetime.now)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)

    owner = db.relationship("User")
    dept = db.relationship("Dept")


class PartyLink(db.Model):
    """客户档案 ↔ 供应商档案的关联：同一家单位既是客户又是供应商时只存一条。

    - 不合并两张表：客户/供应商的编号、责任人、完备度口径本来就不同；
    - 不双向外键：避免循环引用与"两边各存一份"的不一致；
    - 解除关联只删本行，两个档案都保留。
    """
    __tablename__ = "party_links"
    __table_args__ = (
        db.UniqueConstraint("customer_id", "supplier_id", name="uq_party_link"),
    )
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey("customers.id"), nullable=False, index=True)
    supplier_id = db.Column(db.Integer, db.ForeignKey("suppliers.id"), nullable=False, index=True)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    created_name = db.Column(db.String(64))
    created_at = db.Column(db.DateTime, default=datetime.now)

    customer = db.relationship("Customer", backref=db.backref("party_link", uselist=False))
    supplier = db.relationship("Supplier", backref=db.backref("party_link", uselist=False))



class Material(db.Model):
    """物料主数据：M8 MRP 的前置依赖。"""
    __tablename__ = "materials"
    __table_args__ = (
        db.UniqueConstraint("material_no", name="uq_material_no"),
    )
    id = db.Column(db.Integer, primary_key=True)
    material_no = db.Column(db.String(32), nullable=False, index=True)
    name = db.Column(db.String(255), nullable=False)
    spec = db.Column(db.String(128))
    unit = db.Column(db.String(16))
    category = db.Column(db.String(64))
    status = db.Column(db.String(16), default="启用")
    created_at = db.Column(db.DateTime, default=datetime.now)


class AccountSubject(db.Model):
    """会计科目主数据骨架：不碰财务总账，仅作为业务分类口径。"""
    __tablename__ = "account_subjects"
    __table_args__ = (
        db.UniqueConstraint("code", name="uq_account_code"),
    )
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(32), nullable=False, index=True)
    name = db.Column(db.String(128), nullable=False)
    category = db.Column(db.String(32))
    status = db.Column(db.String(16), default="启用")
    created_at = db.Column(db.DateTime, default=datetime.now)


# ---------------------------------------------------------------- 凭证流水（阶段 6）
# 规划：每笔业务动作生成一条不可修改、只能冲销的流水，绝不直接改金额。

class LedgerEntry(db.Model):
    """业务凭证流水：append-only，冲销通过新增反向记录实现，不改原记录。"""
    __tablename__ = "ledger_entries"
    id = db.Column(db.Integer, primary_key=True)
    entry_no = db.Column(db.String(32), nullable=False, unique=True, index=True)
    biz_type = db.Column(db.String(32), nullable=False, index=True)
    biz_id = db.Column(db.Integer, nullable=False)
    direction = db.Column(db.String(8), nullable=False)  # debit 增项 / credit 减项
    amount = db.Column(Money, nullable=False)
    summary = db.Column(db.String(255))
    reverses_id = db.Column(db.Integer, db.ForeignKey("ledger_entries.id"))
    operator_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    operator_name = db.Column(db.String(64))
    created_at = db.Column(db.DateTime, default=datetime.now)

    reverses = db.relationship("LedgerEntry", remote_side=[id])


# ---------------------------------------------------------------- 应收账龄（阶段 8 / M1）
# 规划红线：发票与合同多对多（中间表），开票≠收款，AI 只建议人确认。

# ---------------------------------------------------------------- M3 员工档案
# 规划：员工离职后客户/合同/资料全留下；发放账号按工号与登记部门归属。

class Employee(db.Model):
    """员工档案：含离职交接状态。离职只改状态与交接字段，不删档案、不删其名下业务。"""
    __tablename__ = "employees"
    __table_args__ = (
        db.UniqueConstraint("employee_no", name="uq_employee_no"),
    )
    id = db.Column(db.Integer, primary_key=True)
    employee_no = db.Column(db.String(32), nullable=False, index=True)
    name = db.Column(db.String(64), nullable=False)
    gender = db.Column(db.String(8))
    phone = db.Column(db.String(32))
    email = db.Column(db.String(128))
    id_no = db.Column(db.String(32))
    position = db.Column(db.String(64))
    dept_id = db.Column(db.Integer, db.ForeignKey("depts.id"))
    entry_date = db.Column(db.Date)
    leave_date = db.Column(db.Date)
    status = db.Column(db.String(16), default="在职", index=True)
    # 离职交接：接手人、交接状态、交接说明
    handover_to = db.Column(db.String(64))
    handover_status = db.Column(db.String(16), default="未交接")
    handover_note = db.Column(db.Text)
    remark = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.now)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)

    dept = db.relationship("Dept")


# ---------------------------------------------------------------- M4 统一文件库（专属链接分享）

class FileShare(db.Model):
    """附件专属分享链接：随机 token，可设有效期与提取码；不暴露存储路径。"""
    __tablename__ = "file_shares"
    id = db.Column(db.Integer, primary_key=True)
    token = db.Column(db.String(64), nullable=False, unique=True, index=True)
    attachment_id = db.Column(db.Integer, db.ForeignKey("attachments.id"), nullable=False)
    passcode = db.Column(db.String(16))           # 提取码（可选，明文存，非敏感文件）
    expires_at = db.Column(db.DateTime)
    status = db.Column(db.String(16), default="有效")
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    created_name = db.Column(db.String(64))
    created_at = db.Column(db.DateTime, default=datetime.now)

    attachment = db.relationship("Attachment", backref="shares")


# ---------------------------------------------------------------- 档案管理工作台

class Archive(db.Model):
    """档案管理工作台：档案主记录（文件实体复用通用 Attachment/FileShare）。

    2026-12-16 客户答复 §三-1 起按档案设置可见范围与动作权限：
    * ``visibility``：``private`` 仅本人 / ``dept`` 本部门 / ``all`` 全公司 /
      ``specified`` 指定部门或人员；默认 ``dept`` 与旧口径零收窄。
    * ``visible_dept_ids`` / ``visible_user_ids``：JSON 数组文本，指定范围。
    * ``perm_*``：查看/下载/编辑/删除/生成分享链接各动作的作用域（与 visibility
      同枚举，或 ``inherit`` 继承可见范围）；默认 ``inherit`` 保持旧「能看到即
      可操作」口径。实际判定一律在 ``services/archive_service`` 服务端强制。
    """
    __tablename__ = "archives"
    id = db.Column(db.Integer, primary_key=True)
    archive_no = db.Column(db.String(32), nullable=False, unique=True)
    title = db.Column(db.String(255), nullable=False)
    category = db.Column(db.String(64), index=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), index=True)
    owner_name = db.Column(db.String(64))
    dept_id = db.Column(db.Integer, db.ForeignKey("depts.id"), index=True)
    remark = db.Column(db.Text)
    status = db.Column("status", db.String(16), default="有效", index=True)
    visibility = db.Column(db.String(16), nullable=False, default="baseline", index=True)
    visible_dept_ids = db.Column(db.Text)   # JSON: [dept_id, ...]
    visible_user_ids = db.Column(db.Text)   # JSON: [user_id, ...]
    perm_view = db.Column(db.String(16), nullable=False, default="inherit")
    perm_download = db.Column(db.String(16), nullable=False, default="inherit")
    perm_edit = db.Column(db.String(16), nullable=False, default="inherit")
    perm_delete = db.Column(db.String(16), nullable=False, default="inherit")
    perm_share = db.Column(db.String(16), nullable=False, default="inherit")
    created_at = db.Column(db.DateTime, default=datetime.now, index=True)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)

    owner = db.relationship("User", foreign_keys=[owner_id])
    dept = db.relationship("Dept", foreign_keys=[dept_id])


# ---------------------------------------------------------------- 自定义字段

class CustomField(db.Model):
    """自定义字段定义：业务方在页面上自建的扩展列，不用改表结构。

    biz_type 预留扩展（当前仅 customer 已用）；
    field_key 生成后不再变，值表靠它关联，改标签不影响数据。
    """
    __tablename__ = "custom_fields"
    id = db.Column(db.Integer, primary_key=True)
    biz_type = db.Column(db.String(32), nullable=False, default="customer", index=True)
    field_key = db.Column(db.String(48), nullable=False)
    label = db.Column(db.String(64), nullable=False)
    field_type = db.Column(db.String(16), nullable=False, default="text")
    options_text = db.Column(db.Text)          # 下拉选项，一行一个
    required = db.Column(db.Boolean, default=False)
    show_in_list = db.Column(db.Boolean, default=False)
    sort = db.Column(db.Integer, default=0)
    status = db.Column(db.String(16), default="启用")   # 启用 / 停用
    created_at = db.Column(db.DateTime, default=datetime.now)

    __table_args__ = (
        db.UniqueConstraint("biz_type", "field_key", name="uq_custom_field_key"),
    )

    @property
    def options(self):
        return [x.strip() for x in (self.options_text or "").splitlines() if x.strip()]


class CustomFieldValue(db.Model):
    """自定义字段的值：一条 (字段, 业务记录) 一行，空值不落库。"""
    __tablename__ = "custom_field_values"
    id = db.Column(db.Integer, primary_key=True)
    field_id = db.Column(db.Integer, db.ForeignKey("custom_fields.id"), nullable=False, index=True)
    biz_type = db.Column(db.String(32), nullable=False, default="customer")
    biz_id = db.Column(db.Integer, nullable=False, index=True)
    value = db.Column(db.Text)
    # 结构化值（P2-14）：JSON 文本，与旧 value 共存，新旧读取互不破坏。
    value_json = db.Column(db.Text)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)

    field = db.relationship("CustomField")

    __table_args__ = (
        db.UniqueConstraint("field_id", "biz_id", name="uq_custom_field_value"),
    )


class ProductCategory(db.Model):
    """产品大类选项（2026-12-18）：字段管理独立页签，记录添加人。

    ``customers.product_category`` 仍保存名称文本（旧筛选/导出口径不变）；
    本表是可选项目录：管理员在字段管理维护，业务员登记客户时填写了目录外
    的新值并确认后也会自动加入，``created_by_name`` 记录是谁添加的。
    """
    __tablename__ = "product_categories"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(64), nullable=False, unique=True)
    status = db.Column(db.String(16), nullable=False, default="启用", index=True)
    source = db.Column(db.String(16), nullable=False, default="管理员维护")
    created_by_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    created_by_name = db.Column(db.String(64))
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)
    updated_at = db.Column(
        db.DateTime, nullable=False, default=datetime.now, onupdate=datetime.now)

    created_by = db.relationship("User")


# ---------------------------------------------------------------- CRM：客户资产流转
# 需求一~六：绑定/移交/认领/释放/锁定全部留痕；流水表只增不改，可追溯。

class CustomerTransfer(db.Model):
    """客户绑定流转流水：移交 / 释放 / 认领 / 锁定 / 解锁，一次操作一行。"""
    __tablename__ = "customer_transfers"
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey("customers.id"), nullable=False, index=True)
    from_user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    from_user_name = db.Column(db.String(64))
    to_user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    to_user_name = db.Column(db.String(64))
    operator_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    operator_name = db.Column(db.String(64))
    from_dept_id = db.Column(db.Integer, db.ForeignKey("depts.id"))
    to_dept_id = db.Column(db.Integer, db.ForeignKey("depts.id"))
    action = db.Column(db.String(16), nullable=False)   # transfer / release / claim / lock / unlock
    reason = db.Column(db.Text)
    note = db.Column(db.Text)
    source = db.Column(db.String(16), default="manual")  # manual / agent / import
    created_at = db.Column(db.DateTime, default=datetime.now, index=True)

    customer = db.relationship("Customer")
    from_dept = db.relationship("Dept", foreign_keys=[from_dept_id])
    to_dept = db.relationship("Dept", foreign_keys=[to_dept_id])


class CustomerTransferRequest(db.Model):
    """员工发起的客户移交申请：pending -> approved / rejected / cancelled。

    申请只记录拟移交关系，审批通过前不改客户归属、不写 ``customer_transfers``。
    同一客户只允许一条 pending 申请；数据库部分唯一索引负责并发兜底，服务层
    负责给出可读的业务提示。审批通过后由
    ``customer_transfer_service.transfer`` 在既有归属变更链路中完成客户更新和流水。
    """

    __tablename__ = "customer_transfer_requests"
    __table_args__ = (
        db.Index(
            "ix_customer_transfer_requests_customer_status",
            "customer_id",
            "status",
        ),
        db.Index(
            "ix_customer_transfer_requests_status_created",
            "status",
            "created_at",
        ),
        db.Index(
            "ux_customer_transfer_requests_pending",
            "customer_id",
            unique=True,
            postgresql_where=db.text("status = 'pending'"),
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(
        db.Integer, db.ForeignKey("customers.id"), nullable=False
    )
    applicant_id = db.Column(
        db.Integer, db.ForeignKey("users.id"), nullable=False
    )
    from_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id"), nullable=False
    )
    to_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id"), nullable=False
    )
    reason = db.Column(db.String(32), nullable=False)
    note = db.Column(db.Text)
    status = db.Column(
        db.String(16), nullable=False, default="pending",
        server_default=db.text("'pending'"),
    )
    decided_by_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    decided_at = db.Column(db.DateTime)
    decision_note = db.Column(db.Text)
    created_at = db.Column(
        db.DateTime, nullable=False, default=datetime.now,
        server_default=db.func.now(),
    )
    updated_at = db.Column(
        db.DateTime, nullable=False, default=datetime.now,
        onupdate=datetime.now, server_default=db.func.now(),
    )

    customer = db.relationship("Customer")
    applicant = db.relationship("User", foreign_keys=[applicant_id])
    from_user = db.relationship("User", foreign_keys=[from_user_id])
    to_user = db.relationship("User", foreign_keys=[to_user_id])
    decided_by = db.relationship("User", foreign_keys=[decided_by_id])


class CustomerSavedView(db.Model):
    """当前用户保存的客户列表筛选条件，跨登录、浏览器与进程重启持久化。"""

    __tablename__ = "customer_saved_views"
    __table_args__ = (
        db.UniqueConstraint(
            "user_id", "name", name="uq_customer_saved_views_user_name"
        ),
        db.Index(
            "ix_customer_saved_views_user_updated", "user_id", "updated_at"
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id"), nullable=False
    )
    name = db.Column(db.String(60), nullable=False)
    params = db.Column(db.Text, nullable=False)
    created_at = db.Column(
        db.DateTime, nullable=False, default=datetime.now,
        server_default=db.func.now(),
    )
    updated_at = db.Column(
        db.DateTime, nullable=False, default=datetime.now,
        onupdate=datetime.now, server_default=db.func.now(),
    )

    user = db.relationship("User")


class HandoverBatch(db.Model):
    """离职交接批次快照（R6-7 / D74）。

    在**批次内**生成：把该员工名下客户在交接开始那一刻的数量固化下来，避免交接
    过程中客户被他人认领/移交导致"数字对不上"。部门经理确认后归档。

    计数口径：``customer_count`` = 名下私有客户（批次内快照）；``transferred`` /
    ``released`` / ``unhandled`` 三者之和应等于 ``customer_count``（未处理的含
    失败与未勾选）。``status``：draft → confirmed（部门经理确认归档）。
    """
    __tablename__ = "handover_batches"
    __table_args__ = (
        db.Index("ix_handover_batches_owner_created", "owner_id", "created_at"),
    )
    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    owner_name = db.Column(db.String(64))
    dept_id = db.Column(db.Integer, db.ForeignKey("depts.id"))
    operator_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    operator_name = db.Column(db.String(64))
    reason = db.Column(db.Text)
    customer_count = db.Column(db.Integer, nullable=False, default=0)
    transferred_count = db.Column(db.Integer, nullable=False, default=0)
    released_count = db.Column(db.Integer, nullable=False, default=0)
    unhandled_count = db.Column(db.Integer, nullable=False, default=0)
    status = db.Column(db.String(16), nullable=False, default="draft", index=True)
    confirmed_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    confirmed_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)

    owner = db.relationship("User", foreign_keys=[owner_id])
    dept = db.relationship("Dept")
    operator = db.relationship("User", foreign_keys=[operator_id])
    confirmer = db.relationship("User", foreign_keys=[confirmed_by])
    items = db.relationship(
        "HandoverBatchItem", back_populates="batch", cascade="all, delete-orphan",
        order_by="HandoverBatchItem.id",
    )


class HandoverBatchItem(db.Model):
    """交接批次逐条明细（R6-3「失败条目单独列出原因」的落库载体）。

    ``action``：transfer / release / unhandled；``result``：ok / failed；
    ``reason``：失败原因（接收人不在职、超出数据范围、无继续维护价值等）。
    """
    __tablename__ = "handover_batch_items"
    __table_args__ = (
        db.Index("ix_handover_batch_items_batch", "batch_id", "result"),
    )
    id = db.Column(db.Integer, primary_key=True)
    batch_id = db.Column(
        db.Integer, db.ForeignKey("handover_batches.id"), nullable=False, index=True
    )
    customer_id = db.Column(db.Integer, db.ForeignKey("customers.id"))
    customer_no = db.Column(db.String(32))
    customer_name = db.Column(db.String(255))
    action = db.Column(db.String(16), nullable=False, default="unhandled")
    result = db.Column(db.String(16), nullable=False, default="failed")
    reason = db.Column(db.Text)
    to_user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    to_user_name = db.Column(db.String(64))
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)

    batch = db.relationship("HandoverBatch", back_populates="items")
    customer = db.relationship("Customer")
    to_user = db.relationship("User", foreign_keys=[to_user_id])


class CustomerRelation(db.Model):
    """客户关联：有序客户对只存一条，双向查询同一记录。"""
    __tablename__ = "customer_relations"
    __table_args__ = (
        db.CheckConstraint(
            "customer_a_id < customer_b_id", name="ck_customer_relations_order"
        ),
        db.Index(
            "ux_customer_relations_active_pair",
            "customer_a_id", "customer_b_id",
            unique=True,
            postgresql_where=db.text("status = 'active'"),
        ),
        db.Index("ix_customer_relations_a_status", "customer_a_id", "status"),
        db.Index("ix_customer_relations_b_status", "customer_b_id", "status"),
    )
    id = db.Column(db.Integer, primary_key=True)
    customer_a_id = db.Column(
        db.Integer, db.ForeignKey("customers.id"), nullable=False
    )
    customer_b_id = db.Column(
        db.Integer, db.ForeignKey("customers.id"), nullable=False
    )
    relation_desc = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(16), nullable=False, default="active", index=True)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)
    removed_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    removed_at = db.Column(db.DateTime)

    customer_a = db.relationship("Customer", foreign_keys=[customer_a_id])
    customer_b = db.relationship("Customer", foreign_keys=[customer_b_id])
    creator = db.relationship("User", foreign_keys=[created_by])
    remover = db.relationship("User", foreign_keys=[removed_by])


class CustomerClaim(db.Model):
    """公共池认领审批单：员工认领 → 上级部门经理审批 → 通过绑定/驳回回池。

    R2-2「同一条客户同一时间只允许一个有效认领申请」由部分唯一索引
    ``ux_customer_claims_pending`` 在数据库层兜底（并发窗口靠它拦，服务层
    负责给出业务提示）；索引口径必须与 0004 迁移逐字一致，否则
    ``alembic check`` 会报 diff。
    """
    __tablename__ = "customer_claims"
    __table_args__ = (
        db.Index(
            "ux_customer_claims_pending",
            "customer_id",
            unique=True,
            postgresql_where=db.text("status = 'pending'"),
        ),
    )
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey("customers.id"), nullable=False, index=True)
    claimant_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    claimant_name = db.Column(db.String(64))
    approver_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    approver_name = db.Column(db.String(64))
    status = db.Column(db.String(16), default="pending", index=True)  # pending / approved / rejected
    # 申请人说明：服务层强制不少于 5 字；历史认领单保持 NULL。
    reason = db.Column(db.Text)
    followup_plan = db.Column(db.Text)
    opinion = db.Column(db.Text)
    submitted_at = db.Column(db.DateTime, default=datetime.now)
    approved_at = db.Column(db.DateTime)

    customer = db.relationship("Customer")
    claimant = db.relationship("User", foreign_keys=[claimant_id])
    approver = db.relationship("User", foreign_keys=[approver_id])


class CustomerReleaseRequest(db.Model):
    """客户释放申请表：主负责人申请，部门经理/GM/SUPER 审批。"""

    __tablename__ = "customer_release_requests"
    __table_args__ = (
        db.Index(
            "ux_release_request_pending",
            "customer_id",
            unique=True,
            postgresql_where=db.text("status = 'pending'"),
        ),
        db.Index(
            "ix_release_requests_customer_status", "customer_id", "status"
        ),
        db.Index(
            "ix_release_requests_applicant_status", "applicant_id", "status"
        ),
    )
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(
        db.Integer, db.ForeignKey("customers.id"), nullable=False
    )
    applicant_id = db.Column(
        db.Integer, db.ForeignKey("users.id"), nullable=False
    )
    reason_code = db.Column(db.String(32), nullable=False)
    note = db.Column(db.Text)
    status = db.Column(
        db.String(16), nullable=False, default="pending",
        server_default=db.text("'pending'"),
    )
    approver_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    opinion = db.Column(db.Text)
    created_at = db.Column(
        db.DateTime, nullable=False, default=datetime.now,
        server_default=db.func.now(),
    )
    decided_at = db.Column(db.DateTime)

    customer = db.relationship("Customer")
    applicant = db.relationship("User", foreign_keys=[applicant_id])
    approver = db.relationship("User", foreign_keys=[approver_id])


# ---------------------------------------------------------------- 钉钉 / 外部集成

class ExternalIdMap(db.Model):
    """外部身份映射：unionid / 审批单号等 → 本系统记录，幂等键。"""
    __tablename__ = "external_id_map"
    __table_args__ = (
        db.UniqueConstraint("source", "external_id", "biz_type", name="uq_external_id_map"),
    )
    id = db.Column(db.Integer, primary_key=True)
    source = db.Column(db.String(16), nullable=False, index=True)       # dingtalk / feishu / wecom
    external_id = db.Column(db.String(128), nullable=False)             # unionid 或 process_instance_id
    biz_type = db.Column(db.String(32), nullable=False)                 # employee / sample_mail / dept
    biz_id = db.Column(db.Integer)                                      # 本地记录 id（登录绑定时可为空）
    created_at = db.Column(db.DateTime, default=datetime.now)


class SyncCheckpoint(db.Model):
    """同步游标：每个平台每个任务记录处理到哪、最后一次成功时间。"""
    __tablename__ = "sync_checkpoint"
    __table_args__ = (
        db.UniqueConstraint("source", "job", name="uq_sync_checkpoint"),
    )
    id = db.Column(db.Integer, primary_key=True)
    source = db.Column(db.String(16), nullable=False)
    job = db.Column(db.String(32), nullable=False)
    process_code = db.Column(db.String(128))
    cursor_value = db.Column(db.String(128))
    last_success_at = db.Column(db.DateTime)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)


class SyncLog(db.Model):
    """同步日志：只记摘要，不记密钥与敏感原文。"""
    __tablename__ = "sync_log"
    id = db.Column(db.Integer, primary_key=True)
    source = db.Column(db.String(16), nullable=False, index=True)
    job = db.Column(db.String(32), nullable=False)
    result = db.Column(db.String(16), default="成功")    # 成功 / 失败 / 部分成功
    summary = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.now, index=True)


class SampleMail(db.Model):
    """样品邮寄记录：从钉钉审批流同步，process_instance_id 唯一幂等。

    W6-B（V1.3 §11：表 11-2 / L909 / L911-913 / §14）在本表上补齐：

    * 客户关联：``customer_id``（外键 ``customers.id``）+ **冗余** ``customer_name``
      —— 客户未匹配时允许为空并标 ``link_status='未关联'``，由业务在台账中人工关联
      （L904-905），冗余名称保证未关联时仍可检索（L911-912）；
    * 申请人原文（``applicant_name`` / ``applicant_dept``）与起止时间
      （``started_at`` / ``finished_at``）—— 起止时间此前**从不写入**（D78）；
    * 审批状态中文枚举（``approval_status``，表 11-2「审批状态」行）与
      来源更新时间 ``source_updated_at``（L909 幂等判重依据）；
    * 字段缺失标注 ``field_missing``（L903「留空并在记录上标注」）；
    * 明细子表见 :class:`SampleExpressItem`（L912「一单多样品」）。

    表名保持 ``sample_mails``：AGENTS §6.4 禁止直接改名；§14 的 ``sample_express``
    是目标模型名，改名留待后续专项（审计「表名与 §14 目标不一致」行已登记）。
    旧列 ``status``（待确认/已确认/作废）语义不变，勿与新列 ``approval_status`` 混用。
    """
    __tablename__ = "sample_mails"
    __table_args__ = (
        db.UniqueConstraint("process_instance_id", name="uq_sample_mail_instance"),
        db.Index("ix_sample_mails_approval_status", "approval_status"),
        db.Index("ix_sample_mails_link_status", "link_status"),
        db.Index("ix_sample_mails_started_at", "started_at"),
    )
    id = db.Column(db.Integer, primary_key=True)
    process_instance_id = db.Column(db.String(128), nullable=False, index=True)
    process_code = db.Column(db.String(128))
    applicant_unionid = db.Column(db.String(128))
    employee_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    dept_id = db.Column(db.Integer, db.ForeignKey("depts.id"))
    # 客户关联（表 11-2 客户名称行 + L911-912「客户关联字段存客户 ID 与冗余名称」）
    customer_id = db.Column(db.Integer, db.ForeignKey("customers.id"), index=True)
    customer_name = db.Column(db.String(255))
    # 客户税号（P2-02）：冗余列，客户未匹配时由台账人工补录，可空。
    customer_tax_no = db.Column(db.String(64))
    # 申请人原文：与员工表关联用于按人统计，未匹配到账号时仍保留原文
    applicant_name = db.Column(db.String(64))
    applicant_dept = db.Column(db.String(64))
    sample_name = db.Column(db.String(255))
    receiver = db.Column(db.String(64))
    receiver_phone = db.Column(db.String(32))
    address = db.Column(db.String(255))
    carrier = db.Column(db.String(64))
    tracking_no = db.Column(db.String(64))
    mail_date = db.Column(db.Date)
    status = db.Column(db.String(16), default="待确认", index=True)   # 待确认 / 已确认 / 作废
    dingtalk_status = db.Column(db.String(16))                        # COMPLETED / TERMINATED
    # 审批状态中文枚举：审批中 / 已通过 / 已拒绝 / 已撤销 / 已终止 / 未知
    approval_status = db.Column(db.String(16))
    # 跟单状态与备注（P2-03）：可空，与审批状态 approval_status 语义分离。
    followup_status = db.Column(db.String(32))
    followup_note = db.Column(db.Text)
    # 2026-12-16 需求批次：来源标注（钉钉同步/手工添加），存量回填钉钉同步；
    # followup_terminal 标记样品测试是否已终结（终结后停止状态提醒）。
    source = db.Column(db.String(16), nullable=False, default="钉钉同步", index=True)
    followup_terminal = db.Column(db.Boolean, nullable=False, default=False)
    # 客户关联标记：未关联 / 已关联（表 11-2 客户名称行「匹配不上标注未关联」）
    link_status = db.Column(
        db.String(16), nullable=False, default="未关联",
        server_default=db.text("'未关联'"),
    )
    field_missing = db.Column(db.Text)                                 # 缺失字段标注（L903）
    started_at = db.Column(db.DateTime)                                # 审批发起时间
    finished_at = db.Column(db.DateTime)                               # 审批完成时间
    # 来源更新时间：L909「以实例 ID 与更新时间做幂等」的比对基准
    source_updated_at = db.Column(db.DateTime, index=True)
    submitted_at = db.Column(db.DateTime)
    approved_at = db.Column(db.DateTime)
    raw_form = db.Column(db.Text)                                      # 原始表单 JSON 快照
    created_at = db.Column(db.DateTime, default=datetime.now)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)

    employee = db.relationship("User")
    dept = db.relationship("Dept")
    customer = db.relationship("Customer", viewonly=True)
    items = db.relationship(
        "SampleExpressItem", back_populates="express", viewonly=False,
        cascade="all, delete-orphan", order_by="SampleExpressItem.id",
    )


class SampleExpressItem(db.Model):
    """寄样明细子表（V1.3 §11.5 L912、§14 目标模型 ``sample_express_items``）。

    表 11-2「样品名称与数量」要求**支持多行明细**（一单多样品），故明细行单独建表；
    ``express_id`` 指向 :class:`SampleMail`，随主记录删除（delete-orphan）。
    """
    __tablename__ = "sample_express_items"
    id = db.Column(db.Integer, primary_key=True)
    express_id = db.Column(
        db.Integer, db.ForeignKey("sample_mails.id"), nullable=False, index=True,
    )
    product_name = db.Column(db.String(255))
    qty = db.Column(db.Numeric(12, 2))
    unit = db.Column(db.String(16))
    created_at = db.Column(db.DateTime, default=datetime.now)

    express = db.relationship("SampleMail", back_populates="items")

    @property
    def qty_label(self):
        """数量展示文本：去掉 Decimal 的尾随零（2.00 → 2，1.50 → 1.5）。"""
        if self.qty is None:
            return ""
        from decimal import Decimal

        return format(Decimal(self.qty).normalize(), "f")


class SampleCommunication(db.Model):
    """样品沟通记录（2026-12-16 需求批次 §三-2）。

    每条记录挂在样品主记录上，存沟通内容、操作人与时间；样品测试终结后
    不再产生状态提醒，但沟通记录本身只增不改，供监督办理进度追溯。
    """
    __tablename__ = "sample_communications"
    id = db.Column(db.Integer, primary_key=True)
    sample_id = db.Column(
        db.Integer, db.ForeignKey("sample_mails.id"), nullable=False, index=True
    )
    content = db.Column(db.Text, nullable=False)
    operator_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    operator_name = db.Column(db.String(64))
    created_at = db.Column(db.DateTime, default=datetime.now, index=True)

    sample = db.relationship("SampleMail", backref="communications")
    operator = db.relationship("User")


class SampleReconcileLog(db.Model):
    """样品快递完整性对账与补数记录（V1.3 L873-876）。

    每日对比**最近 7 天**数据完整性：远端应拉取数、本地已有数、补拉成功数、
    仍缺失的实例 ID（``missing_ids`` 存 JSON 数组，供人工重试，L876）、未关联客户数
    与字段缺失数；差异写本表（``/samples/reconcile`` 可查看与重试）。
    ``status``：成功 / 部分失败 / 失败。
    """
    __tablename__ = "sample_reconcile_logs"
    id = db.Column(db.Integer, primary_key=True)
    window_start = db.Column(db.DateTime, nullable=False)
    window_end = db.Column(db.DateTime, nullable=False)
    days = db.Column(db.Integer, nullable=False, default=7)
    remote_count = db.Column(db.Integer, nullable=False, default=0)
    local_count = db.Column(db.Integer, nullable=False, default=0)
    filled_count = db.Column(db.Integer, nullable=False, default=0)   # 补拉成功数
    missing_count = db.Column(db.Integer, nullable=False, default=0)  # 对账时仍缺的条数
    failed_count = db.Column(db.Integer, nullable=False, default=0)   # 补拉失败条数
    unmatched_count = db.Column(db.Integer, nullable=False, default=0)
    missing_field_count = db.Column(db.Integer, nullable=False, default=0)
    missing_ids = db.Column(db.Text)                                  # JSON：应拉未拉的实例 ID
    status = db.Column(db.String(16), nullable=False, default="成功")
    detail = db.Column(db.Text)
    retry_count = db.Column(db.Integer, nullable=False, default=0)
    retried_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=datetime.now, index=True)


# ---------------------------------------------------------------- 智能体审计

class AiConversation(db.Model):
    """智能体会话：记录发起时的权限快照，只存摘要不存密钥/完整原文。"""
    __tablename__ = "ai_conversations"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    user_role = db.Column(db.String(32))
    dept_id = db.Column(db.Integer)
    question = db.Column(db.Text)
    answer_summary = db.Column(db.Text)
    visible_scope = db.Column(db.String(255))
    created_at = db.Column(db.DateTime, default=datetime.now, index=True)

    user = db.relationship("User")


class AiAction(db.Model):
    """智能体操作：写操作预览/确认/结果全量留痕。"""
    __tablename__ = "ai_actions"
    id = db.Column(db.Integer, primary_key=True)
    conversation_id = db.Column(db.Integer, db.ForeignKey("ai_conversations.id"), nullable=False, index=True)
    action = db.Column(db.String(32))
    customer_id = db.Column(db.Integer, db.ForeignKey("customers.id"))
    from_user_id = db.Column(db.Integer)
    to_user_id = db.Column(db.Integer)
    preview = db.Column(db.Text)
    confirmed = db.Column(db.Boolean, default=False)
    result = db.Column(db.String(32))
    operator_id = db.Column(db.Integer)
    created_at = db.Column(db.DateTime, default=datetime.now)

    conversation = db.relationship("AiConversation")


# ------------------------------------------------- 智能助手「手动保存」历史会话（2026-12-18）

class AiChatSession(db.Model):
    """用户手动保存的智能助手历史会话。

    默认聊天不落库；只有用户在聊天窗口显式点「保存对话」才写入本表。
    历史会话仅 ``user_id`` 本人可见，删除采用逻辑删除（``is_deleted``）。
    与此前未启用的 ``ai_conversations`` 审计表相互独立，避免破坏既有结构。
    """
    __tablename__ = "ai_chat_sessions"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    title = db.Column(db.String(120), nullable=False)
    is_deleted = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)
    updated_at = db.Column(
        db.DateTime, nullable=False, default=datetime.now, onupdate=datetime.now)

    user = db.relationship("User")
    messages = db.relationship(
        "AiChatMessage", back_populates="session",
        cascade="all, delete-orphan", order_by="AiChatMessage.id")

    __table_args__ = (
        db.Index("ix_ai_chat_sessions_user_updated", "user_id", "updated_at"),
    )


class AiChatMessage(db.Model):
    """手动保存会话里的一条用户/助手消息（按时间顺序追加）。"""
    __tablename__ = "ai_chat_messages"
    id = db.Column(db.Integer, primary_key=True)
    session_id = db.Column(
        db.Integer,
        db.ForeignKey("ai_chat_sessions.id", ondelete="CASCADE"),
        nullable=False,
    )
    role = db.Column(db.String(16), nullable=False)   # user / assistant
    content = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)

    session = db.relationship("AiChatSession", back_populates="messages")

    __table_args__ = (
        db.Index("ix_ai_chat_messages_session", "session_id", "id"),
    )
