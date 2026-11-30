"""M3 领域规则：员工在职/离职交接、印章编号与用章状态。纯 Python。"""
from datetime import date

EMPLOYEE_STATUS = ["在职", "离职"]
HANDOVER_STATUS = ["未交接", "交接中", "已交接"]
SEAL_STATUS = ["在库", "借出", "停用"]
USE_STATUS = ["借出", "已归还", "已作废"]

# 离职交接清单：这些是"人走了资料要留下"的关键项
HANDOVER_CHECKLIST = [
    "名下客户档案",
    "名下合同与附件",
    "进行中的应收/收款",
    "时效文件与证照原件",
    "系统账号权限",
]


def next_employee_no(existing_numbers):
    prefix = "YG-"
    nums = []
    for no in existing_numbers:
        if no and no.startswith(prefix) and no[len(prefix):].isdigit():
            nums.append(int(no[len(prefix):]))
    return f"{prefix}{(max(nums) + 1) if nums else 1:04d}"


def next_seal_no(existing_numbers):
    prefix = "YZ-"
    nums = []
    for no in existing_numbers:
        if no and no.startswith(prefix) and no[len(prefix):].isdigit():
            nums.append(int(no[len(prefix):]))
    return f"{prefix}{(max(nums) + 1) if nums else 1:04d}"


def next_use_no(existing_numbers):
    prefix = "YY-"
    nums = []
    for no in existing_numbers:
        if no and no.startswith(prefix) and no[len(prefix):].isdigit():
            nums.append(int(no[len(prefix):]))
    return f"{prefix}{(max(nums) + 1) if nums else 1:04d}"


def handover_complete(status, to_whom, note=""):
    """离职交接是否完成：状态=已交接 且 有接手人。"""
    return status == "已交接" and bool((to_whom or "").strip())


def leave_summary(status, leave_date, handover_status, to_whom):
    """离职档案的风险提示，供页面显示。"""
    if status != "离职":
        return None
    if handover_complete(handover_status, to_whom):
        return "已离职并完成交接"
    return "已离职但交接未完成：客户/合同/资料需确认接手人"


def is_seal_available(seal_status):
    return seal_status == "在库"


def use_status_for(return_date, cancelled=False):
    """用章状态：作废优先；有归还日=已归还；否则借出。"""
    if cancelled:
        return "已作废"
    if return_date:
        return "已归还"
    return "借出"
