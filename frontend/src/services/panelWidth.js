// The map and graph panel beside the chat can be dragged wider or narrower; both sides keep enough room to use.
// Minimums are in design pixels; scale is the screen's size of one (the CSS --px), so they shrink with the layout.
export const MIN_CHAT_WIDTH = 380;
export const MIN_PANEL_WIDTH = 420;
export const KEYBOARD_STEP = 32;
const STORAGE_KEY = "foodsight.panelWidth";

// space: the width the chat and the panel share. Too narrow for both minimums, they split it evenly.
export function clampPanelWidth(width, space, scale = 1) {
  if (!(space > 0)) return width;
  const minChat = MIN_CHAT_WIDTH * scale;
  const minPanel = MIN_PANEL_WIDTH * scale;
  if (space < minChat + minPanel) return Math.round(space / 2);
  return Math.round(Math.min(Math.max(width, minPanel), space - minChat));
}

export function panelWidthFor(chosen, space, scale = 1) {
  return clampPanelWidth(Number.isFinite(chosen) ? chosen : space / 2, space, scale);
}

export function screenScale(root = globalThis.document?.documentElement) {
  const value = root ? parseFloat(getComputedStyle(root).getPropertyValue("--px")) : NaN;
  return value > 0 ? value : 1;
}

export function loadPanelWidth(storage = globalThis.localStorage) {
  try {
    const width = Number(storage?.getItem(STORAGE_KEY));
    return width > 0 ? width : null;
  } catch {
    return null;
  }
}

export function savePanelWidth(width, storage = globalThis.localStorage) {
  try {
    if (Number.isFinite(width)) storage?.setItem(STORAGE_KEY, String(Math.round(width)));
    else storage?.removeItem(STORAGE_KEY);
  } catch {
    // Storage unavailable (private mode): the width still applies for this session.
  }
}
