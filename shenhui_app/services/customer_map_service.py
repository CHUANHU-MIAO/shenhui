"""客户分布地图应用服务：按登录人数据范围聚合并下钻客户地域分布。

复用：
- ``utils.customer_scope.visible_customer_query`` 强制执行 V1.3 R5-6 数据范围；
- ``services.region_service`` 将客户登记的地区/区划代码/地址归并到标准省市，并列出空白省份；
- ``domain.customer.CUSTOMER_STAGES`` 保持阶段口径唯一（AGENTS §2.7）。
"""
from __future__ import annotations

from collections import Counter, defaultdict

from sqlalchemy.orm import joinedload

from domain.context import GM, MANAGER, STAFF, SUPER, PermissionCode
from domain.customer import CUSTOMER_STAGES
from models import SEGMENT_VALUES, Customer
from services import region_service
from utils.context_factory import build_permission_context
from utils.customer_scope import visible_customer_query

# 未细分到地级市时在城市下钻面板中的统一标签
CITY_UNSPECIFIED_LABEL = "省级/未细分市"
UNFILLED_KEY = "__unfilled__"
UNMATCHED_KEY = "__unmatched__"
UNASSIGNED_DEPT_LABEL = "未分配部门"
UNASSIGNED_OWNER_LABEL = "未指派"

SEGMENT_OPTIONS = (
    ("", "全部口径（合并）"),
    ("domestic", "国内省市（已定位）"),
    ("unclassified", "未定位 / 海外其他"),
)

#: 业务板块筛选（V1.3 C1 裁定：板块来自部门，取值见 ``models.SEGMENT_VALUES``）。
#: 与上面的「统计口径」（是否已定位到省市）是**两个正交维度**，不要混用。
BIZ_SEGMENT_OPTIONS = tuple(
    [("", "全部板块")] + [(value, value) for value in SEGMENT_VALUES]
)


def _scope_label(ctx) -> str:
    if ctx.role in (SUPER, GM) or ctx.has_grant(PermissionCode.CUSTOMER_VIEW_ALL):
        return "全公司"
    if ctx.role == MANAGER or ctx.has_grant(PermissionCode.CUSTOMER_VIEW_DEPT):
        return "本部门"
    if ctx.role == STAFF:
        return "本人主负责及协办"
    return "无可见客户范围"


def _dept_name(customer: Customer) -> str:
    if customer.dept and customer.dept.name:
        return customer.dept.name
    return UNASSIGNED_DEPT_LABEL


def _owner_name(customer: Customer) -> str:
    if customer.owner and customer.owner.real_name:
        return customer.owner.real_name
    if customer.owner_name:
        return customer.owner_name
    return UNASSIGNED_OWNER_LABEL


def _clean_int(val):
    if val is None or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _stage_dict(counter: Counter) -> dict[str, int]:
    return {s: int(counter.get(s, 0)) for s in CUSTOMER_STAGES if counter.get(s, 0)}


def _matches_segment(entry: dict, segment: str) -> bool:
    """「统计口径」筛选：客户是否已定位到国内省市（与业务板块无关）。"""
    if not segment or segment == "all":
        return True
    if segment == "domestic":
        return bool(entry["matched"])
    if segment == "unclassified":
        return not entry["matched"]
    return True


def _matches_biz_segment(entry: dict, biz_segment: str) -> bool:
    """「业务板块」筛选（V1.3 C1）：取 ``customers.segment``（国内/国外/未分类）。"""
    if not biz_segment or biz_segment == "all":
        return True
    return entry.get("biz_segment") == biz_segment


def build_map_data(
    user,
    *,
    stage: str = "",
    customer_type: str = "",
    segment: str = "",
    biz_segment: str = "",
    province: str = "",
    city: str = "",
    dept_id=None,
    owner_id=None,
    limit: int = 50,
) -> dict:
    """聚合当前用户权限范围内客户的省市分布、下钻部门与主负责人。"""
    ctx = build_permission_context(user)
    stage_f = (stage or "").strip()
    type_f = (customer_type or "").strip()
    segment_f = (segment or "").strip()
    biz_f = (biz_segment or "").strip()
    province_f = (province or "").strip()
    city_f = (city or "").strip()
    dept_f = _clean_int(dept_id)
    owner_f = _clean_int(owner_id)
    limit = max(1, min(int(limit or 50), 200))

    # 单次预取可见范围内的私有客户及部门/负责人，避免 N+1 查询
    rows = (
        visible_customer_query(user)
        .options(joinedload(Customer.dept), joinedload(Customer.owner))
        .order_by(Customer.id.desc())
        .all()
    )

    all_provinces = region_service.list_provinces()
    type_set = set()
    dept_options_map = {}

    enriched = []
    for c in rows:
        ctype = (c.type or "").strip()
        if ctype:
            type_set.add(ctype)
        if c.dept_id is not None:
            dept_options_map[c.dept_id] = _dept_name(c)

        geo = region_service.resolve_province_city(
            c.region,
            region_code=getattr(c, "region_code", None),
            address=getattr(c, "address", None),
        )
        enriched.append({
            "customer": c,
            "id": c.id,
            "customer_no": c.customer_no,
            "name": c.name,
            "stage": c.stage or "线索",
            "type": ctype,
            "region": (c.region or "").strip(),
            "region_code": (getattr(c, "region_code", None) or "").strip(),
            "province": geo["province"],
            "city": geo["city"],
            "matched": geo["matched"],
            "source": geo["source"],
            "dept_id": c.dept_id,
            "dept_name": _dept_name(c),
            "owner_id": c.owner_id,
            "owner_name": _owner_name(c),
            "biz_segment": (getattr(c, "segment", None) or "").strip(),
        })

    # 1. 全局维度筛选（阶段 / 客户类型 / 统计口径 / 业务板块），用于计算地图各省数据
    base_rows = [
        item for item in enriched
        if (not stage_f or item["stage"] == stage_f)
        and (not type_f or item["type"] == type_f)
        and _matches_segment(item, segment_f)
        and _matches_biz_segment(item, biz_f)
    ]

    # 如果选了顶部部门下拉，也在地图上反映该部门的覆盖情况
    map_rows = [
        item for item in base_rows
        if (dept_f is None or item["dept_id"] == dept_f)
    ]

    prov_counts = Counter()
    prov_stages = defaultdict(Counter)
    prov_cities = defaultdict(set)
    unfilled_count = 0
    unmatched_count = 0
    mapped_count = 0

    for item in map_rows:
        if item["matched"] and item["province"]:
            mapped_count += 1
            prov = item["province"]
            prov_counts[prov] += 1
            prov_stages[prov][item["stage"]] += 1
            if item["city"]:
                prov_cities[prov].add(item["city"])
        elif item["source"] == "empty":
            unfilled_count += 1
        else:
            unmatched_count += 1

    province_items = []
    blank_provinces = []
    for prov in all_provinces:
        cnt = int(prov_counts.get(prov, 0))
        if cnt == 0:
            blank_provinces.append(prov)
        province_items.append({
            "name": prov,
            "value": cnt,
            "cities_count": len(prov_cities.get(prov, ())),
            "stages": _stage_dict(prov_stages[prov]),
        })
    # 按数量倒序排列供排行表使用（地图本体接收全量 34 项）
    province_items.sort(key=lambda x: (-x["value"], x["name"]))

    # 2. 按省份下钻筛选
    if province_f == UNFILLED_KEY:
        prov_rows = [i for i in map_rows if not i["matched"] and i["source"] == "empty"]
    elif province_f == UNMATCHED_KEY:
        prov_rows = [i for i in map_rows if not i["matched"] and i["source"] != "empty"]
    elif province_f:
        prov_rows = [i for i in map_rows if i["province"] == province_f]
    else:
        prov_rows = map_rows

    # 3. 城市聚合（选定省份时展示该省地级市；全国视角展示重点城市 Top 20）
    city_counter = Counter()
    city_stages = defaultdict(Counter)
    city_prov_map = {}
    for item in prov_rows:
        if not item["matched"]:
            continue
        cname = item["city"] or CITY_UNSPECIFIED_LABEL
        key = (item["province"], cname)
        city_counter[key] += 1
        city_stages[key][item["stage"]] += 1
        city_prov_map[key] = item["province"]

    city_items = [
        {
            "name": cname,
            "province": prov,
            "value": int(cnt),
            "stages": _stage_dict(city_stages[(prov, cname)]),
        }
        for (prov, cname), cnt in city_counter.items()
    ]
    city_items.sort(key=lambda x: (-x["value"], x["province"], x["name"]))
    if not province_f:
        city_items = city_items[:20]

    # 4. 城市下钻过滤
    if city_f:
        if city_f == CITY_UNSPECIFIED_LABEL:
            area_rows = [i for i in prov_rows if i["matched"] and not i["city"]]
        else:
            area_rows = [i for i in prov_rows if i["city"] == city_f]
    else:
        area_rows = prov_rows

    # 5. 部门下钻聚合（基于当前省/市选区 + stage/type/segment，不叠加 owner_f 便于切换同区域下其它部门）
    dept_source = [
        item for item in base_rows
        if (
            (province_f == UNFILLED_KEY and not item["matched"] and item["source"] == "empty")
            or (province_f == UNMATCHED_KEY and not item["matched"] and item["source"] != "empty")
            or (province_f and province_f not in (UNFILLED_KEY, UNMATCHED_KEY) and item["province"] == province_f)
            or (not province_f)
        )
        and (
            not city_f
            or (city_f == CITY_UNSPECIFIED_LABEL and item["matched"] and not item["city"])
            or (city_f != CITY_UNSPECIFIED_LABEL and item["city"] == city_f)
        )
    ]

    dept_counter = Counter()
    dept_names = {}
    dept_stages = defaultdict(Counter)
    for item in dept_source:
        did = item["dept_id"] if item["dept_id"] is not None else 0
        dept_counter[did] += 1
        dept_names[did] = item["dept_name"]
        dept_stages[did][item["stage"]] += 1

    dept_total = len(dept_source) or 1
    dept_items = [
        {
            "dept_id": did if did != 0 else None,
            "dept_name": dept_names[did],
            "count": int(cnt),
            "pct": round(cnt * 100 / dept_total, 1),
            "stages": _stage_dict(dept_stages[did]),
        }
        for did, cnt in dept_counter.items()
    ]
    dept_items.sort(key=lambda x: (-x["count"], x["dept_name"]))

    # 6. 主负责人下钻聚合（叠加 dept_f）
    owner_counter = Counter()
    owner_meta = {}
    owner_stages = defaultdict(Counter)
    for item in area_rows:
        oid = item["owner_id"] if item["owner_id"] is not None else 0
        owner_counter[oid] += 1
        owner_meta[oid] = (item["owner_name"], item["dept_name"])
        owner_stages[oid][item["stage"]] += 1

    area_total = len(area_rows) or 1
    owner_items = [
        {
            "owner_id": oid if oid != 0 else None,
            "owner_name": owner_meta[oid][0],
            "dept_name": owner_meta[oid][1],
            "count": int(cnt),
            "pct": round(cnt * 100 / area_total, 1),
            "stages": _stage_dict(owner_stages[oid]),
        }
        for oid, cnt in owner_counter.items()
    ]
    owner_items.sort(key=lambda x: (-x["count"], x["owner_name"]))

    # 7. 最终客户明细（叠加 owner_f）
    if owner_f is not None:
        final_rows = [i for i in area_rows if i["owner_id"] == owner_f]
    else:
        final_rows = area_rows

    stage_counter = Counter(item["stage"] for item in final_rows)
    stage_items = [
        {"stage": s, "count": int(stage_counter.get(s, 0))}
        for s in CUSTOMER_STAGES
        if stage_counter.get(s, 0)
    ]

    customer_items = [
        {
            "id": item["id"],
            "customer_no": item["customer_no"],
            "name": item["name"],
            "stage": item["stage"],
            "type": item["type"],
            "region": item["region"],
            "province": item["province"],
            "city": item["city"],
            "matched": item["matched"],
            "dept_name": item["dept_name"],
            "owner_name": item["owner_name"],
            "detail_url": f"/customers/{item['id']}",
        }
        for item in final_rows[:limit]
    ]

    covered_provinces = sum(1 for item in province_items if item["value"] > 0)
    available_depts = [
        {"id": did, "name": dname}
        for did, dname in sorted(dept_options_map.items(), key=lambda x: x[1])
    ]

    # P2-09：把"有没有数据、为什么没有"明确告知前端，空数据不再是一张全灰的空地图。
    # 这里只描述数据状态；静态资源（ECharts/china.json）是否加载成功由页面脚本判定。
    if not all_provinces:
        data_status = {
            "has_customers": bool(map_rows),
            "has_located": mapped_count > 0,
            "message": "内置行政区划数据未加载，区域密度分布图无法渲染，请联系管理员检查 regions.json。",
        }
    elif not map_rows:
        data_status = {
            "has_customers": False,
            "has_located": False,
            "message": "当前可见范围内没有客户，区域密度分布图暂无数据。",
        }
    elif not mapped_count:
        data_status = {
            "has_customers": True,
            "has_located": False,
            "message": "当前可见范围内没有已定位到省市的客户，地图无可渲染数据；可在客户档案补全登记地区。",
        }
    else:
        data_status = {
            "has_customers": True,
            "has_located": True,
            "message": "",
        }

    return {
        "ok": True,
        "data_status": data_status,
        "scope_label": _scope_label(ctx),
        "role": ctx.role,
        "filters": {
            "stage": stage_f,
            "type": type_f,
            "segment": segment_f,
            "biz_segment": biz_f,
            "province": province_f,
            "city": city_f,
            "dept_id": dept_f,
            "owner_id": owner_f,
        },
        "options": {
            "stages": list(CUSTOMER_STAGES),
            "types": sorted(type_set),
            "segments": [{"value": v, "label": l} for v, l in SEGMENT_OPTIONS],
            "biz_segments": [{"value": v, "label": l}
                             for v, l in BIZ_SEGMENT_OPTIONS],
            "depts": available_depts,
        },
        "summary": {
            "total": len(map_rows),
            "mapped": mapped_count,
            "unfilled": unfilled_count,
            "unmatched": unmatched_count,
            "covered_provinces": covered_provinces,
            "total_provinces": len(all_provinces),
            "blank_provinces": blank_provinces,
            "active_count": len(final_rows),
        },
        "provinces": province_items,
        "cities": city_items,
        "departments": dept_items,
        "owners": owner_items,
        "stage_breakdown": stage_items,
        "customers": customer_items,
        "customers_total": len(final_rows),
    }

# -------------------------------------------------------------- 世界模式（0029）

#: 国际客户「国家/地区」中文 → world.json（echarts 4 world）英文国名映射。
#: 客户表 country 存中文（表单 datalist 常用国家），世界地图按英文国名渲染，
#: 未命中映射的按原样尝试（前端再兜一层模糊匹配）。
COUNTRY_NAME_MAP = {
    "美国": "United States", "德国": "Germany", "日本": "Japan",
    "韩国": "Korea", "英国": "United Kingdom", "法国": "France",
    "意大利": "Italy", "荷兰": "Netherlands", "瑞士": "Switzerland",
    "新加坡": "Singapore", "马来西亚": "Malaysia", "泰国": "Thailand",
    "越南": "Vietnam", "印度": "India", "印度尼西亚": "Indonesia",
    "澳大利亚": "Australia", "加拿大": "Canada", "俄罗斯": "Russia",
    "巴西": "Brazil", "沙特阿拉伯": "Saudi Arabia", "阿联酋": "United Arab Emirates",
    "西班牙": "Spain", "比利时": "Belgium", "瑞典": "Sweden",
    "奥地利": "Austria", "土耳其": "Turkey", "墨西哥": "Mexico",
    "菲律宾": "Philippines", "柬埔寨": "Cambodia", "缅甸": "Myanmar",
    "波兰": "Poland", "芬兰": "Finland", "挪威": "Norway",
    "丹麦": "Denmark", "爱尔兰": "Ireland", "新西兰": "New Zealand",
    "南非": "South Africa", "埃及": "Egypt", "阿根廷": "Argentina",
    "智利": "Chile", "哥伦比亚": "Colombia", "秘鲁": "Peru",
    "卡塔尔": "Qatar", "科威特": "Kuwait", "以色列": "Israel",
    "巴基斯坦": "Pakistan", "孟加拉国": "Bangladesh", "斯里兰卡": "Sri Lanka",
    "老挝": "Laos", "尼泊尔": "Nepal", "蒙古": "Mongolia",
    "捷克": "Czech Rep.", "匈牙利": "Hungary", "罗马尼亚": "Romania",
    "希腊": "Greece", "葡萄牙": "Portugal", "乌克兰": "Ukraine",
    "尼日利亚": "Nigeria", "肯尼亚": "Kenya", "摩洛哥": "Morocco",
    "阿尔及利亚": "Algeria", "突尼斯": "Tunisia", "伊拉克": "Iraq",
    "伊朗": "Iran", "约旦": "Jordan", "黎巴嫩": "Lebanon",
    "其他": "",
}


WORLD_UNLABELED = "未标注国家"


def _world_country_key(customer):
    """世界模式国家键：旧国内客户返回空串（不纳入）；国际但无国别归未标注。"""
    from services import country_service

    raw = (getattr(customer, "country", None) or "").strip()
    if raw:
        canon = country_service.canonical_country(raw) or raw
        if canon == country_service.CHINA:
            return ""
        return canon
    if (getattr(customer, "market", None) or "") == "国际":
        return WORLD_UNLABELED
    return ""


def build_world_data(
    user,
    *,
    stage: str = "",
    customer_type: str = "",
    biz_segment: str = "",
    dept_id=None,
    country: str = "",
    limit: int = 50,
) -> dict:
    """世界模式：权限范围内海外客户按国家聚合成气泡，选中某国后给地区/客户明细。

    - 只纳入海外客户（国别非中国，或历史 market=国际）；数据范围与国内共用
      ``visible_customer_query``（含已删除排除）；
    - 不使用颜色浓度：``countries`` 给每国中文短名、中心经纬度、客户数，
      前端按经纬度画气泡；「未标注国家」无气泡但可选中查看；
    - 选中 ``country`` 后返回该国 ``regions: [{name, count}]`` 与
      ``customers``（最多 limit 家），地区按「州/省 · 城市」区分（同国不串）。
    """
    from services import country_service

    ctx = build_permission_context(user)
    stage_f = (stage or "").strip()
    type_f = (customer_type or "").strip()
    biz_f = (biz_segment or "").strip()
    dept_f = _clean_int(dept_id)
    country_raw = (country or "").strip()
    country_f = (country_service.canonical_country(country_raw)
                 if country_raw else "") or country_raw
    limit = max(1, min(int(limit or 50), 200))

    rows = (
        visible_customer_query(user)
        .options(joinedload(Customer.dept), joinedload(Customer.owner))
        .filter(Customer.is_deleted.is_(False))
        .order_by(Customer.id.desc())
        .all()
    )
    intl, type_set, dept_options_map = [], set(), {}
    for c in rows:
        ctype = (c.type or "").strip()
        if ctype:
            type_set.add(ctype)
        if c.dept_id is not None:
            dept_options_map[c.dept_id] = _dept_name(c)
        key = _world_country_key(c)
        if not key:
            continue
        intl.append({
            "id": c.id,
            "customer_no": c.customer_no,
            "name": c.name,
            "stage": c.stage or "线索",
            "type": ctype,
            "country": key,
            "region": (c.region or "").strip(),
            "region_display": (c.region or "").strip(),
            "dept_id": c.dept_id,
            "dept_name": _dept_name(c),
            "owner_name": _owner_name(c),
            "biz_segment": (getattr(c, "segment", None) or "").strip(),
        })

    base = [
        item for item in intl
        if (not stage_f or stage_f not in CUSTOMER_STAGES or item["stage"] == stage_f)
        and (not type_f or item["type"] == type_f)
        and (not biz_f or item["biz_segment"] == biz_f)
        and (dept_f is None or item["dept_id"] == dept_f)
    ]
    by_country = defaultdict(list)
    for item in base:
        name = item["country"]
        if name != WORLD_UNLABELED:
            canon_region = country_service.canonical_region(name, item["region"])
            if canon_region:
                item["region_display"] = canon_region
        by_country[name].append(item)

    countries = []
    for name, items in by_country.items():
        info = country_service.country_info(name) if name != WORLD_UNLABELED else None
        for item in items:
            item["country"] = name
        countries.append({
            "name": name,
            "en": info["en"] if info else "",
            "code": info["code"] if info else "",
            "lat": info["lat"] if info else None,
            "lon": info["lon"] if info else None,
            "count": len(items),
            "has_map": bool(info),
        })
    countries.sort(key=lambda c: (not c["has_map"], c["name"] == WORLD_UNLABELED,
                                  -c["count"], c["name"]))

    selected_rows = by_country.get(country_f, []) if country_f else []
    region_counts = Counter()
    for item in selected_rows:
        region_counts[item["region_display"] or "未填写地区"] += 1
    regions = [
        {"name": name, "count": int(count)}
        for name, count in sorted(region_counts.items(),
                                  key=lambda kv: (-kv[1], kv[0]))
    ]
    customer_items = [
        {
            "id": item["id"],
            "customer_no": item["customer_no"],
            "name": item["name"],
            "stage": item["stage"],
            "type": item["type"],
            "country": item["country"],
            "region": item["region_display"],
            "dept_name": item["dept_name"],
            "owner_name": item["owner_name"],
            "detail_url": f"/customers/{item['id']}",
        }
        for item in selected_rows[:limit]
    ]

    total = len(base)
    mapped_countries = sum(1 for c in countries if c["has_map"])
    covered_regions = len({
        (item["country"], item["region_display"])
        for item in base if item["region_display"]
    })
    unlabeled = len(by_country.get(WORLD_UNLABELED, []))
    if not base:
        message = ("当前筛选条件下没有海外客户。可在客户档案把国别选为中国以外的国家/地区后登记。"
                   if not intl else "当前筛选条件下没有符合的海外客户。")
    elif not mapped_countries:
        message = "海外客户尚未匹配到标准国别（或未标注国家），可在客户档案补选国别后再查看气泡。"
    else:
        message = ""
    option_depts = [{"id": did, "name": dname}
                    for did, dname in sorted(dept_options_map.items(),
                                             key=lambda kv: kv[1])]
    filters = {
        "mode": "world", "stage": stage_f, "type": type_f, "segment": "",
        "biz_segment": biz_f, "province": "", "city": "",
        "dept_id": dept_f, "owner_id": None, "country": country_f,
    }
    return {
        "ok": True,
        "mode": "world",
        "data_status": {
            "has_customers": bool(base), "has_located": bool(mapped_countries),
            "message": message,
        },
        "total": total,
        "countries": countries,
        "regions": regions,
        "customers": customer_items,
        "customers_total": len(selected_rows),
        "selected_country": country_f,
        "summary": {
            "total": total,
            "countries": mapped_countries,
            "regions": covered_regions,
            "unlabeled": unlabeled,
            "active_count": len(selected_rows),
        },
        "filters": filters,
        "options": {
            "stages": list(CUSTOMER_STAGES),
            "types": sorted(type_set),
            "segments": [{"value": v, "label": l} for v, l in SEGMENT_OPTIONS],
            "biz_segments": [{"value": v, "label": l} for v, l in BIZ_SEGMENT_OPTIONS],
            "depts": option_depts,
        },
        "name_map": {k: v for k, v in COUNTRY_NAME_MAP.items() if v},
        "stage": stage_f,
        "biz_segment": biz_f,
    }
