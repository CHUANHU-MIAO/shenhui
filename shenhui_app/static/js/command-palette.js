/* 全局命令面板（Ctrl+K / Cmd+K）
 * ---------------------------------------------------------------
 * ERP 里"找东西"比"点菜单"高频，所以顶栏留一个大搜索位。
 *
 * - 静态项：导航与快速新建，直接从已渲染的侧栏 DOM 抓（所以权限、模块开关、
 *   分组顺序都跟左侧菜单完全一致，JS 不重复判断任何权限）
 * - 动态项：输入后请求 /search，按合同号/客户名/证书名匹配，
 *   后端已按模块权限与部门数据范围过滤，这里拿到的一定打得开
 * - 无依赖，不引第三方库
 */
(function () {
  "use strict";

  var NAV = [];
  var root, input, list, mask;
  var rows = [];
  var active = 0;
  var seq = 0;
  var timer = null;
  var lastQuery = "";

  var ICONS = {
    doc: '<path d="M7 3h7l4 4v14H7z"/><path d="M14 3v4h4"/><path d="M9.5 12h6M9.5 16h4"/>',
    org: '<circle cx="9" cy="8" r="3.2"/><path d="M3.5 20c0-3 2.5-5 5.5-5s5.5 2 5.5 5"/><path d="M16.5 9.5a3 3 0 100-6"/>',
    truck: '<path d="M3 7h11v9H3z"/><path d="M14 10h4l3 3v3h-7"/><circle cx="7" cy="18" r="1.6"/><circle cx="17.5" cy="18" r="1.6"/>',
    clock: '<circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/>',
    go: '<path d="M5 12h13"/><path d="M12.5 6.5L19 12l-6.5 5.5"/>',
    plus: '<path d="M12 5v14M5 12h14"/>'
  };

  function icon(name, cls) {
    return '<svg class="' + (cls || "cd-ic") + '" viewBox="0 0 24 24" fill="none" stroke="currentColor" ' +
      'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">' + (ICONS[name] || ICONS.go) + "</svg>";
  }

  /* 侧栏图标的原始 innerHTML 直接复用，面板与左侧菜单图形完全一致 */
  function glyph(row, cls) {
    if (row.svg) {
      return '<svg class="' + (cls || "cd-ic") + '" viewBox="0 0 24 24" fill="none" stroke="currentColor" ' +
        'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">' + row.svg + "</svg>";
    }
    return icon(row.icon, cls);
  }

  function esc(text) {
    return String(text == null ? "" : text).replace(/[&<>"]/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c];
    });
  }

  /* ---------------------------------------------------------- 数据 */
  /* 从已渲染的侧栏与隐藏的新建入口收集，避免在 JS 里重写一份权限判断 */
  function collectNav() {
    var out = [];
    var group = "";
    Array.prototype.forEach.call(document.querySelectorAll(".sidebar nav > *"), function (el) {
      if (el.classList.contains("group")) {
        group = (el.textContent || "").replace(/NEW/gi, "").trim();
        return;
      }
      if (el.tagName !== "A") return;
      var tx = el.querySelector(".tx");
      var svg = el.querySelector(".ni svg");
      out.push({
        group: group,
        title: tx ? tx.textContent.trim() : "",
        svg: svg ? svg.innerHTML : "",
        url: el.getAttribute("href"),
        keywords: group
      });
    });
    Array.prototype.forEach.call(document.querySelectorAll("#cmdkSeed a"), function (el) {
      out.push({
        group: "快速新建",
        title: el.getAttribute("data-title") || "",
        svg: "",
        icon: "plus",
        url: el.getAttribute("href"),
        drawer: el.getAttribute("data-drawer") || "",
        keywords: "新建 登记 添加 new"
      });
    });
    return out;
  }

  function navRows(q) {
    var terms = q.toLowerCase().split(/\s+/).filter(Boolean);
    if (!terms.length) return NAV;
    return NAV.filter(function (item) {
      var hay = (item.title + " " + (item.keywords || "")).toLowerCase();
      return terms.every(function (t) { return hay.indexOf(t) >= 0; });
    });
  }

  function draw(q, hits) {
    var groups = [];
    var nav = navRows(q);
    var quick = nav.filter(function (r) { return r.group === "快速新建"; });
    var pages = nav.filter(function (r) { return r.group !== "快速新建"; });

    // 空输入时把"快速新建"放最前：开单是最常见的第一个动作
    if (quick.length && !q) groups.push({ name: "快速新建", items: quick });
    if (pages.length) groups.push({ name: "功能与页面", items: pages.slice(0, q ? 5 : 9) });

    var buckets = [
      ["contract", "合同"], ["customer", "客户"], ["supplier", "供应商"], ["expiry", "时效文件"]
    ];
    buckets.forEach(function (pair) {
      var items = hits.filter(function (h) { return h.type === pair[0]; });
      if (items.length) groups.push({ name: pair[1], items: items });
    });

    rows = [];
    groups.forEach(function (g) { rows = rows.concat(g.items); });

    if (!rows.length) {
      list.innerHTML = '<div class="cd-empty">' + icon("go", "cd-empty-ic") +
        "<p>没有匹配结果</p><span>换个关键词，或直接从左侧菜单进入</span></div>";
      return;
    }

    var html = "";
    var i = 0;
    groups.forEach(function (g) {
      html += '<div class="cd-group">' + esc(g.name) + "</div>";
      g.items.forEach(function (r) {
        html += '<div class="cd-item' + (i === 0 ? " on" : "") + '" role="option" data-i="' + i + '">' +
          glyph(r) +
          '<div class="cd-txt"><b>' + esc(r.title) + "</b>" +
          (r.sub ? "<span>" + esc(r.sub) + "</span>" : "") + "</div>" +
          '<span class="cd-go">' + icon("go", "cd-go-ic") + "</span></div>";
        i += 1;
      });
    });
    list.innerHTML = html;
    active = 0;
  }

  function remote(q) {
    var mine = ++seq;
    fetch("/search?q=" + encodeURIComponent(q), { headers: { "X-Requested-With": "fetch" } })
      .then(function (r) { return r.ok ? r.json() : { data: [] }; })
      .then(function (data) {
        if (mine !== seq) return;          // 早于最新请求的返回直接丢掉
        draw(q, data.data || []);
      })
      .catch(function () {
        if (mine !== seq) return;
        draw(q, []);
      });
  }

  function query(q) {
    q = (q || "").trim();
    lastQuery = q;
    if (!q) {
      draw("", []);
      return;
    }
    draw(q, []);                            // 先给本地的功能匹配，别让面板空着等网络
    clearTimeout(timer);
    timer = setTimeout(function () { remote(q); }, 170);
  }

  /* ---------------------------------------------------------- 开关 */
  function open(prefill) {
    if (!root) return;
    root.hidden = false;
    document.documentElement.classList.add("cdk-open");
    input.value = prefill || "";
    query(input.value);
    setTimeout(function () { input.focus(); }, 20);
  }

  function close() {
    if (!root) return;
    root.hidden = true;
    document.documentElement.classList.remove("cdk-open");
    input.value = "";
    lastQuery = "";
  }

  function isOpen() { return root && !root.hidden; }

  function move(step) {
    if (!rows.length) return;
    active = (active + step + rows.length) % rows.length;
    Array.prototype.forEach.call(list.querySelectorAll(".cd-item"), function (el, i) {
      el.classList.toggle("on", i === active);
      if (i === active && el.scrollIntoView) el.scrollIntoView({ block: "nearest" });
    });
  }

  function go(index) {
    var row = rows[index];
    if (!row) return;
    close();
    if (row.drawer && typeof window.shOpen === "function") {
      window.shOpen(row.url + "?embed=1", row.drawer);
      return;
    }
    if (typeof window.shNavigate === "function") window.shNavigate(row.url);
    else window.location.href = row.url;
  }

  /* ---------------------------------------------------------- 绑定 */
  function bind() {
    root = document.getElementById("cmdk");
    if (!root) return;
    input = document.getElementById("cmdkInput");
    list = document.getElementById("cmdkList");
    mask = root.querySelector(".cmdk-mask");
    NAV = collectNav();

    mask.addEventListener("click", close);
    input.addEventListener("input", function () { query(input.value); });
    list.addEventListener("mousedown", function (e) {
      var el = e.target.closest ? e.target.closest(".cd-item") : null;
      if (!el) return;
      e.preventDefault();
      go(Number(el.getAttribute("data-i")));
    });

    document.querySelectorAll("[data-cmdk-open]").forEach(function (btn) {
      btn.addEventListener("click", function (e) { e.preventDefault(); open(); });
    });

    document.addEventListener("keydown", function (e) {
      var meta = e.ctrlKey || e.metaKey;
      if (meta && (e.key === "k" || e.key === "K")) {
        e.preventDefault();
        if (isOpen()) close(); else open();
        return;
      }
      if (!isOpen()) return;
      if (e.key === "Escape") { e.preventDefault(); close(); }
      else if (e.key === "ArrowDown") { e.preventDefault(); move(1); }
      else if (e.key === "ArrowUp") { e.preventDefault(); move(-1); }
      else if (e.key === "Enter") { e.preventDefault(); go(active); }
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bind);
  } else {
    bind();
  }

  window.shCmdk = { open: open, close: close };
})();
