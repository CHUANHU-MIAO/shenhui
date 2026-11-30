"""数据视图层：实时汇总，不存冗余字段（数据同源）。

规划核心：合同的"已开票/已收款/应收余额"不建字段，用视图实时算，
永不对账。视图定义在 finance.py，由 cli/db_init.py 在 init-db 时重建。
"""
from views.finance import VIEW_SQL, create_views

__all__ = ["VIEW_SQL", "create_views"]
