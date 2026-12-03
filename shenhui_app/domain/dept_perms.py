"""部门类型与权限模板（纯 Python，不碰数据库）。

职责边界：
- 这里只回答「某个类型的部门，默认每个模块给什么权限」；
- 真正写 Permission 表由 cli/db_init.seed_department_permissions 与后台路由完成；
- 运行时判定永远看 Permission 表，不看部门类型（类型只是建档时的起点）。
"""
from config import (
    ACTION_KEYS,
    DEFAULT_DEPT_TYPE,
    DEPT_TYPE_KEYWORDS,
    DEPT_TYPE_LABELS,
    DEPT_TYPE_TEMPLATES,
    MODULE_KEYS,
    MODULE_LABELS,
)


def normalize_type(value):
    """未知/空值一律落到 other，避免脏类型让模板取空。"""
    value = (value or "").strip()
    return value if value in DEPT_TYPE_TEMPLATES else DEFAULT_DEPT_TYPE


def type_label(value):
    return DEPT_TYPE_LABELS.get(normalize_type(value), DEPT_TYPE_LABELS[DEFAULT_DEPT_TYPE])


def infer_type(name):
    """按部门名猜类型：只在老库升级/手工建档时用，猜不中就是 other。"""
    text = (name or "").strip()
    for key, words in DEPT_TYPE_KEYWORDS:
        if any(w in text for w in words):
            return key
    return DEFAULT_DEPT_TYPE


def template(dept_type):
    """返回 {module: {action: bool}}，覆盖全部模块与动作。

    「编辑从属于查看」在这里再兜一次：模板里写错也不会有 view=False/edit=True。
    """
    raw = DEPT_TYPE_TEMPLATES.get(normalize_type(dept_type), {})
    result = {}
    for module in MODULE_KEYS:
        view, edit = raw.get(module, (False, False))
        view = bool(view)
        result[module] = {
            "view": view,
            "edit": bool(edit) and view,
        }
    return result


def seed_defaults(dept_type):
    """转成 seed_department_permissions 需要的 {module: {action: allowed}}。"""
    return {m: dict(actions) for m, actions in template(dept_type).items()}


def editable_modules(dept_type):
    """一句话摘要，给权限页/部门列表做副标注。"""
    tpl = template(dept_type)
    labels = []
    for module in MODULE_KEYS:
        acts = tpl[module]
        if acts["edit"]:
            labels.append(MODULE_LABELS.get(module, module))
        elif acts["view"]:
            labels.append(f"{MODULE_LABELS.get(module, module)}(只读)")
    return labels or ["无"]


def diff_count(matrix, dept_type, dept_id=None):
    """当前矩阵与该类型模板的差异格数，用来提示「哪些部门已偏离模板」。"""
    tpl = template(dept_type)
    n = 0
    for module in MODULE_KEYS:
        for action in ACTION_KEYS:
            expected = tpl[module][action]
            actual = matrix.get((dept_id, module, action))
            if bool(actual) != expected:
                n += 1
    return n
