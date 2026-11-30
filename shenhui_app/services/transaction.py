"""显式事务边界（阶段 5）：关键多表写入用事务包裹，保证原子性。

用法：
    from services.transaction import atomic
    with atomic():
        db.session.add(a)
        db.session.add(b)
    # 成功自动 commit，异常自动 rollback

Flask-SQLAlchemy 的 db.session 本身有请求级事务，但多个业务动作需要
"要么全成要么全败"时，用 atomic 显式圈定边界，避免半截写入。
"""
from contextlib import contextmanager

from extensions import db


@contextmanager
def atomic():
    try:
        yield db.session
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
