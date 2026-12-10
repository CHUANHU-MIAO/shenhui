/* 后台长卡片：即时搜索 + 只显示前 N 条（默认 3 条）。
 *
 * 约定（模板侧）：
 *   <input type="search" data-card-search="userTable">
 *   <button type="button" data-card-toggle="userTable">展开全部（N）</button>
 *   <table id="userTable" data-collapse="3"> ... <tr data-filter="工号 姓名 部门 角色">
 *
 * 行为：
 * - 输入即按 data-filter（缺省取整行文本）过滤，清空恢复全部；
 * - 默认只显示前 3 条，点「展开全部（N）」展开，「收起」回到 3 条；
 * - 展开状态只存在当前页（变量），切换筛选不会重置；
 * - 无匹配时显示 .filter-empty 行（「没有匹配的记录」），表头保持不动。
 */
(function () {
  'use strict';

  var DEFAULT_LIMIT = 3;

  function normalize(text) {
    return (text || '').replace(/\s+/g, ' ').trim().toLowerCase();
  }

  function initTable(table) {
    if (!table || table.dataset.cardsBound === '1') return;
    table.dataset.cardsBound = '1';

    var tbody = table.tBodies[0];
    if (!tbody) return;

    var limit = parseInt(table.getAttribute('data-collapse'), 10);
    if (!limit || limit < 1) limit = DEFAULT_LIMIT;

    var search = document.querySelector('[data-card-search="' + table.id + '"]');
    var toggle = document.querySelector('[data-card-toggle="' + table.id + '"]');
    var empty = tbody.querySelector('.filter-empty');
    var emptyRow = tbody.querySelector('tr[data-empty-row]:not(.filter-empty)');
    var expanded = false;

    function dataRows() {
      return Array.prototype.filter.call(tbody.rows, function (tr) {
        return !tr.classList.contains('filter-empty') &&
          !tr.hasAttribute('data-empty-row');
      });
    }

    function haystack(tr) {
      var explicit = tr.getAttribute('data-filter');
      return (explicit === null ? normalize(tr.textContent) : explicit).toLowerCase();
    }

    function render() {
      var all = dataRows();
      var query = search ? search.value.trim().toLowerCase() : '';
      var matched = [];

      all.forEach(function (tr) {
        var hit = !query || haystack(tr).indexOf(query) !== -1;
        tr.classList.toggle('filter-hidden', !hit);
        if (hit) matched.push(tr);
      });

      matched.forEach(function (tr, index) {
        tr.classList.toggle('collapse-hidden', index >= limit && !expanded);
      });

      if (empty) {
        /* 真没有任何数据行时交给服务端空状态，只有「有数据但筛不到」才提示 */
        empty.hidden = !(all.length > 0 && matched.length === 0);
      }
      if (emptyRow) emptyRow.hidden = all.length > 0;

      table.setAttribute(
        'data-collapsed',
        (!expanded && matched.length > limit) ? '1' : '0'
      );

      if (toggle) {
        toggle.hidden = matched.length <= limit;
        toggle.textContent = expanded
          ? '收起'
          : '展开全部（' + matched.length + '）';
        toggle.setAttribute('aria-expanded', expanded ? 'true' : 'false');
        toggle.setAttribute('aria-controls', table.id);
      }
    }

    if (toggle) {
      toggle.addEventListener('click', function () {
        expanded = !expanded;
        render();
      });
    }

    if (search) {
      search.addEventListener('input', render);
      search.addEventListener('search', render);
      search.addEventListener('keydown', function (event) {
        if (event.key === 'Escape' && search.value) {
          search.value = '';
          render();
        }
      });
    }

    render();
  }

  function boot() {
    Array.prototype.forEach.call(
      document.querySelectorAll('table[data-collapse]'),
      initTable
    );
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
