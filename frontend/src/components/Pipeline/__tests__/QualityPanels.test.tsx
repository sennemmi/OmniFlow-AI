import { act } from 'react';
import { cleanupViews, exactText, renderView } from '../../../test/render';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { DeliveryPanel } from '../DeliveryPanel';
import { TestingPanel } from '../TestingPanel';
import { createPipelineHandlers, failedDelivery, passingTests, protectedFailure } from '../../../mocks/handlers';
import { server } from '../../../mocks/server';
import { buildFlowElements } from '../../../hooks/usePipelineFlow';
import { buildMarkdownFromPipeline } from '../../../utils/pipelineReport';
import { getRetryableDelivery } from '../../../utils/pipelineQuality';
import type { ApiResponse, CodeReviewResponse, Pipeline } from '@types';

afterEach(cleanupViews);

describe('quality and delivery contract', () => {
  it('renders all layers, failed test IDs, contract diagnostics and protected-baseline notice', () => {
    renderView(<TestingPanel outputData={{ testing_result: {
      ...protectedFailure,
      contract_check: { success: false, violations: ['Missing symbol: run'], warnings: ['Deprecated field'] },
    } }} />);
    for (const label of ['防御测试', '回归测试', '新增测试', '未运行', 'Missing symbol: run', 'Deprecated field']) {
      expect(exactText(label)).toHaveLength(1);
    }
    expect(document.body).toHaveTextContent(/test_baseline/);
    expect(document.querySelector('[role="alert"]')).toHaveTextContent('系统未自动修改受保护测试');
    expect(exactText('继续进入代码审查')).toHaveLength(0);
  });

  it('shows a retained commit and retries only when the PR is missing', () => {
    const retry = vi.fn();
    const { rerender } = renderView(<DeliveryPanel outputData={failedDelivery} onRetry={retry} />);
    expect(document.querySelector('[role="alert"]')).toHaveTextContent('Git provider is unavailable');
    expect(exactText(failedDelivery.git_branch!)).toHaveLength(1);
    expect(exactText(failedDelivery.commit_hash!)).toHaveLength(1);
    expect(exactText('PR 创建成功')).toHaveLength(0);
    act(() => (exactText('重试创建 PR')[0] as HTMLButtonElement).click());
    expect(retry).toHaveBeenCalledOnce();

    rerender(<DeliveryPanel outputData={{ ...failedDelivery, retryable: false, pr_created: true, pr_url: 'https://example.com/pull/2' }} onRetry={retry} />);
    expect(exactText('PR 创建成功')).toHaveLength(1);
    expect(document.querySelector('a')).toHaveAttribute('href', 'https://example.com/pull/2');
    expect(exactText('重试创建 PR')).toHaveLength(0);
  });

  it('uses nested receipts and the manifest for a successful gate', () => {
    renderView(<TestingPanel outputData={{ testing_result: passingTests }} />);
    expect(exactText('契约检查通过')).toHaveLength(1);
    expect(document.body).toHaveTextContent(/已验证变更清单/);
    expect(document.querySelector('[role="alert"]')).toBeNull();
  });

  it('keeps both retry_both branches running independently and completes a resumed delivery through MSW', async () => {
    server.use(...createPipelineHandlers());
    const base = 'http://localhost/api/v1/pipeline/';
    const approve = async (id: number, accept: boolean) => {
      const response = await fetch(base + id + '/approve-code-review', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ approve_coding: accept, approve_testing: accept, feedback: 'Review feedback' }),
      });
      return await response.json() as ApiResponse<CodeReviewResponse>;
    };
    const get = async (id: number) => {
      const response = await fetch(base + id + '/status');
      return (await response.json() as ApiResponse<Pipeline>).data;
    };
    const protectedReport = buildMarkdownFromPipeline(await get(1));
    expect(protectedReport).toContain('受保护基线需人工裁决');
    expect(protectedReport).toContain('Interface has a deprecated field');
    expect((await approve(1, true)).success).toBe(false);
    expect((await approve(1, false)).data.action).toBe('retry_both');
    const running = await get(1);
    const { nodes } = buildFlowElements(running.stages, running.current_stage, running.status, 'normal');
    expect(nodes.filter(node => ['CODER', 'TESTER'].includes(node.id)).map(node => node.data.status)).toEqual(['running', 'running']);
    expect(getRetryableDelivery(await get(2))?.commit_hash).toBe(failedDelivery.commit_hash);
    expect((await approve(2, true)).data.pr_created).toBe(true);
    expect(getRetryableDelivery(await get(2))).toBeUndefined();
  });
});
