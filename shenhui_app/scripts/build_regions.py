"""生成全国行政区划数据 shenhui_app/data/regions.json。

数据来源：modood/Administrative-divisions-of-China 的 pcas-code.json（省/市/区县三级）。
只保留三级，街道不收录；港澳台按省级行政区补入。

用法（一般不需要重跑，除非要更新区划）：
    curl -sL -o /tmp/pcas.json \
      https://cdn.jsdelivr.net/gh/modood/Administrative-divisions-of-China@master/dist/pcas-code.json
    python scripts/build_regions.py /tmp/pcas.json

产物结构（紧凑数组，省体积）：
    {"v": "...", "items": [[名称, 完整路径, 层级], ...]}
层级 1=省级 2=地级 3=区县。
"""
import json
import sys
from pathlib import Path

# 源数据里这几种是"占位"层级，不是真实地名：北京市 > 市辖区 > 东城区
PLACEHOLDERS = {"市辖区", "县", "省直辖县级行政区划", "自治区直辖县级行政区划"}

# 源数据只含大陆 31 省，港澳台按省级行政区补入（区划依官方口径）
EXTRA = [
    ["香港特别行政区", "香港特别行政区", 1],
    ["中西区", "香港特别行政区 中西区", 3],
    ["湾仔区", "香港特别行政区 湾仔区", 3],
    ["东区", "香港特别行政区 东区", 3],
    ["南区", "香港特别行政区 南区", 3],
    ["油尖旺区", "香港特别行政区 油尖旺区", 3],
    ["深水埗区", "香港特别行政区 深水埗区", 3],
    ["九龙城区", "香港特别行政区 九龙城区", 3],
    ["黄大仙区", "香港特别行政区 黄大仙区", 3],
    ["观塘区", "香港特别行政区 观塘区", 3],
    ["葵青区", "香港特别行政区 葵青区", 3],
    ["荃湾区", "香港特别行政区 荃湾区", 3],
    ["屯门区", "香港特别行政区 屯门区", 3],
    ["元朗区", "香港特别行政区 元朗区", 3],
    ["北区", "香港特别行政区 北区", 3],
    ["大埔区", "香港特别行政区 大埔区", 3],
    ["沙田区", "香港特别行政区 沙田区", 3],
    ["西贡区", "香港特别行政区 西贡区", 3],
    ["离岛区", "香港特别行政区 离岛区", 3],
    ["澳门特别行政区", "澳门特别行政区", 1],
    ["花地玛堂区", "澳门特别行政区 花地玛堂区", 3],
    ["花王堂区", "澳门特别行政区 花王堂区", 3],
    ["望德堂区", "澳门特别行政区 望德堂区", 3],
    ["大堂区", "澳门特别行政区 大堂区", 3],
    ["风顺堂区", "澳门特别行政区 风顺堂区", 3],
    ["嘉模堂区", "澳门特别行政区 嘉模堂区", 3],
    ["路氹填海区", "澳门特别行政区 路氹填海区", 3],
    ["圣方济各堂区", "澳门特别行政区 圣方济各堂区", 3],
    ["台湾省", "台湾省", 1],
    ["台北市", "台湾省 台北市", 2],
    ["新北市", "台湾省 新北市", 2],
    ["桃园市", "台湾省 桃园市", 2],
    ["台中市", "台湾省 台中市", 2],
    ["台南市", "台湾省 台南市", 2],
    ["高雄市", "台湾省 高雄市", 2],
    ["基隆市", "台湾省 基隆市", 2],
    ["新竹市", "台湾省 新竹市", 2],
    ["嘉义市", "台湾省 嘉义市", 2],
    ["新竹县", "台湾省 新竹县", 2],
    ["苗栗县", "台湾省 苗栗县", 2],
    ["彰化县", "台湾省 彰化县", 2],
    ["南投县", "台湾省 南投县", 2],
    ["云林县", "台湾省 云林县", 2],
    ["嘉义县", "台湾省 嘉义县", 2],
    ["屏东县", "台湾省 屏东县", 2],
    ["宜兰县", "台湾省 宜兰县", 2],
    ["花莲县", "台湾省 花莲县", 2],
    ["台东县", "台湾省 台东县", 2],
    ["澎湖县", "台湾省 澎湖县", 2],
    ["金门县", "台湾省 金门县", 2],
    ["连江县", "台湾省 连江县", 2],
]


def build(source_path):
    data = json.load(open(source_path, encoding="utf-8"))
    items, seen = [], set()

    def add(name, path, level):
        key = (name, path)
        if key in seen:
            return
        seen.add(key)
        items.append([name, path, level])

    for prov in data:
        pname = prov["name"]
        add(pname, pname, 1)
        for city in prov.get("children", []):
            cname = city["name"]
            placeholder = cname in PLACEHOLDERS
            if not placeholder:
                add(cname, f"{pname} {cname}", 2)
            for dist in city.get("children", []):
                dname = dist["name"]
                path = f"{pname} {dname}" if placeholder else f"{pname} {cname} {dname}"
                add(dname, path, 3)

    for row in EXTRA:
        add(row[0], row[1], row[2])
    return items


def main():
    src = sys.argv[1] if len(sys.argv) > 1 else "/tmp/pcas.json"
    items = build(src)
    out = Path(__file__).resolve().parent.parent / "data" / "regions.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {"v": "2026-11", "items": items}
    out.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                   encoding="utf-8")
    levels = {1: 0, 2: 0, 3: 0}
    for _n, _p, lv in items:
        levels[lv] = levels.get(lv, 0) + 1
    print(f"写入 {out}")
    print(f"共 {len(items)} 条：省 {levels[1]} / 地级 {levels[2]} / 区县 {levels[3]}")
    print(f"文件大小 {out.stat().st_size / 1024:.0f} KB")


if __name__ == "__main__":
    main()
