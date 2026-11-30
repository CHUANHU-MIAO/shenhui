"""发票 OCR 识别服务（M2）：OCR 取文字 → 对话模型抽字段 → 人工确认关联合同。

AI 只产出建议字段，不写业务库；关联合同、写库由路由 + receivable_service 完成。
与合同/证书识别共用 utils.ai_ocr 两段链路（OCR 专用 Key + 对话 API）。
"""
import json

from utils import money

INVOICE_FIELDS = ["invoice_no", "title", "amount", "invoice_date", "seller", "buyer", "remark"]

FIELD_HINTS = """请从发票 OCR 文字中提取以下字段，输出严格的 JSON（不要 markdown 代码块、不要解释文字）：
{
  "invoice_no": "发票号码，找不到填空字符串",
  "title": "发票抬头/购买方名称，找不到填空字符串",
  "amount": "价税合计金额，纯数字（元），找不到填 0",
  "invoice_date": "开票日期，格式 YYYY-MM-DD，找不到填空字符串",
  "seller": "销售方名称，找不到填空字符串",
  "buyer": "购买方名称，找不到填空字符串",
  "remark": "其他要点（发票类型、税率、项目名称等），没有填空字符串"
}
只输出这个 JSON 对象，字段必须齐全。金额不要带单位和逗号，日期补全为 YYYY-MM-DD。
只写文字里明确出现的事实，不要推测。"""


def _extract_json(text):
    from utils.ai_ocr import AiError
    if not text:
        raise AiError("模型没有返回内容。")
    s = text.strip()
    if s.startswith("```"):
        s = s.strip("`")
        if s.lower().startswith("json"):
            s = s[4:]
    start, end = s.find("{"), s.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise AiError("模型返回的不是 JSON，无法解析。可重试一次。")
    try:
        return json.loads(s[start:end + 1])
    except json.JSONDecodeError as exc:
        raise AiError(f"模型返回的 JSON 格式有误：{exc}")


def _normalize(result):
    out = {}
    for key in INVOICE_FIELDS:
        value = result.get(key, "")
        if key == "amount":
            try:
                cleaned = str(value).replace(",", "").replace("¥", "").replace("元", "").strip()
                out[key] = money.to_float(cleaned)
            except (TypeError, ValueError):
                out[key] = 0.0
        else:
            out[key] = ("" if value is None else str(value)).strip()
    return out


def is_ready():
    from utils.ai_ocr import is_configured
    return is_configured()


def recognize(path, filename=None, on_stage=None):
    """识别单张发票，返回 (建议字段, 原始记录文本)。"""
    from utils import ai_ocr
    from utils.ai_ocr import AiError

    cfg = ai_ocr.ai_config()
    ocr = ai_ocr.ocr_config()
    if not cfg["enabled"]:
        raise AiError("AI 识别未启用，请让超级管理员在「系统设置」中开启。")
    if not cfg["api_key"]:
        raise AiError("对话 API 未配置：请在「系统设置 → 对话 API」填写 Key 并保存。")
    if not ocr["api_key"]:
        raise AiError("OCR 接口未配置：请在「系统设置 → OCR 接口」填写专用 Key 并保存。")

    def stage(name, message, **meta):
        if on_stage is not None:
            on_stage(name, message, **meta)

    stage("ocr", "正在识别发票文字…", progress=12)
    pages, meta = ai_ocr.ocr_file(path, filename)
    stage("extract", f"已识别 {meta['pages']} 页，正在归纳发票字段…", progress=62, pages=meta["pages"])

    body = "\n\n".join(
        f"【第{i + 1}页】\n{text}" for i, text in enumerate(pages[: cfg["max_pages"]]) if text
    ).strip()
    if len(body) < 10:
        raise AiError("OCR 没有识别到可用文字：可能是空白页或图片过于模糊，请换清晰的原件重试。")
    if len(body) > ai_ocr.TEXT_BUDGET:
        body = body[:ai_ocr.TEXT_BUDGET] + "\n…（后文过长已截断）"

    prompt = (
        "下面是一张发票经 OCR 得到的文字，可能含错字、断行和表格错位。\n"
        "请只在文字范围内提取，不要推测文件里没写的内容。\n\n"
        f"=== 文件文字开始 ===\n{body}\n=== 文件文字结束 ===\n\n"
        + FIELD_HINTS
    )
    chat_meta = {}
    data = ai_ocr._post(
        f"{cfg['base_url']}/chat/completions",
        {"model": cfg["model"], "messages": [{"role": "user", "content": prompt}], "temperature": 0},
        cfg["api_key"], cfg["timeout"], chat_meta,
    )
    text, choice = ai_ocr.extract_text(data)
    if not text:
        raise AiError(
            "模型没有返回识别内容（finish_reason="
            f"{choice.get('finish_reason') or '空'}）。请稍后重试。"
        )
    result = _extract_json(text)
    header = (
        f"OCR：{meta['pages']} 页 / {meta.get('elapsed', 0)} 秒"
        f"｜字段提取：{cfg['model']} / {chat_meta.get('elapsed', 0)} 秒"
    )
    return _normalize(result), header + "\n\n模型输出：\n" + text[:2000]
