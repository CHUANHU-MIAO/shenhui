"""AI 网关（阶段 6）：统一 DeepSeek 调用入口，未来 Function Calling 复用。

现阶段 ai_ocr.py 已有一套稳定的 OCR + chat 调用链路，不重复造轮子。
本模块提供：
1. config() —— 统一的 AI 配置读取（与 ai_ocr 同一来源，settings 表）
2. available() —— 是否配置完整
3. chat(messages, ...) —— 对话入口，委托 ai_ocr 底层 _post（保持超时/重试/错误口径一致）
4. tools 注册位 —— Function Calling 工具描述表，M9 智能体填充

红线（规划）：AI 只做"识别 + 建议"，精确计算、写库一律由业务代码完成。
"""
def config():
    """AI 配置，与 utils.ai_ocr.ai_config() 同源。"""
    from utils.ai_ocr import ai_config
    return ai_config()


def available():
    """AI 助手是否就绪：只依赖对话 API。

    助手只调 /chat/completions，不碰 OCR。原实现复用 is_configured()，
    要求「启用 AI 识别 + 对话 Key + OCR Key」三者齐备，导致只配了对话 API
    的用户在助手页看到"尚未就绪"。字段抽取/识别链路仍各自用 is_configured()。
    """
    from utils.ai_ocr import ai_config
    return bool(ai_config().get("api_key"))


def chat(messages, model=None, timeout=None, meta=None, tools=None):
    """对话调用。messages 为 OpenAI 格式 [{'role','content'}, ...]。

    委托 ai_ocr._post，保持与现有识别链路一致的超时、重试与错误口径。
    tools 为 Function Calling 工具描述（可选），传了就带上让模型决定调用。
    返回响应 JSON；调用方负责从 choices 里取内容。
    """
    from utils.ai_ocr import AiError, _post, ai_config, build_chat_payload

    cfg = ai_config()
    if not cfg.get("api_key"):
        raise AiError("对话 API 未配置，请让超级管理员在「系统设置 → AI 设置」填写 Key。")
    url = f"{cfg['base_url']}/chat/completions"
    payload = build_chat_payload(cfg, messages, tools=tools, model=model or cfg["model"])
    return _post(url, payload, cfg["api_key"], timeout or cfg["timeout"], meta=meta)


# Function Calling 工具注册表（M9 填充）。每个工具：名称 → {描述, 参数, 执行函数}
TOOLS = {}


def register_tool(name, description, parameters, handler):
    """注册一个可被智能体调用的业务工具。handler(payload) -> dict。"""
    TOOLS[name] = {
        "name": name,
        "description": description,
        "parameters": parameters,
        "handler": handler,
    }


def tool_specs():
    """导出 OpenAI Function Calling 格式的工具描述。"""
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t["description"],
                "parameters": t["parameters"],
            },
        }
        for t in TOOLS.values()
    ]


def invoke_tool(name, arguments):
    if name not in TOOLS:
        raise ValueError(f"未注册的工具：{name}")
    return TOOLS[name]["handler"](arguments)
