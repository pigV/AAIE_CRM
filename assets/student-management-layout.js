(function (root) {
  'use strict';
  function createSelectionController(adapter) {
    let active = false;
    const boxes = () => Array.from(adapter.boxes()).filter(box => !box.disabled);
    function sync() {
      const items = boxes(), count = items.filter(box => box.checked).length;
      adapter.render({active, count, total: items.length,
        all: items.length > 0 && count === items.length,
        partial: count > 0 && count < items.length});
    }
    function selectAll(checked) {
      boxes().forEach(box => {
        if (box.checked !== checked) {
          box.checked = checked;
          adapter.changed(box);
        }
      });
      sync();
    }
    return {sync, selectAll, toggle() {
      active = !active;
      if (!active) selectAll(false);
      else sync();
    }};
  }
  if (typeof module === 'object' && module.exports) module.exports = {createSelectionController};
  if (!root.document) return;
  if (root.aaieStudentManagementLayout) return;
  root.aaieStudentManagementLayout = true;
  const doc = root.document;
  const scope = () => doc.querySelector('[data-student-management-application-summary]');
  let stickyObserver;
  function syncStickyOffsets() {
    stickyObserver?.disconnect();
    const page = scope();
    const filters = page?.querySelector('.student-management-filters');
    const topbar = page?.closest('.main')?.querySelector(':scope > .topbar');
    if (!page || !filters || !topbar) return;
    const measure = () => {
      const toolbarTop = topbar.offsetHeight;
      page.style.setProperty('--student-toolbar-top', toolbarTop + 'px');
      page.style.setProperty('--student-table-top', (toolbarTop + filters.offsetHeight) + 'px');
    };
    stickyObserver = new ResizeObserver(measure);
    stickyObserver.observe(topbar);
    stickyObserver.observe(filters);
    measure();
  }
  const controller = createSelectionController({
    boxes: () => scope()?.querySelectorAll('input[name="student_ids"]') || [],
    changed: box => box.dispatchEvent(new Event('change', {bubbles: true})),
    render(state) {
      const page = scope();
      if (!page) return;
      page.dataset.bulkMode = String(state.active);
      const toggle = page.querySelector('[data-student-bulk-toggle]');
      if (toggle) {
        toggle.textContent = state.active ? '退出批量管理' : '批量管理';
        toggle.setAttribute('aria-pressed', String(state.active));
      }
      const all = page.querySelector('[data-student-select-all]');
      if (all) {
        all.checked = state.all;
        all.indeterminate = state.partial;
        all.disabled = state.total === 0;
      }
      const mobileAll = page.querySelector('[data-student-select-all-action]');
      if (mobileAll) {
        mobileAll.textContent = state.all ? '取消全选' : '全选当前列表';
        mobileAll.disabled = state.total === 0;
      }
      const count = page.querySelector('[data-student-selected-count]');
      if (count) count.textContent = `已选择 ${state.count} 名学生`;
      const submit = page.querySelector('[data-student-bulk-submit]');
      if (submit) submit.disabled = !state.active || state.count === 0;
      page.querySelectorAll('input[name="student_ids"]').forEach(box => {
        box.closest('tr')?.classList.toggle('student-row-selected', box.checked);
      });
    }
  });
  doc.addEventListener('click', event => {
    if (event.target.closest('[data-student-bulk-toggle]')) controller.toggle();
    if (event.target.closest('[data-student-select-all-action]')) {
      const boxes = Array.from(scope().querySelectorAll('input[name="student_ids"]')).filter(box => !box.disabled);
      controller.selectAll(!boxes.every(box => box.checked));
    }
    doc.querySelectorAll('[data-student-row-menu][open]').forEach(menu => {
      if (!menu.contains(event.target)) menu.open = false;
    });
  });
  doc.addEventListener('change', event => {
    if (!scope()?.contains(event.target)) return;
    if (event.target.matches('[data-student-select-all]')) controller.selectAll(event.target.checked);
    else if (event.target.matches('input[name="student_ids"]')) controller.sync();
  });
  doc.addEventListener('keydown', event => {
    if (event.key !== 'Escape') return;
    doc.querySelectorAll('[data-student-row-menu][open]').forEach(menu => {
      menu.open = false;
      menu.querySelector('summary')?.focus();
    });
  });
  doc.addEventListener('toggle', event => {
    const menu = event.target;
    if (!menu.matches?.('[data-student-row-menu]') || !menu.open) return;
    doc.querySelectorAll('[data-student-row-menu][open]').forEach(other => {
      if (other !== menu) other.open = false;
    });
  }, true);
  doc.addEventListener('aaie:business-fragments-ready', () => controller.sync());
  doc.addEventListener('aaie:business-fragment-rendered', () => {
    controller.sync();
    syncStickyOffsets();
  });
  root.addEventListener('pageshow', () => controller.sync());
  controller.sync();
  syncStickyOffsets();
})(typeof window === 'undefined' ? globalThis : window);
