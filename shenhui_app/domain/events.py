"""领域事件机制（阶段 6）：关键业务动作留钩子，未来挂通知/审计/AI 分析。

纯内存同步事件总线，不引入外部依赖。领域层只定义事件名与订阅接口，
不碰数据库/HTTP。事件处理失败不阻断主业务流程（记录到调用方日志）。
"""
from collections import defaultdict


_SUBSCRIBERS = defaultdict(list)

# 事件名常量：新增模块只在此追加，避免字符串散落各处
CONTRACT_CREATED = "contract.created"
CONTRACT_STATUS_CHANGED = "contract.status_changed"
CUSTOMER_CREATED = "customer.created"
PAYMENT_RECORDED = "payment.recorded"
INVOICE_RECORDED = "invoice.recorded"


def subscribe(event, handler):
    """注册事件处理器。handler 签名：handler(payload) -> None。"""
    if handler not in _SUBSCRIBERS[event]:
        _SUBSCRIBERS[event].append(handler)


def unsubscribe(event, handler):
    if handler in _SUBSCRIBERS.get(event, []):
        _SUBSCRIBERS[event].remove(handler)


def publish(event, payload):
    """同步派发事件，返回各处理器结果。单个处理器异常被吞掉，不影响主流程。"""
    results = []
    for handler in list(_SUBSCRIBERS.get(event, [])):
        try:
            results.append((handler, handler(payload), None))
        except Exception as exc:  # noqa: BLE001
            results.append((handler, None, exc))
    return results


def clear(event=None):
    """清空订阅（测试用）。"""
    if event:
        _SUBSCRIBERS.pop(event, None)
    else:
        _SUBSCRIBERS.clear()
