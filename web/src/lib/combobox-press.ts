import type { PointerEvent } from "react";

/**
 * (fork) 下拉选项: 按下鼠标后输入框被别的东西弄失焦, 仍选上按住的那一项.
 *
 * Mantine 的下拉在输入框失焦时立刻关闭. 正常点击不会失焦 (选项拦了 `mousedown` 的默认行为); 但浏览器扩展等
 * 可能恰在按下时移走焦点, 下拉先关, 点击落空, 怎么点都选不上. 只处理「按下到松开之间失焦」这一种, 平时不起作用.
 * 触屏不处理: 手指按下多半是在滑动列表.
 */
export function submitOptionOnPressBlur(event: PointerEvent<HTMLElement>) {
  if (event.pointerType !== "mouse" || event.button !== 0) return;
  const option = event.currentTarget;
  let submitted = false;
  // 捕获阶段在 React 处理失焦 (关下拉) 之前, 这时选项还在, 点击能走到它的 onClick.
  const onBlur = () => {
    if (submitted) return;
    // 先置真再点: 自己发的这一下也走下面的 onClick.
    submitted = true;
    option.click();
  };
  // 松开时若选项还没卸载, 浏览器会再给一次真的点击: 已经选过, 不能再切换回去.
  // 先到的是点击时也记为已选: onChange 里移走焦点不能再点一次.
  const onClick = (click: MouseEvent) => {
    if (!option.contains(click.target as Node)) return;
    if (submitted && click.isTrusted) click.stopPropagation();
    submitted = true;
  };
  const stop = () => {
    window.removeEventListener("blur", onBlur, true);
    window.removeEventListener("pointerup", onRelease, true);
    window.removeEventListener("pointercancel", onRelease, true);
    window.removeEventListener("click", onClick, true);
  };
  // 点击在 pointerup 之后同一轮派发, 等它过去再拆.
  const onRelease = () => {
    setTimeout(stop, 0);
  };
  window.addEventListener("blur", onBlur, true);
  window.addEventListener("pointerup", onRelease, true);
  window.addEventListener("pointercancel", onRelease, true);
  window.addEventListener("click", onClick, true);
}
