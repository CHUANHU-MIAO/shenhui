"""地区检索：全国省/市/区县 + 企业自定义地区，支持多词模糊匹配。

数据在 data/regions.json（scripts/build_regions.py 生成），进程内缓存一次读入。
地区只是"提示候选"，输入框始终允许自由填写，历史自由文本不受影响。

匹配口径：
- 多个词用空格/逗号分隔时，要求每个词都出现在完整路径里（"河北 肥乡"命中肥乡区）；
- 名称完全一致、名称前缀、名称包含、路径包含依次降分，同级按层级浅的靠前
  （搜"邯郸"先给"邯郸市"，再给各区县）。
"""
import json
import re
import unicodedata
from functools import lru_cache
from pathlib import Path

DATA_FILE = Path(__file__).resolve().parent.parent / "data" / "regions.json"

_SPLIT = re.compile(r"[\s,，/、;；]+")


@lru_cache(maxsize=1)
def _builtin():
    """内置行政区划，返回 [(name, path, level)]；文件缺失时退回空表，不影响登记。"""
    try:
        payload = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    return tuple((row[0], row[1], int(row[2])) for row in payload.get("items", []))


def custom_regions():
    """字典里企业自己维护的地区，作为补充候选（level=0 表示自定义）。"""
    from models import DictItem

    try:
        rows = DictItem.query.filter_by(category="region", status="启用").all()
    except Exception:      # 未建表 / 无请求上下文时不拖累页面
        return ()
    return tuple((r.value, r.value, 0) for r in rows if (r.value or "").strip())


def _norm(text):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(text or ""))).lower()


def _terms(keyword):
    raw = unicodedata.normalize("NFKC", str(keyword or ""))
    return [_norm(part) for part in _SPLIT.split(raw) if _norm(part)]


def _rank(name, path, terms):
    """越小越靠前；返回 None 表示不匹配。"""
    hay_path = _norm(path)
    if not all(t in hay_path for t in terms):
        return None
    hay_name = _norm(name)
    head = terms[0]
    if hay_name == head and len(terms) == 1:
        return 0
    if hay_name.startswith(head):
        return 1
    if head in hay_name:
        return 2
    return 3


def search(keyword, limit=20):
    """按关键字返回候选地区，最多 limit 条。"""
    terms = _terms(keyword)
    if not terms:
        return []

    seen, scored = set(), []
    for source in (_builtin(), custom_regions()):
        for name, path, level in source:
            key = (_norm(name), _norm(path))
            if key in seen:
                continue
            rank = _rank(name, path, terms)
            if rank is None:
                continue
            seen.add(key)
            # 同分时：自定义项（level=0）与省级靠前，其次名称短的
            scored.append((rank, level, len(name), name, path))

    scored.sort()
    return [
        {"name": name, "path": path, "level": level}
        for _r, level, _n, name, path in scored[:limit]
    ]


# ---------------------------------------------------------------- 省市解析（客户分布地图复用）

# GB/T 2260 行政区划代码前两位 → 省级全称（与 data/regions.json 一级条目一致）
REGION_CODE_PROVINCES = {
    "11": "北京市", "12": "天津市", "13": "河北省", "14": "山西省", "15": "内蒙古自治区",
    "21": "辽宁省", "22": "吉林省", "23": "黑龙江省",
    "31": "上海市", "32": "江苏省", "33": "浙江省", "34": "安徽省",
    "35": "福建省", "36": "江西省", "37": "山东省",
    "41": "河南省", "42": "湖北省", "43": "湖南省", "44": "广东省",
    "45": "广西壮族自治区", "46": "海南省",
    "50": "重庆市", "51": "四川省", "52": "贵州省", "53": "云南省", "54": "西藏自治区",
    "61": "陕西省", "62": "甘肃省", "63": "青海省", "64": "宁夏回族自治区", "65": "新疆维吾尔自治区",
    "71": "台湾省", "81": "香港特别行政区", "82": "澳门特别行政区",
}

_DIRECT_CITIES = frozenset({
    "北京市", "天津市", "上海市", "重庆市", "香港特别行政区", "澳门特别行政区",
})

_PROV_SUFFIXES = (
    "维吾尔自治区", "壮族自治区", "回族自治区", "特别行政区", "自治区", "省", "市",
)
_CITY_SUFFIXES = ("自治州", "地区", "盟", "市")


def _strip_suffix(name, suffixes):
    for suf in suffixes:
        if name.endswith(suf) and len(name) > len(suf):
            return name[:-len(suf)]
    return name


@lru_cache(maxsize=1)
def list_provinces():
    """返回内置区划里的全部省级名称（34 个，保持 regions.json 顺序）。"""
    return tuple(name for name, _path, level in _builtin() if level == 1)


@lru_cache(maxsize=1)
def _region_index():
    """构建内置行政区划的省/市反查索引，仅基于 data/regions.json。"""
    provinces = []
    prov_aliases = []  # [(alias_norm, prov_name)] 按别名长度倒序
    by_norm_name = {}
    cities_by_prov = {}  # prov -> [(city_norm, short_norm, city_name)]

    for name, path, level in _builtin():
        nname = _norm(name)
        by_norm_name.setdefault(nname, []).append((name, path, level))
        if level == 1:
            provinces.append(name)
            short = _strip_suffix(name, _PROV_SUFFIXES)
            for alias in (name, short):
                na = _norm(alias)
                if len(na) >= 2:
                    prov_aliases.append((na, name))
        elif level == 2:
            parts = path.split(" ")
            prov = parts[0]
            short_c = _strip_suffix(name, _CITY_SUFFIXES)
            cities_by_prov.setdefault(prov, []).append((nname, _norm(short_c), name))

    prov_aliases.sort(key=lambda item: len(item[0]), reverse=True)
    # 同省内城市也按名字长度倒序，避免短词抢占长名
    for prov, clist in cities_by_prov.items():
        clist.sort(key=lambda item: max(len(item[0]), len(item[1])), reverse=True)

    return {
        "provinces": tuple(provinces),
        "prov_aliases": tuple(prov_aliases),
        "by_norm_name": by_norm_name,
        "cities_by_prov": cities_by_prov,
    }


def province_from_code(region_code):
    """从 6 位（或 ≥2 位）行政区划代码提取省级全称，无法识别返回空串。"""
    digits = re.sub(r"\D+", "", str(region_code or ""))
    if len(digits) < 2:
        return ""
    return REGION_CODE_PROVINCES.get(digits[:2], "")


def _split_path(path):
    parts = [p for p in (path or "").split(" ") if p]
    if not parts:
        return "", ""
    province = parts[0]
    if len(parts) >= 2:
        return province, parts[1]
    return province, (province if province in _DIRECT_CITIES else "")


def _pick_candidate(candidates, code_prov, address):
    """同名区划消歧：优先 region_code 所属省 → address 命中 → 浅层级。"""
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    norm_addr = _norm(address)
    scored = []
    for name, path, level in candidates:
        parts = path.split(" ")
        prov = parts[0]
        score = 0
        if code_prov and prov == code_prov:
            score -= 100
        if norm_addr:
            if _norm(prov) in norm_addr or _norm(_strip_suffix(prov, _PROV_SUFFIXES)) in norm_addr:
                score -= 20
            if len(parts) >= 2 and _norm(parts[1]) in norm_addr:
                score -= 10
        scored.append((score, level, len(name), (name, path, level)))
    scored.sort(key=lambda item: (item[0], item[1], item[2]))
    return scored[0][3]


def _search_builtin(keyword, limit=8, *, strict_single=False):
    """只在内置行政区划内检索（不受企业自定义地区干扰省市口径）。"""
    terms = _terms(keyword)
    if not terms:
        return []
    seen, scored = set(), []
    for name, path, level in _builtin():
        key = (_norm(name), _norm(path))
        if key in seen:
            continue
        rank = _rank(name, path, terms)
        if rank is None:
            continue
        if strict_single and len(terms) == 1 and rank > 1:
            continue
        seen.add(key)
        scored.append((rank, level, len(name), name, path))
    scored.sort()
    return [(name, path, level) for _r, level, _n, name, path in scored[:limit]]


def _match_compact_text(text, idx, code_prov=""):
    """匹配无空格连写文本（如「广东深圳」「河北省石家庄市」或地址片段）。"""
    ntext = _norm(text)
    if not ntext:
        return "", ""
    matched_prov = ""
    for alias, prov in idx["prov_aliases"]:
        if alias in ntext:
            matched_prov = prov
            break
    if not matched_prov and code_prov:
        matched_prov = code_prov
    if matched_prov:
        for city_norm, short_norm, city_name in idx["cities_by_prov"].get(matched_prov, ()):
            if city_norm in ntext or (len(short_norm) >= 2 and short_norm in ntext):
                return matched_prov, city_name
        if matched_prov in _DIRECT_CITIES:
            return matched_prov, matched_prov
        return matched_prov, ""
    return "", ""


def resolve_province_city(region, region_code=None, address=None):
    """把客户登记的 region / region_code / address 归并到标准「省 + 市」。

    复用内置区划 ``data/regions.json``（``_builtin()``），返回字典：
        ``province``  标准省级名（如「河北省」「北京市」），未匹配为空串
        ``city``      标准地级/区名（如「邯郸市」「朝阳区」），省级直填或未细分时可为空串
        ``matched``   是否归并到中国省级行政区
        ``source``    命中来源（region / code / address / empty / unmatched）
    """
    idx = _region_index()
    code_prov = province_from_code(region_code)
    raw = (region or "").strip()

    if raw:
        nraw = _norm(raw)
        # 1. 精确命中内置名称
        exact = idx["by_norm_name"].get(nraw)
        if exact:
            picked = _pick_candidate(exact, code_prov, address)
            prov, city = _split_path(picked[1])
            return {"province": prov, "city": city, "matched": True, "source": "region"}

        # 2. 简称精确命中省级或地级市（如「河北」「石家庄」）
        for alias, prov in idx["prov_aliases"]:
            if nraw == alias:
                city = prov if prov in _DIRECT_CITIES else ""
                return {"province": prov, "city": city, "matched": True, "source": "region"}

        # 3. 复用分词检索（支持「河北 肥乡」「朝阳区」「邯郸」等；
        #    单词要求精确或前缀命中，避免「新加坡」误命中「吉林中国新加坡食品区」）
        hits = _search_builtin(raw, limit=8, strict_single=True)
        if hits:
            picked = _pick_candidate(hits, code_prov, address)
            prov, city = _split_path(picked[1])
            return {"province": prov, "city": city, "matched": True, "source": "region"}

        # 4. 连写文本兜底（如「广东深圳」「河北省石家庄市」）
        prov, city = _match_compact_text(raw, idx, code_prov=code_prov)
        if prov:
            return {"province": prov, "city": city, "matched": True, "source": "region"}

    # 5. 地区未填或未匹配时，依次尝试区划代码与地址文本
    if code_prov:
        _, city = _match_compact_text(address, idx, code_prov=code_prov)
        if not city and code_prov in _DIRECT_CITIES:
            city = code_prov
        return {"province": code_prov, "city": city, "matched": True, "source": "code"}

    if address:
        prov, city = _match_compact_text(address, idx)
        if prov:
            return {"province": prov, "city": city, "matched": True, "source": "address"}

    return {
        "province": "",
        "city": "",
        "matched": False,
        "source": "unmatched" if raw else "empty",
    }
