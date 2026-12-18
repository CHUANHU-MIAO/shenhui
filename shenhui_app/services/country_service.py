"""国别与境外州省/城市数据服务（2026-12-18）。

数据在 ``data/world_regions.json``（``scripts/build_world_regions.py`` 生成）：
* 250 个国家/地区（ISO2、中文短名、英文名、中文别名、经纬度）；
* 5293 个州/省（中文名优先，缺译名回落英文名）；
* 156791 个去重后的城市（每个城市挂在所属州/省下，当地/英文名）。

口径：
* 中国客户的地区继续走既有 ``region_service``（省/市/区县，``data/regions.json``）；
* 非中国客户的地区是「州/省 · 城市」或（无城市数据时）州/省本身，存储文本 ≤64 字；
  超长组合退回城市名（城市名最长 59 字），不截断专名；
* 国别入库前统一成中文短名；英文名、中文正式译名、ISO 代码等都可作为检索别名；
* 国家/地区校验只用于防止「美国 + 河北省」这类跨国串用，不新增表结构。
"""
from __future__ import annotations

import json
import re
import unicodedata
from functools import lru_cache
from pathlib import Path

DATA_FILE = Path(__file__).resolve().parent.parent / "data" / "world_regions.json"
CHINA = "中国"
MAX_REGION_LEN = 64
_SPLIT = re.compile(r"[\s,，/、;；]+")

# 常见英文缩写/旧写法（不在数据源标准字段里）
_EXTRA_ALIASES = {
    "usa": "US", "u.s.a.": "US", "america": "US",
    "美利坚合众国": "US", "美利坚": "US",
    "uk": "GB", "u.k.": "GB", "britain": "GB", "england": "GB",
    "uae": "AE", "holland": "NL", "holland": "NL",
    "russia": "RU", "southkorea": "KR", "korea": "KR",
}


def _norm(value) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    return re.sub(r"\s+", "", text).casefold()


@lru_cache(maxsize=1)
def _index():
    try:
        payload = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        payload = {"countries": []}
    by_code = {}
    by_alias = {}
    for row in payload.get("countries") or []:
        code, zh, en, alt_zh, lat, lon, states_raw = row
        states = []
        for st in states_raw or []:
            szh, sen, scode, cities = st
            states.append({
                "zh": szh or sen or "",
                "en": sen or "",
                "code": scode or "",
                "cities": tuple(cities or ()),
            })
        info = {
            "code": code, "name": zh, "en": en, "alt_zh": alt_zh or "",
            "lat": float(lat or 0), "lon": float(lon or 0),
            "states": tuple(states),
        }
        by_code[code] = info
        for alias in (zh, en, alt_zh, code):
            key = _norm(alias)
            if key:
                by_alias.setdefault(key, zh)
    for alias, code in _EXTRA_ALIASES.items():
        info = by_code.get(code)
        if info:
            by_alias.setdefault(_norm(alias), info["name"])
    return {"by_code": by_code, "by_alias": by_alias,
            "countries": tuple(by_code.values())}


def all_countries():
    return _index()["countries"]


def canonical_country(value):
    """国别/别名/代码 → 标准中文短名；识别不了返回 None。"""
    key = _norm(value)
    if not key:
        return None
    return _index()["by_alias"].get(key)


def country_info(value):
    canon = canonical_country(value)
    if not canon:
        return None
    for info in all_countries():
        if info["name"] == canon:
            return info
    return None


def is_china(value):
    return canonical_country(value) == CHINA


def search_countries(keyword, limit=20):
    """按中文短名/英文名/中文别名/ISO2 搜索国家；返回中文短名候选。"""
    key = _norm(keyword)
    if not key:
        return []
    try:
        limit = max(1, min(int(limit or 20), 50))
    except (TypeError, ValueError):
        limit = 20
    scored = []
    for info in all_countries():
        zh = info["name"]
        aliases = [zh, info["en"], info["alt_zh"], info["code"]]
        best = None
        for alias in aliases:
            a = _norm(alias)
            if not a:
                continue
            if a == key:
                rank = 0
            elif a.startswith(key):
                rank = 1
            elif key in a:
                rank = 2
            else:
                continue
            if best is None or rank < best:
                best = rank
        if best is not None:
            scored.append((best, len(zh), zh, info["en"], info["code"]))
    scored.sort(key=lambda item: (item[0], item[1], item[2]))
    return [
        {"name": zh, "path": f"{en} · {code}", "code": code, "level": 0}
        for _rank, _ln, zh, en, code in scored[:limit]
    ]


def _region_label(state_zh, city):
    """境外地区存储文本：优先「州 · 城市」，超过 64 字退回城市名。"""
    if not city:
        return (state_zh or "")[:MAX_REGION_LEN]
    label = f"{state_zh} · {city}" if state_zh else city
    if len(label) > MAX_REGION_LEN:
        label = city
    return label[:MAX_REGION_LEN]


@lru_cache(maxsize=8)
def _corpus(country_name):
    """某国的检索语料：州省元组 + 城市（归一化名, 原始名, 州省 dict）。"""
    info = country_info(country_name)
    if not info:
        return (), ()
    states, cities = [], []
    for st in info["states"]:
        states.append((_norm(st["zh"]), _norm(st["en"]), _norm(st["code"]), st))
        for city in st["cities"]:
            cities.append((_norm(city), city, st))
    return tuple(states), tuple(cities)


def search_regions(country, keyword, limit=20):
    """在指定国家的州省/城市中搜索；国内（中国）由调用方交给 region_service。"""
    canon = canonical_country(country)
    if not canon or canon == CHINA:
        return []
    try:
        limit = max(1, min(int(limit or 20), 50))
    except (TypeError, ValueError):
        limit = 20
    states, cities = _corpus(canon)
    if not states:
        return []
    key = _norm(keyword)
    scored = []
    if not key:
        # 空关键词先列州/省，方便用户知道该输入哪个州下的城市；选择州本身也可保存。
        for idx, (szh, sen, scode, st) in enumerate(states):
            scored.append((0, idx, 0, st["zh"],
                           f"{canon} · {st['en']}（全州/省）", 1, st))
    else:
        for idx, (szh, sen, scode, st) in enumerate(states):
            best = None
            for alias in (szh, sen, scode):
                if not alias:
                    continue
                if alias == key:
                    best = 0 if best is None or 0 < best else best
                elif alias.startswith(key):
                    best = 1 if best is None or 1 < best else best
                elif key in alias:
                    best = 2 if best is None or 2 < best else best
            if best is not None:
                scored.append((best, idx, 0, st["zh"],
                               f"{canon} · {st['en']}（全州/省）", 1, st))
        for cidx, (cnorm, original, st) in enumerate(cities):
            if key not in cnorm:
                continue
            rank = 0 if cnorm == key else (1 if cnorm.startswith(key) else 2)
            label = _region_label(st["zh"], original)
            scored.append((rank, cidx, 2, label,
                           f"{canon} · {st['zh']}（{st['en']}）", 2, st))
            if len(scored) > 4000:
                break
        # 命中州名时顺带列出该州前几个城市，方便按州浏览城市
        state_hits = {id(row[6]) for row in scored if row[5] == 1}
        if state_hits:
            for cidx, (cnorm, original, st) in enumerate(cities):
                if id(st) in state_hits and key not in cnorm:
                    label = _region_label(st["zh"], original)
                    scored.append((6, cidx, 2, label,
                                   f"{canon} · {st['zh']}（{st['en']}）", 2, st))
                if len(scored) > 4000:
                    break
    # 排序：匹配等级 → 州省优先/城市序号 → 名称
    scored.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    out, seen = [], set()
    for _rank, _idx, _kindno, name, path, level, _st in scored:
        if name in seen:
            continue
        seen.add(name)
        out.append({"name": name, "path": path, "level": level})
        if len(out) >= limit:
            break
    return out


def canonical_region(country, region):
    """把境外地区归一成可存储文本；不属于该国家/地区返回 None。

    中国：保持原文本（由既有 region_service 提供省/市/区县口径，兼容旧数据）。
    无州省/城市数据的境外小地区：允许自由填写（原样返回）。
    """
    raw = str(region or "").strip()
    if not raw:
        return ""
    canon = canonical_country(country)
    if not canon:
        return None
    if canon == CHINA:
        return raw[:MAX_REGION_LEN]
    info = country_info(canon)
    if not info or not info["states"]:
        return raw[:MAX_REGION_LEN]
    key = _norm(raw)
    states, cities = _corpus(canon)
    # 1) 州/省本身（允许只登记到州一级）
    for szh, sen, scode, st in states:
        if key in (szh, sen, scode):
            return st["zh"][:MAX_REGION_LEN]
    # 2) 城市标签 / 城市名 / 州名+城市名（中英文均可）
    #    全标签或「州+城市」唯一；只写城市名且该城市在本国多个州都有时视为歧义，
    #    返回 None 让用户从候选中选择「州 · 城市」，避免把 Houston 错归到第一个州。
    city_matches = set()
    for cnorm, original, st in cities:
        label = _region_label(st["zh"], original)
        if key == _norm(label):
            return label
        if key in (_norm(st["zh"] + " " + original),
                   _norm(st["en"] + " " + original)):
            return label
        if key == cnorm:
            city_matches.add(label)
    if len(city_matches) == 1:
        return next(iter(city_matches))
    return None


def region_matches_country(country, region):
    """地区是否属于所选国家；空地区视为未填（允许）。"""
    raw = str(region or "").strip()
    if not raw:
        return True
    canon = canonical_country(country)
    if not canon:
        return False
    if canon == CHINA:
        # 国内继续用既有省/市/区县数据；兼容字典里企业自定义地区。
        from services import region_service
        if region_service.resolve_province_city(raw).get("matched"):
            return True
        key = _norm(raw)
        if any(_norm(name) == key or key in _norm(path)
               for name, path, _level in region_service.custom_regions()):
            return True
        return False
    info = country_info(canon)
    if not info or not info["states"]:
        return True
    return canonical_region(canon, raw) is not None


def customer_country_value(customer):
    """表单回显用：旧国内客户（country 为空且 market 国内）视作中国。"""
    raw = (getattr(customer, "country", None) or "").strip()
    if raw:
        return canonical_country(raw) or raw
    if (getattr(customer, "market", None) or "") == "国际":
        return ""
    return CHINA
