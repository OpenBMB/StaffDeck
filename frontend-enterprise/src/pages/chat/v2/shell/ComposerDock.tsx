import { cn } from '@/lib/utils';
import { useI18n } from '@/i18n';

import Composer from '../../components/Composer';
import './chatV2-composer.css';
import type { UseChatSession } from '../../useChatSession';

/**
 * v2 输入区外框。
 *
 * 行为完全由既有 `Composer` 提供：发送/停止、附件上传与拖拽、斜杠指令、
 * 模型选择、互联网检索、定时任务意图、快捷提问都与旧版一致 —— 这里**只**
 * 负责 v2 的外框视觉（dock 背景、执行中提示条、可选的底部提示文案），
 * 不复制、不改写任何发送逻辑，也没有新增接口调用。
 *
 * 审批策略：执行中的提示明确写「会自动继续」，不出现任何「确认/批准」入口。
 */

export type ComposerDockProps = {
  chat: UseChatSession;
  /** 底部提示文案（可选）。不传时只有执行中才会有提示条。 */
  hint?: string;
  className?: string;
  /** 分享访客场景：模型在创建分享时已锁定，隐藏选择器。 */
  hideModelSelector?: boolean;
  /** 分享访客场景：不允许通过分享链接创建定时任务。 */
  hideScheduledTask?: boolean;
};

export default function ComposerDock({
  chat,
  hint,
  className,
  hideModelSelector = false,
  hideScheduledTask = false,
}: ComposerDockProps) {
  const { t } = useI18n();
  const running = Boolean(chat.currentSessionRunning);

  return (
    <div className={cn('cv2-dock', className)} data-testid="chat-v2-composer-dock">
      {running && (
        <div className="cv2-dock__status" role="status">
          <span className="cv2-dock__status-dot" aria-hidden="true" />
          <span>
            {t('{1} 正在执行：新消息会排入队列，到需要继续的节点会自动继续。', {
              1: chat.displayedAgent?.name || t('员工'),
            })}
          </span>
        </div>
      )}

      {/* Composer 自带白卡与工具行（+ / 联网 / 模型 / 发送），这里只提供 dock 容器。 */}
      <div className="cv2-dock__surface">
        <Composer
          variant="v2"
          chat={chat}
          modelLabelOverride="自动"
          hideModelSelector={hideModelSelector}
          hideScheduledTask={hideScheduledTask}
        />
      </div>

      {hint && <p className="cv2-dock__hint">{hint}</p>}
    </div>
  );
}