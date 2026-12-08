import { useEffect } from 'react';
import { useSearchParams } from 'react-router-dom';

import ChatPageLegacy from './ChatPageLegacy';
import ChatPageV2 from './v2';

/**
 * 对话页入口：只负责选择要渲染的版本。
 *
 * - 默认（不带 `ui` 参数且本 tab 没有 v2 预览记录）：渲染 `ChatPageLegacy`，
 *   与 v2 改造前的行为完全一致。
 * - `?ui=v2`：渲染 v2，并把偏好记进 sessionStorage。`useChatSession` 在
 *   打开/新建会话时会 `navigate('/workspace/chat/{id}')` 并丢掉 query；
 *   路由改写后不再有 `ui` 参数，但本 tab 仍能凭记录继续停留在 v2。
 * - `?ui=legacy`：清除本 tab 的预览记录并回到旧版；之后不带参数默认仍是旧版。
 *
 * 用 sessionStorage 而不是 localStorage：预览偏好只应跟随当前标签页，
 * 其他标签页/其他用户路径仍保持旧版默认。
 */
const V2_PREVIEW_STORAGE_KEY = 'chat-ui-v2:preview-mode';

function readV2PreviewPreference(): boolean {
  if (typeof window === 'undefined') return false;
  try {
    return window.sessionStorage.getItem(V2_PREVIEW_STORAGE_KEY) === 'v2';
  } catch {
    // 隐私模式或存储被禁用时退回「只看当前 URL 参数」。
    return false;
  }
}

function writeV2PreviewPreference(enabled: boolean) {
  if (typeof window === 'undefined') return;
  try {
    if (enabled) window.sessionStorage.setItem(V2_PREVIEW_STORAGE_KEY, 'v2');
    else window.sessionStorage.removeItem(V2_PREVIEW_STORAGE_KEY);
  } catch {
    // 存储不可用时不影响本次渲染；v2 仍可由显式 `?ui=v2` 打开。
  }
}

export default function ChatPage() {
  const [searchParams] = useSearchParams();
  const explicitUi = searchParams.has('ui')
    ? (searchParams.get('ui') || '').trim().toLowerCase()
    : null;

  useEffect(() => {
    // 只有显式参数才改写偏好；路由改写导致的「无参数」必须保留已有 v2 记录。
    if (explicitUi !== null) writeV2PreviewPreference(explicitUi === 'v2');
  }, [explicitUi]);

  const useV2 = explicitUi === 'v2'
    || (explicitUi === null && readV2PreviewPreference());

  return useV2 ? <ChatPageV2 /> : <ChatPageLegacy />;
}