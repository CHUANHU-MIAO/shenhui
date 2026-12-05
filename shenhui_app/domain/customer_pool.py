"""公共客户池纯领域规则（V1.3 §5.4 / §5.5 / §5.6，表 5-4）。

本模块不碰数据库、不碰 HTTP、不 import models/flask——只做三件事：

1. **池状态**：``private / public / locked`` 三值（§5.4）。三值互斥，
   由 ``customers.pool_status`` 单独承载；旧 ``pool``（private/public 二值）
   与 ``claim_status`` 都不再表达池状态。
2. **释放原因字典**：表 5-4 的 10 个编码逐字照抄，含中文名、「是否属有需求
   未成交」与分区归属。公共池分区**不落物理表**，由本模块把原因归类映射成
   视图筛选条件（§5.6）。
3. **状态机与必填校验**：合法转移集合 + R2-8「强制记录释放原因，否则不允许
   提交」。

约定（供服务层/迁移引用）：

* ``pool_status`` 是唯一权威；旧 ``pool`` 只保留 private/public 二值语义，
  由 :func:`legacy_pool_value` 单向映射（locked 归入 public），供仍在读
  ``customer.pool`` 的老调用方兼容（AGENTS §6.4）。
* ``claim_status`` **只**表达认领审批状态，绝不再承载「总经理锁定」。
  历史字面量由 :func:`normalize_claim_status` 识别并转写为
  ``pool_status='locked'``（迁移与服务层共用同一口径）。
"""

# ---------------------------------------------------------------------------
# 池状态（V1.3 §5.4）
# ---------------------------------------------------------------------------

PRIVATE = "private"
PUBLIC = "public"
LOCKED = "locked"

POOL_STATUSES = (PRIVATE, PUBLIC, LOCKED)

POOL_STATUS_LABELS = {
    PRIVATE: "私有",
    PUBLIC: "公共池",
    LOCKED: "已锁定",
}

# 合法的池状态转移（V1.3 表 5-2 / 权限表）：
#   private → public   释放回公共池（R2-8）
#   public  → private  认领审批通过（R2-4）
#   public  → locked   总经理锁定公共客户（R2-6）
#   locked  → public   解锁（R2-6）
# private → locked 非法（锁定只能对公共客户）；locked → private 非法
# （必须先解锁，否则认领会绕过锁定）。
ALLOWED_TRANSITIONS = {
    PRIVATE: frozenset({PUBLIC}),
    PUBLIC: frozenset({PRIVATE, LOCKED}),
    LOCKED: frozenset({PUBLIC}),
}

# 旧「总经理锁定」字面量：V1.3 §5.5 起禁止再写入 claim_status。
LEGACY_LOCKED_CLAIM_STATUS = "总经理锁定"


class PoolRuleError(Exception):
    """池领域规则失败基类。"""


class InvalidPoolStatus(PoolRuleError):
    """池状态值不在 private/public/locked 三值内。"""


class InvalidPoolTransition(PoolRuleError):
    """非法的池状态转移。"""


class ReleaseReasonRequired(PoolRuleError):
    """R2-8：释放必须记录原因，否则不允许提交。"""


class ReleaseReasonInvalid(PoolRuleError):
    """释放原因不是表 5-4 的合法编码。"""


def normalize_pool_status(value, default=None):
    """把输入收敛到三值之一；空值取 ``default``；非法值返回 None。

    返回 None 表示"无法判定"，由调用方决定拒绝还是取默认值。
    """
    text = (value or "").strip().lower()
    if not text:
        return default
    return text if text in POOL_STATUSES else None


def ensure_pool_status(value):
    """校验池状态合法，否则抛 :class:`InvalidPoolStatus`。"""
    status = normalize_pool_status(value)
    if status is None:
        raise InvalidPoolStatus(f"池状态 {value!r} 不在 {POOL_STATUSES} 之内")
    return status


def can_transition(source, target):
    """source → target 是否为合法转移；同值（无转移）与未知值一律 False。"""
    src = normalize_pool_status(source)
    dst = normalize_pool_status(target)
    if src is None or dst is None:
        return False
    return dst in ALLOWED_TRANSITIONS.get(src, frozenset())


def ensure_transition(source, target):
    """校验并返回 target；非法转移抛 :class:`InvalidPoolTransition`。"""
    src = normalize_pool_status(source)
    dst = normalize_pool_status(target)
    if src is None or dst is None:
        raise InvalidPoolStatus(f"池状态不合法：{source!r} → {target!r}")
    if not can_transition(src, dst):
        raise InvalidPoolTransition(
            f"不允许的池状态转移：{src} → {dst}"
        )
    return dst


# ---------------------------------------------------------------------------
# 旧字段兼容口径（AGENTS §6.4：新增字段 + 回填 + 双写/兼容读取）
# ---------------------------------------------------------------------------

def legacy_pool_status(pool, claim_status):
    """旧 ``pool`` / ``claim_status`` → ``pool_status``（迁移回填唯一口径）。

    这是 0002 里 SQL CASE 的 Python 等价实现，也是模型钩子接受"只写旧字段"
    的旧调用方时的换算口径。三者顺序：旧锁定字面量 > public > private。
    """
    if (claim_status or "").strip() == LEGACY_LOCKED_CLAIM_STATUS:
        return LOCKED
    if (pool or "").strip().lower() == PUBLIC:
        return PUBLIC
    return PRIVATE


def pool_status_from_legacy_pool(pool):
    """旧 ``pool`` 二值（private/public）→ ``pool_status``。

    旧字段表达不了锁定，``pool='public'`` 一律按未锁定处理；锁定只能由
    ``pool_status`` 或（历史数据里的）``claim_status='总经理锁定'`` 表达。
    """
    return PUBLIC if (pool or "").strip().lower() == PUBLIC else PRIVATE


def legacy_pool_value(pool_status):
    """``pool_status`` → 旧 ``pool`` 二值（locked 归入 public）。

    锁定是"在公共池里但员工不可见"的子状态，旧 ``pool`` 不认识 locked，
    所以映射成 public，保持老读代码（``pool == 'public'``）语义不失效。
    """
    return PUBLIC if normalize_pool_status(pool_status) in (PUBLIC, LOCKED) else PRIVATE


# ---------------------------------------------------------------------------
# 释放原因字典（V1.3 表 5-4，10 个编码逐字照抄）
# ---------------------------------------------------------------------------

ZONE_CLAIMABLE = "可认领区"
ZONE_INVALID = "无效客户区"
ZONE_ARCHIVED = "归档"

PUBLIC_ZONES = (ZONE_CLAIMABLE, ZONE_INVALID)

# code → (中文名, 适用情形, 是否属「有需求未成交」, 分区归属)
# 「是否属有需求未成交」：True 是 / False 否 / None 按备注判断（表 5-4 原文）
RELEASE_REASONS = {
    "LONG_NO_DEAL": ("长期未成交", "未成单超期、成交后无新成交", True, ZONE_CLAIMABLE),
    "NO_DEMAND": ("客户无需求", "无效客户", False, ZONE_INVALID),
    "WRONG_INDUSTRY": ("非目标行业", "无效客户", False, ZONE_INVALID),
    "PRICE": ("价格不匹配", "成交后无新成交", True, ZONE_CLAIMABLE),
    "QUALITY": ("产品质量不达标", "成交后无新成交", True, ZONE_CLAIMABLE),
    "COMPETITION": ("市场竞争失利", "成交后无新成交", True, ZONE_CLAIMABLE),
    "CAPACITY": ("业务员精力不足", "成交后无新成交、主动释放", True, ZONE_CLAIMABLE),
    "CLOSED": ("客户停业或转产", "成交后无新成交、主动释放", False, ZONE_ARCHIVED),
    "GIVE_UP": ("主动放弃", "主动释放", True, ZONE_CLAIMABLE),
    "OTHER": ("其他", "通用", None, ZONE_CLAIMABLE),
}

RELEASE_REASON_CODES = tuple(RELEASE_REASONS)

# 「无效客户区」的原因集合：视图筛选条件由此生成（不落物理表，§5.6）
INVALID_ZONE_CODES = tuple(
    code for code, item in RELEASE_REASONS.items() if item[3] == ZONE_INVALID
)
CLAIMABLE_ZONE_CODES = tuple(
    code for code, item in RELEASE_REASONS.items() if item[3] == ZONE_CLAIMABLE
)
ARCHIVED_ZONE_CODES = tuple(
    code for code, item in RELEASE_REASONS.items() if item[3] == ZONE_ARCHIVED
)


def release_reason_label(code):
    """编码 → 中文名；未知编码返回空串。"""
    item = RELEASE_REASONS.get(normalize_release_reason_code(code))
    return item[0] if item else ""


def release_reason_scenario(code):
    """编码 → 表 5-4「适用情形」原文，供下拉提示。"""
    item = RELEASE_REASONS.get(normalize_release_reason_code(code))
    return item[1] if item else ""


def has_real_demand(code):
    """该原因是否属「有需求未成交」；OTHER 为 None（按备注判断）。"""
    item = RELEASE_REASONS.get(normalize_release_reason_code(code))
    return item[2] if item else None


def normalize_release_reason_code(value):
    """把输入收敛成大写编码（去掉首尾空白）；不做合法性判断。"""
    return (value or "").strip().upper()


def is_release_reason(value):
    """是否为表 5-4 的合法编码。"""
    return normalize_release_reason_code(value) in RELEASE_REASONS


def require_release_reason(value):
    """R2-8 强制校验：空 → :class:`ReleaseReasonRequired`；未知编码 →

    :class:`ReleaseReasonInvalid`；合法则返回规范化编码。
    """
    code = normalize_release_reason_code(value)
    if not code:
        raise ReleaseReasonRequired("释放必须选择原因（V1.3 R2-8：强制记录释放原因，否则不允许提交）")
    if code not in RELEASE_REASONS:
        raise ReleaseReasonInvalid(
            f"释放原因 {value!r} 不在释放原因字典（表 5-4）之内"
        )
    return code


def release_zone(value, default=ZONE_CLAIMABLE):
    """释放原因编码 → 分区（可认领区 / 无效客户区 / 归档）。

    未记录原因（``value`` 为空或非法）时取 ``default``：没有原因可从无效/
    归档分区排除，保守归入可认领区。分区不落物理表，本函数就是视图筛选口径。
    """
    item = RELEASE_REASONS.get(normalize_release_reason_code(value))
    return item[3] if item else default


def zone_codes(zone):
    """分区 → 该分区的原因编码集合（生成视图筛选条件用）。"""
    return {
        ZONE_CLAIMABLE: CLAIMABLE_ZONE_CODES,
        ZONE_INVALID: INVALID_ZONE_CODES,
        ZONE_ARCHIVED: ARCHIVED_ZONE_CODES,
    }.get(zone, ())


def is_invalid_reason(value):
    """是否「无效客户区」原因：公共池列表需标注「无效」。"""
    return release_zone(value) == ZONE_INVALID


def is_archived_reason(value):
    """是否「归档」原因（客户停业或转产）。"""
    return release_zone(value) == ZONE_ARCHIVED


def is_claimable_reason(value):
    """公共池内的客户是否可被认领。

    §5.5：无效客户**仍可被认领**（避免误伤潜在客户）；「归档」（CLOSED
    客户停业或转产）不进公共池列表、不参与认领。
    """
    return release_zone(value) != ZONE_ARCHIVED


def reason_display_items():
    """下拉渲染用列表：``[{code, name, scenario, has_demand, zone}]``。

    按表 5-4 顺序（即 :data:`RELEASE_REASONS` 的插入顺序）。
    """
    return [
        {
            "code": code,
            "name": item[0],
            "scenario": item[1],
            "has_demand": item[2],
            "zone": item[3],
        }
        for code, item in RELEASE_REASONS.items()
    ]


# ---------------------------------------------------------------------------
# 认领审批状态（V1.3 §5.5：claim_status 只表达认领审批状态）
# ---------------------------------------------------------------------------

# 认领单 ``CustomerClaim.status`` 是权威枚举；``customers.claim_status`` 是
# 「当前有无待审批认领」的镜像字段，取值只能是下列固定枚举，禁止自由文本。
CLAIM_STATUS_NONE = ""
CLAIM_STATUS_PENDING = "待审批"
CLAIM_STATUS_APPROVED = "已通过"
CLAIM_STATUS_REJECTED = "已驳回"

CLAIM_STATUSES = (
    CLAIM_STATUS_NONE,
    CLAIM_STATUS_PENDING,
    CLAIM_STATUS_APPROVED,
    CLAIM_STATUS_REJECTED,
)


def normalize_claim_status(value):
    """返回 (清理后的 claim_status, 强制池状态)。

    历史字面量 ``'总经理锁定'`` 不是认领审批状态（§5.5 禁止），转写为
    ``pool_status='locked'`` 并清空 ``claim_status``；其余取值原样返回，
    第二项为 None。迁移回填与模型钩子共用本函数，口径只此一处。
    """
    text = (value or "").strip()
    if text == LEGACY_LOCKED_CLAIM_STATUS:
        return CLAIM_STATUS_NONE, LOCKED
    return text, None


# ---------------------------------------------------------------------------
# 移交 / 锁定原因（V1.3 未定义字典，本波按 R3-6/§5.6 收敛为编码）
# ---------------------------------------------------------------------------

# R3-6「移交必须选择原因」；V1.3 未给出编码表，这里按常见交接归因收敛。
# 待 Lead 确认后如需改回自由文本，只需改这里与模板下拉。
TRANSFER_REASONS = {
    "DEPT_ADJUST": "部门调整",
    "REGION_ADJUST": "区域划分调整",
    "RESIGN": "离职交接",
    "WORKLOAD": "工作负荷调整",
    "CAPABILITY": "能力匹配调整",
    "OTHER": "其他",
}

# 锁定 / 解锁原因：V1.3 未定义字典，按 §5.6 收敛为编码，选填。
LOCK_REASONS = {
    "DISPUTE": "归属争议待核",
    "RISK": "风险客户",
    "KEY_ACCOUNT": "重点客户保护",
    "OTHER": "其他",
}


def is_transfer_reason(value):
    return (value or "").strip().upper() in TRANSFER_REASONS


def is_lock_reason(value):
    return (value or "").strip().upper() in LOCK_REASONS


def normalize_optional_reason(value, dictionary):
    """选填原因校验：空值返回空串；合法编码返回规范化编码；否则返回 None。

    返回 None 表示"给了值但不合法"，由调用方拒绝（路由层 400 / 服务层报错）。
    """
    code = (value or "").strip().upper()
    if not code:
        return ""
    return code if code in dictionary else None


def transfer_reason_items():
    return [{"code": code, "name": name} for code, name in TRANSFER_REASONS.items()]


def lock_reason_items():
    return [{"code": code, "name": name} for code, name in LOCK_REASONS.items()]
