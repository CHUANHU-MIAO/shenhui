/* ============================================================
   原型引擎：图标、格式化、通用组件、演示数据
   ============================================================ */
const $ = (s, r) => (r || document).querySelector(s);
const $$ = (s, r) => Array.prototype.slice.call((r || document).querySelectorAll(s));
const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const money = n => Number(n).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const wan = n => (Number(n) / 10000).toLocaleString('zh-CN', { maximumFractionDigits: 1 });
/* 读当前主题下的 CSS 变量值，供规范页展示真实色值 */
const cv = n => getComputedStyle(document.documentElement).getPropertyValue(n).trim().toUpperCase();

const ICONS = {
  dash: '<rect x="3" y="3" width="7.5" height="7.5" rx="1.7"/><rect x="13.5" y="3" width="7.5" height="7.5" rx="1.7"/><rect x="3" y="13.5" width="7.5" height="7.5" rx="1.7"/><rect x="13.5" y="13.5" width="7.5" height="7.5" rx="1.7"/>',
  doc: '<path d="M7 3h7l4 4v14H7z"/><path d="M14 3v4h4"/><path d="M9.5 12h6M9.5 16h4"/>',
  clock: '<circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/>',
  cust: '<circle cx="9" cy="8" r="3.2"/><path d="M3.5 20c0-3 2.5-5 5.5-5s5.5 2 5.5 5"/><path d="M16.5 9.5a3 3 0 100-6"/><path d="M20.5 20c0-2.4-1.6-4-3.8-4.4"/>',
  truck: '<path d="M3 7h11v9H3z"/><path d="M14 10h4l3 3v3h-7"/><circle cx="7" cy="18" r="1.7"/><circle cx="17.5" cy="18" r="1.7"/>',
  chart: '<path d="M4 19V5M4 19h16"/><path d="M7 15l3.5-4 3 2.5L18 7"/>',
  folder: '<path d="M3 7a2 2 0 012-2h4l2 2h8a2 2 0 012 2v9a2 2 0 01-2 2H5a2 2 0 01-2-2z"/><path d="M3 10.5h18"/>',
  bot: '<rect x="4" y="7" width="16" height="12" rx="3"/><path d="M12 3v4"/><circle cx="9" cy="13" r="1"/><circle cx="15" cy="13" r="1"/><path d="M9.5 16.5h5"/>',
  grid: '<rect x="3" y="3" width="8" height="8" rx="1.8"/><rect x="13" y="3" width="8" height="8" rx="1.8"/><rect x="3" y="13" width="8" height="8" rx="1.8"/><circle cx="17" cy="17" r="4"/>',
  shield: '<path d="M12 3l7 3v6c0 4.2-2.9 7.6-7 9-4.1-1.4-7-4.8-7-9V6z"/><path d="M9.2 12l2 2 3.6-3.8"/>',
  gear: '<circle cx="12" cy="12" r="3.2"/><path d="M12 2.8v2.4M12 18.8v2.4M21.2 12h-2.4M5.2 12H2.8M18.5 5.5l-1.7 1.7M7.2 16.8l-1.7 1.7M18.5 18.5l-1.7-1.7M7.2 7.2L5.5 5.5"/>',
  key: '<circle cx="8" cy="12" r="4"/><path d="M12 12h9M17 12v3M20 12v2"/>',
  book: '<path d="M4 5.5c3-1.6 6-1.2 8 .6 2-1.8 5-2.2 8-.6v13c-3-1.6-6-1.2-8 .6-2-1.8-5-2.2-8-.6z"/><path d="M12 6.1v13"/>',
  seal: '<circle cx="12" cy="12" r="8.5"/><circle cx="12" cy="12" r="3"/><path d="M12 3.5v3M12 17.5v3"/>',
  users: '<circle cx="9" cy="8" r="3"/><path d="M3.5 20c0-3 2.5-5 5.5-5s5.5 2 5.5 5"/><path d="M16 11l2 2 3-4"/>',
  exchange: '<path d="M4 8.5h13l-3.2-3.2M20 15.5H7l3.2 3.2"/>',
  log: '<path d="M6 3h12v18H6z"/><path d="M9 8h6M9 12h6M9 16h4"/>',
  lock: '<rect x="4.5" y="10" width="15" height="10" rx="2"/><path d="M8 10V7a4 4 0 018 0v3"/>',
  search: '<circle cx="11" cy="11" r="7"/><path d="M20 20l-3.6-3.6"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  down: '<path d="M12 4v12M7 11l5 5 5-5"/><path d="M4 20h16"/>',
  up: '<path d="M12 20V8M7 13l5-5 5 5"/><path d="M4 4h16"/>',
  check: '<path d="M20 6L9 17l-5-5"/>',
  alert: '<path d="M12 4l9 16H3z"/><path d="M12 10v4M12 17h.01"/>',
  x: '<path d="M6 6l12 12M18 6L6 18"/>',
  chevR: '<path d="M9 6l6 6-6 6"/>',
  chevD: '<path d="M6 9l6 6 6-6"/>',
  more: '<circle cx="5" cy="12" r="1.4"/><circle cx="12" cy="12" r="1.4"/><circle cx="19" cy="12" r="1.4"/>',
  eye: '<path d="M2 12s3.6-6.5 10-6.5S22 12 22 12s-3.6 6.5-10 6.5S2 12 2 12z"/><circle cx="12" cy="12" r="2.8"/>',
  edit: '<path d="M4 20h4L19 9l-4-4L4 16z"/><path d="M14 5l4 4"/>',
  trash: '<path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13"/>',
  link: '<path d="M10 13a4.5 4.5 0 006.4 0l2.6-2.6a4.5 4.5 0 10-6.4-6.4L11 5.7"/><path d="M14 11a4.5 4.5 0 00-6.4 0L5 13.6a4.5 4.5 0 106.4 6.4l1.5-1.5"/>',
  file: '<path d="M7 3h7l4 4v14H7z"/><path d="M14 3v4h4"/>',
  cal: '<rect x="3.5" y="5" width="17" height="15.5" rx="2.2"/><path d="M3.5 10h17M8 3v4M16 3v4"/>',
  inbox: '<path d="M3 12l3-8h12l3 8v7H3z"/><path d="M3 12h5l1.5 3h5L16 12h5"/>',
  spark: '<path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9z"/><path d="M18.5 15.5l.8 2.2 2.2.8-2.2.8-.8 2.2-.8-2.2-2.2-.8 2.2-.8z"/>',
  pin: '<path d="M12 21s7-6.3 7-11a7 7 0 10-14 0c0 4.7 7 11 7 11z"/><circle cx="12" cy="10" r="2.6"/>',
  copy: '<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M15 9V5a1 1 0 00-1-1H5a1 1 0 00-1 1v9a1 1 0 001 1h4"/>',
  refresh: '<path d="M20 11a8 8 0 10-2.3 5.7"/><path d="M20 4v7h-7"/>'
};
function ic(n, cls) {
  const p = ICONS[n] || ICONS.doc;
  return '<svg' + (cls ? ' class="' + cls + '"' : '') + ' viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">' + p + '</svg>';
}

/* ---------------- 通用组件 ---------------- */
function ph(title, sub, act) {
  return '<div class="ph"><div><h1>' + title + '</h1>' + (sub ? '<div class="sub">' + sub + '</div>' : '') + '</div>' +
    (act ? '<div class="act">' + act + '</div>' : '') + '</div>';
}
function stat(o) {
  return '<div class="stat ' + (o.tone || '') + '">' +
    '<div class="lbl">' + o.label + '</div>' +
    '<div class="big">' + o.val + (o.unit ? '<small>' + o.unit + '</small>' : '') + '</div>' +
    '<div class="ft">' + (o.foot || '') + '</div>' +
    (o.icon ? '<span class="ic">' + ic(o.icon) + '</span>' : '') + '</div>';
}
function card(title, body, ext, flush) {
  return '<div class="card">' + (title ? '<div class="hd"><h2>' + title + '</h2>' + (ext || '') + '</div>' : '') +
    '<div class="bd' + (flush ? ' flush' : '') + '">' + body + '</div></div>';
}
function tag(txt, kind, dot) {
  return '<span class="tag ' + kind + '">' + (dot ? '<i class="dt"></i>' : '') + txt + '</span>';
}
function tbl(cols, rows, opt) {
  opt = opt || {};
  const th = cols.map(c => '<th' + (c.cls ? ' class="' + c.cls + '"' : '') + (c.w ? ' style="width:' + c.w + '"' : '') + '>' + c.t + '</th>').join('');
  const body = rows.map(r => {
    const cells = r.map((c, i) => '<td' + (cols[i].cls ? ' class="' + cols[i].cls + '"' : '') + '>' + c + '</td>').join('');
    return '<tr>' + (opt.check ? '<td class="ck"><input type="checkbox"></td>' : '') + cells + '</tr>';
  }).join('');
  return '<div class="tw"><table class="t"><thead><tr>' + (opt.check ? '<th class="ck"><input type="checkbox"></th>' : '') + th + '</tr></thead><tbody id="' + (opt.id || '') + '">' + body + '</tbody></table></div>';
}
function pager(total, page, size) {
  return '<div class="pager"><span>共 ' + total + ' 条 · 每页 ' + size + ' 条</span><div class="grow"></div>' +
    '<button class="pbtn">‹</button><button class="pbtn on">1</button><button class="pbtn">2</button><button class="pbtn">3</button><button class="pbtn">›</button></div>';
}
function empty(title, desc, act, icon) {
  return '<div class="empty"><div class="ico">' + ic(icon || 'inbox') + '</div><b>' + title + '</b><p>' + (desc || '') + '</p>' + (act || '') + '</div>';
}
function field(label, ctrl, o) {
  o = o || {};
  return '<div class="fld">' + (label ? '<label>' + label + (o.req ? '<span class="req">*</span>' : '') + (o.opt ? '<span class="opt">' + o.opt + '</span>' : '') + '</label>' : '') +
    ctrl + (o.hint ? '<div class="hint' + (o.warn ? ' warn' : '') + '">' + o.hint + '</div>' : '') + '</div>';
}
function statusTag(s) {
  const m = { '履行中': 'ac', '待续签': 'wn', '已到期': 'dg', '已完成': 'ok', '草稿': 'nt', '已作废': 'nt' };
  return tag(s, m[s] || 'nt', true);
}

/* ---------------- 演示数据 ---------------- */
const D = {
  contracts: [
    { no: 'HT-2026-0041', name: '肥乡区法院综合审判楼建设项目 可行性研究报告编制', party: '邯郸市肥乡区人民法院', type: '销售', amount: 128000, sign: '2026-09-12', end: '2027-03-31', st: '履行中', owner: '马立亚', dept: '工程咨询部', days: 121 },
    { no: 'HT-2026-0040', name: '肥乡京津新材料园区管网及基础设施建设项目 财务测算', party: '邯郸市肥乡区住房和城乡建设局', type: '销售', amount: 356000, sign: '2026-09-08', end: '2027-09-07', st: '履行中', owner: '马立亚', dept: '工程咨询部', days: 281 },
    { no: 'HT-2026-0039', name: '邯郸市东部静脉循环产业园 PPP 项目绩效评价', party: '邯郸市城市管理综合行政执法局', type: '销售', amount: 96000, sign: '2026-08-21', end: '2026-12-20', st: '待续签', owner: '李静', dept: '工程咨询部', days: 19 },
    { no: 'HT-2026-0038', name: '河北美临多维粮油设备升级项目 竣工验收咨询', party: '河北美临多维粮油贸易有限公司', type: '销售', amount: 42000, sign: '2026-08-03', end: '2026-11-30', st: '已到期', owner: '王振', dept: '项目管理部', days: -1 },
    { no: 'HT-2026-0036', name: '涉县经济开发区总体发展规划 编制', party: '涉县经济开发区管理委员会', type: '销售', amount: 520000, sign: '2026-07-15', end: '2027-07-14', st: '履行中', owner: '马立亚', dept: '工程咨询部', days: 226 },
    { no: 'HT-2026-0033', name: '邯郸市永年区高标准农田建设 实施方案', party: '邯郸市永年区农业农村局', type: '销售', amount: 184000, sign: '2026-06-28', end: '2026-12-27', st: '履行中', owner: '李静', dept: '工程咨询部', days: 26 },
    { no: 'HT-2026-0031', name: '河北中联造价软件年度服务', party: '河北中联软件科技有限公司', type: '采购', amount: 18600, sign: '2026-06-10', end: '2027-06-09', st: '履行中', owner: '王振', dept: '综合部', days: 190 },
    { no: 'HT-2026-0029', name: '邯郸市丛台区老旧小区改造 可行性研究', party: '邯郸市丛台区住房和城乡建设局', type: '销售', amount: 208000, sign: '2026-05-19', end: '2026-11-18', st: '已到期', owner: '张宁', dept: '工程咨询部', days: -13 },
    { no: 'HT-2026-0025', name: '峰峰矿区矿山生态修复 项目建议书', party: '邯郸市峰峰矿区自然资源和规划局', type: '销售', amount: 76000, sign: '2026-04-22', end: '2026-10-21', st: '已完成', owner: '李静', dept: '工程咨询部', days: -41 },
    { no: 'HT-2026-0018', name: '邯郸市金方砖网络科技 信息化咨询服务', party: '邯郸市金方砖网络科技有限责任公司', type: '销售', amount: 64000, sign: '2026-03-11', end: '2027-03-10', st: '履行中', owner: '马立亚', dept: '工程咨询部', days: 100 },
    { no: 'HT-2026-0012', name: '石家庄华信图文 图文印制框架协议', party: '石家庄华信图文制作有限公司', type: '采购', amount: 32000, sign: '2026-02-18', end: '2027-02-17', st: '履行中', owner: '王振', dept: '综合部', days: 78 },
    { no: 'HT-2026-0007', name: '邱县城乡供水一体化工程 可行性研究', party: '邱县水利局', type: '销售', amount: 142000, sign: '2026-01-09', end: '2026-07-08', st: '已完成', owner: '张宁', dept: '工程咨询部', days: -146 },
    { no: 'HT-2026-0042', name: '魏县城区排水防涝专项规划 编制', party: '魏县住房和城乡建设局', type: '销售', amount: 88000, sign: '—', end: '2027-06-30', st: '草稿', owner: '张宁', dept: '工程咨询部', days: 211 }
  ],
  customers: [
    { no: 'KH-2026-0031', name: '邯郸市肥乡区人民法院', code: '1213040640256178XK', ind: '政府机关', region: '河北省 邯郸市 肥乡区', lv: 'A', owner: '马立亚', cnt: 2 },
    { no: 'KH-2026-0030', name: '邯郸市肥乡区住房和城乡建设局', code: '11130406MB1A000012', ind: '政府机关', region: '河北省 邯郸市 肥乡区', lv: 'A', owner: '马立亚', cnt: 3 },
    { no: 'KH-2026-0029', name: '邯郸市城市管理综合行政执法局', code: '11130400MB1C000045', ind: '政府机关', region: '河北省 邯郸市 丛台区', lv: 'A', owner: '李静', cnt: 1 },
    { no: 'KH-2026-0027', name: '河北美临多维粮油贸易有限公司', code: '91130424MA07XXXX2B', ind: '制造业', region: '河北省 邯郸市 邯山区', lv: 'B', owner: '王振', cnt: 1 },
    { no: 'KH-2026-0025', name: '涉县经济开发区管理委员会', code: '11130426MB1D000033', ind: '政府机关', region: '河北省 邯郸市 涉县', lv: 'A', owner: '马立亚', cnt: 1 },
    { no: 'KH-2026-0022', name: '邯郸市永年区农业农村局', code: '11130429MB1E000021', ind: '政府机关', region: '河北省 邯郸市 永年区', lv: 'B', owner: '李静', cnt: 1 },
    { no: 'KH-2026-0019', name: '邯郸市丛台区住房和城乡建设局', code: '11130402MB1F000018', ind: '政府机关', region: '河北省 邯郸市 丛台区', lv: 'B', owner: '张宁', cnt: 1 },
    { no: 'KH-2026-0014', name: '邯郸市金方砖网络科技有限责任公司', code: '91130403MA0AXXXX7Y', ind: '信息技术', region: '河北省 邯郸市 丛台区', lv: 'C', owner: '马立亚', cnt: 1 }
  ],
  suppliers: [
    { no: 'GYS-2026-0008', name: '河北中联软件科技有限公司', code: '91130108MA0EXXXX3C', ind: '软件服务', region: '河北省 石家庄市 裕华区', lv: 'A', owner: '王振', cnt: 1 },
    { no: 'GYS-2026-0007', name: '石家庄华信图文制作有限公司', code: '91130104MA09XXXX1D', ind: '图文印刷', region: '河北省 石家庄市 桥西区', lv: 'B', owner: '王振', cnt: 1 },
    { no: 'GYS-2026-0006', name: '邯郸市永盛印务有限公司', code: '91130404MA0BXXXX5E', ind: '图文印刷', region: '河北省 邯郸市 复兴区', lv: 'B', owner: '张宁', cnt: 0 },
    { no: 'GYS-2026-0005', name: '河北博瑞工程检测有限公司', code: '91130402MA0CXXXX9F', ind: '检测服务', region: '河北省 邯郸市 邯山区', lv: 'A', owner: '李静', cnt: 0 },
    { no: 'GYS-2026-0004', name: '邯郸市恒信会计师事务所', code: '91130403MA0DXXXX2G', ind: '财务审计', region: '河北省 邯郸市 丛台区', lv: 'B', owner: '王振', cnt: 0 }
  ],
  expiry: [
    { name: '工程咨询单位甲级资信证书', no: '甲1320240100xx', cat: '资质证书', own: '河北鑫奥工程咨询有限公司', end: '2027-05-20', days: 171, dept: '综合部', st: '正常' },
    { name: 'ISO9001 质量管理体系认证证书', no: '00124Q3XXXXR0M', cat: '体系认证', own: '河北鑫奥工程咨询有限公司', end: '2026-12-08', days: 7, dept: '综合部', st: '预警' },
    { name: '注册造价工程师 王振 执业印章', no: '建[造]1320xxxxxxx', cat: '执业资格', own: '王振', end: '2026-11-15', days: -16, dept: '项目管理部', st: '已过期' },
    { name: '实用新型专利 一种工程测量用便携支架', no: 'ZL2024 2 0xxxxxx.1', cat: '专利', own: '河北鑫奥工程咨询有限公司', end: '2027-03-02', days: 92, dept: '技术部', st: '正常' },
    { name: '安全生产许可证', no: '(冀)JZ安许证字[2024]00xx', cat: '资质证书', own: '河北鑫奥工程咨询有限公司', end: '2026-12-25', days: 24, dept: '综合部', st: '临期' },
    { name: '注册咨询工程师 李静 执业证', no: '咨登1320xxxxx', cat: '执业资格', own: '李静', end: '2026-12-03', days: 2, dept: '工程咨询部', st: '紧急' },
    { name: '工程勘察资质证书 乙级', no: 'B2130xxxxx', cat: '资质证书', own: '河北鑫奥工程咨询有限公司', end: '2027-08-11', days: 254, dept: '综合部', st: '正常' },
    { name: '高新技术企业证书', no: 'GR20241300xxxx', cat: '资质证书', own: '河北鑫奥工程咨询有限公司', end: '2027-11-30', days: 365, dept: '综合部', st: '正常' },
    { name: '计算机软件著作权 合同台账管理系统 V1.0', no: '2026SR0xxxxxx', cat: '软著', own: '河北鑫奥工程咨询有限公司', end: '', days: null, dept: '技术部', st: '长期' },
    { name: '建筑业企业资质 市政公用工程 三级', no: 'D3130xxxxx', cat: '资质证书', own: '河北鑫奥工程咨询有限公司', end: '2027-01-09', days: 39, dept: '综合部', st: '临期' }
  ],
  todos: [
    { t: '注册咨询工程师 李静 执业证', m: '时效文件 · 执业资格 · 工程咨询部', d: 2, k: 'dg', act: '续期材料未提交' },
    { t: 'ISO9001 质量管理体系认证证书', m: '时效文件 · 体系认证 · 综合部', d: 7, k: 'dg', act: '年审排期中' },
    { t: 'HT-2026-0038 河北美临多维粮油设备升级项目', m: '合同 · 客户：河北美临多维粮油贸易有限公司', d: -1, k: 'dg', act: '已到期 1 天' },
    { t: '注册造价工程师 王振 执业印章', m: '时效文件 · 执业资格 · 项目管理部', d: -16, k: 'dg', act: '已过期 16 天' },
    { t: 'HT-2026-0039 东部静脉循环产业园 PPP 绩效评价', m: '合同 · 客户：邯郸市城市管理综合行政执法局', d: 19, k: 'wn', act: '待续签' },
    { t: '安全生产许可证', m: '时效文件 · 资质证书 · 综合部', d: 24, k: 'wn', act: '' },
    { t: 'HT-2026-0033 永年区高标准农田建设实施方案', m: '合同 · 客户：邯郸市永年区农业农村局', d: 26, k: 'ac', act: '' },
    { t: '河北美临多维粮油贸易有限公司', m: '客户资料 · 缺 统一社会信用代码、地址', d: null, k: 'wn', act: '待补全' },
    { t: 'HT-2026-0031 与 河北中联软件 签约快照', m: '合同快照 · 供应商名称已变更，需核对', d: null, k: 'wn', act: '待核对' }
  ]
};
