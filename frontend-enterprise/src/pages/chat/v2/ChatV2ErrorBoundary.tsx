import { Component, type ErrorInfo, type ReactNode } from 'react';

type ChatV2ErrorBoundaryProps = {
  children: ReactNode;
  /** 分享页和外站场景没有「返回旧版」入口。 */
  mode?: 'chat' | 'share';
};

type ChatV2ErrorBoundaryState = {
  error: Error | null;
};

/**
 * v2 对话 / 分享页的兜底边界。
 *
 * React 只能兜住渲染期错误；发送、SSE、下载等异步错误仍由消息错误卡 / toast
 * 处理。这里的职责是避免「某一条消息渲染抛错 -> 整页白屏」，并给用户两个
 * 明确动作：重新加载、或回退旧版（仅站内对话）。
 */
export default class ChatV2ErrorBoundary extends Component<
  ChatV2ErrorBoundaryProps,
  ChatV2ErrorBoundaryState
> {
  state: ChatV2ErrorBoundaryState = { error: null };

  static getDerivedStateFromError(error: Error): ChatV2ErrorBoundaryState {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    const detail = {
      message: error.message,
      stack: error.stack,
      componentStack: info.componentStack,
    };
    console.error('[chat-v2] render error', detail);
  }

  render() {
    const { error } = this.state;
    if (!error) return this.props.children;

    return (
      <div className="chat-v2 cv2-crash" role="alert">
        <div className="cv2-crash__card">
          <span className="cv2-crash__icon" aria-hidden="true">!</span>
          <h1 className="cv2-crash__title">页面遇到问题</h1>
          <p className="cv2-crash__text">
            对话界面在渲染这一屏时出错了。可以先重新加载；如果仍然失败，回退旧版继续使用。
          </p>
          <div className="cv2-crash__actions">
            <button
              type="button"
              className="cv2-crash__primary"
              onClick={() => window.location.reload()}
            >
              重新加载
            </button>
            {this.props.mode === 'chat' && (
              <a className="cv2-crash__secondary" href="/workspace/chat?ui=legacy">
                返回旧版
              </a>
            )}
          </div>
          <details className="cv2-crash__detail">
            <summary>错误详情</summary>
            <pre>{error.message}</pre>
          </details>
        </div>
      </div>
    );
  }
}