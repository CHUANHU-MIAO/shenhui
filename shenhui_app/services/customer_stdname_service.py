"""客户标准名称（std_name）重算入口（D62 / P2 数据卫生）。

背景
----
``std_name`` 的唯一口径是 ``domain.masterdata.name_key``（NFKC → 去空白/边缘
标点 → 去括号字符 → 去后缀），模型钩子、查重与历史迁移都调用它。名称归一规则
是**配置项**（``crm_dup_name_suffixes`` / ``crm_dup_strip_brackets``），修改
规则不会自动回刷存量数据，于是库里会出现「旧规则下算出的 std_name」与
「当前规则应得的 std_name」不一致的脏数据（D62）。

本服务只做两件事：

* :func:`build_plan` / :func:`dry_run`：只读扫描全部未删除客户，算出变更清单
  与冲突组，**零写库**；
* :func:`apply`：冲突数为 0 时，在**单个事务**内重算并写 ``op_logs``。

冲突处置原则：不自动合并、不删行、不猜。只要最终会出现重名（包括与未变更客户
的既有 std_name 撞车），就抛 :class:`StdNameConflictError` 并保持零写入。

链式改名
--------
唯一索引 ``ux_customers_std_name_active`` 是**非延迟**的部分唯一索引。若出现
``A → B_old``、``B → C_old`` 这种链式改名，逐条直接写最终值会在中途撞索引。
所以 :func:`apply` 分两阶段写：

1. 先把所有待改行写成互不相同的临时值并 ``flush``；
2. 再把最终值写回并 ``flush``。

写最终值时旧键已全部释放，任何顺序都不会触发唯一索引冲突。临时值带随机
token，且会避开当前所有有效 std_name，只在本事务内短暂存在。
"""
import uuid

from sqlalchemy import update

from domain.masterdata import name_key
from extensions import db
from models import Customer
from utils.audit import write_log

ACTION_RECALC_STD_NAME = "重算标准名称"
OBJECT_TYPE_CUSTOMER = "客户"

# 临时值前缀只用于两阶段写入，不会落盘到事务之外。
_TEMP_PREFIX = "__stdname_recalc__"

# 报告截断：CLI 可读性优先，避免几千行变更刷屏；截断只是展示，不影响计划本身。
MAX_REPORT_GROUPS = 20
MAX_REPORT_CUSTOMERS = 20
MAX_REPORT_SAMPLES = 10


class StdNameConflictError(Exception):
    """重算后会出现重名冲突，apply 被拒绝（零写库）。"""

    def __init__(self, report):
        self.report = report
        groups = report.get("conflicts") or []
        super().__init__(f"标准名称重算存在 {len(groups)} 个冲突组，已拒绝写入")


def _active_rows():
    """全部未删除客户的只读快照（不加载 ORM 实体，避免触发 before_update 钩子）。"""
    return (
        Customer.query
        .filter(Customer.is_deleted.is_(False))
        .with_entities(
            Customer.id, Customer.customer_no, Customer.name,
            Customer.std_name,
        )
        .order_by(Customer.id)
        .all()
    )


def build_plan():
    """扫描并返回重算计划（纯读，不写库，不提交事务）。

    返回字典字段：

    ``scanned``
        扫描的未删除客户数。
    ``changed_count`` / ``changes``
        与当前规则不一致、需要改写的客户清单。
    ``conflicts``
        最终会出现重名的分组；非空时 :func:`apply` 必须拒绝执行。
    ``samples``
        前若干条变更的前后值，供 CLI 直接展示。
    """
    rows = _active_rows()

    groups = {}
    changes = []
    for row in rows:
        new_std_name = name_key(row.name)
        old_std_name = row.std_name or ""
        item = {
            "id": row.id,
            "customer_no": row.customer_no,
            "name": row.name,
            "old_std_name": old_std_name,
            "new_std_name": new_std_name,
            "changed": new_std_name != old_std_name,
        }
        groups.setdefault(new_std_name, []).append(item)
        if item["changed"]:
            changes.append(item)

    conflicts = []
    for new_std_name, members in groups.items():
        if not new_std_name:
            conflicts.append({
                "new_std_name": "",
                "reason": "名称归一后为空，无法生成标准名称",
                "customers": members,
            })
        elif len(members) > 1:
            conflicts.append({
                "new_std_name": new_std_name,
                "reason": "多份有效客户重算后得到同一标准名称",
                "customers": members,
            })
    conflicts.sort(key=lambda group: group["new_std_name"])

    return {
        "scanned": len(rows),
        "changed_count": len(changes),
        "changes": changes,
        "conflicts": conflicts,
        "samples": changes[:MAX_REPORT_SAMPLES],
        "applied": None,
        "logs": 0,
    }


def dry_run():
    """dry-run 入口：返回计划，零写库。"""
    return build_plan()


def _temp_values(changes):
    """生成一组成员互异、且不与当前有效 std_name 撞车的临时值。"""
    existing = {
        std for (std,) in (
            Customer.query
            .filter(Customer.is_deleted.is_(False))
            .with_entities(Customer.std_name)
            .all()
        )
    }
    while True:
        token = uuid.uuid4().hex
        temps = [f"{_TEMP_PREFIX}{token}__{item['id']}" for item in changes]
        if len(set(temps)) == len(temps) and not (set(temps) & existing):
            return temps


def _detail(item):
    return (
        f"标准名称：{item['old_std_name']!r} → {item['new_std_name']!r}；"
        f"客户名称：{item['name']}"
    )


def apply(operator=None):
    """按当前规则重算 std_name；冲突时抛 :class:`StdNameConflictError`。

    * 只在 ``conflicts`` 为空时执行；
    * 两阶段写入避免链式改名撞唯一索引；
    * 每条变更写一条 ``op_logs``（动作「重算标准名称」，含前后值）；
    * 单事务提交，失败整体回滚；重复执行时第二次变更数为 0。
    """
    report = build_plan()
    if report["conflicts"]:
        raise StdNameConflictError(report)

    changes = report["changes"]
    if not changes:
        report["applied"] = 0
        return report

    temps = _temp_values(changes)
    try:
        # 阶段 1：全部待改行先挪到唯一临时值，释放旧键。
        for item, temp in zip(changes, temps):
            db.session.execute(
                update(Customer)
                .where(Customer.id == item["id"])
                .values(std_name=temp)
                .execution_options(synchronize_session=False)
            )
        db.session.flush()

        # 阶段 2：旧键已释放，写最终值不会触发唯一索引中途冲突。
        for item in changes:
            db.session.execute(
                update(Customer)
                .where(Customer.id == item["id"])
                .values(std_name=item["new_std_name"])
                .execution_options(synchronize_session=False)
            )
        db.session.flush()

        # 逐条留痕：谁、对哪个客户、从什么改成什么。
        for item in changes:
            write_log(
                ACTION_RECALC_STD_NAME,
                OBJECT_TYPE_CUSTOMER,
                item["customer_no"],
                _detail(item),
                operator=operator,
            )
        db.session.flush()
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    report["applied"] = len(changes)
    report["logs"] = len(changes)
    return report


def _cut(items, limit):
    items = list(items)
    return items[:limit], max(len(items) - limit, 0)


def format_report(report):
    """把计划/执行结果渲染成人类可读的多行报告。"""
    lines = [
        f"扫描客户：{report.get('scanned', 0)}",
        f"将变更：{report.get('changed_count', 0)}",
        f"冲突组：{len(report.get('conflicts') or [])}",
    ]

    conflicts = report.get("conflicts") or []
    if conflicts:
        shown, rest = _cut(conflicts, MAX_REPORT_GROUPS)
        for index, group in enumerate(shown, 1):
            members = group.get("customers") or []
            lines.append(
                f"  冲突 {index}：{group.get('new_std_name')!r}"
                f"（{len(members)} 条；{group.get('reason') or ''}）"
            )
            members_shown, members_rest = _cut(members, MAX_REPORT_CUSTOMERS)
            for item in members_shown:
                marker = "" if item.get("changed") else "（当前值不变）"
                lines.append(
                    f"    - {item.get('customer_no')} {item.get('name')}"
                    f"：{item.get('old_std_name')!r} → "
                    f"{item.get('new_std_name')!r}{marker}"
                )
            if members_rest:
                lines.append(f"    …… 另有 {members_rest} 条未展示")
        if rest:
            lines.append(f"  …… 另有 {rest} 个冲突组未展示")
    else:
        samples = report.get("samples") or []
        if samples:
            lines.append("变更示例：")
        for item in samples:
            lines.append(
                f"  - {item.get('customer_no')} {item.get('name')}"
                f"：{item.get('old_std_name')!r} → "
                f"{item.get('new_std_name')!r}"
            )
        if report.get("changed_count", 0) > len(samples):
            lines.append(
                f"  …… 另有 {report['changed_count'] - len(samples)} 条未展示")

    if report.get("applied") is not None:
        lines.append(
            f"已写入：{report.get('applied', 0)} 条；"
            f"操作日志：{report.get('logs', 0)} 条"
        )
    return "\n".join(lines)


__all__ = [
    "ACTION_RECALC_STD_NAME",
    "StdNameConflictError",
    "apply",
    "build_plan",
    "dry_run",
    "format_report",
]
