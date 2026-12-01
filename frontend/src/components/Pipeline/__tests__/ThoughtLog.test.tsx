import { act } from 'react';
import { cleanupViews, exactText, renderView } from '../../../test/render';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ThoughtLog } from '../ThoughtLog';

class TestEventSource extends EventTarget {
  static connections: TestEventSource[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((event: MessageEvent<string>) => void) | null = null;
  onerror: (() => void) | null = null;
  url: string;
  close = vi.fn();

  constructor(url: string) {
    super();
    this.url = url;
    TestEventSource.connections.push(this);
  }

  log(seq: number, msg: string, lastEventId = String(seq)) {
    this.onmessage?.(new MessageEvent('message', {
      data: JSON.stringify({ seq, level: 'info', msg, stage: 'CODING' }), lastEventId,
    }));
  }
}

describe('ThoughtLog', () => {
  beforeEach(() => {
    TestEventSource.connections = [];
    vi.useFakeTimers();
    vi.stubGlobal('EventSource', TestEventSource);
  });
  afterEach(() => {
    cleanupViews();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it('resumes automatic and manual reconnects, dedupes replay, and closes on done', () => {
    renderView(<ThoughtLog pipelineId="17" status="running" />);
    act(() => { vi.advanceTimersByTime(0); });
    const [initial] = TestEventSource.connections;
    expect(initial.url).toBe('/api/v1/pipeline/17/logs');

    act(() => {
      initial.onopen?.();
      initial.log(101, 'original message');
      initial.onerror?.();
    });
    expect(document.body).toHaveTextContent(/RECONNECTING 1/);
    expect(initial.close).toHaveBeenCalledOnce();

    act(() => { vi.advanceTimersByTime(1000); });
    const retry = TestEventSource.connections[1];
    expect(retry.url).toBe('/api/v1/pipeline/17/logs?last_event_id=101');
    act(() => {
      retry.onopen?.();
      retry.log(101, 'original message');
      retry.log(102, 'replayed message');
      retry.log(103, 'invalid frame', '104');
      retry.log(103, 'JSON sequence fallback', '');
      initial.log(500, 'stale connection');
      retry.onerror?.();
    });

    expect(exactText('original message')).toHaveLength(1);
    expect(exactText('replayed message')).toHaveLength(1);
    expect(exactText('JSON sequence fallback')).toHaveLength(1);
    expect(document.body).not.toHaveTextContent('stale connection');
    expect(document.body).not.toHaveTextContent('invalid frame');

    act(() => document.querySelector<HTMLButtonElement>('[title="Reconnect log stream"]')?.click());
    const manual = TestEventSource.connections[2];
    expect(manual.url).toBe('/api/v1/pipeline/17/logs?last_event_id=103');
    act(() => {
      manual.onopen?.();
      manual.dispatchEvent(new Event('replay-gap'));
      manual.dispatchEvent(new Event('done'));
      manual.onerror?.();
      vi.runOnlyPendingTimers();
    });
    expect(exactText('COMPLETE')).toHaveLength(1);
    expect(document.body).toHaveTextContent(/超出服务器的重放保留范围/);
    expect(TestEventSource.connections).toHaveLength(3);
    expect(manual.close).toHaveBeenCalledOnce();
  });

  it('cleans up a scheduled reconnect when the pipeline changes', () => {
    const { rerender, unmount } = renderView(<ThoughtLog pipelineId="17" status="running" />);
    act(() => { vi.advanceTimersByTime(0); });
    const [initial] = TestEventSource.connections;
    act(() => {
      initial.log(1, 'previous pipeline');
      initial.onerror?.();
    });

    rerender(<ThoughtLog pipelineId="18" status="success" />);
    act(() => { vi.advanceTimersByTime(1000); });
    expect(TestEventSource.connections.map(source => source.url)).toEqual([
      '/api/v1/pipeline/17/logs', '/api/v1/pipeline/18/logs',
    ]);
    expect(document.body).not.toHaveTextContent('previous pipeline');
    unmount();
    expect(TestEventSource.connections[1].close).toHaveBeenCalledOnce();
  });
});
