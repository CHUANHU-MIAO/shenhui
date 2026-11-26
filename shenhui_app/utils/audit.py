"""统一操作日志：谁、何时、对什么、做了什么、结果如何。"""
from flask import has_request_context, request
from flask_login import current_user

from extensions import db
from models import OpLog


def write_log(action, object_type=None, object_id=None, detail=None, result="成功",
              operator=None, ip=None):
    if operator is None:
        operator = "系统"
        if has_request_context() and current_user.is_authenticated:
            operator = current_user.real_name or current_user.username
    if ip is None:
        ip = request.remote_addr if has_request_context() else "本机"
    log = OpLog(
        operator=operator,
        action=action,
        object_type=object_type,
        object_id=str(object_id) if object_id is not None else None,
        detail=detail,
        ip=ip,
        result=result,
    )
    db.session.add(log)
    return log
