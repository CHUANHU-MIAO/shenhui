"""M9 AI 助手：自然语言查询（Function Calling Agent 循环）。

红线（规划）：
- AI 只做"查询 + 人话解释"，精确数字由业务查询函数给出，不让 AI 算账；
- AI 不写库、不改状态；所有工具都是只读查询，且沿用登录用户的数据范围。
- 不单独收费，卖点落在结果上。
"""
from datetime import date, timedelta

from utils import money


def _register_tools():
    """注册只读查询工具（幂等，重复注册覆盖）。"""
    from services import ai_gateway
    from models import Contract, ExpiryItem
    from utils.scope import apply_scope

    def query_contracts(args):
        """按关键词/状态/到期区间查合同。"""
        q = (args.get("q") or "").strip()
        status = (args.get("status") or "").strip()
        query = apply_scope(Contract.query, Contract)
        if q:
            query = query.filter(
                Contract.name.ilike(f"%{q}%") | Contract.contract_no.ilike(f"%{q}%")
                | Contract.counterparty.ilike(f"%{q}%")
            )
        if status:
            query = query.filter(Contract.status == status)
        rows = query.order_by(Contract.end_date.asc()).limit(20).all()
        return {
            "count": len(rows),
            "items": [
                {
                    "合同编号": c.contract_no, "名称": c.name, "对方单位": c.counterparty or "",
                    "金额": money.to_text(c.amount), "状态": c.status,
                    "到期日": str(c.end_date or ""),
                }
                for c in rows
            ],
        }

    def query_expiring(args):
        """查未来 N 天内到期的合同/时效文件。"""
        days = int(args.get("days") or 30)
        days = max(1, min(days, 365))
        today = date.today()
        end = today + timedelta(days=days)

        contracts = apply_scope(Contract.query, Contract).filter(
            Contract.end_date >= today, Contract.end_date <= end
        ).order_by(Contract.end_date.asc()).limit(30).all()
        expiry = apply_scope(ExpiryItem.query, ExpiryItem).filter(
            ExpiryItem.expiry_date >= today, ExpiryItem.expiry_date <= end,
            ExpiryItem.status != "已作废",
        ).order_by(ExpiryItem.expiry_date.asc()).limit(30).all()
        return {
            "window": f"未来 {days} 天（{today} ~ {end}）",
            "contracts": [
                {"编号": c.contract_no, "名称": c.name, "到期日": str(c.end_date)}
                for c in contracts
            ],
            "expiry_files": [
                {"编号": e.item_no, "名称": e.name, "类别": e.category,
                 "到期日": str(e.expiry_date)}
                for e in expiry
            ],
        }

    def query_receivables(args):
        """查应收账龄汇总与欠款最多的合同。"""
        from services import receivable_service as rs
        summary = rs.aging_summary()
        rows = rs.list_receivables()
        top = [
            {"编号": r["contract"].contract_no, "名称": r["contract"].name,
             "应收余额": r["balance"], "账龄天数": r["aging_days"], "分桶": r["bucket"]}
            for r in rows if r["balance"] > 0
        ][:10]
        return {"账龄汇总": {k: v for k, v in summary.items()}, "欠款前十": top}

    ai_gateway.register_tool(
        "query_contracts", "查询合同台账：按关键词、状态筛选，返回合同编号/名称/对方单位/金额/状态/到期日。",
        {"type": "object", "properties": {
            "q": {"type": "string", "description": "合同编号/名称/对方单位关键词"},
            "status": {"type": "string", "enum": ["pending", "active", "archived", "terminated", ""],
                       "description": "合同状态，留空为全部"},
        }, "additionalProperties": False},
        query_contracts,
    )
    ai_gateway.register_tool(
        "query_expiring", "查询未来 N 天内到期的合同和时效文件（换证/年审提醒）。",
        {"type": "object", "properties": {
            "days": {"type": "integer", "description": "未来天数，默认 30"},
        }, "additionalProperties": False},
        query_expiring,
    )
    ai_gateway.register_tool(
        "query_receivables", "查询应收账龄汇总（各账龄段金额）与欠款最多的合同。",
        {"type": "object", "properties": {}, "additionalProperties": False},
        query_receivables,
    )


SYSTEM_PROMPT = """你是企业合同管理系统的查询助手。用户用中文提问，你通过调用工具查询真实数据后回答。
规则：
1. 所有数字必须来自工具返回的真实数据，绝不编造、不要自己计算金额；
2. 需要查询时调用工具，不要凭空回答；工具返回的 JSON 就是事实依据；
3. 回答用人话、简洁、条目化，金额保留两位小数并带「元」；
4. 只做查询与解释，绝不建议或执行任何写库、修改、删除操作；
5. 用户问系统做不到的事，如实说明，不要假装完成。"""


def chat(user_message, history=None, max_rounds=4, meta=None):
    """Agent 循环：思考 → 调工具 → 再思考 → 回答。返回助手回复文本。

    只走对话 API；工具执行是只读查询，沿用当前用户数据范围。
    """
    from services import ai_gateway
    from utils.ai_ocr import AiError, extract_text

    if not ai_gateway.available():
        raise AiError("AI 助手未就绪：请让超级管理员在系统设置中配置对话 API。")

    _register_tools()
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    for item in (history or [])[-10:]:
        role = "user" if item.get("role") == "user" else "assistant"
        content = (item.get("content") or "")[:2000]
        if content:
            messages.append({"role": role, "content": content})
    messages.append({"role": "user", "content": user_message[:4000]})

    for _ in range(max_rounds):
        data = ai_gateway.chat(messages, tools=ai_gateway.tool_specs(), meta=meta)
        reply, choice = extract_text(data)
        tool_calls = (choice.get("message") or {}).get("tool_calls") or []
        if not tool_calls:
            return reply or "（模型未返回内容，请换个问法重试。）"

        # 把助手的 tool_calls 原样放回上下文，再逐条附上工具结果
        messages.append({
            "role": "assistant", "content": reply or None,
            "tool_calls": tool_calls,
        })
        for call in tool_calls:
            func = call.get("function") or {}
            name = func.get("name") or ""
            raw_args = func.get("arguments") or "{}"
            try:
                import json
                args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                result = ai_gateway.invoke_tool(name, args)
            except Exception as exc:  # noqa: BLE001
                result = {"error": f"查询失败：{exc}"}
            messages.append({
                "role": "tool", "tool_call_id": call.get("id"),
                "content": json.dumps(result, ensure_ascii=False)[:6000],
            })
    return "查询轮次过多，请缩小问题范围后重试。"
