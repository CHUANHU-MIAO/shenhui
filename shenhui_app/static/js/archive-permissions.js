(function () {
  'use strict';

  function initArchivePermissions(form) {
    var rulesNode = document.getElementById('archivePermRules');
    var visibility = form.querySelector('[data-perm-visibility]');
    if (!rulesNode || !visibility) return;

    var rules = {};
    try { rules = JSON.parse(rulesNode.textContent || '{}'); } catch (e) { rules = {}; }
    var actionBlock = form.querySelector('[data-perm-action-block]');
    var actionSelects = Array.prototype.slice.call(
      form.querySelectorAll('select[data-perm-action]')
    );
    var specifiedBox = form.querySelector('[data-perm-specified]');
    var specifiedSelects = specifiedBox
      ? Array.prototype.slice.call(specifiedBox.querySelectorAll('select'))
      : [];
    var minimalNote = form.querySelector('[data-perm-minimal-note]');

    function syncActions(visibilityValue) {
      var options = rules[visibilityValue] || [];
      // baseline / private 没有更小的动作范围：隐藏整个区块，避免重复选择。
      var showActions = options.length > 1;
      if (actionBlock) actionBlock.hidden = !showActions;
      if (minimalNote) {
        minimalNote.hidden = showActions;
        if (!showActions) {
          minimalNote.textContent = visibilityValue === 'private'
            ? minimalNote.getAttribute('data-minimal-private')
            : minimalNote.getAttribute('data-minimal-baseline');
        }
      }

      actionSelects.forEach(function (select) {
        var previous = select.value || 'inherit';
        select.innerHTML = '';
        options.forEach(function (opt) {
          var node = document.createElement('option');
          node.value = opt.value;
          node.textContent = opt.label;
          select.appendChild(node);
        });
        var keep = options.some(function (opt) { return opt.value === previous; });
        select.value = keep ? previous : 'inherit';
        select.disabled = !showActions;
      });

      var isSpecified = visibilityValue === 'specified';
      if (specifiedBox) specifiedBox.hidden = !isSpecified;
      specifiedSelects.forEach(function (select) {
        select.disabled = !isSpecified;
      });
    }

    visibility.addEventListener('change', function () {
      syncActions(visibility.value);
    });
    syncActions(visibility.value);
  }

  function boot() {
    Array.prototype.forEach.call(
      document.querySelectorAll('form[data-archive-perm-form]'),
      initArchivePermissions
    );
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
