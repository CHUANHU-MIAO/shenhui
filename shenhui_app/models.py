"""数据模型：底座表 + 首期三业务表 + 通用附件表。
业务数据入库，实体文件入盘；附件通过 biz_type/biz_id 与业务解耦。
"""
from datetime import date, datetime

from flask_login import UserMixin
from werkzeug.security import generate_password_hash, check_password_hash

from extensions import db
from config import SUPER_ADMIN, DEPT_ADMIN


# ---------------------------------------------------------------- 设置

class Setting(db.Model):
    __tablename__ = "settings"
    key = db.Column(db.String(64), primary_key=True)
    value = db.Column(db.Text)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)


def get_setting(key, default=None):
    try:
        row = Setting.query.filter_by(key=key).first()
    except RuntimeError:
        # 无应用上下文（如独立脚本直接调用）时返回默认值
        return default
    if row is None or row.value is None:
        return default
    return row.value


def set_setting(key, value):
    row = db.session.get(Setting, key)
    if row is None:
        row = Setting(key=key, value=str(value) if value is not None else None)
        db.session.add(row)
    else:
        row.value = str(value) if value is not None else None
    return row


# ---------------------------------------------------------------- 底座

class Dept(db.Model):
    __tablename__ = "depts"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(64), nullable=False, unique=True)
    parent_id = db.Column(db.Integer, db.ForeignKey("depts.id"), nullable=True)
    sort = db.Column(db.Integer, default=0)
    status = db.Column(db.String(16), default="启用")

    children = db.relationship("Dept", remote_side=[id], backref="parent")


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
    status = db.Column(db.String(16), default="启用")
    created_at = db.Column(db.DateTime, default=datetime.now)

    dept = db.relationship("Dept")
    role = db.relationship("Role")

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        try:
            return check_password_hash(self.password_hash, password)
        except Exception:
            return False

    @property
    def is_dept_admin(self):
        return bool(self.role and self.role.name == DEPT_ADMIN)

    def has_permission(self, module, action="view"):
        """权限按部门判定：部门矩阵行决定该部门所有人的模块权限；超管直通。"""
        if self.role and self.role.name == SUPER_ADMIN:
            return True
        if not self.dept_id:
            return False
        p = Permission.query.filter_by(
            dept_id=self.dept_id, module=module, action=action, allowed=True
        ).first()
        return p is not None


class Permission(db.Model):
    """权限矩阵：部门 × 模块 × 动作。role_id 保留仅为兼容旧库，不再参与判定。"""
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


class Attachment(db.Model):
    __tablename__ = "attachments"
    id = db.Column(db.Integer, primary_key=True)
    biz_type = db.Column(db.String(32), nullable=False, index=True)
    biz_id = db.Column(db.Integer, nullable=False)
    original_name = db.Column(db.String(255), nullable=False)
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
    id = db.Column(db.Integer, primary_key=True)
    customer_no = db.Column(db.String(32), nullable=False, unique=True, index=True)
    name = db.Column(db.String(255), nullable=False)
    credit_code = db.Column(db.String(32))
    type = db.Column(db.String(32))
    industry = db.Column(db.String(64))
    region = db.Column(db.String(64))
    level = db.Column(db.String(16))
    status = db.Column(db.String(16), default="合作中")
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    owner_name = db.Column(db.String(64))
    dept_id = db.Column(db.Integer, db.ForeignKey("depts.id"))
    address = db.Column(db.String(255))
    remark = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.now)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)

    owner = db.relationship("User")
    dept = db.relationship("Dept")
    contracts = db.relationship("Contract", back_populates="customer")
    contacts = db.relationship(
        "CustomerContact", back_populates="customer", cascade="all, delete-orphan"
    )
    followups = db.relationship(
        "CustomerFollowup", back_populates="customer", cascade="all, delete-orphan"
    )


class CustomerContact(db.Model):
    __tablename__ = "customer_contacts"
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey("customers.id"), nullable=False)
    name = db.Column(db.String(64), nullable=False)
    position = db.Column(db.String(64))
    phone = db.Column(db.String(64))
    email = db.Column(db.String(128))
    is_primary = db.Column(db.Boolean, default=False)

    customer = db.relationship("Customer", back_populates="contacts")


class CustomerFollowup(db.Model):
    __tablename__ = "customer_followups"
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey("customers.id"), nullable=False)
    follow_date = db.Column(db.Date, nullable=False)
    way = db.Column(db.String(32))
    content = db.Column(db.Text)
    next_date = db.Column(db.Date)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    owner_name = db.Column(db.String(64))
    created_at = db.Column(db.DateTime, default=datetime.now)

    customer = db.relationship("Customer", back_populates="followups")
    owner = db.relationship("User")


# ---------------------------------------------------------------- 合同

class Contract(db.Model):
    __tablename__ = "contracts"
    id = db.Column(db.Integer, primary_key=True)
    contract_no = db.Column(db.String(32), nullable=False, unique=True, index=True)
    name = db.Column(db.String(255), nullable=False)
    customer_id = db.Column(db.Integer, db.ForeignKey("customers.id"))
    counterparty = db.Column(db.String(255))
    type = db.Column(db.String(32))
    amount = db.Column(db.Float, default=0)
    sign_date = db.Column(db.Date)
    start_date = db.Column(db.Date)
    end_date = db.Column(db.Date, index=True)
    status = db.Column(db.String(16), default="pending", index=True)
    region = db.Column(db.String(64))
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    owner_name = db.Column(db.String(64))
    dept_id = db.Column(db.Integer, db.ForeignKey("depts.id"))
    remark = db.Column(db.Text)
    # AI 识别出的、不在标准字段内的补充信息（JSON 文本）
    extra_info = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.now)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)

    customer = db.relationship("Customer", back_populates="contracts")
    owner = db.relationship("User")
    dept = db.relationship("Dept")
    status_logs = db.relationship(
        "ContractStatusLog", back_populates="contract", cascade="all, delete-orphan"
    )

    @property
    def remaining_days(self):
        if not self.end_date:
            return None
        return (self.end_date - date.today()).days

    @property
    def display_status(self):
        if self.status == "pending":
            return "待签署"
        if self.status == "archived":
            return "已归档"
        if self.status == "terminated":
            return "已终止"
        r = self.remaining_days
        if r is None:
            return "履行中"
        if r < 0:
            return "已到期"
        if r <= 7:
            return "待续签"
        if r <= 30:
            return "临期"
        return "履行中"


class ContractStatusLog(db.Model):
    __tablename__ = "contract_status_logs"
    id = db.Column(db.Integer, primary_key=True)
    contract_id = db.Column(db.Integer, db.ForeignKey("contracts.id"), nullable=False)
    from_status = db.Column(db.String(16))
    to_status = db.Column(db.String(16), nullable=False)
    operator_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    operator_name = db.Column(db.String(64))
    created_at = db.Column(db.DateTime, default=datetime.now)

    contract = db.relationship("Contract", back_populates="status_logs")


# ---------------------------------------------------------------- 时效档案

class ExpiryItem(db.Model):
    __tablename__ = "expiry_items"
    id = db.Column(db.Integer, primary_key=True)
    item_no = db.Column(db.String(32), nullable=False, unique=True, index=True)
    name = db.Column(db.String(255), nullable=False)
    category = db.Column(db.String(64), nullable=False)
    issuer = db.Column(db.String(255))
    issue_date = db.Column(db.Date)
    expiry_date = db.Column(db.Date, index=True)
    dept_id = db.Column(db.Integer, db.ForeignKey("depts.id"))
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    owner_name = db.Column(db.String(64))
    status = db.Column(db.String(16), default="有效")
    remark = db.Column(db.Text)
    # 换证 / 年审的申报说明：AI 辅助申报的输入之一（轻量迁移，老库自动补列）
    apply_note = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.now)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)

    dept = db.relationship("Dept")
    owner = db.relationship("User")

    @property
    def remaining_days(self):
        if not self.expiry_date:
            return None
        return (self.expiry_date - date.today()).days

    @property
    def level(self):
        if self.status == "已作废":
            return "void"
        if not self.expiry_date:
            return "longterm"
        r = self.remaining_days
        if r < 0:
            return "expired"
        try:
            w1 = int(get_setting("remind_w1", "10"))
            w2 = int(get_setting("remind_w2", "3"))
        except (TypeError, ValueError):
            w1, w2 = 10, 3
        if r <= w2:
            return "urgent"
        if r <= w1:
            return "warn"
        if r <= 30:
            return "near"
        return "normal"


LEVEL_LABELS = {
    "expired": "已过期",
    "urgent": "紧急",
    "warn": "预警",
    "near": "临期",
    "normal": "正常",
    "longterm": "长期",
    "void": "已作废",
}


class ReminderLog(db.Model):
    __tablename__ = "reminder_logs"
    __table_args__ = (
        db.UniqueConstraint(
            "biz_type", "biz_id", "window", "send_date", name="uq_reminder_once"
        ),
    )
    id = db.Column(db.Integer, primary_key=True)
    biz_type = db.Column(db.String(32), nullable=False)
    biz_id = db.Column(db.Integer, nullable=False)
    window = db.Column(db.String(16), nullable=False)
    channel = db.Column(db.String(16), default="mail")
    recipients = db.Column(db.String(255))
    send_date = db.Column(db.Date, nullable=False)
    sent_at = db.Column(db.DateTime, default=datetime.now)
    result = db.Column(db.String(16), default="成功")
