"""**兼容壳（deprecated）**：旧数据范围入口，内部转调统一出口 `utils.data_scope`。

定位
----
本模块曾经是"第二套实现"。PK-05 第二阶段起，它只剩三个**签名保持不变**的转发函数，
角色 → 档位的**真源**只在 :mod:`utils.data_scope` / :mod:`domain.data_scope` 维护：

===================  ==========================================  ============================
旧入口（本文件）        现转调                                        返回
===================  ==========================================  ============================
``apply_scope``        ``data_scope.scoped(query, model, ctx, …)``    过滤后的 ``Query``
``in_scope``           ``data_scope.visible(obj, ctx, …)``            ``bool``
``get_scoped_or_404``  ``data_scope.scoped_or_404(model, obj_id, …)`` 对象 / 404 / 403
===================  ==========================================  ============================

**新代码请直接** ``from utils.data_scope import scoped, visible, scoped_or_404``；
本文件保留只为让既有调用方（合同/时效/看板/搜索/供应商/应收/交接/附件/仓储 …）
一行都不用改。刻意**不加运行期 DeprecationWarning**：这些入口仍在被人合法使用，
刷日志只会淹没真正的问题；"已废弃"是给评审与新代码看的注释语义。

本兼容壳锁定的是"改造前"口径（PK-05 验收：除"子部门"两档外**逐项一致**）
--------------------------------------------------------------------
新出口的 ``staff`` 档是 ``SELF``（仅本人主负责），而 ``utils/scope.py`` 改造前的口径是
**"本部门 ``dept_id`` OR 本人 ``owner_id``"**。通用资产（合同/供应商/时效/看板/搜索/
附件/交接）一直按"本部门"在用，直接换成 ``SELF`` 会让员工在这些入口少看一整个部门的
记录（实测：同一夹具下员工 /search 8→4、/contracts 2→1，另一员工 4→0；也会让
``tests/test_global_search.py`` / ``test_dashboard_export.py`` / ``test_contract_fields.py``
变红）。因此本壳用新出口**官方扩展点** ``extra_scope`` 把"本部门"补回员工档：

* ``extra_scope=DataScope(dept_ids={我的部门})`` 只在当前角色含 ``SELF`` 档（即员工）
  且 ``users.dept_id`` 有效时传入；经 ``combine`` 并进角色档位后仍是
  ``WHERE dept_id IN (本部门) OR owner_id = 我`` —— **与改造前逐字同口径**；
* 超管 / 总经理（``ALL``）、部门经理（``DEPT_AND_CHILD`` ∪ ``DEPT_LEAD_AND_CHILD``）、
  匿名（零权限恒假）都**不**补：经理的两档是施工单认可的**有意修正**（本部门及子部门 +
  我负责的部门及子部门），演示/当前数据是扁平部门，可见集合不变；
* 未登录 / 零权限仍然恒假（``Model.id IS NULL``），不会因为补分支而放行。

真实口径（改造后，与改造前一致）
--------------------------------
* 超级管理员：``ALL``——全部数据（2026-12-08 客户裁定：参与业务、不受部门限制）；
* 总经理：``ALL``——全部销售部门数据，不受本部门限制（D94）；
* 部门经理：``本部门及子部门 ∪ 我负责的部门及子部门``（**唯一**有意修正处）；
* 员工：**本部门 ∪ 本人**（旧口径，由上面的 ``extra_scope`` 桥接；协办/公共池不在
  本链路，见 ``utils/customer_scope.py``，阶段二后半再合并）；
* 未登录 / 未登记角色：零权限**恒假**。

其它行为差异与风险
------------------
* 两列都缺的模型：旧实现 ``if not conditions: return query`` 静默返回**全量**；新出口抛
  :class:`utils.data_scope.ScopeModelError`（fail-closed，清单 N27）。现有调用点的模型
  （Customer / Contract / Supplier / ExpiryItem / User）都至少有一列，不会触发；新增
  调用点若用到无 ``dept_id``/``owner_id`` 的模型，须改用 ``system_call(...)`` 显式声明。
* ``in_scope(User)``（``blueprints/handover.py``）：``User`` 只有 ``dept_id``、无
  ``owner_id``，新出口的 ``SELF`` 档在它身上产不出分支；本壳传的 ``extra_scope``
  正是为这种"只有部门维度"的对象兜底，行为与改造前一致。
"""
from domain.data_scope import DataScope, ScopeTier
from utils import data_scope

__all__ = ["apply_scope", "get_scoped_or_404", "in_scope"]


def _positive_int(value):
    """归一 id：``None`` / 非数字 / ``<=0`` 一律当"无"（与 data_scope 同口径）。"""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _legacy_dept_scope(ctx):
    """旧口径给"员工"补回"本部门"；其余角色返回 ``None``（不补）。"""
    dept_id = _positive_int(getattr(ctx, "dept_id", None))
    if dept_id is None:
        return None
    tiers = data_scope.role_tiers(ctx)
    # 只有"含 SELF 档"的角色（当前仅有 staff）才需要补本部门；
    # 超管/总经理是 ALL，经理有自己的部门档，匿名没有档位。
    if not any(tier is ScopeTier.SELF for _label, tier in tiers):
        return None
    return DataScope(dept_ids=frozenset({dept_id}))


def _context_and_extra():
    """解析当前上下文，并算出给新出口的 ``extra_scope``（员工补本部门）。"""
    ctx = data_scope.current_context()
    return ctx, _legacy_dept_scope(ctx)


def apply_scope(query, model):
    """【deprecated】给查询叠加当前登录人的数据范围（转调新出口）。

    签名与返回类型不变；口径见模块 docstring（员工仍含本部门）。
    """
    ctx, extra = _context_and_extra()
    return data_scope.scoped(query, model, ctx=ctx, extra_scope=extra)


def in_scope(obj):
    """【deprecated】单个对象是否在当前登录人的数据范围内（转调新出口）。

    签名与返回类型不变；与 :func:`apply_scope` 共用同一套口径（含员工的部门分支）。
    """
    ctx, extra = _context_and_extra()
    return data_scope.visible(obj, ctx=ctx, extra_scope=extra)


def get_scoped_or_404(model, obj_id):
    """【deprecated】取对象并校验数据范围：不存在 → 404，越权 → 403。

    签名与返回类型不变；转调新出口，口径与 :func:`in_scope` 一致。
    """
    ctx, extra = _context_and_extra()
    return data_scope.scoped_or_404(model, obj_id, ctx=ctx, extra_scope=extra)
