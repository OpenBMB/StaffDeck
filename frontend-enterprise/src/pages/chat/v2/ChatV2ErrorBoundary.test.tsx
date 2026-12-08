// @vitest-environment jsdom

import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import ChatV2ErrorBoundary from './ChatV2ErrorBoundary';

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function Bomb(): never {
  throw new Error('boom');
}

describe('ChatV2ErrorBoundary', () => {
  it('renders a recoverable fallback instead of a blank page', () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});

    render(
      <ChatV2ErrorBoundary mode="chat">
        <Bomb />
      </ChatV2ErrorBoundary>,
    );

    expect(screen.getByText('页面遇到问题')).toBeTruthy();
    expect(screen.getByRole('button', { name: '重新加载' })).toBeTruthy();
    expect(screen.getByRole('link', { name: '返回旧版' })).toBeTruthy();
    expect(screen.getByText('boom')).toBeTruthy();
  });
});
