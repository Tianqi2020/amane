import { useState, type Dispatch, type SetStateAction } from "react";

/**
 * Local state that re-initializes when `resetKey` changes.
 * Adjustment happens during render (React-allowed), not in an effect.
 */
export function useResettingState<T>(
  factory: () => T,
  resetKey: unknown,
): [T, Dispatch<SetStateAction<T>>] {
  const [state, setState] = useState(factory);
  const [prevKey, setPrevKey] = useState(resetKey);
  // (fork) 按 Object.is 比较: 键为 NaN (如网址里的编号不是数字) 时 !== 恒为真, 每次渲染都重设直至报错.
  if (!Object.is(prevKey, resetKey)) {
    setPrevKey(resetKey);
    setState(factory());
  }
  return [state, setState];
}
