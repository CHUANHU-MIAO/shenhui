"""M3 领域规则：员工在职/离职交接与账号发放口径。纯 Python。"""
from datetime import date

EMPLOYEE_STATUS = ["在职", "离职"]
HANDOVER_STATUS = ["未交接", "交接中", "已交接"]
# 发放账号固定使用员工角色，不授予管理身份（领域层不依赖 config，字面量写死）
ISSUE_ACCOUNT_ROLE = "员工"
ISSUE_ACCOUNT_PASSWORD = "123456"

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
