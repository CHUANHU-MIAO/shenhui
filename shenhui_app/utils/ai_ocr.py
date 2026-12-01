"""AI 识别：OCR 接口取文字 + 对话模型抽字段（两段式，凭据各自独立）。

链路：
    附件 --multipart--> OCR 接口（固定：DeepSeek） --> 每页文本
         --清洗版面标记--> 对话模型（设置页可填任意 OpenAI 兼容接口） --> 标准字段

两段凭据分开（2026-11-30）：
- OCR 只能用 DeepSeek 官方接口，Key 单独存在 `ai_ocr_api_key`（老配置回退到 ai_api_key）；
- 对话模型（字段抽取、AI 助手）用 `ai_base_url` + `ai_api_key` + `ai_model`，
  可换成任意大模型。这样把对话 Key 换成别家时，OCR 不会跟着失效。

设计要点：
- 只用标准库（urllib/zlib/struct）发请求、生成探测图，不新增依赖。
- 接口限制：文件 ≤100MiB、≤1000 页、总时长 180 秒、同账号并发 15 路。
- 识别过程中的错误统一抛 AiError，message 直接能展示给经办人。
"""
import json
import re
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from pathlib import Path

from utils import money

from models import get_setting

# DeepSeek 官方默认地址（可在设置页改；官方文档：
# https://api-docs.deepseek.com/zh-cn/api/ocr 、
# https://api-docs.deepseek.com/zh-cn/api/create-chat-completion/）
OCR_URL = "https://api.deepseek.com/v1/tools/ocr"
DEFAULT_BASE_URL = "https://api.deepseek.com"   # 官方 OpenAI 格式 Base URL
DEFAULT_MODEL = "deepseek-flash"                # 官方当前模型名

# OCR 接口能吃的格式（官方：PDF / Word / PowerPoint / 常见图片）
OCR_EXTS = {
    "pdf", "doc", "docx", "ppt", "pptx",
    "png", "jpg", "jpeg", "webp", "gif", "bmp", "tif", "tiff",
}

MIME_TYPES = {
    "pdf": "application/pdf",
    "doc": "application/msword",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "ppt": "application/vnd.ms-powerpoint",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "gif": "image/gif",
    "bmp": "image/bmp",
    "tif": "image/tiff",
    "tiff": "image/tiff",
}

OCR_MAX_BYTES = 100 * 1024 * 1024   # 官方上限 100 MiB
OCR_TIMEOUT = 200                   # 官方总时长 180 秒，留一点余量
TEXT_BUDGET = 24000                 # 送进对话模型的字数上限，防止超上下文

# 要求模型返回的字段，与合同表标准字段一一对应
CONTRACT_FIELDS = [
    "contract_no", "name", "counterparty", "type", "amount",
    "sign_date", "start_date", "end_date", "region", "remark",
]

# 我方主体：合同里出现这些名称（含简称/别名）时不进「对方单位」
OUR_COMPANY = "邯郸市金方砖网络科技有限责任公司"
OUR_COMPANY_KEYWORDS = ("金方砖",)


def normalize_company_name(name):
    """统一全角/半角括号与空白，便于判定“是不是我方”。"""
    text = str(name or "").strip()
    text = text.replace("（", "(").replace("）", ")")
    return re.sub(r"\s+", "", text)


def is_our_company(name):
    text = normalize_company_name(name)
    return all(keyword in text for keyword in OUR_COMPANY_KEYWORDS)


FIELD_HINTS = """请从合同文字中提取以下字段，输出严格的 JSON（不要 markdown 代码块、不要解释文字）：
{
  "party_a": "甲方全称，找不到填空字符串",
  "party_b": "乙方全称，找不到填空字符串",
  "other_parties": ["丙方等其他签约单位全称；没有就填空数组 []"],
  "our_role": "我方在合同中的身份：甲方 或 乙方；判断不了填空字符串",
  "contract_no": "合同编号，找不到填空字符串",
  "name": "合同名称",
  "counterparty": "对方单位：先列出全部签约单位，去掉我方，剩下的单位用中文逗号「，」连接；没有填空字符串",
  "type": "合同类型，只能是：销售合同 或 采购合同 之一；判断不了填空字符串",
  "amount": "合同金额，纯数字（元），没有则填 0",
  "sign_date": "签订日期，格式 YYYY-MM-DD，找不到填空字符串",
  "start_date": "生效/起始日期，格式 YYYY-MM-DD，找不到填空字符串",
  "end_date": "到期/终止日期，格式 YYYY-MM-DD，长期或没有则填空字符串",
  "region": "项目所在地或业务地区，找不到填空字符串",
  "remark": "其他需要备注的关键信息（付款方式、质保期、违约条款等），没有填空字符串",
  "extra": {"条目名称": "条目内容"}
}
我方固定为「邯郸市金方砖网络科技有限责任公司」，名称中的括号全角/半角、是否带“河北”、是否用简称，都算我方。
对方单位必须排除我方；如果合同有甲方、乙方、丙方等多个单位，只把非我方的单位用中文逗号「，」连接后填入 counterparty。
合同类型按我方身份判断：我方是甲方 → 采购合同；我方是乙方 → 销售合同；判断不了填空字符串。
如果合同使用买方/卖方、需方/供方等称谓，请对应判断：我方是买方/需方算甲方，卖方/供方算乙方，并填入 our_role。
extra 用于收录上面没有对应字段、但经办人会用到的要点，例如发票号、税率、结算方式、验收节点、保证金比例、联系人电话。
最多 8 条，条目名称用简短中文（不超过 8 个字），内容只写文字里明确写着的事实，不要推测。没有就填空对象 {}。
只输出这个 JSON 对象，字段必须齐全。金额不要带单位和逗号。日期必须补全为 YYYY-MM-DD。"""


def store_temp_file(file_storage):
    """把上传文件存到临时目录，供后台识别线程使用。返回 (路径, 安全文件名)。

    合同/时效/发票识别共用，避免各处重复校验格式与大小。
    """
    import uuid
    from config import ALLOWED_EXTENSIONS, UPLOAD_DIR
    from utils.attachments import clean_filename

    name = clean_filename(file_storage.filename)
    if not name:
        raise AiError("文件名无效，请重新选择。")
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in ALLOWED_EXTENSIONS:
        raise AiError("文件类型不支持。")
    if ext not in OCR_EXTS:
        raise AiError(
            f"识别不支持 .{ext} 格式：请选择 PDF、Word（doc/docx）、PPT 或图片。"
        )
    content = file_storage.read()
    if not content:
        raise AiError("文件内容为空，请重新选择。")
    if len(content) > OCR_MAX_BYTES:
        raise AiError(f"文件 {len(content) / 1024 / 1024:.1f}MB 超过上限 100MB，请压缩或拆分。")
    tmp_dir = Path(UPLOAD_DIR) / ".ai_tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    path = tmp_dir / f"{uuid.uuid4().hex}.{ext}"
    path.write_bytes(content)
    return path, name


def preview_kind(filename):
    """附件的预览类型：pdf / image / none。"""
    ext = (filename or "").rsplit(".", 1)[-1].lower()
    if ext == "pdf":
        return "pdf"
    if ext in {"jpg", "jpeg", "png", "gif", "bmp", "webp"}:
        return "image"
    return "none"


class AiError(Exception):
    """AI 识别过程中的可预期错误，message 可直接展示给用户。"""

    def __init__(self, message, status=None, detail=""):
        super().__init__(message)
        self.status = status
        self.detail = detail or ""


# ---------------------------------------------------------------- 配置

def normalize_base_url(url):
    """去掉末尾斜杠；只填域名时补 /v1；粘了整条 /chat/completions 也纠正掉。"""
    value = (url or "").strip().rstrip("/")
    if not value:
        return ""
    for suffix in ("/chat/completions", "/completions"):
        if value.endswith(suffix):
            value = value[: -len(suffix)].rstrip("/")
    parts = urllib.parse.urlsplit(value)
    if parts.path in ("", "/"):
        value = value + "/v1"
    return value


def _int_setting(key, default, low, high):
    try:
        value = int(get_setting(key, str(default)) or default)
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


def _float_or_none(key):
    try:
        text = (get_setting(key, "") or "").strip()
        return None if not text else float(text)
    except (TypeError, ValueError):
        return None


def _int_or_none(key):
    try:
        text = (get_setting(key, "") or "").strip()
        return None if not text else int(text)
    except (TypeError, ValueError):
        return None


def ai_config():
    """读取并归一化 AI 配置（对话模型 + 通用参数），地址与模型都给默认值。

    保留该函数名供 ai_gateway 等既有调用方使用；OCR 专用 Key 单独从
    ocr_config() 取，避免把对话 Key 误当成 OCR Key。
    温度 / 最大输出 / 思考强度留空时不放进请求，兼容第三方模型。
    """
    purpose = (get_setting("ai_ocr_purpose", "") or "").strip()
    if purpose not in ("text_recognition", "rich_layout_recognition"):
        purpose = "text_recognition"
    temperature = _float_or_none("ai_temperature")
    if temperature is not None and not 0 <= temperature <= 2:
        temperature = None
    max_tokens = _int_or_none("ai_max_tokens")
    if max_tokens is not None and not 1 <= max_tokens <= 393216:
        max_tokens = None
    effort = (get_setting("ai_reasoning_effort", "") or "").strip()
    if effort not in ("none", "low", "high", "max"):
        effort = ""
    return {
        "enabled": (get_setting("ai_enabled", "0") or "0") == "1",
        "base_url": normalize_base_url(get_setting("ai_base_url", "")) or DEFAULT_BASE_URL,
        "api_key": (get_setting("ai_api_key", "") or "").strip(),
        "model": (get_setting("ai_model", "") or "").strip() or DEFAULT_MODEL,
        "timeout": _int_setting("ai_timeout", 120, 30, 300),
        "max_pages": _int_setting("ai_max_pages", 5, 1, 20),
        "temperature": temperature,
        "max_tokens": max_tokens,
        "reasoning_effort": effort,
        "purpose": purpose,
        "ocr_url": OCR_URL,
    }


def ocr_config():
    """OCR 接口配置：地址可改，Key 独立。

    老库没有 ai_ocr_api_key 时回退到 ai_api_key，升级后不丢配置；
    没有 ai_ocr_url 时回退到 DeepSeek 官方地址。
    """
    cfg = ai_config()
    ocr_key = (get_setting("ai_ocr_api_key", "") or "").strip()
    url = (get_setting("ai_ocr_url", "") or "").strip().rstrip("/") or OCR_URL
    return {
        "enabled": cfg["enabled"],
        "api_key": ocr_key or cfg["api_key"],
        "key_source": "ocr" if ocr_key else "legacy",
        "purpose": cfg["purpose"],
        "url": url,
        "timeout": _int_setting("ai_ocr_timeout", 200, 30, 300),
    }


def build_chat_payload(cfg, messages, tools=None, **overrides):
    """按设置页参数组装 chat/completions 请求体；调用方可覆盖单项参数。"""
    payload = {
        "model": cfg["model"],
        "messages": messages,
        "stream": False,
    }
    for key in ("temperature", "max_tokens"):
        if cfg.get(key) is not None:
            payload[key] = cfg[key]
    if cfg.get("reasoning_effort"):
        payload["reasoning_effort"] = cfg["reasoning_effort"]
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    payload.update(overrides)
    return payload


def is_configured():
    """合同/发票识别是否可用：启用 + 对话 Key + OCR Key 三者齐备。"""
    cfg = ai_config()
    ocr = ocr_config()
    return bool(cfg["enabled"] and cfg["api_key"] and ocr["api_key"])


# ---------------------------------------------------------------- 文本清洗

_TOKEN_RE = re.compile(r"<[|｜][^<>]{0,24}[|｜]>")
_BOX_RE = re.compile(r"\[\[\s*-?\d+\s*,\s*-?\d+\s*,\s*-?\d+\s*,\s*-?\d+\s*\]\]")


def clean_ocr_text(text):
    """去掉 OCR 保留的版面标记：<|ref|>…<|/ref|>、<|box|>[[x1,y1,x2,y2]]<|/box|>。

    这些标记对话模型读不懂，留着只会干扰；但正文本身不做任何删改。
    """
    value = _BOX_RE.sub("", text or "")
    value = _TOKEN_RE.sub("", value)
    value = re.sub(r"[ \t\u3000]+\n", "\n", value)
    value = re.sub(r"\n{3,}", "\n\n", value)
    value = re.sub(r"[ \t]{2,}", " ", value)
    return value.strip()


# ---------------------------------------------------------------- HTTP

def _multipart(fields, file_field, filename, content, mime):
    """拼 multipart/form-data。purpose 等普通字段排在 file 之前（官方要求）。"""
    boundary = "----shenhui" + uuid.uuid4().hex
    chunks = []
    for name, value in fields:
        chunks.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode("utf-8")
        )
    # 文件名走 ASCII，扩展名保留（接口按内容判断格式，中文名反倒可能出问题）
    safe_name = "document" + Path(filename or "").suffix.lower()
    chunks.append(
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; '
            f'filename="{safe_name}"\r\nContent-Type: {mime}\r\n\r\n'
        ).encode("utf-8")
    )
    chunks.append(content)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return boundary, b"".join(chunks)


def _json_body(resp):
    """读响应体并按 JSON 解析。OCR 接口识别期间会先发换行保活，需 strip 后再解析。"""
    raw = resp.read().decode("utf-8", "ignore")
    text = raw.strip()
    if not text:
        raise AiError("接口返回空内容，请稍后重试。")
    try:
        return json.loads(text), raw
    except json.JSONDecodeError:
        raise AiError(
            "接口返回的不是 JSON。若 Base URL 填的是网页地址，请改成接口地址（形如 https://api.deepseek.com/v1）。",
            detail=text[:400],
        )


def _ocr_post(content, filename, api_key, purpose, timeout, meta=None, url=None):
    """调用 OCR 接口（默认 DeepSeek）。返回 (解析后的 JSON, 原始响应文本)。"""
    ext = Path(filename or "").suffix.lstrip(".").lower()
    mime = MIME_TYPES.get(ext, "application/octet-stream")
    boundary, body = _multipart([("purpose", purpose)], "file", filename, content, mime)
    req = urllib.request.Request(
        url or OCR_URL, data=body, method="POST",
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
        },
    )
    started = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data, raw = _json_body(resp)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "ignore")[:600]
        except Exception:  # noqa: BLE001
            pass
        if meta is not None:
            meta["elapsed"] = round(time.time() - started, 2)
        raise AiError(_ocr_http_message(exc.code, detail), exc.code, detail)
    except urllib.error.URLError as exc:
        reason = str(exc.reason).rstrip("。")
        raise AiError(
            f"连不上 OCR 接口（{reason}）。请确认服务器能访问 api.deepseek.com："
            "内网专机需放行该域名，或给本机配置代理。"
        )
    except TimeoutError:
        raise AiError("OCR 请求超时（接口总时长上限 180 秒）。文件页数多时请拆分后重试。")
    if meta is not None:
        meta["elapsed"] = round(time.time() - started, 2)
    if isinstance(data, dict) and data.get("error"):
        message = (data["error"] or {}).get("message") if isinstance(data["error"], dict) else str(data["error"])
        raise AiError(_ocr_error_text(message), detail=json.dumps(data, ensure_ascii=False)[:600])
    return data, raw


def _ocr_http_message(code, detail):
    """把 OCR 接口的状态码翻成经办人看得懂的话（对照官方错误表）。"""
    mapping = {
        400: "OCR 请求不合法（400）：文件无法解析、格式不支持，或 purpose 取值有误。请换一份文件重试。",
        401: "OCR 鉴权失败（401）：API Key 不正确或已失效，请在「系统设置 → AI 设置」重新填写。",
        402: "账户余额不足（402）：请充值后重试。",
        403: "OCR 无权限访问（403）：请确认该 Key 已开通 OCR 接口权限。",
        408: "上传过慢（408）：网络中断或上传超过 120 秒，请检查网络后重试。",
        413: "文件超过 100MB（413）：请压缩或拆分后再识别。",
        429: "识别并发超限（429）：同一账号最多同时识别 15 个文件，请稍后重试。",
        500: "OCR 服务处理失败（500），请稍后重试。",
        503: "OCR 服务繁忙（503），请稍后重试。",
        504: "OCR 处理超时（504），请减少页数后重试。",
    }
    base = mapping.get(code)
    if base:
        return base
    return f"OCR 接口返回错误 {code}：{(detail or '')[:200] or '未知原因'}"


def _ocr_error_text(message):
    """识别开始后状态码已是 200，失败信息在 body 的 error 里。"""
    text = (message or "").strip()
    low = text.lower()
    if "password" in low:
        return "这份文件设置了打开密码，请去掉密码后重新上传。"
    if "more than 1000 pages" in low:
        return "文档超过 1000 页，OCR 接口无法处理，请拆分后上传。"
    if "too large" in low:
        return "文件超过 100MB，请压缩或拆分后再识别。"
    if "did not finish" in low or "timeout" in low:
        return "OCR 识别超时（接口总时长 180 秒），请拆分文件后重试。"
    if "could not be parsed" in low or "not supported" in low or "could not be decoded" in low:
        return "文件无法解析：可能已损坏，或格式不被支持。请转成 PDF 或图片后重试。"
    if "temporarily unavailable" in low or "internal server error" in low:
        return "OCR 服务暂时不可用，请稍后重试。"
    return f"OCR 识别失败：{text or '未返回原因'}"


def _post_once(url, payload, api_key, timeout):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "ignore")[:600]
        except Exception:  # noqa: BLE001
            pass
        low = detail.lower()
        if exc.code in (401, 403):
            raise AiError("模型接口鉴权失败，请检查 API Key 是否正确、是否已充值。", exc.code, detail)
        if exc.code == 404:
            model = (payload.get("model") if isinstance(payload, dict) else "") or ""
            raise AiError(
                f"模型接口地址或模型名不正确（404）。当前模型名：{model or '未填'}。"
                "DeepSeek 官方当前模型名是 deepseek-flash / deepseek-v4-pro，"
                "OpenAI 格式 Base URL 应为 https://api.deepseek.com。",
                exc.code, detail,
            )
        if exc.code == 402:
            raise AiError("模型账户余额不足（402），请充值后重试。", exc.code, detail)
        if exc.code == 429:
            raise AiError("模型接口调用频率超限（429），请稍后重试。", exc.code, detail)
        if exc.code == 400 and ("max_tokens" in low or "temperature" in low):
            raise AiError(str(detail)[:300], exc.code, detail)
        raise AiError(f"模型接口返回错误 {exc.code}：{detail or exc.reason}", exc.code, detail)
    except urllib.error.URLError as exc:
        reason = str(exc.reason).rstrip("。")
        raise AiError(f"连不上模型接口：{reason}。请检查 Base URL 与网络（内网专机需放行该域名）。")
    except TimeoutError:
        raise AiError("模型接口请求超时，请稍后重试或调大超时时间。")
    except json.JSONDecodeError:
        raise AiError("模型接口返回的不是 JSON，可能 Base URL 指向了网页而不是接口地址。")


def _post(url, payload, api_key, timeout, meta=None):
    """发请求，并按需自动兼容不同厂商的参数差异（最多重试 2 次）。"""
    started = time.time()
    queue = [payload]
    tries = 0
    last = None
    while queue and tries < 3:
        current = queue.pop(0)
        tries += 1
        try:
            data = _post_once(url, current, api_key, timeout)
            if meta is not None:
                meta["elapsed"] = round(time.time() - started, 2)
                meta["payload"] = current
            return data
        except AiError as exc:
            last = exc
            low = (exc.detail or "").lower()
            if exc.status == 400 and "max_tokens" in low and "max_tokens" in current:
                alt = {k: v for k, v in current.items() if k != "max_tokens"}
                alt["max_completion_tokens"] = current["max_tokens"]
                queue.append(alt)
                continue
            if exc.status == 400 and "temperature" in low and "temperature" in current:
                queue.append({k: v for k, v in current.items() if k != "temperature"})
                continue
            raise
    raise last or AiError("模型调用失败。")


def extract_text(data):
    """从 chat/completions 响应里取正文；推理型模型正文为空时退回 reasoning_content。"""
    try:
        choice = data["choices"][0]
    except (KeyError, IndexError, TypeError):
        raise AiError("模型返回结构异常，未取到回复内容。")
    message = choice.get("message") or {}
    content = message.get("content")
    if isinstance(content, list):
        content = "".join(
            part.get("text", "") for part in content if isinstance(part, dict)
        )
    text = (content or "").strip()
    if not text:
        text = (message.get("reasoning_content") or "").strip()
    return text, choice


# ---------------------------------------------------------------- 探测图

# 5×7 点阵，仅用于连接测试：画一张写着 OCR TEST OK 的 PNG，验证接口真的能识字
_FONT = {
    "O": ["01110", "10001", "10001", "10001", "10001", "10001", "01110"],
    "C": ["01110", "10001", "10000", "10000", "10000", "10001", "01110"],
    "R": ["11110", "10001", "10001", "11110", "10100", "10010", "10001"],
    "T": ["11111", "00100", "00100", "00100", "00100", "00100", "00100"],
    "E": ["11111", "10000", "10000", "11110", "10000", "10000", "11111"],
    "S": ["01111", "10000", "10000", "01110", "00001", "00001", "11110"],
    "K": ["10001", "10010", "10100", "11000", "10100", "10010", "10001"],
}


def probe_png(text="OCR TEST OK", scale=8):
    """生成一张白底黑字的 PNG，用于测试 OCR 接口是否连通。"""
    glyph_w, glyph_h, gap, pad = 5, 7, 1, 30
    width = len(text) * (glyph_w + gap) * scale + pad * 2
    height = glyph_h * scale + pad * 2
    pixels = bytearray(b"\xff" * (width * height * 3))
    x0 = pad
    for char in text:
        rows = _FONT.get(char.upper())
        if rows:
            for ry, row in enumerate(rows):
                for rx, bit in enumerate(row):
                    if bit != "1":
                        continue
                    for dy in range(scale):
                        for dx in range(scale):
                            x = x0 + rx * scale + dx
                            y = pad + ry * scale + dy
                            pos = (y * width + x) * 3
                            pixels[pos:pos + 3] = b"\x00\x00\x00"
        x0 += (glyph_w + gap) * scale
    raw = b"".join(
        b"\x00" + bytes(pixels[y * width * 3:(y + 1) * width * 3]) for y in range(height)
    )

    def chunk(tag, data):
        return (
            struct.pack(">I", len(data)) + tag + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


# ---------------------------------------------------------------- 连接测试

def test_connection():
    """分两步验证：① 对话模型能不能回话；② OCR 接口能不能识字。

    结果结构化返回，设置页常驻展示，不用再猜是哪一段没通。
    """
    cfg = ai_config()
    ocr = ocr_config()
    chat_url = f"{cfg['base_url']}/chat/completions"
    result = {
        "ok": False,
        "message": "",
        "url": chat_url,
        "model": cfg["model"],
        "ocr_url": ocr["url"],
        "chat": {"ok": False, "url": chat_url, "model": cfg["model"], "key": "已填" if cfg["api_key"] else "未填",
                 "elapsed": 0, "reply": "", "finish": "", "message": "", "raw": ""},
        "ocr": {"ok": False, "url": ocr["url"], "key": "专用 Key" if ocr["key_source"] == "ocr" else "兼容旧配置",
                "elapsed": 0, "status": "", "pages": 0, "text": "", "message": "", "raw": ""},
    }
    if not cfg["enabled"]:
        result["message"] = "AI 识别处于停用状态，请先把「启用 AI 识别」改成启用并保存。"
        return result
    if not cfg["api_key"] and not ocr["api_key"]:
        result["message"] = "两段都没填 Key：请在「系统设置 → AI 设置」分别填写并保存后再测试。"
        return result

    # ① 对话模型
    payload = build_chat_payload(
        cfg, [{"role": "user", "content": "请回复四个字：接口可用"}], max_tokens=64,
    )
    meta = {}
    try:
        if not cfg["api_key"]:
            raise AiError("对话 API Key 未填：请在「系统设置 → AI 设置」填写 Key 并保存。")
        data = _post(chat_url, payload, cfg["api_key"], min(cfg["timeout"], 60), meta)
        text, choice = extract_text(data)
        result["chat"].update(
            ok=True, elapsed=meta.get("elapsed", 0), reply=text,
            finish=str(choice.get("finish_reason") or ""),
            raw=json.dumps(data, ensure_ascii=False)[:1500],
            message=f"模型可用，返回：{text[:60]}" if text else
                    f"模型连通但正文为空（finish_reason={choice.get('finish_reason') or '空'}）。",
        )
    except AiError as exc:
        result["chat"].update(elapsed=meta.get("elapsed", 0), message=str(exc))
    except Exception as exc:  # noqa: BLE001
        result["chat"].update(elapsed=meta.get("elapsed", 0), message=f"调用异常：{exc}")

    # ② OCR 接口（只用 OCR 专用 Key，与对话 Key 分开）
    ocr_meta = {}
    try:
        if not ocr["api_key"]:
            raise AiError("OCR 专用 Key 未填：请在「系统设置 → AI 设置」填写 OCR 专用 Key。")
        data, raw = _ocr_post(
            probe_png(), "probe.png", ocr["api_key"], "text_recognition",
            ocr["timeout"], ocr_meta, url=ocr["url"],
        )
        pages = data.get("pages") or []
        text = re.sub(r"\s+", " ", clean_ocr_text("\n".join(str(p.get("text") or "") for p in pages))).strip()
        result["ocr"].update(
            ok=True, elapsed=ocr_meta.get("elapsed", 0),
            status=f"200 · {data.get('purpose') or ''}".strip(" ·"),
            pages=len(pages), text=text[:120],
            raw=json.dumps(data, ensure_ascii=False)[:1500],
            message=(
                f"OCR 接口可用，探测图识别到 {len(pages)} 页"
                + (f"，文字：{text[:40]}" if text else "（测试图未识别出文字，属正常）")
            ),
        )
    except AiError as exc:
        result["ocr"].update(elapsed=ocr_meta.get("elapsed", 0), message=str(exc))
    except Exception as exc:  # noqa: BLE001
        result["ocr"].update(elapsed=ocr_meta.get("elapsed", 0), message=f"调用异常：{exc}")

    result["ok"] = bool(result["chat"]["ok"] and result["ocr"]["ok"])
    if result["ok"]:
        result["message"] = "模型与 OCR 接口都通了，可以直接用「AI 识别并填表」。"
    elif result["chat"]["ok"]:
        result["message"] = f"模型通了，但 OCR 接口没通：{result['ocr']['message']}"
    elif result["ocr"]["ok"]:
        result["message"] = f"OCR 接口通了，但模型没通：{result['chat']['message']}"
    else:
        result["message"] = f"两段都不通。模型：{result['chat']['message']}；OCR：{result['ocr']['message']}"
    return result


# ---------------------------------------------------------------- 识别主流程

def _extract_json(text):
    """从模型输出里提取 JSON 对象，容忍 ```json 包裹和前后杂字。"""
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


_PARTY_SPLIT_RE = re.compile(r"[，,、;；/]+")
_PARTY_LABEL_RE = re.compile(r"^(甲方|乙方|丙方|丁方|戊方|己方)\s*[:：]\s*")


def _clean_party(value):
    text = str(value or "").strip()
    text = _PARTY_LABEL_RE.sub("", text)
    text = re.sub(r"[（(](甲方|乙方|丙方|丁方|盖章|签章|公章)[)）]\s*$", "", text)
    return text.strip(" ，,、;；")


def _party_list(*values):
    """把模型给的甲/乙方、其他方、对方单位合并成一个名单。"""
    found = []
    for value in values:
        if value is None:
            continue
        if isinstance(value, (list, tuple, set)):
            items = list(value)
        else:
            items = _PARTY_SPLIT_RE.split(str(value))
        for item in items:
            name = _clean_party(item)
            if name:
                found.append(name)
    return found


def _dedupe_parties(names):
    seen, out = set(), []
    for name in names:
        key = normalize_company_name(name)
        key = re.sub(r"[（(](甲方|乙方|丙方|丁方|盖章|签章|公章)[)）]$", "", key)
        if key in seen:
            continue
        seen.add(key)
        out.append(name)
    return out


def _apply_party_rules(result, out):
    """落实两条固定规则：

    1. 对方单位只放非我方单位，多个用中文逗号连接；
    2. 我方在甲方 → 采购合同，我方在乙方 → 销售合同。
    """
    parties = _party_list(
        result.get("party_a"), result.get("party_b"),
        result.get("other_parties"), result.get("counterparty"),
    )
    out["counterparty"] = "，".join(
        _dedupe_parties([p for p in parties if not is_our_company(p)])
    )

    role = ""
    if is_our_company(result.get("party_a")) and not is_our_company(result.get("party_b")):
        role = "甲方"
    elif is_our_company(result.get("party_b")) and not is_our_company(result.get("party_a")):
        role = "乙方"
    else:
        raw_role = str(result.get("our_role") or "").strip()
        if raw_role in ("甲方", "乙方"):
            role = raw_role

    if role == "甲方":
        out["type"] = "采购合同"
    elif role == "乙方":
        out["type"] = "销售合同"
    elif out["type"] not in ("销售合同", "采购合同"):
        out["type"] = ""


def _normalize(result):
    """只保留标准字段并做类型清洗，再套用我方主体规则。"""
    out = {}
    for key in CONTRACT_FIELDS:
        value = result.get(key, "")
        if key == "amount":
            try:
                cleaned = str(value).replace(",", "").replace("¥", "").replace("元", "").strip()
                out[key] = money.to_float(cleaned)
            except (TypeError, ValueError):
                out[key] = 0.0
        else:
            out[key] = ("" if value is None else str(value)).strip()
    _apply_party_rules(result, out)
    return out


def _extra_text(result):
    """把模型返回的 extra 对象转成"名称：内容"的多行文本，便于人工阅读修改。"""
    extra = result.get("extra")
    lines = []
    if isinstance(extra, dict):
        for key, value in list(extra.items())[:12]:
            name = str(key).strip()
            text = "" if value is None else str(value).strip()
            if name and text:
                lines.append(f"{name}：{text}")
    elif isinstance(extra, list):
        for item in extra[:12]:
            text = str(item).strip()
            if text:
                lines.append(text)
    return "\n".join(lines)


def ocr_file(path, filename=None):
    """对单个附件调 OCR，返回 (逐页文本列表, 元信息)。只用 OCR 专用 Key。"""
    cfg = ocr_config()
    if not cfg["api_key"]:
        raise AiError("还没填写 OCR 专用 API Key，请让超级管理员在「系统设置 → AI 设置」里填写。")

    name = filename or Path(path).name
    ext = Path(name).suffix.lstrip(".").lower()
    if ext not in OCR_EXTS:
        raise AiError(
            f"AI 识别不支持 .{ext or '未知'} 格式。OCR 接口支持 PDF、Word（doc/docx）、"
            "PowerPoint（ppt/pptx）和图片（jpg/png/webp/bmp/tif），Excel、压缩包请先导出成 PDF。"
        )
    content = Path(path).read_bytes()
    if not content:
        raise AiError("附件内容为空，无法识别。")
    if len(content) > OCR_MAX_BYTES:
        raise AiError(f"文件 {len(content) / 1024 / 1024:.1f}MB 超过 OCR 接口上限 100MB，请压缩或拆分。")

    meta = {}
    data, raw = _ocr_post(
        content, name, cfg["api_key"], cfg["purpose"], cfg["timeout"], meta, url=cfg["url"],
    )
    meta["key_source"] = cfg["key_source"]
    pages = data.get("pages") or []
    if not pages:
        raise AiError("OCR 没有返回任何页面内容，请确认文件不是空白页。")
    texts = [clean_ocr_text(str(p.get("text") or "")) for p in pages]
    meta.update(
        pages=len(pages), purpose=data.get("purpose") or cfg["purpose"],
        ocr_id=data.get("id") or "", usage=data.get("usage") or {},
        truncated=[p.get("index") for p in pages if p.get("finish_reason") == "length"],
    )
    return texts, meta


def recognize_contract(path, extra_hint="", filename=None, on_stage=None):
    """识别单个合同附件，返回 (标准字段, 补充要点文本, 原始记录文本)。

    on_stage(name, message, **meta) 用于向进度页汇报当前阶段：
    ocr（取文字，用 OCR 专用 Key）→ extract（对话模型归纳字段，用对话 API）→ done。
    """
    cfg = ai_config()
    ocr = ocr_config()
    if not cfg["enabled"]:
        raise AiError("AI 识别未启用，请让超级管理员在「系统设置」中开启。")
    if not cfg["api_key"]:
        raise AiError("对话 API 未配置：请在「系统设置 → AI 设置」填写 Key 并保存。")
    if not ocr["api_key"]:
        raise AiError("OCR 接口未配置：请在「系统设置 → AI 设置」填写专用 Key 并保存。")

    def stage(name, message, **meta):
        if on_stage is not None:
            on_stage(name, message, **meta)

    stage("ocr", "正在识别文字…", progress=12)
    pages, meta = ocr_file(path, filename)
    stage("extract", f"已识别 {meta['pages']} 页，正在归纳合同字段…",
          progress=62, pages=meta["pages"])
    body = "\n\n".join(
        f"【第{i + 1}页】\n{text}" for i, text in enumerate(pages[: cfg["max_pages"]]) if text
    ).strip()
    if len(body) < 20:
        raise AiError("OCR 没有识别到可用文字：可能是空白页、图片过于模糊或拍反了。请换清晰的原件重试。")
    if len(body) > TEXT_BUDGET:
        body = body[:TEXT_BUDGET] + "\n…（后文过长已截断）"

    prompt = (
        "下面是一份合同经 OCR 得到的文字，可能含错字、断行、表格错位和页眉页脚噪声。\n"
        "请只在文字范围内提取，不要推测文件里没写的内容。\n\n"
        f"=== 文件文字开始 ===\n{body}\n=== 文件文字结束 ===\n\n"
        + FIELD_HINTS
    )
    if extra_hint:
        prompt += f"\n额外提示：{extra_hint}"

    payload = build_chat_payload(cfg, [{"role": "user", "content": prompt}])
    chat_meta = {}
    data = _post(f"{cfg['base_url']}/chat/completions", payload, cfg["api_key"], cfg["timeout"], chat_meta)

    text, choice = extract_text(data)
    if not text:
        raise AiError(
            "模型没有返回识别内容（finish_reason="
            f"{choice.get('finish_reason') or '空'}）。请检查模型名（当前 {cfg['model']}），或稍后重试。"
        )

    result = _extract_json(text)
    header = (
        f"OCR：{meta['pages']} 页 / {meta.get('elapsed', 0)} 秒 / purpose={meta['purpose']}"
        f"｜字段提取：{cfg['model']} / {chat_meta.get('elapsed', 0)} 秒"
        f"｜OCR 凭据：{'专用 Key' if meta.get('key_source') == 'ocr' else '兼容旧配置'}"
    )
    if meta.get("truncated"):
        header += f"｜注意：第 {[i + 1 for i in meta['truncated']]} 页输出达到上限，文字可能不完整"
    raw = header + "\n\n模型输出：\n" + text
    return _normalize(result), _extra_text(result), raw
