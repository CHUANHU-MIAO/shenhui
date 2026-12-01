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
