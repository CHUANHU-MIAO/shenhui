/* 产品大类可搜索下拉 + 未列出值确认新增（2026-12-18）。
 *
 * 数据来自页面里的 <script type="application/json" id="productCategoryData">
 * {options: [启用的产品大类], current: 编辑时库内原值}。
 * 输入框仍提交 name="product_category" 文本；选择已有值不确认，
 * 输入目录外新值时在离开输入框/提交保存时弹窗确认，确认后把隐藏键
 * confirm_add_product_category 置为 1，服务端据此新增选项并记录添加人。
 */
(function () {
  'use strict';

  var input = document.getElementById('productCategoryInput');
  if (!input) return;
  var dataEl = document.getElementById('productCategoryData');
  var payload = { options: [], current: '' };
  try {
    payload = JSON.parse((dataEl && dataEl.textContent) || '{}') || payload;
  } catch (e) { payload = { options: [], current: '' }; }
  var OPTIONS = Array.isArray(payload.options) ? payload.options : [];
  var CURRENT = payload.current || '';
  var flag = document.getElementById('confirmAddProductCategory');
  var form = document.getElementById('customerForm');

  function norm(value) {
    return String(value == null ? '' : value).replace(/\s+/g, ' ').trim();
  }
  function needsConfirm(value) {
    var v = norm(value);
    return !!v && OPTIONS.indexOf(v) < 0 && v !== CURRENT;
  }
  function clearConfirmed() {
    if (flag) flag.value = '';
    if (input.dataset.pcConfirmed) input.dataset.pcConfirmed = '';
  }
  function resetIfChanged() {
    var confirmed = input.dataset.pcConfirmed || '';
    if (confirmed && norm(input.value) !== confirmed) clearConfirmed();
  }
  function confirmMessage(value) {
    return '产品大类「' + value + '」不在现有选项中，是否确认新增到产品大类字段？\n\n' +
      '确认后会自动加入「系统设置 → 字段管理 → 产品大类」，并记录添加人为当前登录人。';
  }
  function markConfirmed(value) {
    if (flag) flag.value = '1';
    input.dataset.pcConfirmed = value;
  }

  // ---------- 可搜索下拉（复用 rp-* 样式） ----------
  var wrap = document.createElement('div');
  wrap.className = 'rp-wrap';
  input.parentNode.insertBefore(wrap, input);
  wrap.appendChild(input);
  var panel = document.createElement('div');
  panel.className = 'rp-panel';
  panel.setAttribute('role', 'listbox');
  panel.hidden = true;
  wrap.appendChild(panel);
  var rows = [], active = -1;

  function close() {
    panel.hidden = true;
    panel.innerHTML = '';
    rows = [];
    active = -1;
  }
  function pick(index) {
    var value = rows[index];
    if (value == null) return;
    input.value = value;
    close();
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
      empty.textContent = keyword
        ? '没有现有选项，可直接填写；离开输入框或保存时会询问是否新增'
        : '暂无产品大类选项，可直接填写';
      panel.appendChild(empty);
      panel.hidden = false;
      return;
    }
    rows.forEach(function (value, index) {
      var el = document.createElement('div');
      el.className = 'rp-item';
      el.setAttribute('role', 'option');
      var name = document.createElement('span');
      name.className = 'rp-name';
      name.textContent = value;
      el.appendChild(name);
      el.addEventListener('mousedown', function (e) {
        e.preventDefault();
        pick(index);
      });
      panel.appendChild(el);
    });
    panel.hidden = false;
  }
  function filter() {
    var key = norm(input.value).toLowerCase();
    var list = OPTIONS.filter(function (value) {
      return !key || String(value).toLowerCase().indexOf(key) >= 0;
    });
    render(list, key);
  }
  function markActive(next) {
    var nodes = panel.querySelectorAll('.rp-item');
    if (!nodes.length) return;
    active = (next + nodes.length) % nodes.length;
    for (var i = 0; i < nodes.length; i += 1) nodes[i].classList.toggle('on', i === active);
    var cur = nodes[active];
    if (cur && cur.scrollIntoView) cur.scrollIntoView({ block: 'nearest' });
  }

  input.addEventListener('focus', filter);
  input.addEventListener('input', function () {
    resetIfChanged();
    filter();
  });
  input.addEventListener('keydown', function (e) {
    if (panel.hidden) {
      if (e.key === 'ArrowDown') { e.preventDefault(); filter(); }
      return;
    }
    if (e.key === 'ArrowDown') { e.preventDefault(); markActive(active + 1); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); markActive(active - 1); }
    else if (e.key === 'Enter') {
      if (active >= 0) { e.preventDefault(); pick(active); }
    } else if (e.key === 'Escape') { close(); }
  });
  input.addEventListener('blur', function () {
    setTimeout(close, 130);
  });

  // ---------- 离开输入框时确认新值 ----------
  input.addEventListener('change', function () {
    var value = norm(input.value);
    if (!needsConfirm(value)) {
      clearConfirmed();
      return;
    }
    if (input.dataset.pcConfirmed === value && flag && flag.value === '1') return;
    if (window.confirm(confirmMessage(value))) {
      markConfirmed(value);
    } else {
      // 取消：恢复原来的有效值，避免未确认的新值误提交
      input.value = CURRENT;
      clearConfirmed();
    }
  });

  // ---------- 提交兜底：防止未确认的新值直接提交 ----------
  if (form) {
    form.addEventListener('submit', function (e) {
      resetIfChanged();
      var value = norm(input.value);
      if (!needsConfirm(value)) return;
      if (input.dataset.pcConfirmed === value && flag && flag.value === '1') return;
      e.preventDefault();
      e.stopImmediatePropagation();
      if (window.confirm(confirmMessage(value))) {
        markConfirmed(value);
        if (form.requestSubmit) form.requestSubmit();
        else form.submit();
      } else {
        input.value = CURRENT;
        clearConfirmed();
        input.focus();
      }
    }, true);
  }
})();
