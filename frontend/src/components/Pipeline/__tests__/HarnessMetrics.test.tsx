import { cleanupViews, renderView } from '../../../test/render';
import { afterEach, describe, expect, it } from 'vitest';
import { HarnessMetrics } from '../HarnessMetrics';

describe('Harness metrics', () => {
  afterEach(cleanupViews);

  it('shows cache utilization, first-check outcome and the per-run trajectory', () => {
    const run = {
      tool_calls_count: 18, parallel_read_batches: 5, compaction_count: 2,
      diagnostics_runs: 3, cached_tokens: 500, input_tokens: 1000, wall_time_ms: 72,
      first_pass_success: false,
    };
    renderView(<HarnessMetrics summary={{ ...run, runs: 1, checked_runs: 1, first_pass_successes: 0 }} runs={[run]} />);
    const panel = document.querySelector('section[aria-label="Harness 运行轨迹"]');
    expect(panel).toHaveTextContent('500 (50.0%)');
    expect(panel).toHaveTextContent('0 / 1');
    expect(panel?.querySelector('li')).toHaveTextContent(/18 次调用.*5 批并发.*首次校验失败/);
  });
});
