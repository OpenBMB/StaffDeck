import { useEffect, useState } from 'react';

/**
 * 网络断开时保留一个常驻提示，恢复后自动消失。
 *
 * 不在 offline 时禁用发送：部分离线场景仍可排队/重试，禁用会让用户以为
 * 输入区坏了；发送失败由消息错误卡 / toast 给出具体动作。
 */
export function useOnlineStatus(): boolean {
  const [online, setOnline] = useState(() => (
    typeof navigator === 'undefined' ? true : navigator.onLine
  ));

  useEffect(() => {
    const update = () => setOnline(navigator.onLine);
    window.addEventListener('online', update);
    window.addEventListener('offline', update);
    return () => {
      window.removeEventListener('online', update);
      window.removeEventListener('offline', update);
    };
  }, []);

  return online;
}

export default function ChatV2ConnectionBanner() {
  const online = useOnlineStatus();
  if (online) return null;

  return (
    <div className="cv2-offline" role="status" aria-live="polite">
      <span className="cv2-offline__dot" aria-hidden="true" />
      <span>网络已断开。恢复连接后可以继续发送；已经发出的内容不会丢。</span>
    </div>
  );
}