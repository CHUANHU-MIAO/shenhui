"""钉钉 API 客户端：token 缓存、限流退避、统一请求。

设计约定（需求方案第十三章）：
- 只做「取数 + 验签」，不碰业务表、不写库；
- 密钥从系统设置读，绝不硬编码、绝不打印；
- 所有请求 HTTPS + 校验证书，失败显式抛错，不静默吞掉；
- 平台适配器接口保持最小：部门树、成员、审批单号、审批详情。
"""
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

BASE_URL = "https://api.dingtalk.com"


class DingTalkError(Exception):
    pass


def _setting(key, default=""):
    try:
        from models import get_setting
        return get_setting(key, default) or default
    except Exception:
        return default


def credentials():
    """返回 (app_key, app_secret)；未配置时抛错。"""
    key = _setting("dingtalk_app_key").strip()
    secret = _setting("dingtalk_app_secret").strip()
    if not key or not secret:
        raise DingTalkError("钉钉应用凭证未配置，请到系统设置填写 AppKey / AppSecret。")
    return key, secret


class TokenCache:
    """进程内 token 缓存：提前 5 分钟刷新，避免并发重复取。"""

    def __init__(self):
        self._token = None
        self._expire_at = 0
        self._lock = None

    def get(self, force=False):
        import threading
        if self._lock is None:
            self._lock = threading.Lock()
        now = time.time()
        if not force and self._token and now < self._expire_at:
            return self._token
        with self._lock:
            now = time.time()
            if not force and self._token and now < self._expire_at:
                return self._token
            key, secret = credentials()
            body = {"appKey": key, "appSecret": secret}
            data = _post("/v1.0/oauth2/accessToken", body, token=None)
            self._token = data.get("accessToken")
            if not self._token:
                raise DingTalkError("钉钉未返回 accessToken，请核对 AppKey / AppSecret。")
            expires_in = int(data.get("expireIn") or 7200)
            self._expire_at = now + max(60, expires_in - 300)
            return self._token


TOKENS = TokenCache()


def _post(path, body, token, retry=2):
    """POST JSON，失败退避重试；只记录状态码，不打印密钥或响应体。"""
    url = BASE_URL + path
    headers = {"Content-Type": "application/json"}
    if token:
        headers["x-acs-dingtalk-access-token"] = token
    import json
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    last = None
    for attempt in range(retry + 1):
        req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last = exc
            # 429 限流 / 5xx 可重试；4xx 直接失败（含 401 token 过期由调用方强制刷新）
            if exc.code < 500 and exc.code != 429:
                raise DingTalkError(f"钉钉接口返回 HTTP {exc.code}（{path}）") from exc
        except urllib.error.URLError as exc:
            last = exc
        if attempt < retry:
            time.sleep(min(8, 2 ** attempt))
    raise DingTalkError(f"钉钉接口调用失败（{path}）：{type(last).__name__}") from last


def _get(path, params, token, retry=2):
    url = BASE_URL + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    headers = {}
    if token:
        headers["x-acs-dingtalk-access-token"] = token
    import json
    last = None
    for attempt in range(retry + 1):
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code < 500 and exc.code != 429:
                raise DingTalkError(f"钉钉接口返回 HTTP {exc.code}（{path}）") from exc
        except urllib.error.URLError as exc:
            last = exc
        if attempt < retry:
            time.sleep(min(8, 2 ** attempt))
    raise DingTalkError(f"钉钉接口调用失败（{path}）：{type(last).__name__}") from last


def request(path, body=None, params=None, method="POST", force_token=False):
    """统一入口：自动带 token；401 时强制刷新重试一次。"""
    token = TOKENS.get(force=force_token)
    try:
        if method == "GET":
            return _get(path, params or {}, token)
        return _post(path, body or {}, token)
    except DingTalkError as exc:
        if "HTTP 401" in str(exc) and not force_token:
            token = TOKENS.get(force=True)
            if method == "GET":
                return _get(path, params or {}, token)
            return _post(path, body or {}, token)
        raise


# ------------------------------------------------------------------ 平台适配器接口

def fetch_departments():
    """取部门列表（新版接口）。返回原始 list，翻译交给同步服务。"""
    data = request("/v1.0/contact/departments/listAll", method="GET")
    return data.get("result") or []


def fetch_dept_members(dept_id, cursor=0, size=100):
    """按部门取成员 unionid 列表（含分页游标）。"""
    body = {"deptId": int(dept_id), "cursor": cursor, "size": size}
    data = request("/v1.0/contact/users/listByDepartment", body=body)
    result = data.get("result") or {}
    return result.get("list") or [], result.get("nextCursor")


def fetch_user_detail(unionid):
    data = request("/v1.0/contact/users/" + urllib.parse.quote(unionid), method="GET")
    return data.get("result") or {}


def fetch_instance_ids(process_code, start_ms, end_ms, cursor=0, size=100):
    """按时间窗取审批实例 ID（新版接口，窗口 ≤120 天）。"""
    body = {
        "processCode": process_code,
        "startTime": int(start_ms), "endTime": int(end_ms),
        "cursor": cursor, "size": size,
    }
    data = request("/v1.0/workflow/processes/instanceIds/query", body=body)
    result = data.get("result") or {}
    return result.get("list") or [], result.get("nextCursor")


def fetch_instance_detail(instance_id):
    data = request("/v1.0/workflow/processes/" + urllib.parse.quote(instance_id)
                   + "/detail", method="GET")
    return data.get("result") or {}


def ms(dt):
    """datetime → 毫秒时间戳（钉钉接口要求毫秒，直接用 Shell 校验过的转换）。"""
    return int(dt.timestamp() * 1000)

# ---------------------------------------------------------------- 扫码登录（OAuth 免登码换身份）

OAUTH_TOKEN_URL = "https://api.dingtalk.com/v1.0/oauth2/userAccessToken"
OAUTH_ME_URL = "https://api.dingtalk.com/v1.0/contact/users/me"


def exchange_code_for_unionid(code, values):
    """扫码登录回调：authCode 换 userAccessToken → 拉取用户信息取 unionid。

    ``values``：{"dingtalk_app_key", "dingtalk_app_secret"}（回调页传入，
    与组织同步共用同一对凭证）。失败抛 DingTalkError。
    """
    import json as _json
    import urllib.request as _request

    body = _json.dumps({
        "clientId": values["dingtalk_app_key"],
        "clientSecret": values["dingtalk_app_secret"],
        "code": code,
        "grantType": "authorization_code",
    }, ensure_ascii=False).encode("utf-8")
    req = _request.Request(OAUTH_TOKEN_URL, data=body, method="POST",
                           headers={"Content-Type": "application/json"})
    with _request.urlopen(req, timeout=20) as resp:
        token_payload = _json.loads(resp.read().decode("utf-8"))
    access_token = token_payload.get("accessToken")
    if not access_token:
        raise DingTalkError("钉钉 OAuth 换取 accessToken 失败（响应缺 accessToken）")

    me_req = _request.Request(OAUTH_ME_URL, method="GET",
                              headers={"x-acs-dingtalk-access-token": access_token})
    with _request.urlopen(me_req, timeout=20) as resp:
        me = _json.loads(resp.read().decode("utf-8"))
    unionid = me.get("unionId") or me.get("openId")
    if not unionid:
        raise DingTalkError("钉钉 OAuth 用户信息缺 unionId")
    return unionid

