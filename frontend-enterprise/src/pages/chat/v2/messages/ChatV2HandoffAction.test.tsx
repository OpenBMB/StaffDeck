// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import type { UseChatSession } from '../../useChatSession';
import { ChatV2HandoffAction } from './ChatV2Blocks';

afterEach(cleanup);

describe('ChatV2HandoffAction', () => {
  it('explains what handoff does and sends the action text', () => {
    const sendQuickText = vi.fn();
    render(
      <ChatV2HandoffAction
        action={{ label: '转人工', text: '请转人工' }}
        chat={{ sendQuickText } as unknown as UseChatSession}
      />,
    );

    expect(screen.getByText('需要人工同事继续处理')).toBeTruthy();
    expect(screen.getByText('转接后员工会暂停，人工回复后自动继续')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /转人工/ }));
    expect(sendQuickText).toHaveBeenCalledWith('请转人工');
  });
});
