declare global {
  interface Window {
    checkLayout: () => string[];
  }
}

// Playwright serializes this function into each document, including portal content.
export function installLayoutCheck() {
  function visible(el: HTMLElement) {
    return el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })
      && !el.closest('[aria-hidden="true"]') && el.getClientRects().length > 0;
  }

  function name(el: Element) {
    return el.getAttribute("data-e2e") || el.classList[0] || el.tagName;
  }

  // A label outside a scrollable form or table can be scrolled into view.
  function outsideScroller(el: HTMLElement, x: number, y: number) {
    for (let p = el.parentElement; p; p = p.parentElement) {
      const rect = p.getBoundingClientRect();
      if ((x < rect.left || x >= rect.right) && /auto|scroll/.test(getComputedStyle(p).overflowX)) return true;
      if ((y < rect.top || y >= rect.bottom) && /auto|scroll/.test(getComputedStyle(p).overflowY)) return true;
    }
    return false;
  }

  window.checkLayout = () => {
    const issues = new Set<string>();
    const viewport = document.documentElement;
    const width = viewport.clientWidth;
    const height = viewport.clientHeight;
    // Drawer transforms temporarily enlarge the document during entry and exit.
    const panels = document.querySelectorAll(".ant-drawer-content-wrapper, .ant-modal, .ant-modal-wrap, .ant-popover");
    if ([...panels].some(panel => panel.getAnimations().length)) return [];

    const extra = viewport.scrollWidth - width;
    if (extra > 2) issues.add(`页面横向溢出 ${extra}px`);

    const dialogs = document.querySelectorAll<HTMLElement>('[role="dialog"], [role="alertdialog"], .ant-popover');
    const dialog = [...dialogs].filter(visible).at(-1);
    if (dialog) {
      const rect = dialog.getBoundingClientRect();
      if (rect.left < -2 || rect.right > width + 2 || rect.top < -2 || rect.bottom > height + 2
          || dialog.scrollWidth > dialog.clientWidth + 2) {
        issues.add(`${name(dialog)} 弹窗越界 ${Math.round(rect.width)}×${Math.round(rect.height)} @ ${Math.round(rect.left)},${Math.round(rect.top)}`);
      }
    }

    const scope = dialog ?? document.body;
    const controls = scope.querySelectorAll<HTMLElement>(
      "button, label, h1, h2, h3, h4, .ant-modal-title, .ant-drawer-title, .ant-btn, .ant-tag",
    );
    for (const el of controls) {
      if (!el.textContent?.trim() || !visible(el) || el.closest(".ant-switch, .ant-table-measure-row")) continue;
      const rect = el.getBoundingClientRect();
      const x = rect.left + rect.width / 2;
      const y = rect.top + rect.height / 2;
      if (x < 0 || x >= width || y < 0 || y >= height) continue;
      const style = getComputedStyle(el);
      if (el.clientWidth && style.textOverflow !== "ellipsis"
          && (el.scrollWidth > el.clientWidth + 3 || el.scrollHeight > el.clientHeight + 3)) {
        issues.add(`${name(el)} 文字溢出 ${el.scrollWidth}×${el.scrollHeight} / ${el.clientWidth}×${el.clientHeight}`);
      }
      if (el.matches(":disabled, [aria-disabled=true]") || style.pointerEvents === "none") continue;
      const hit = document.elementFromPoint(x, y);
      if (!hit || el.contains(hit) || hit.contains(el) || outsideScroller(el, x, y)) continue;
      // Menus, transient messages and sticky headers intentionally cover the layer below.
      if (!dialog && hit.closest(".ant-modal-wrap, .ant-drawer")) continue;
      if (hit.closest([
        ".ant-dropdown", ".ant-select-dropdown", ".ant-picker-dropdown", ".ant-tooltip", ".ant-message",
        ".ant-notification", ".ant-layout-header", ".ant-table-sticky-holder", ".ant-table-cell-fix-left",
        ".ant-table-cell-fix-right", ".ant-spin-spinning",
      ].join(","))) continue;
      issues.add(`${name(el)} 被 ${name(hit)} 遮挡 @ ${Math.round(x)},${Math.round(y)}`);
    }
    return [...issues];
  };
}
