import ChatDialogs from '../components/ChatDialogs';
import ChatV2ConnectionBanner from './ChatV2ConnectionBanner';
import ChatV2ErrorBoundary from './ChatV2ErrorBoundary';
import { useChatSession } from '../useChatSession';
import ChatV2ContextRail from './context/ChatV2ContextRail';
import ChatV2MessageList from './messages/ChatV2MessageList';
import { ChatV2Layout } from './shell';
import './chatV2.css';

/**
 * 对话端 v2 正式组合页（默认入口；`?ui=legacy` 回退旧版）。
 *
 * 这里只做「接线」：调用一次 `useChatSession`，把同一个 chat 实例交给
 * v2 外壳（对话栏 / 顶栏 / 三栏布局 / 输入区）、消息区、上下文右栏和既有对话框。
 * 消息发送、附件、模型选择、重命名、待回答等行为全部复用 hook 与旧版组件，
 * 本页不新增任何接口请求。
 *
 * 审批策略：**绝不向用户请求审批**。员工执行到需要继续的节点会自动继续；
 * v2 没有审批卡、审批按钮或等待确认的阻塞态。
 */
export default function ChatPageV2() {
  return (
    <ChatV2ErrorBoundary mode="chat">
      <ChatPageV2Inner />
    </ChatV2ErrorBoundary>
  );
}

function ChatPageV2Inner() {
  const chat = useChatSession();

  return (
    <>
      <ChatV2Layout
        chat={chat}
        banner={<ChatV2ConnectionBanner />}
        context={(
          <ChatV2ContextRail
            chat={chat}
            onCitationClick={chat.setActiveCitation}
          />
        )}
      >
        {/* 槽位只负责撑满中间列；滚动、日期分组与消息渲染都在消息区内部。 */}
        <div className="chat-v2__message-slot" data-testid="chat-v2-messages">
          <ChatV2MessageList chat={chat} />
        </div>
      </ChatV2Layout>

      {/* 重命名、删除、待回答、引用详情、模型配置：沿用旧版对话框。 */}
      <ChatDialogs chat={chat} />
    </>
  );
}