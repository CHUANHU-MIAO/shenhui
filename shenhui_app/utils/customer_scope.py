"""CRM 客户数据范围：基于 PermissionContext 统一过滤。

规则（V1.3，超管口径见 2026-12-08 客户裁定）：
- 超管：参与业务、拥有最高权限、**不受部门限制**（含删除客户）。可见性与归属短路
  保留（`customer_visible` / `customer_query` 的 SUPER 分支、locked 圈），业务动作
  闸门（can_edit_customer / can_write_followup / can_transfer / can_release_or_lock /
  can_approve_claim / can_delete_customer / can_create_relation）对超管一律放行。
- 总经理：全部销售部门客户。
- 部门经理：本部门客户。
- 员工：自己主负责 或 自己协办。
- 公共池：销售条线可见，但只在 `/crm/public` 列表脱敏展示；认领（形成归属）
  之前不存在「完整档案」入口（§5.1，见 `can_view_full_archive`）。
  公共池**再叠加板块分区**（C1 / 施工单 0010，2026-12-08 追加裁定）：
  销售员工/部门经理只看「本板块 ∪ 未分类」的公共客户（0010 的严格相等口径
  已被客户裁定修正，原因见下方板块分区说明），总经理/超管不受限。
- 锁定客户：仅总经理/超管可见。

`pool_status` 与「归属」是两个正交维度，列表查询与单条可见性
（`customer_visible`）必须同口径：
- private：按归属过滤（staff 本人主负责∪有效协办、manager 本部门、gm/super 全部）。
- public：由 `in_sales_scope()` 决定，不看归属（销售条线的可认领区），
  **并且**要过 `public_segment_allows()` 的板块闸门。
- locked：仅 `include_locked=True` 且角色为 GM/SUPER 时可见。

板块闸门必须**同口径成对实现**：`public_segment_allows`（Python 判定，详情/认领走
`customer_visible` 调它）与 `public_segment_clause`（SQL 谓词，列表/导出走
`customer_query` / `public_query` 用它）。D13 的教训是「两处口径不一致 → 列表看不到、
详情点得开」，所以两处不允许各写一份规则：改一处必须同时改另一处，并由
`tests/test_customer_segment.py` 的矩阵守卫钉住。
`include_public` 默认 False：私有客户列表/导出保持纯净，公共池走 `/crm/public`。

PermissionGrant 可作为角色之外的补充授权：
- customer.view.dept  / customer.view.all
- customer.edit.dept  / customer.edit.all
- customer.transfer / customer.transfer.cross_dept
- customer.release / customer.lock / customer.approve_claim
- customer.export（导出：仅放开协办维度与公共池档案导出，见 `can_export_customer`）
"""
from __future__ import annotations

from flask import abort, has_request_context
from flask_login import current_user
from sqlalchemy import and_, false, or_

from domain.context import GM, MANAGER, STAFF, SUPER, PermissionCode, PermissionContext, role_of
from extensions import db
from models import (SEGMENT_UNCLASSIFIED, Customer, CustomerCoOwner,
                    normalize_segment, segment_of_dept_id, User)
from utils.context_factory import build_permission_context


# 公共池返回字段白名单
PUBLIC_FIELDS = (
    "id", "customer_no", "name", "std_name", "region", "region_code", "stage", "pool_status"
)


# ---------------------------------------------------------------------------
# 业务板块分区（C1 / 施工单 0010；口径修正见 2026-12-08 追加裁定）
#
# 客户裁定：「公共池里的客户其实也可以分为国内客户和国外客户，国内销售部门开放
# 国内客户的查看，国外销售部门开放国外客户的查看。」
#
# 【2026-12-08 追加裁定】**公共池可见性 = 「本板块 ∪ 未分类」**：
#   * 部门已打标签（国内 / 国外）：可见「客户板块 == 本人部门板块」**或**
#     「客户板块 == 未分类」的公共客户（0010 的「严格等于」已被此裁定取代）；
#   * 部门未打标签（未分类）：**维持 0010 原口径**，可见全部公共池客户；
#   * 总经理 / 超管：走 `unrestricted` 分支，不受板块限制（既有口径，不改）。
#
# 为什么要并上「未分类」（死循环）：0010 迁移时没有任何部门打过标签，存量公共池
# 客户的 ``dept_id`` 已清空，回填时按「不猜」全部落在「未分类」。若沿用严格相等，
# 销售部一旦打上「国内 / 国外」标签，这批存量客户立刻对它全部不可见，而它们又必须
# 先被认领（形成归属）才能补上板块 —— 于是谁也认领不了、板块永远补不上。
# 并上「未分类」后，存量客户对每个已打标签的部门照旧可见；再由新增的
# 「公共池批量打标」入口（**仅总经理 / 超管**，见 blueprints/crm.py）人工归类，
# 逐步收敛掉这个兜底集合，而不是自动推断（施工单 §二.2「不猜」仍然有效）。
#
# D13 的口径一致性：列表 / 认领 / 导出走 `public_segment_clause`（SQL 谓词），
# 详情走 `public_segment_allows`（Python 判定）。**改任何一处必须同时改另一处**，
# `tests/test_customer_segment.py` 用「SQL 集合 == Python 逐条判定」的矩阵把它们
# 钉在一起，避免再出现「列表看不到、详情点得开」。
# ---------------------------------------------------------------------------

def _my_segment(ctx: PermissionContext) -> str:
    """当前上下文（按部门）的板块取值。

    只在**单条判定**里调用（列表/导出的 SQL 分支见 `public_segment_clause`），
    因此这里按部门主键取一次即可，不做跨请求缓存——板块标签随时可能被设置页改掉，
    缓存只会制造「刚改完标签还看到旧池子」的假象。
    """
    return segment_of_dept_id(getattr(ctx, "dept_id", None))


def public_segment_allows(customer, ctx: PermissionContext) -> bool:
    """公共池板块闸门（Python 版）：该客户是否落在当前用户可见的板块内。

    * 总经理 / 超管：不受限（与既有 `unrestricted` 分支同口径）；
    * 部门未打标签（未分类）：看全部（0010 原口径，**不变**）；
    * 部门为 国内/国外：可见 ``本板块 ∪ 未分类``（2026-12-08 追加裁定）。
    """
    if ctx.role in (SUPER, GM):
        return True
    mine = _my_segment(ctx)
    if mine == SEGMENT_UNCLASSIFIED:
        return True
    return normalize_segment(getattr(customer, "segment", None)) in (
        mine, SEGMENT_UNCLASSIFIED)


def public_segment_clause(ctx: PermissionContext):
    """板块闸门的 SQL 版本（与 `public_segment_allows` 同一口径，供列表/导出使用）。

    返回 ``None`` 表示不加限制（GM/SUPER 或未打标签部门）；否则返回
    ``segment = 本板块 OR segment = 未分类``，与 Python 版的
    ``normalize_segment(...) in (mine, 未分类)`` 一句一句对应。

    字典外取值/``NULL`` 在库层不可能出现（0010 是 NOT NULL + server_default，且
    迁移末尾有字典校验），所以这里的等值比较与 Python 的归一化等价；``NULL``
    仍然显式并上，属纵深防御（历史脏行不许「列表看不见、详情看得见」）。
    """
    if ctx.role in (SUPER, GM):
        return None
    mine = _my_segment(ctx)
    if mine == SEGMENT_UNCLASSIFIED:
        return None
    return or_(Customer.segment == mine,
               Customer.segment == SEGMENT_UNCLASSIFIED,
               Customer.segment.is_(None))


def public_segment_scope_label(ctx: PermissionContext) -> str:
    """公共池当前板块范围的人话标签（页面提示用，与闸门同源，不复制判断）。"""
    if ctx.role in (SUPER, GM):
        return "全部板块（总经理/超管不受限）"
    mine = _my_segment(ctx)
    if mine == SEGMENT_UNCLASSIFIED:
        return "全部板块（本部门未打板块标签，按现状显示全部）"
    return f"「{mine}」板块 ∪ 未分类（存量未分类客户对已打标签部门保持可见）"


def _active_coowner_subquery(user_id: int):
    """当前用户作为有效协办人的客户 ID 子查询。"""
    return (
        db.session.query(CustomerCoOwner.customer_id)
        .filter(
            CustomerCoOwner.user_id == user_id,
            CustomerCoOwner.status == "active",
        )
    )


def _is_active_coowner(customer_id: int, user_id: int) -> bool:
    return (
        db.session.query(CustomerCoOwner)
        .filter(
            CustomerCoOwner.customer_id == customer_id,
            CustomerCoOwner.user_id == user_id,
            CustomerCoOwner.status == "active",
        )
        .first()
        is not None
    )


def customer_query(ctx: PermissionContext, *, include_public: bool = False, include_locked: bool = False):
    """返回当前用户可见客户的 SQLAlchemy 查询对象。

    单条 OR 组合三个正交分支，不在 Python 端二次过滤：
        (pool_status='public'  AND 销售条线)
        OR (pool_status='private' AND 归属范围)
        OR (pool_status='locked'  AND 仅 GM/SUPER 且显式 include_locked)
    `is_deleted` 始终在 SQL 层排除。
    """
    query = Customer.query.filter(Customer.is_deleted.is_(False))

    # 入口判定与 customer_visible 对齐：非销售条线（超管除外）一律不可见。
    if ctx.role != SUPER and not ctx.in_sales_scope():
        return query.filter(false())

    branches = []

    # 1. 公共池：销售条线的可认领区，不看 owner_id / dept_id；再叠加板块闸门
    #    （C1 / 施工单 0010 + 2026-12-08 追加裁定：本板块 ∪ 未分类）。
    if include_public and ctx.in_sales_scope():
        segment_clause = public_segment_clause(ctx)
        branches.append(
            Customer.pool_status == "public" if segment_clause is None
            else and_(Customer.pool_status == "public", segment_clause)
        )

    # 2. 私有客户：按归属维度过滤。
    if ctx.role in (SUPER, GM) or ctx.has_grant(PermissionCode.CUSTOMER_VIEW_ALL):
        # 总经理 / 超管 / customer.view.all：全部私有客户。
        branches.append(Customer.pool_status == "private")
    elif ctx.role == MANAGER or ctx.has_grant(PermissionCode.CUSTOMER_VIEW_DEPT):
        # 部门经理 / customer.view.dept：本部门私有客户。
        if ctx.dept_id is not None:
            branches.append(and_(
                Customer.pool_status == "private",
                Customer.dept_id == ctx.dept_id,
            ))
    elif ctx.role == STAFF:
        # 员工：本人主负责 ∪ 有效协办。
        branches.append(and_(
            Customer.pool_status == "private",
            or_(
                Customer.owner_id == ctx.user_id,
                Customer.id.in_(_active_coowner_subquery(ctx.user_id)),
            ),
        ))
    # anon / 未匹配角色：没有私有客户分支。

    # 3. 锁定客户：仅 GM/SUPER 且调用方显式要求。
    if include_locked and ctx.role in (SUPER, GM):
        branches.append(Customer.pool_status == "locked")

    if not branches:
        return query.filter(false())
    return query.filter(or_(*branches))


def customer_visible(customer: Customer, ctx: PermissionContext) -> bool:
    """单条客户可见性判断。"""
    if customer.is_deleted:
        return False
    if not ctx.in_sales_scope() and ctx.role != SUPER:
        return False

    if ctx.role == SUPER:
        return True
    if ctx.role == GM:
        return True

    # 锁定客户先于动态授权判定：customer.view.all 也不能绕过总经理锁定。
    if customer.pool_status == "locked":
        return ctx.role in (SUPER, GM)

    # 公共池：先判销售条线，再叠加板块闸门（与列表的 SQL 分支同口径）。
    # **必须排在 customer.view.all 之前**：授权点放宽的是「私有客户」的归属维度
    # （staff → 全部部门），公共池的板块分区是另一个维度。若让它先返回 True，
    # 会出现「列表按板块过滤掉、详情却点得开」——正是 D13 那类自相矛盾。
    if customer.pool_status == "public":
        return ctx.in_sales_scope() and public_segment_allows(customer, ctx)

    if ctx.has_grant(PermissionCode.CUSTOMER_VIEW_ALL):
        return True

    # private
    if ctx.role == MANAGER or ctx.has_grant(PermissionCode.CUSTOMER_VIEW_DEPT):
        return customer.dept_id == ctx.dept_id
    if ctx.role == STAFF:
        if customer.owner_id == ctx.user_id:
            return True
        return _is_active_coowner(customer.id, ctx.user_id)
    return False


def customer_get_or_403(cid: int, ctx: PermissionContext) -> Customer:
    """取单条并校验可见性；不存在 404，越权 403。"""
    customer = db.session.get(Customer, cid)
    if customer is None or customer.is_deleted:
        abort(404)
    if not customer_visible(customer, ctx):
        abort(403)
    return customer


# ---------------------------------------------------------------------------
# 业务动作权限
# ---------------------------------------------------------------------------

def can_edit_customer(customer: Customer, ctx: PermissionContext) -> bool:
    """编辑客户主数据权限：主负责、本部门经理、总经理、超管。
    协办人禁止编辑主数据。超管不受部门限制（2026-12-08 客户裁定）。"""
    # 公共池客户在认领形成归属前不提供完整档案维护入口（V1.3 §5.1）：只有
    # PUBLIC_ARCHIVE_ALLOWED_ROLES 里的角色例外，其余角色一律不得编辑其主数据 ——
    # 否则「仅开放名称与地区」会被编辑表单绕开（表单会渲染税号/地址/备注）。
    #
    # A2 裁定（2026-12-08）把白名单从 `()` 放开为 `(总经理, 超管)`：这两个角色
    # 既然可以看完整档案（详情/阶段/导出同一闸门），编辑入口也必须同口径放开，
    # 否则会出现「详情能看、编辑 403」的自相矛盾。**部门经理与员工不变**：
    # 这一句仍然挡住两条实测可达的路径：
    #   * 持 customer.edit.all 授权的员工（下方第 2 个分支）
    #   * 原归属部门的部门经理（下方第 3 个分支按 dept_id 匹配）
    # D66 已让释放真正清空 dept_id（含 0007 数据修订），因此经理分支本就不会再
    # 命中公共池客户；这里的显式短路仍然保留 —— 它是唯一不依赖数据自洽的防线
    # （导入 / 历史残留 / 未来新增的释放路径都可能绕过服务层），属纵深防御。
    # 口径与 can_view_full_archive 共用同一个常量，改一处即可同时收放读与写。
    if is_public_pool_customer(customer) and ctx.role not in PUBLIC_ARCHIVE_ALLOWED_ROLES:
        return False
    if not customer_visible(customer, ctx):
        return False
    if ctx.role in (SUPER, GM) or ctx.has_grant(PermissionCode.CUSTOMER_EDIT_ALL):
        return True
    if ctx.role == MANAGER or ctx.has_grant(PermissionCode.CUSTOMER_EDIT_DEPT):
        return customer.dept_id == ctx.dept_id
    if ctx.role == STAFF:
        # 仅主负责可编辑；协办人不可编辑主数据
        return customer.owner_id == ctx.user_id
    return False


def can_write_followup(customer: Customer, ctx: PermissionContext) -> bool:
    """写跟进权限：主负责、协办人、部门经理、总经理、超管（不受部门限制）。"""
    if can_edit_customer(customer, ctx):
        return True
    if ctx.has_grant(PermissionCode.CUSTOMER_FOLLOWUP):
        return customer_visible(customer, ctx)
    if ctx.role == STAFF and _is_active_coowner(customer.id, ctx.user_id):
        return True
    return False


def can_transfer(customer: Customer, ctx: PermissionContext, target: User | None = None, *, cross_dept: bool = False) -> bool:
    """移交、释放、锁定等流转操作权限。超管与总经理不受部门限制（2026-12-08 裁定）。"""
    if not customer_visible(customer, ctx):
        return False

    # 总经理 / 超管 / 跨部门授权
    if ctx.role in (SUPER, GM) or ctx.has_grant(PermissionCode.CUSTOMER_TRANSFER_CROSS_DEPT):
        return True

    # 部门经理或 transfer 授权：本部门内
    if ctx.role == MANAGER or ctx.has_grant(PermissionCode.CUSTOMER_TRANSFER):
        if cross_dept:
            return False
        if customer.dept_id != ctx.dept_id:
            return False
        if target is not None and target.dept_id != ctx.dept_id:
            return False
        return True

    return False


def can_release_or_lock(ctx_or_user: PermissionContext | User) -> bool:
    """释放到公共池 / 锁定公共客户 / 解锁。超管与总经理不受部门限制（2026-12-08 裁定）。

    兼容旧接口：参数可以是 PermissionContext，也可以是 User。
    """
    ctx = ctx_or_user if isinstance(ctx_or_user, PermissionContext) else build_permission_context(ctx_or_user)
    return (ctx.role in (SUPER, GM) or ctx.has_grant(PermissionCode.CUSTOMER_LOCK)
            or ctx.has_grant(PermissionCode.CUSTOMER_RELEASE))


def can_lock_customer(ctx_or_user: PermissionContext | User) -> bool:
    """锁定/解锁公共客户：仅总经理与超管，授权点不能放宽。"""
    ctx = ctx_or_user if isinstance(ctx_or_user, PermissionContext) else build_permission_context(ctx_or_user)
    return ctx.role in (SUPER, GM)


def can_approve_claim(ctx_or_user: PermissionContext | User, claimant: User | None = None) -> bool:
    """认领审批：上级部门经理、总经理、超管（不受部门限制，2026-12-08 裁定）。

    兼容旧接口：第一个参数可以是 PermissionContext，也可以是 User。
    """
    ctx = ctx_or_user if isinstance(ctx_or_user, PermissionContext) else build_permission_context(ctx_or_user)
    if ctx.role in (SUPER, GM) or ctx.has_grant(PermissionCode.CUSTOMER_APPROVE_CLAIM):
        return True
    if ctx.role == MANAGER and claimant is not None:
        return claimant.dept_id == ctx.dept_id
    return False


def can_delete_customer(ctx: PermissionContext) -> bool:
    """客户删除：总经理、超管（或持 ``customer.delete`` 授权点）。

    R1-10「客户删除仅限管理员」与 V1.3 §3.4 对系统管理员职责的限定存在原文
    冲突，按 2026-12-08 客户裁定收口：**超管可参与全部业务动作，含删除客户**。
    """
    return ctx.role in (SUPER, GM) or ctx.has_grant(PermissionCode.CUSTOMER_DELETE)


# ---------------------------------------------------------------------------
# 导出授权与导出数据范围（D18 / D44；V1.3 表 2-2、表 3-2、表 3-3「导出私有客户」）
#
# 基线口径：
#   * 表 3-3「导出私有客户」：销售员工 **仅本人**、部门经理 **本部门**、总经理 **全部**；
#   * 表 3-2：协办人「共同维护但不分担归属，不计业绩，**默认不可导出**」；
#   * 表 2-2 数据保护：导出字段受白名单约束（白名单见 `utils/customer_excel.py`）；
#   * F1-6：按权限范围导出、字段受白名单约束、**写导出日志**（见 `ExportLog`）。
#
# 因此「可见」≠「可导出」：`customer_query`（列表/详情）对协办人是放行的，
# 导出必须另走本组函数 —— 否则协办人可整表导出（D44 实测缺陷）。
# 唯一放开入口是授权点 `customer.export`（表 3-2 的「默认」二字）。
# ---------------------------------------------------------------------------

def can_export_customer(customer, ctx: PermissionContext) -> bool:
    """单条客户能否进入「导出」结果集（表 3-2 / 表 3-3）。

    * 可见性是**前置条件**（软删 / 越范围一律 False）；
    * 总经理、超管：全部私有客户（超管沿用 D42 未收口前的过渡直通语义，
      与 `blueprints/customers.py::_scope_allowed` 同口径）；
    * 部门经理：本部门私有客户；
    * 销售员工：**仅本人主负责**；协办人默认不可导出，只有下发
      `customer.export` 授权点后才放开其协办客户（表 3-2「默认不可导出」）；
    * 公共池客户：表 3-3「导出公共客户池」在员工/经理侧为**禁止**、总经理侧为
      **按授权**，故一律要求持有 `customer.export` 授权点（fail-closed）。
    """
    if customer is None or getattr(customer, "is_deleted", False):
        return False
    if not customer_visible(customer, ctx):
        return False
    if is_public_pool_customer(customer):
        # 公共池不进私有客户档案导出；确需导出池内档案时必须有授权点。
        return ctx.role in (GM, SUPER) and ctx.has_grant(PermissionCode.CUSTOMER_EXPORT)
    if ctx.role in (SUPER, GM):
        return True
    if ctx.role == MANAGER:
        return ctx.dept_id is not None and customer.dept_id == ctx.dept_id
    if ctx.role == STAFF:
        if customer.owner_id == ctx.user_id:
            return True
        # 协办：默认不可导出，授权点下发后放开
        return (ctx.has_grant(PermissionCode.CUSTOMER_EXPORT)
                and _is_active_coowner(customer.id, ctx.user_id))
    return False


def can_export_customers(ctx: PermissionContext) -> bool:
    """导出**入口**的能力判定（不含具体客户），决定路由是 403 还是出文件。

    与 `can_export_customer` 的差别：这里回答「这个身份此刻有没有导出私有客户的
    资格」，用于把「协办人点导出」判成 **403** 而不是「一个空 Excel」。

    * 总经理 / 超管 / 部门经理：有资格（结果集仍由 :func:`customer_export_query` 收窄）；
    * 销售员工：只有在「本人主负责」这一身份下才有资格（表 3-3「仅本人」），
      或持有 `customer.export` 授权点；**纯协办人（本人无主负责客户）→ False**。
    """
    if ctx.role in (SUPER, GM, MANAGER):
        return True
    if ctx.role == STAFF:
        if ctx.has_grant(PermissionCode.CUSTOMER_EXPORT):
            return True
        return (
            db.session.query(Customer.id)
            .filter(
                Customer.is_deleted.is_(False),
                Customer.pool_status == "private",
                Customer.owner_id == ctx.user_id,
            )
            .first()
            is not None
        )
    return False


def customer_export_query(ctx: PermissionContext, *, include_public: bool = False):
    """导出用的数据范围查询 = **可见范围 ∩ 导出范围**（表 3-3）。

    先取统一数据范围函数 `customer_query`（列表/详情/看板/AI 工具同一口径），
    再按角色叠加导出侧收窄。这样结构上保证「导出结果 ⊆ 可见结果」：
    列表里看不到的客户永远不会因为导出而暴露；反之，导出比列表更窄 ——
    员工分支只取「本人主负责」，不并入协办（表 3-2），除非持有
    `customer.export` 授权点。软删/公共池的排除沿用 `customer_query` 的口径。
    """
    query = customer_query(ctx, include_public=include_public)
    if ctx.role in (SUPER, GM):
        return query
    if ctx.role == MANAGER:
        if ctx.dept_id is None:
            return query.filter(false())
        return query.filter(Customer.dept_id == ctx.dept_id)
    if ctx.role == STAFF:
        owned = [Customer.owner_id == ctx.user_id]
        if ctx.has_grant(PermissionCode.CUSTOMER_EXPORT):
            owned.append(Customer.id.in_(_active_coowner_subquery(ctx.user_id)))
        return query.filter(or_(*owned))
    # anon / 未匹配角色：`customer_query` 本身已 fail-closed
    return query.filter(false())


def export_scope_label(ctx: PermissionContext) -> str:
    """导出范围的人话标签，写进 `ExportLog.filter_snapshot`（审计可读）。"""
    if ctx.role == SUPER:
        return "超管-全部私有客户"
    if ctx.role == GM:
        return "总经理-全部私有客户"
    if ctx.role == MANAGER:
        return "部门经理-本部门私有客户"
    if ctx.role == STAFF:
        if ctx.has_grant(PermissionCode.CUSTOMER_EXPORT):
            return "员工-本人主负责∪协办（含授权点）"
        return "员工-仅本人主负责"
    return "无"


# ---------------------------------------------------------------------------
# 客户关联关系权限（V1.3 §13 F7-4/F7-5、表 13-3、R7-4）
#
# 两套校验（A-13.1）：
#   * 卡片出不出现 —— 由对本客户的 ``customer_visible`` 决定（调用方负责）；
#   * 点开详情 —— 再走一次 ``can_view_relation_detail``（对方客户归属校验）。
# 三档授权（R7-4）：同一主负责人的两客户→该主负责人；同部门不同主负责人→
# 部门经理；跨部门→总经理或超管（2026-12-08 客户裁定）；其余角色一律 False（路由转 403）。
# 判定**全部按当前** owner_id / dept_id 实时计算，不读缓存、不读冗余字段
# （A-13.3：移交 / 释放 / 部门调整后自动重算）。
# ---------------------------------------------------------------------------

def can_create_relation(a, b, ctx: PermissionContext) -> bool:
    """是否可以建立/解除客户 a 与客户 b 之间的关联。

    依据 V1.3 R7-4 与表 13-3：
    * 总经理：任意部门之间 → 允许；
    * 超管：任意部门之间 → 允许（2026-12-08 客户裁定：参与业务且不受部门限制）；
    * 部门经理：本部门客户之间（含本部门不同主负责人）→ 允许；
    * 销售员工：**仅本人主负责的两个客户**之间 → 允许；
    * 其余（含跨部门经理、非本人主负责的员工）→ 拒绝（路由须返回 403）。

    只判角色与归属：**记录状态**（已删除 / 合并 / 释放）由服务层各自校验，
    这样「对方档案已逻辑删除」时仍能按同一规则解除关联以便清理（R7-8）。
    """
    if a is None or b is None:
        return False
    a_id = getattr(a, "id", None)
    b_id = getattr(b, "id", None)
    if a_id is None or b_id is None or a_id == b_id:
        return False
    if ctx.role in (SUPER, GM):
        return True
    if ctx.role == MANAGER:
        # 本部门客户之间（要求两侧都确有部门，避免空部门互相“相等”）
        dept = getattr(a, "dept_id", None)
        return (dept is not None and dept == getattr(b, "dept_id", None)
                and dept == ctx.dept_id)
    if ctx.role == STAFF:
        # 仅本人主负责的两个客户：owner_id 必须两侧都等于操作人，且不为空
        owner = getattr(a, "owner_id", None)
        return (owner is not None and owner == getattr(b, "owner_id", None)
                and owner == ctx.user_id)
    return False


def can_remove_relation(relation, ctx: PermissionContext) -> bool:
    """是否可以解除该关联（F7-5：**按建立时的同一权限规则**）。

    解除不额外放宽：权限按**当前**归属实时重算（A-13.3），
    因此移交后原主负责人不再具备解除权，接任者 / 本部门经理自动获得。
    """
    if relation is None:
        return False
    a = getattr(relation, "customer_a", None)
    b = getattr(relation, "customer_b", None)
    if a is None or b is None:
        return False
    return can_create_relation(a, b, ctx)


def can_view_relation_detail(other, ctx: PermissionContext) -> bool:
    """点「查看详情」时对**关联客户**的归属校验（A-13.1 第二套 / A-13.6）。

    与列表、详情、导出共用同一套数据范围函数 ``customer_visible``：
    * 销售员工：对方属本人主负责或协办 → 可看，否则 False；
    * 部门经理：对方在本部门 → 可看；
    * 总经理：全部 → 可看。
    已逻辑删除 / 已合并的对方客户一律 False（R7-8：不再提供详情入口）。
    无权时调用方只回统一提示，**不得泄露记录是否存在**（A-13.2）。
    """
    if other is None or getattr(other, "is_deleted", False):
        return False
    return customer_visible(other, ctx)


# ---------------------------------------------------------------------------
# 公共池序列化
# ---------------------------------------------------------------------------

def public_masked(customer: Customer) -> dict:
    """公共池脱敏：仅返回白名单字段，杜绝前端 F12 绕过。"""
    return {key: getattr(customer, key, None) for key in PUBLIC_FIELDS}


# ---------------------------------------------------------------------------
# 公共池「完整档案」禁令（V1.3 §5.1）
#
# 原文（docs/reference/V1.3-需求提取.txt:520-521 逐字）：
#   「公共客户在被认领（形成归属）之前，仅对销售员工开放企业名称与所在地区两项
#     信息，其余字段一律不开放，防止客户资源被无偿获取。」
# 配套 §5.2 表 5-1 F2-1 只定义池内**列表**的脱敏字段（企业名称、地区、原阶段、
# 释放原因、释放时间），**没有**定义池内「完整档案」页。
#
# 因此 pool_status='public' 的记录不存在「完整档案」入口：池内信息一律走
# `/crm/public` 的脱敏列表。此判定被详情、编辑表单、档案类导出共用
# （AGENTS §2.2：路由只做权限转发；§2.3：权限服务端强制，不靠前端隐藏）。
# ---------------------------------------------------------------------------

# 公共池完整档案的角色白名单。
#
# 【A2 客户裁定，2026-12-08】**公共池完整档案对总经理与超管开放**；
# 部门经理与员工对公共池仍然只有「企业名称 + 所在地区」（V1.3 §5.1）。
# 裁定原文见 `docs/待确认需求清单-发客户.md` A2 行。
#
#   * 总经理 / 超管：可以看完整档案（税号、地址、内部备注、联系人）；
#   * 部门经理 / 销售员工 / 协办人 / 匿名：仍被 §5.1 拦截，只走 `/crm/public`
#     的脱敏列表（`PUBLIC_FIELDS`），拿不到档案字段。
#
# 该白名单是**单一判定点**，四个档案类入口全部经由 `can_view_full_archive`：
#   1. 详情页        `blueprints/customers.py::customer_detail` / `render_detail`
#   2. 编辑表单      `blueprints/customers.py::edit_customer`（GET/POST）
#   3. 阶段变更      `blueprints/customers.py::change_stage`
#   4. 档案类导出    `blueprints/customers.py::export_customers` / `export_followups`
# 另有移交页 `blueprints/crm.py::transfer` 复用同一闸门。
# 写权限的耦合见 `can_edit_customer`：白名单角色在该客户上同时获得编辑权，
# 其余角色一律 False（只改本元组即可同时收放读与写）。
#
# 范围边界（D88 未决项，现状不变）：`is_public_pool_customer` 只认 `public`，
# 因此 `locked`（总经理锁定）客户**不**受本白名单约束 —— 锁定客户对 GM/SUPER
# 照旧可看完整档案、对部门经理/员工照旧不可见（`customer_visible` 的 locked 分支）。
PUBLIC_ARCHIVE_ALLOWED_ROLES: tuple[str, ...] = (GM, SUPER)

# 拒绝时的统一提示（路由 302/403 都用它，口径唯一）
PUBLIC_DETAIL_DENIED_MESSAGE = (
    "公共池客户在认领形成归属前不提供完整档案，请从公共客户池查看（V1.3 §5.1）"
)


def is_public_pool_customer(customer) -> bool:
    """是否处于「未形成归属」的公共池状态（§5.1 的脱敏对象）。"""
    return getattr(customer, "pool_status", None) == "public"


def can_view_full_archive(customer, ctx: PermissionContext | None = None) -> bool:
    """能否查看客户的**完整档案**（详情 / 编辑表单 / 档案类导出）。

    非公共池（private / locked）客户行为不变：可见性仍由 ``customer_visible`` 决定，
    本函数只回答「这个客户此刻有没有完整档案可看」。

    公共池（认领前）按 ``PUBLIC_ARCHIVE_ALLOWED_ROLES`` 判定（A2 裁定：
    总经理 / 超管可看，部门经理 / 员工 / 协办 / 匿名仍不可看）；
    ``ctx`` 只用于该白名单，传 None（无请求上下文）时同样 fail-closed。
    """
    if not is_public_pool_customer(customer):
        return True
    return bool(ctx is not None and ctx.role in PUBLIC_ARCHIVE_ALLOWED_ROLES)


# ---------------------------------------------------------------------------
# 旧接口兼容包装（后续逐步迁移到 PermissionContext）
# ---------------------------------------------------------------------------

def _compat_user(user: User | None):
    """未显式传用户时回退到 Flask-Login 当前用户；无请求上下文仍保持 anon。"""
    if user is not None:
        return user
    return current_user if has_request_context() else None


def public_query(q: str = "", region: str = "", ctx: PermissionContext | None = None):
    """返回公共池查询对象（名称/地区筛选 + 排除锁定 + 板块分区）。

    C1 / 施工单 0010：公共池**列表**也必须过板块闸门。列表走这里、详情/认领走
    `customer_visible`，两处必须由同一个 `public_segment_clause` /
    `public_segment_allows` 决定，否则会出现「列表看得到、点进去 403」的
    D13 自相矛盾。``ctx`` 省略时按当前登录用户构造（兼容旧调用方）。
    """
    if ctx is None:
        ctx = build_permission_context(_compat_user(None))
    query = Customer.query.filter(
        Customer.is_deleted.is_(False),
        Customer.pool_status == "public",
    )
    segment_clause = public_segment_clause(ctx)
    if segment_clause is not None:
        query = query.filter(segment_clause)
    if q:
        query = query.filter(Customer.name.ilike(f"%{q}%"))
    if region:
        query = query.filter(Customer.region == region)
    return query

def crm_mode() -> bool:
    """兼容旧接口：返回 CRM 分级模式是否开启。"""
    from config import crm_enabled
    return crm_enabled()


def in_sales_scope(user: User | None) -> bool:
    """兼容旧接口：判定用户是否在 CRM 销售条线范围内。"""
    ctx = build_permission_context(_compat_user(user))
    return ctx.in_sales_scope()


def visible_customer_query(user: User | None = None, *, include_public: bool = False, include_locked: bool = False):
    """兼容旧接口：返回当前用户可见客户的查询对象。

    默认只返回私有客户；公共池有自己的页面（`/crm/public`），
    私有客户列表/导出不应混入无归属的公共池客户。
    """
    ctx = build_permission_context(_compat_user(user))
    return customer_query(ctx, include_public=include_public, include_locked=include_locked)


def in_scope(customer: Customer, user: User | None = None) -> bool:
    """兼容旧接口：单条客户可见性判断。"""
    ctx = build_permission_context(_compat_user(user))
    return customer_visible(customer, ctx)


def customer_visible_or_404(cid: int, user: User | None = None) -> Customer:
    """兼容旧接口：取单条并校验可见性；不存在 404，越权 403。"""
    ctx = build_permission_context(_compat_user(user))
    return customer_get_or_403(cid, ctx)
