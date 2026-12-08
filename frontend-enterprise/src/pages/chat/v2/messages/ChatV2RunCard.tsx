import { useEffect, useState } from 'react';

import StaffdeckIcon from '@/components/StaffdeckIcon';
import { formatTraceDuration } from '../../chatHelpers';
import type { TraceLine } from '../../chatTypes';

/**
 * v2 执行过程卡（设计稿 `.run` / `.run-head` / `.steps` / `.step` / `.tool-line`）。
 *
 * ## 只负责「普通轨迹行」，复杂行整卡回退
 *
 * 轨迹行里有三类东西**不适合**在 v2 卡片里重新画：
 * - `line.mcpApp`：MCP App 是隔离视图（自带 iframe 生命周期与错误兜底），
 *   由现有 `MCPAppView` 负责；
 * - `line.code` / `line.output`：可折叠代码/输出块，现有 `ExecutionRecord`
 *   已经接好 `CodeBlock`（含语言高亮、超长截断）。
 *
 * 所以 `ChatV2MessageList` 在**同一轮任何一行**命中上面两种能力时，整轮执行记录
 * 交回 `ExecutionRecord`（见 `traceNeedsLegacyRecord()`）。本组件只处理
 * 纯文本 + 耗时 + 状态的标准轨迹，避免重写一套代码/输出渲染。
 *
 * 审批策略：执行过程是**只读**的。卡里没有「继续 / 暂停 / 确认」按钮 ——
 * 员工到需要继续的节点会自动继续，绝不向用户请求审批。
 */
export default function ChatV2RunCard({
  traceTurnId,
  summary,
  details,
  expanded,
  onToggle,
  active = false,
  startedAt,
  durationMs,
  completedAt,
}: {
  traceTurnId: string;
  summary: { text: string; state: TraceLine['state'] };
  details: TraceLine[];
  expanded: boolean;
  onToggle: (turnId: string, isExpanded: boolean) => void;
  /** 本轮是否仍在执行：只有 true 才实时跳表（定稿但缺终态的 trace 不假装在跑）。 */
  active?: boolean;
  /** 本轮开始时间（毫秒时间戳），未完成时用于实时跳动。 */
  startedAt?: number;
  durationMs?: number;
  completedAt?: number;
}) {
  const running = active && completedAt === undefined && durationMs === undefined;
  // 初值 0 表示「还没有读到当前时刻」；只有 running 的 effect 才写入 Date.now()，
  // 避免 completed/failed 行在渲染期读时钟。
  const [now, setNow] = useState(0);
  useEffect(() => {
    if (!running || startedAt === undefined) return undefined;
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), 500);
    return () => window.clearInterval(timer);
  }, [running, startedAt]);

  // 没有终态、也不再执行的 trace（刷新后投影还没回来）：不显示计时，
  // 等服务端把 completed_at / duration_ms 带回来再一次性显示权威值。
  const totalMs = durationMs
    ?? (completedAt !== undefined && startedAt !== undefined
      ? Math.max(0, completedAt - startedAt)
      : running && startedAt !== undefined && now > 0
        ? Math.max(0, now - startedAt)
        : undefined);
  const totalLabel = totalMs === undefined ? '' : formatTraceDuration(totalMs);
  const failed = summary.state === 'failed';

  return (
    <section
      className={`cv2-run${failed ? ' is-failed' : ''}${expanded ? ' is-open' : ''}`}
      aria-label="执行过程"
    >
      <button
        type="button"
        className="cv2-run__head"
        aria-expanded={expanded}
        onClick={() => onToggle(traceTurnId, expanded)}
      >
        <span className={`cv2-run__state${failed ? ' is-failed' : ''}`} aria-hidden="true">
          {failed
            ? <StaffdeckIcon name="warning" size={13} />
            : <StaffdeckIcon name="check" size={13} />}
        </span>
        <span className="cv2-run__title">{failed ? '执行遇到问题' : '执行过程'}</span>
        {summary.state === 'running' && (
          <span className="cv2-run__spinner" aria-hidden="true" />
        )}
        {totalLabel && <span className="cv2-run__right">{totalLabel}</span>}
        <StaffdeckIcon
          name="arrow"
          size={12}
          className={`cv2-run__chevron${expanded ? ' is-expanded' : ''}`}
        />
      </button>

      {expanded && details.length > 0 && (
        <div className="cv2-run__body">
          {details.map((line) => (
            <div
              className={`cv2-step is-${line.state}${line.kind === 'tool' ? ' is-tool' : ''}`}
              key={line.id}
              style={line.depth ? { marginLeft: `${Math.min(line.depth, 3) * 14}px` } : undefined}
            >
              <span className="cv2-step__node" aria-hidden="true">
                {line.state === 'completed'
                  ? <StaffdeckIcon name="check" size={9} />
                  : line.state === 'failed'
                    ? <StaffdeckIcon name="close" size={9} />
                    : <span className="cv2-step__dot" />}
              </span>
              <span className="cv2-step__content">
                <span className="cv2-step__text">
                  {line.kind === 'tool' ? (
                    <>
                      <span className="cv2-step__tool-label">调用工具</span>
                      <code className="cv2-step__tool" title={line.text}>{toolName(line)}</code>
                      <span className={`cv2-step__status is-${line.state}`}>
                        {toolStateLabel(line.state)}
                      </span>
                      {line.state === 'running' && <span className="cv2-step__flow" aria-hidden="true" />}
                    </>
                  ) : (
                    <>
                      {line.text}
                      {line.state === 'running' && <span className="cv2-step__flow" aria-hidden="true" />}
                    </>
                  )}
                </span>
                {traceDetail(line.detail) && (
                  <span className="cv2-step__detail">{traceDetail(line.detail)}</span>
                )}
                {line.code && (
                  <details className="cv2-step__output">
                    <summary>查看代码</summary>
                    <pre>{line.code}</pre>
                  </details>
                )}
                {line.output && (
                  <details className="cv2-step__output">
                    <summary>{line.kind === 'tool' ? '查看调用结果' : (line.outputTitle || '查看输出')}</summary>
                    <pre>{line.output}</pre>
                  </details>
                )}
              </span>
              <span className="cv2-step__dur">{lineDuration(line)}</span>
            </div>
          ))}
        </div>
      )}
    </section>
  );
}

/**
 * 单步耗时：优先服务端权威值。
 *
 * 只有 `running` 行允许用 `Date.now()` 做前端计时；completed/failed 行若既没有
 * `durationMs` 也没有 `completedAt`，说明历史投影没有带回终态时间，此时宁可不显示，
 * 也不要每次渲染都算出一个越来越大的假耗时（旧版 ExecutionRecord 同口径）。
 */
function lineDuration(line: TraceLine): string {
  if (typeof line.durationMs === 'number' && line.durationMs >= 0) {
    return formatTraceDuration(line.durationMs);
  }
  if (line.state !== 'running') {
    if (typeof line.completedAt === 'number' && typeof line.startedAt === 'number') {
      return formatTraceDuration(Math.max(0, line.completedAt - line.startedAt));
    }
    return '';
  }
  if (typeof line.startedAt === 'number') {
    return formatTraceDuration(Math.max(0, Date.now() - line.startedAt));
  }
  return '';
}

/**
 * 这一轮的轨迹是否需要交回 `ExecutionRecord`。
 *
 * 判据只有一条：**有没有本组件不负责的富内容**（目前只剩 MCP App 隔离视图；
 * 代码 / 输出已由本卡的 `cv2-step__output` 接管）。
 * 判在整轮上而不是单行上，是因为 `ExecutionRecord` 是「整卡」组件：
 * 混着渲染会出现「一半 v2 步骤、一半旧样式」的分裂视觉。
 */
export function traceNeedsLegacyRecord(lines: TraceLine[]): boolean {
  // code / output 现在由本卡自己的 details 渲染（见下方 cv2-step__output）；
  // 只有 MCP App 是隔离视图，必须整轮回退旧 ExecutionRecord。
  return lines.some((line) => Boolean(line.mcpApp));
}

/** 工具事件文案 → 纯工具名。后端事件是「调用能力 xxx」，v2 不展示这个前缀。 */
function toolName(line: TraceLine): string {
  return line.text.replace(/^(?:调用能力|能力调用完成|调用工具)\s*/, '').trim() || line.text;
}

/** 「第 N 个动作」是执行序号，不是描述；v2 统一改成「步骤 N」。 */
function traceDetail(detail?: string): string | undefined {
  if (!detail) return undefined;
  const step = detail.match(/^第\s*(\d+)\s*个动作$/);
  return step ? `步骤 ${step[1]}` : detail;
}

function toolStateLabel(state: TraceLine['state']): string {
  if (state === 'running') return '调用中';
  if (state === 'failed') return '失败';
  return '已完成';
}