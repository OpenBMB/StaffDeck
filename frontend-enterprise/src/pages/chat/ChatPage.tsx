import { useEffect } from 'react';
import { useSearchParams } from 'react-router-dom';

import ChatPageLegacy from './ChatPageLegacy';
import ChatPageV2 from './v2';

/**
 * 对话页入口：默认 v2，旧版仅保留为显式回退。
 *
 * - 默认（不带 `ui` 参数且本 tab 没有 legacy 偏好）：渲染 `ChatPageV2`。
 * - `?ui=legacy`：渲染 `ChatPageLegacy`，并把偏好记进 sessionStorage；
 *   之后路由改写、刷新仍停留在旧版（本 tab）。
 * - `?ui=v2`：显式回到 v2，并清除 legacy 偏好。
 *
 * 用 sessionStorage 而不是 localStorage：回退偏好只跟随当前标签页，
 * 不影响其他标签页/其他用户。
 */
const UI_STORAGE_KEY = 'chat-ui-v2:preview-mode';

type UiPreference = 'v2' | 'legacy' | null;

function readPreference(): UiPreference {
  if (typeof window === 'undefined') return null;
  try {
    const value = window.sessionStorage.getItem(UI_STORAGE_KEY);
    return value === 'legacy' ? 'legacy' : value === 'v2' ? 'v2' : null;
  } catch {
    return null;
  }
}

function writePreference(value: 'v2' | 'legacy') {
  if (typeof window === 'undefined') return;
  try {
    window.sessionStorage.setItem(UI_STORAGE_KEY, value);
  } catch {
    // 存储不可用时不影响本次渲染；显式参数仍然生效。
  }
}

export default function ChatPage() {
  const [searchParams] = useSearchParams();
  const explicitUi = searchParams.has('ui')
    ? (searchParams.get('ui') || '').trim().toLowerCase()
    : null;

  useEffect(() => {
    // 只处理两个合法值；路由改写导致的「无参数」必须保留已有偏好。
    if (explicitUi === 'legacy') writePreference('legacy');
    else if (explicitUi === 'v2') writePreference('v2');
  }, [explicitUi]);

  const useLegacy = explicitUi === 'legacy'
    || (explicitUi === null && readPreference() === 'legacy');

  return useLegacy ? <ChatPageLegacy /> : <ChatPageV2 />;
}
