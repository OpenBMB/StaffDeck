import type { ChatAttachmentRead, ChatMessage } from '@/types';

export type SessionSlot = {
  serverMessages: ChatMessage[];
  realtimeMessages: ChatMessage[];
};

export type StreamSlot = {
  loading: boolean;
  phase: string;
  timer: number | null;
  accumulated: string;
  turnId: string | null;
  cancelledTurnId: string | null;
  abortController: AbortController | null;
  relayRecoveryStartedAt: number | null;
  relayRecoveryTurnId: string | null;
  computerApproval: { turnId: string; id: string; message: string } | null;
};

export type TraceSkill = {
  skillId: string;
  name?: string;
  stepId?: string;
  state?: string;
};

export type TraceTool = {
  toolId: string;
  toolCallId?: string;
  toolName: string;
  rawToolName?: string;
  success?: boolean;
  isError?: boolean;
  content?: unknown;
};

export type CotTraceIconName = 'advance' | 'execute' | 'generated' | 'judge' | 'loading' | 'select' | 'tool';

export type MCPAppViewDescriptor = {
  server_id: string;
  resource_uri: string;
  tool_name: string;
  visibility: string[];
  mime_type: string;
  tenant_id?: string | null;
  agent_id?: string | null;
  session_id?: string | null;
  active_skill_id?: string | null;
  initial_result?: unknown;
  initial_meta?: Record<string, unknown>;
};

export type TraceLine = {
  id: string;
  kind: 'thinking' | 'decision' | 'skill' | 'tool' | 'code' | 'knowledge';
  text: string;
  detail?: string;
  code?: string;
  language?: string;
  output?: string;
  outputLanguage?: string;
  outputTitle?: string;
  state: 'running' | 'completed' | 'failed';
  collapsible?: boolean;
  icon?: CotTraceIconName;
  placeholder?: boolean;
  provisional?: boolean;
  depth?: number;
  mcpApp?: MCPAppViewDescriptor;
};

export type TurnTrace = {
  lines: TraceLine[];
  startedAt: number;
  completedAt?: number;
};

export type ComposerAttachment = ChatAttachmentRead & {
  uploadStatus: 'uploading' | 'ready' | 'error';
  uploadKey: string;
};

export type ComposerInteractionMode = 'normal' | 'scheduled_task';
export type DraftScheduleType = 'once' | 'daily' | 'weekly' | 'monthly';

export function createEmptySlot(): SessionSlot {
  return { serverMessages: [], realtimeMessages: [] };
}

export function createStreamSlot(): StreamSlot {
  return {
    loading: false,
    phase: '',
    timer: null,
    accumulated: '',
    turnId: null,
    cancelledTurnId: null,
    abortController: null,
    relayRecoveryStartedAt: null,
    relayRecoveryTurnId: null,
    computerApproval: null,
  };
}

export function createTurnTrace(): TurnTrace {
  return { lines: [], startedAt: Date.now() };
}
