"""演示附件渲染器：按 spec.json 生成 raw/*.jpg 扫描件。

用本机 Edge / Chrome 无头截图直接输出 JPEG，不依赖 PIL、ImageMagick 或 .NET。
改完 spec.json 里的文字后重跑本脚本即可刷新全部演示附件：

    python demo_assets/render_docs.py
"""
import html
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RAW = ROOT / "raw"
TMP = ROOT / "_render"
RAW.mkdir(exist_ok=True)
TMP.mkdir(exist_ok=True)

BROWSERS = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
]
BROWSER = next((p for p in BROWSERS if Path(p).exists()), None)
if not BROWSER:
    raise SystemExit("未找到 Edge / Chrome，无法渲染演示附件")

TEMPLATE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><style>
html,body{margin:0;padding:0;width:1240px;height:1754px;background:#fff;overflow:hidden}
.page{position:relative;width:1240px;height:1754px;box-sizing:border-box;
      font-family:"SimSun","Microsoft YaHei",serif;color:#20242C}
.frame{position:absolute;left:40px;top:40px;width:1160px;height:1674px;
       border:2px solid #D8DDE5}
.kicker{position:absolute;left:92px;top:88px;font:19px "Microsoft YaHei",sans-serif;color:#7A8290}
.title{position:absolute;left:90px;top:138px;font:700 46px "Microsoft YaHei",sans-serif;letter-spacing:2px}
.rule{position:absolute;left:92px;top:232px;width:1056px;border-top:2px solid #D8DDE5}
.meta{position:absolute;left:92px;top:272px;font-size:21px;line-height:46px;white-space:pre}
.body{position:absolute;left:92px;top:__BODY_TOP__px;font-size:21px;line-height:42px;white-space:pre}
.seal{position:absolute;right:118px;bottom:150px;width:220px;height:220px;
      border:5px solid #C22E2E;border-radius:50%;color:#C22E2E;
      display:flex;flex-direction:column;align-items:center;justify-content:center;
      font-family:"SimSun",serif;text-align:center;transform:rotate(-12deg);opacity:.86}
.seal .nm{font-size:17px;font-weight:700;line-height:1.5;padding:0 20px;word-break:break-all}
.seal .sub{font-size:16px;margin-top:8px}
.foot{position:absolute;left:92px;bottom:78px;font:16px "Microsoft YaHei",sans-serif;color:#A8AFBA}
</style></head><body><div class="page">
<div class="frame"></div>
<div class="kicker">__KICKER__</div>
<div class="title">__TITLE__</div>
<div class="rule"></div>
<div class="meta">__META__</div>
<div class="body">__BODY__</div>
<div class="seal"><div class="nm">__SEAL__</div><div class="sub">__SEAL_SUB__</div></div>
<div class="foot">示例数据 · 仅用于系统演示，不具备法律效力</div>
</div></body></html>"""


def esc(value):
    return html.escape(str(value or ""), quote=False)


docs = json.loads((ROOT / "spec.json").read_text(encoding="utf-8"))
for doc in docs:
    meta_lines = doc.get("meta", [])
    body_top = 272 + len(meta_lines) * 46 + 26
    page = TEMPLATE
    for key, value in {
        "__BODY_TOP__": str(body_top),
        "__KICKER__": esc(doc.get("kicker")),
        "__TITLE__": esc(doc.get("title")),
        "__META__": esc("\n".join(meta_lines)),
        "__BODY__": esc("\n".join(doc.get("body", []))),
        "__SEAL__": esc(doc.get("seal")),
        "__SEAL_SUB__": esc(doc.get("seal_sub")),
    }.items():
        page = page.replace(key, value)

    tmp_html = TMP / (Path(doc["file"]).stem + ".html")
    tmp_html.write_text(page, encoding="utf-8")
    out = RAW / doc["file"]
    subprocess.run(
        [
            BROWSER, "--headless=new", "--disable-gpu", "--no-first-run",
            "--hide-scrollbars", "--window-size=1240,1754",
            f"--screenshot={out}", "--virtual-time-budget=1200", tmp_html.as_uri(),
        ],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
    )
    print(doc["file"], out.stat().st_size, "bytes")

for f in TMP.glob("*.html"):
    f.unlink()
TMP.rmdir()
print("done")
