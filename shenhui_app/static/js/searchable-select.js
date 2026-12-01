/* 可搜索下拉：给 <select data-searchable> 前加一个筛选框。
 *
 * 为什么不用自定义下拉替换 select：
 *   1) 原 select 保留，表单提交、required 校验、后端取值逻辑完全不变；
 *   2) 只把不匹配的 <option> 置 hidden，浏览器原生下拉照常展开；
 *   3) 历史值（如"某部门（已停用）"）仍在选项里，不会被筛没。
 * 用法：<select name="category" data-searchable>…</select>
 *      可加 data-ss-placeholder="筛选类别" 自定义提示。
 */
(function () {
  'use strict';

  function enhance(select) {
    if (!select || select.dataset.ssReady === '1') return;
    // 选项少于 8 个时不加筛选框：短列表一眼扫完，多一条输入框反而把同排字段压得高低不匀
    if (select.options.length < 8) return;
    select.dataset.ssReady = '1';

    var box = document.createElement('input');
    box.type = 'text';
    box.className = 'ss-filter';
    box.autocomplete = 'off';
    box.placeholder = select.dataset.ssPlaceholder || '输入关键字筛选';
    box.setAttribute('aria-label', box.placeholder);
    // 表单栅格里的字段：插到 select 之后（下方），主控件与同排其它下拉保持同一基线，
    // 不会出现"某一列被筛选框顶下去"的错位；表格行内等非栅格场景仍插在前面。
    var host = select.parentNode;
    if (host && host.classList.contains('field')) {
      host.insertBefore(box, select.nextSibling);
    } else {
      host.insertBefore(box, select);
    }

    function apply() {
      var key = box.value.trim().toLowerCase();
      var selected = select.value;
      for (var i = 0; i < select.options.length; i += 1) {
        var opt = select.options[i];
        if (!opt.value) {           // "全部 / 请选择"这类空值项始终保留
          opt.hidden = false;
          continue;
        }
        var text = (opt.textContent || '').toLowerCase();
        var hit = !key || text.indexOf(key) >= 0 || opt.value.toLowerCase().indexOf(key) >= 0;
        // 当前已选项始终可见，避免筛选后看不出当前选了什么
        opt.hidden = !(hit || opt.value === selected);
      }
    }

    box.addEventListener('input', apply);
    box.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') { box.value = ''; apply(); }
      // 回车不提交外层表单，避免用户想"确认筛选"却把表单提交了
      if (e.key === 'Enter') { e.preventDefault(); apply(); }
    });
    select.addEventListener('change', apply);
  }

  function init() {
    var list = document.querySelectorAll('select[data-searchable]');
    for (var i = 0; i < list.length; i += 1) enhance(list[i]);
  }

  function boot() {
    init();
    // 异步换页后对新插入的 select 重新加持（enhance 内部幂等）
    document.addEventListener('sh:page', init);
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
