/* 地区选择器：给 <input data-region-picker> 加全国省/市/区县候选面板。
 *
 * 为什么不用 <datalist>：
 *   浏览器原生 datalist 只有前缀/子串匹配，中文里搜"肥乡"能中、搜"河北 肥乡"不行，
 *   也没法显示"河北省 邯郸市 肥乡区"这种层级，3300 条全塞进页面还会拖慢每个页面。
 *   这里改成按需请求 /regions/search，输入框本身仍是普通 input：
 *   提交语义、手填任意文本、历史自由文本全部不变。
 *
 * 用法：<input name="region" data-region-picker>
 */
(function () {
  'use strict';

  var ENDPOINT = '/regions/search';
  var DEBOUNCE = 140;

  function enhance(input) {
    if (!input || input.dataset.rpReady === '1') return;
    input.dataset.rpReady = '1';
    input.setAttribute('autocomplete', 'off');

    var wrap = document.createElement('div');
    wrap.className = 'rp-wrap';
    input.parentNode.insertBefore(wrap, input);
    wrap.appendChild(input);

    var panel = document.createElement('div');
    panel.className = 'rp-panel';
    panel.setAttribute('role', 'listbox');
    panel.hidden = true;
    wrap.appendChild(panel);

    var rows = [], active = -1, seq = 0, timer = null;
    var composing = false, suppress = false;

    function close() {
      panel.hidden = true;
      panel.innerHTML = '';
      rows = [];
      active = -1;
    }

    function pick(index) {
      var row = rows[index];
      if (!row) return;
      input.value = row.name;
      close();
      // 通知同页其他逻辑（比如合同表单里的"对方单位"联动），但不触发再次搜索
      suppress = true;
      input.dispatchEvent(new Event('input', { bubbles: true }));
      input.dispatchEvent(new Event('change', { bubbles: true }));
      input.focus();
    }

    function render(list, keyword) {
      panel.innerHTML = '';
      rows = list || [];
      active = -1;

      if (!rows.length) {
        var empty = document.createElement('div');
        empty.className = 'rp-empty';
        empty.textContent = keyword ? '没有匹配的地区，可直接手填' : '';
        panel.appendChild(empty);
        panel.hidden = false;
        return;
      }

      rows.forEach(function (row, index) {
        var el = document.createElement('div');
        el.className = 'rp-item';
        el.setAttribute('role', 'option');

        var name = document.createElement('span');
        name.className = 'rp-name';
        name.textContent = row.name;

        var path = document.createElement('span');
        path.className = 'rp-path';
        path.textContent = row.path;

        el.appendChild(name);
        el.appendChild(path);
        // mousedown 而不是 click：click 前 input 先 blur，面板会被关掉
        el.addEventListener('mousedown', function (e) {
          e.preventDefault();
          pick(index);
        });
        panel.appendChild(el);
      });
      panel.hidden = false;
    }

    function markActive(next) {
      var nodes = panel.querySelectorAll('.rp-item');
      if (!nodes.length) return;
      active = (next + nodes.length) % nodes.length;
      for (var i = 0; i < nodes.length; i += 1) {
        nodes[i].classList.toggle('on', i === active);
      }
      var cur = nodes[active];
      if (cur && cur.scrollIntoView) cur.scrollIntoView({ block: 'nearest' });
    }

    function query(keyword) {
      var mine = ++seq;
      fetch(ENDPOINT + '?q=' + encodeURIComponent(keyword) + '&limit=20', {
        credentials: 'same-origin',
        headers: { 'X-Requested-With': 'fetch' },
      }).then(function (resp) {
        return resp.ok ? resp.json() : { data: [] };
      }).then(function (body) {
        if (mine !== seq) return;          // 只认最后一次请求，避免回包乱序
        render(body.data || [], keyword);
      }).catch(function () {
        if (mine === seq) close();
      });
    }

    input.addEventListener('input', function () {
      if (suppress) { suppress = false; return; }
      if (composing) return;
      var keyword = input.value.trim();
      clearTimeout(timer);
      if (!keyword) { close(); return; }
      timer = setTimeout(function () { query(keyword); }, DEBOUNCE);
    });

    input.addEventListener('compositionstart', function () { composing = true; });
    input.addEventListener('compositionend', function () {
      composing = false;
      var keyword = input.value.trim();
      if (keyword) query(keyword); else close();
    });

    input.addEventListener('keydown', function (e) {
      if (panel.hidden) {
        if (e.key === 'ArrowDown' && input.value.trim()) {
          e.preventDefault();
          query(input.value.trim());
        }
        return;
      }
      if (e.key === 'ArrowDown') { e.preventDefault(); markActive(active + 1); }
      else if (e.key === 'ArrowUp') { e.preventDefault(); markActive(active - 1); }
      else if (e.key === 'Enter') {
        // 没有高亮项时让回车走正常提交流程
        if (active >= 0) { e.preventDefault(); pick(active); }
      } else if (e.key === 'Escape') { close(); }
    });

    input.addEventListener('blur', function () {
      // 等一帧再关：点面板项的 mousedown 已经 preventDefault，这里只是兜底
      setTimeout(close, 130);
    });
  }

  function init() {
    var list = document.querySelectorAll('input[data-region-picker]');
    for (var i = 0; i < list.length; i += 1) enhance(list[i]);
  }

  function boot() {
    init();
    // 异步换页后对新插入的输入框重新加持（enhance 内部幂等）
    document.addEventListener('sh:page', init);
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
