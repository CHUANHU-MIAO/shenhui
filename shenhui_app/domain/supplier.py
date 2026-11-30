"""供应商域规则：纯 Python，无数据库/HTTP 依赖。

- 编号生成：GYS-年-0001
- 状态归一：脏值落到默认"合作中"
"""
from datetime import date

SUPPLIER_STATUS = ("合作中", "潜在供应商", "已终止")
SUPPLIER_STATUS_DEFAULT = "合作中"


def next_supplier_no(existing_numbers, today=None):
    today = today or date.today()
    prefix = f"GYS-{today.year}-"
    nums = []
    for no in existing_numbers:
        if no and no.startswith(prefix):
            tail = no[len(prefix):]
            if tail.isdigit():
                nums.append(int(tail))
    return f"{prefix}{max(nums) + 1 if nums else 1:04d}"


def default_status(status):
    value = (status or "").strip()
    return value if value in SUPPLIER_STATUS else SUPPLIER_STATUS_DEFAULT
