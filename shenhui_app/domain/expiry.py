"""时效域规则：提醒窗口、分级、编号、申报说明归类。纯 Python。"""
from datetime import date


NOTE_HINTS = ("申报说明", "申报材料", "换证说明", "年审说明", "情况说明")

# 证书/专利类时效文件才提供 OCR 识别（用户口径：其他类型可不识别）
# 类别名或文件名命中任一关键词即视为可识别对象。
OCR_CATEGORY_HINTS = ("证书", "专利", "资质", "著作权", "商标", "认证", "执照")
OCR_NAME_HINTS = ("证书", "专利", "著作权", "商标", "资质", "认证")


def is_ocr_eligible(category, name=""):
    """判断时效文件是否属于证书/专利类，值得做 OCR。纯规则，可单测。"""
    text = f"{category or ''} {name or ''}"
    return any(h in text for h in OCR_CATEGORY_HINTS + OCR_NAME_HINTS)


def window_for(days, w1=10, w2=3):
    """提醒窗口判定：已过期 / T-3 / T-10 / 不提醒。

    规则集中在此，reminder_job 与页面共用，避免两处口径不一致。
    """
    if days is None:
        return None
    if days < 0:
        return "已过期"
    if days <= w2:
        return "T-3"
    if days <= w1:
        return "T-10"
    return None


def level_for(expiry_date, status="有效", today=None, w1=10, w2=3):
    """到期分级：void/expired/urgent/warn/near/normal/longterm。"""
    if status == "已作废":
        return "void"
    if not expiry_date:
        return "longterm"
    today = today or date.today()
    days = (expiry_date - today).days
    if days < 0:
        return "expired"
    if days <= w2:
        return "urgent"
    if days <= w1:
        return "warn"
    if days <= 30:
        return "near"
    return "normal"


def next_item_no(existing_numbers):
    prefix = "T-"
    nums = []
    for no in existing_numbers:
        if no and no.startswith(prefix):
            tail = no[len(prefix):]
            if tail.isdigit():
                nums.append(int(tail))
    return f"{prefix}{(max(nums) + 1) if nums else 1:04d}"


def is_declare_note(filename):
    return any(h in (filename or "") for h in NOTE_HINTS)


def ai_apply_ready(item, attachments):
    """AI 辅助申报入口显示门槛：有原件 + 有申报说明（文本或附件）。"""
    has_original = any(not is_declare_note(a.original_name) for a in attachments)
    has_note = bool((getattr(item, "apply_note", "") or "").strip()) or any(
        is_declare_note(a.original_name) for a in attachments
    )
    return has_original and has_note
