"""轻量 IP 限流（2026-12-16 基础设施补课）。

设计口径（AGENTS §1.2 Redis「按模块逐步接入」的第一步）：

- **存储**：有 Redis 用 Redis（``INCR + EXPIRE``，天然跨 worker/进程）；
  Redis 不可用（未安装/挂了）自动降级为**进程内内存窗口**——单机部署下
  语义等价，服务重启即清零（限流器允许这个弱化）。
- **判定**：固定窗口计数，``window`` 秒内同键超过 ``limit`` 次 → 拒绝。
- **失败开放（fail-open）**：限流存储故障不阻断业务，宁可放行也不把登录页
  打挂；Redis 侧异常一律按"未限流"处理并记 warning。

挂载点：``auth.login``（POST /login）——密码爆破的最小防线；
账号级锁定（连续失败计数 + locked_until）仍是主防线（R6-1/V1.3 §2.5），
本模块是它前面的 IP 层减速带。
"""
import logging
import time

logger = logging.getLogger(__name__)

REDIS_URL = "redis://127.0.0.1:6379/3"
DEFAULT_LIMIT = 20       # 窗口内最大尝试次数
DEFAULT_WINDOW = 300     # 窗口 5 分钟

import threading

_memory_window: dict[str, list[float]] = {}
_memory_lock = threading.Lock()
_redis = None
_redis_checked = False
_RETRY_AFTER = 60.0  # 复审 P1-12：失败后 60s 允许重连，而非进程生命周期放弃
_last_fail_ts = 0.0


def _get_redis():
    """惰性连接 Redis；失败退避重连（60s），期间降级内存。"""
    global _redis, _redis_checked, _last_fail_ts
    import time as _time
    now = _time.time()
    if _redis is not None:
        return _redis
    if _redis_checked and now - _last_fail_ts < _RETRY_AFTER:
        return None
    _redis_checked = True
    _last_fail_ts = now
    try:
        import redis as redis_lib
        client = redis_lib.Redis.from_url(
            REDIS_URL, socket_connect_timeout=1, socket_timeout=1)
        client.ping()
        _redis = client
        logger.info("限流器已连接 Redis")
        return _redis
    except Exception as exc:  # 未安装 / 未启动 / 网络不可达
        logger.warning("限流器降级为内存模式：Redis 不可用（%s），60s 后重试", exc)
        _redis = None
        return None


def hit(key: str, limit: int = DEFAULT_LIMIT, window: int = DEFAULT_WINDOW) -> bool:
    """记录一次尝试；返回 True=放行，False=已超限应拒绝。"""
    client = _get_redis()
    now = time.time()
    if client is not None:
        try:
            bucket = f"shenhui:ratelimit:{key}:{int(now // window)}"
            pipe = client.pipeline()
            pipe.incr(bucket)
            pipe.expire(bucket, window + 1)
            count = pipe.execute()[0]
            return int(count) <= limit
        except Exception as exc:
            logger.warning("限流 Redis 写入失败，降级内存（%s）", exc)
    # 内存降级：滑动窗口（加锁；顺手清理过期键防膨胀）
    with _memory_lock:
        expired = [k for k, ts in _memory_window.items()
                   if not ts or now - ts[-1] >= window]
        for k in expired:
            _memory_window.pop(k, None)
        hits = [t for t in _memory_window.get(key, []) if now - t < window]
        if len(hits) >= limit:
            _memory_window[key] = hits
            return False
        hits.append(now)
        _memory_window[key] = hits
        return True


def client_ip() -> str:
    """取客户端 IP。

    复审 P1-12：``X-Forwarded-For`` 是客户端可伪造头——应用直连（当前生产
    无反代）时必须用 ``request.remote_addr``；仅在显式配置 ``SHENHUI_TRUST_PROXY``
    时才信任 XFF 首段（且要求反代用 $remote_addr 覆盖而非追加）。
    """
    from flask import current_app, request
    try:
        trust_proxy = current_app.config.get("SHENHUI_TRUST_PROXY", False)
    except Exception:
        trust_proxy = False
    if trust_proxy:
        forwarded = request.headers.get("X-Forwarded-For", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.remote_addr or "unknown"


def check_login_rate_limit() -> bool:
    """登录路由入口闸：同一 IP 在窗口内登录尝试超限 → False。

    阈值可经 ``app.config["LOGIN_RATE_LIMIT"] = (limit, window)`` 覆盖
    （测试/内网放宽用）。
    """
    from flask import current_app

    limit, window = current_app.config.get(
        "LOGIN_RATE_LIMIT", (DEFAULT_LIMIT, DEFAULT_WINDOW))
    ip = client_ip()
    return hit(f"login:{ip}", limit=limit, window=window)
