"""客户逻辑删除用例（V1.3 R1-10 / D17 写路径）。

删除只允许修改客户的两个删除标记字段，并追加一条操作日志：

* 不物理删除客户，不清理协办、关联、跟进、阶段流水等历史数据；
* 原因去首尾空白后必填，最长 200 字；
* 服务内只 ``flush``，事务提交由调用方（路由）负责。
"""
from datetime import datetime

from extensions import db
from utils.audit import write_log

MAX_REASON_LENGTH = 200
ACTION_DELETE = "删除"
OBJECT_TYPE = "客户"


class CustomerDeleteError(Exception):
    """客户逻辑删除的业务校验失败，由表现层转为页面提示。"""


def _actor_name(actor):
    return (getattr(actor, "real_name", "") or
            getattr(actor, "username", "") or "系统")


def soft_delete_customer(customer, actor, reason):
    """标记客户为已删除并写操作日志，不提交事务。

    调用方必须先完成权限校验。这里仍拒绝已删除客户，避免重复删除产生多条
    删除日志；原因校验发生在任何字段赋值之前，失败时不产生数据库写入。
    """
    if customer is None:
        raise CustomerDeleteError("客户不存在或不可删除")
    if customer.is_deleted:
        raise CustomerDeleteError("该客户已逻辑删除，不能重复删除")

    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise CustomerDeleteError("请填写客户删除原因")
    if len(clean_reason) > MAX_REASON_LENGTH:
        raise CustomerDeleteError(
            f"客户删除原因不能超过 {MAX_REASON_LENGTH} 字")

    operator = _actor_name(actor)
    customer.is_deleted = True
    customer.deleted_at = datetime.now()
    write_log(
        ACTION_DELETE,
        OBJECT_TYPE,
        customer.customer_no,
        f"原因:{clean_reason};操作人:{operator}",
        operator=operator,
    )
    db.session.flush()
    return customer
