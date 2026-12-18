"""生成离线世界国家/州省/城市数据（2026-12-18）。

数据源：dr5hn/countries-states-cities-database（MIT）
  https://github.com/dr5hn/countries-states-cities-database
  使用其 master/json/countries+states+cities.json（下载到本地后通过 --src 传入）。
说明：
* 国家使用 ISO2 + 中文短名（旧版国别名单优先，其余用 Node Intl.DisplayNames 的 zh-Hans）；
  同时保留数据源 zh-CN 正式译名、英文名、ISO3 作为检索别名。
* 州/省用数据源自带 zh-CN 译名（缺省回落英文名），城市使用当地/英文名：
  数据源没有 17.2 万城市的中文译名，不臆造翻译。
* 中国不写入州省/城市（国内继续使用既有 data/regions.json 的省/市/区县）。
* 输出紧凑数组格式（shenhui_app/data/world_regions.json），由 country_service 读取。

用法：
  python scripts/build_world_regions.py --src output/countries_states_cities_src.json
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "shenhui_app" / "data" / "world_regions.json"

# 旧版客户表 country 里常见的「中文短名」优先沿用，避免存量客户国别被改成拗口全称。
SHORT_OVERRIDES = {
    "US": "美国", "DE": "德国", "JP": "日本", "KR": "韩国", "GB": "英国",
    "FR": "法国", "IT": "意大利", "NL": "荷兰", "CH": "瑞士", "SG": "新加坡",
    "MY": "马来西亚", "TH": "泰国", "VN": "越南", "IN": "印度", "ID": "印度尼西亚",
    "AU": "澳大利亚", "CA": "加拿大", "RU": "俄罗斯", "BR": "巴西",
    "SA": "沙特阿拉伯", "AE": "阿联酋", "ES": "西班牙", "BE": "比利时",
    "SE": "瑞典", "AT": "奥地利", "TR": "土耳其", "MX": "墨西哥", "PH": "菲律宾",
    "KH": "柬埔寨", "MM": "缅甸", "PL": "波兰", "FI": "芬兰", "NO": "挪威",
    "DK": "丹麦", "IE": "爱尔兰", "NZ": "新西兰", "ZA": "南非", "EG": "埃及",
    "AR": "阿根廷", "CL": "智利", "CO": "哥伦比亚", "PE": "秘鲁", "QA": "卡塔尔",
    "KW": "科威特", "IL": "以色列", "PK": "巴基斯坦", "BD": "孟加拉国",
    "LK": "斯里兰卡", "LA": "老挝", "NP": "尼泊尔", "MN": "蒙古", "CZ": "捷克",
    "HU": "匈牙利", "RO": "罗马尼亚", "GR": "希腊", "PT": "葡萄牙",
    "UA": "乌克兰", "NG": "尼日利亚", "KE": "肯尼亚", "MA": "摩洛哥",
    "DZ": "阿尔及利亚", "TN": "突尼斯", "IQ": "伊拉克", "IR": "伊朗",
    "JO": "约旦", "LB": "黎巴嫩",
}


def _zh_translation(obj, key="translations"):
    tr = obj.get(key) if isinstance(obj, dict) else None
    if isinstance(tr, dict):
        value = (tr.get("zh-CN") or "").strip()
        if value:
            return value
    return ""


def _intl_names(source_path: Path):
    """用 Node 的 ICU 中文显示名生成常见短国名（离线、无需外网）。"""
    script = (
        "const fs=require('fs'); const data=JSON.parse(fs.readFileSync(process.argv[1],'utf8'));"
        "const dn=new Intl.DisplayNames(['zh-Hans'],{type:'region'});"
        "const out={}; for (const c of data) { try { out[c.iso2]=dn.of(c.iso2); } catch(e) {} }"
        "process.stdout.write(JSON.stringify(out));"
    )
    raw = subprocess.check_output(["node", "-e", script, str(source_path)])
    return json.loads(raw.decode("utf-8"))


def _norm_unique(items):
    seen, out = set(), []
    for item in items:
        text = (item or "").strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


def _load_state_translations(path: Path | None):
    """独立 states.json 带州省 zh-CN 译名；合并后的全量文件没有。按州省 id 关联。"""
    if not path or not path.exists():
        return {}
    rows = json.loads(path.read_text(encoding="utf-8"))
    return {row.get("id"): _zh_translation(row) for row in rows if row.get("id")}


def build(source_path: Path, states_path: Path | None = None):
    data = json.loads(source_path.read_text(encoding="utf-8"))
    intl = _intl_names(source_path)
    state_zh_by_id = _load_state_translations(states_path)
    countries = []
    for co in data:
        code = (co.get("iso2") or "").strip().upper()
        if not code:
            continue
        alt_zh = _zh_translation(co)
        zh = (SHORT_OVERRIDES.get(code) or intl.get(code) or alt_zh or co.get("name") or code).strip()
        en = (co.get("name") or "").strip()
        try:
            lat = round(float(co.get("latitude") or 0), 4)
            lon = round(float(co.get("longitude") or 0), 4)
        except (TypeError, ValueError):
            lat = lon = 0.0
        states = []
        if code != "CN":  # 中国继续用 data/regions.json 省/市/区县
            for st in co.get("states") or []:
                st_zh = (
                    _zh_translation(st) or state_zh_by_id.get(st.get("id"))
                    or st.get("name") or ""
                ).strip()
                st_en = (st.get("name") or "").strip()
                st_code = (st.get("iso2") or st.get("iso3166_2") or "").strip()
                cities = _norm_unique(c.get("name") for c in (st.get("cities") or []))
                if st_zh or st_en:
                    states.append([st_zh or st_en, st_en, st_code, cities])
        countries.append([code, zh, en, alt_zh, lat, lon, states])
    countries.sort(key=lambda row: row[0])
    return {
        "version": "2026-12-18",
        "source": "dr5hn/countries-states-cities-database (MIT)",
        "schema": "country=[iso2,zh,en,altZh,lat,lon,states]; state=[zh,en,code,cities]",
        "countries": countries,
    }


def main():
    parser = argparse.ArgumentParser(description="生成离线世界国家/州省/城市数据")
    parser.add_argument("--src", default=str(ROOT / "output" / "countries_states_cities_src.json"))
    parser.add_argument("--states-src", default=str(ROOT / "output" / "states_src.json"))
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    args = parser.parse_args()
    payload = build(Path(args.src), Path(args.states_src))
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    n_countries = len(payload["countries"])
    n_states = sum(len(c[6]) for c in payload["countries"])
    n_cities = sum(len(s[3]) for c in payload["countries"] for s in c[6])
    print(f"created {out} countries={n_countries} states={n_states} cities={n_cities} bytes={out.stat().st_size}")


if __name__ == "__main__":
    main()
