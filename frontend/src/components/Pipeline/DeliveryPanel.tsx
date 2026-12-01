import { GitBranch, GitCommit, ExternalLink, CheckCircle2, FileEdit, AlertTriangle } from 'lucide-react';

// ============================================
// 交付阶段面板 - 展示 Delivery 输出
// 【修复】增加空值保护，防止字段缺失导致白屏
// ============================================

import type { DeliveryOutput } from '@types';

interface DeliveryPanelProps {
  outputData?: DeliveryOutput | null;
  onRetry?: () => void;
  isRetrying?: boolean;
}

export function DeliveryPanel({ outputData, onRetry, isRetrying = false }: DeliveryPanelProps) {
  if (!outputData) {
    return (
      <div className="p-4 bg-bg-secondary rounded-xl text-text-tertiary text-sm">
        暂无交付数据
      </div>
    );
  }

  const { git_branch: gitBranch, commit_hash: commitHash, pr_url: prUrl,
    pr_created: prCreated, execution_summary: executionSummary, retryable } = outputData;
  const error = outputData.error_message ?? outputData.error;
  const heading = prCreated ? 'PR 创建成功' : retryable ? 'PR 创建失败，等待重试' : 'PR 尚未创建';

  return (
    <div className="space-y-6">
      <div role={retryable && !prCreated ? 'alert' : undefined}
        className={'p-4 rounded-xl border ' + (prCreated ? 'border-status-success/30 bg-status-success/10' : 'border-status-warning/30 bg-status-warning/10')}>
        <div className="flex items-start gap-3">
          {prCreated ? <CheckCircle2 className="w-5 h-5 text-status-success" /> : <AlertTriangle className="w-5 h-5 text-status-warning" />}
          <div>
            <h4 className="text-sm font-medium">{heading}</h4>
            {error && !prCreated && <p className="text-xs text-text-secondary mt-1">{error}</p>}
            {retryable && !prCreated && gitBranch && commitHash && <p className="text-xs mt-1">已保留分支和提交，重试将复用已验证的提交。</p>}
            {retryable && !prCreated && onRetry && (
              <button type="button" className="btn-primary mt-3" disabled={isRetrying} onClick={onRetry}>
                {isRetrying ? '正在重试…' : '重试创建 PR'}
              </button>
            )}
          </div>
        </div>
      </div>

      {/* 交付物信息 */}
      <div className="space-y-4">
        <h4 className="text-sm font-medium text-text-primary flex items-center gap-2">
          <GitBranch className="w-4 h-4 text-brand-primary" />
          交付物信息
        </h4>

        {/* Git 分支 */}
        {gitBranch ? (
          <div className="p-3 bg-bg-secondary rounded-lg border border-border-default">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2">
                <GitBranch className="w-4 h-4 text-text-tertiary" />
                <span className="text-xs text-text-tertiary">Git 分支</span>
              </div>
              <code className="text-sm font-mono text-brand-primary">{gitBranch}</code>
            </div>
          </div>
        ) : (
          <div className="p-3 bg-bg-secondary rounded-lg border border-border-default">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2">
                <GitBranch className="w-4 h-4 text-text-tertiary" />
                <span className="text-xs text-text-tertiary">Git 分支</span>
              </div>
              <span className="text-sm text-text-tertiary">未创建</span>
            </div>
          </div>
        )}

        {/* Commit Hash */}
        {commitHash ? (
          <div className="p-3 bg-bg-secondary rounded-lg border border-border-default">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2">
                <GitCommit className="w-4 h-4 text-text-tertiary" />
                <span className="text-xs text-text-tertiary">Commit Hash</span>
              </div>
              <code className="text-sm font-mono text-text-secondary break-all">
                {commitHash}
              </code>
            </div>
          </div>
        ) : (
          <div className="p-3 bg-bg-secondary rounded-lg border border-border-default">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2">
                <GitCommit className="w-4 h-4 text-text-tertiary" />
                <span className="text-xs text-text-tertiary">Commit Hash</span>
              </div>
              <span className="text-sm text-text-tertiary">未知</span>
            </div>
          </div>
        )}

        {/* PR 链接 */}
        {prCreated && prUrl ? (
          <div className="p-3 bg-bg-secondary rounded-lg border border-border-default">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2">
                <ExternalLink className="w-4 h-4 text-text-tertiary" />
                <span className="text-xs text-text-tertiary">Pull Request</span>
              </div>
              <a
                href={prUrl}
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex items-center gap-1 text-sm text-brand-primary hover:underline"
              >
                查看 PR
                <ExternalLink className="w-3 h-3" />
              </a>
            </div>
          </div>
        ) : (
          <div className="p-3 bg-bg-secondary rounded-lg border border-border-default">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2">
                <ExternalLink className="w-4 h-4 text-text-tertiary" />
                <span className="text-xs text-text-tertiary">Pull Request</span>
              </div>
              <span className="text-sm text-text-tertiary">未创建</span>
            </div>
          </div>
        )}

      </div>

      {/* 变更统计 */}
      {executionSummary && (
        <div className="space-y-2">
          <h4 className="text-sm font-medium text-text-primary flex items-center gap-2">
            <FileEdit className="w-4 h-4 text-brand-primary" />
            变更统计
          </h4>
          <div className="grid grid-cols-2 gap-3">
            <div className="p-3 bg-bg-secondary rounded-lg border border-border-default text-center">
              <div className="text-2xl font-semibold text-status-success">
                {executionSummary.success}
              </div>
              <div className="text-xs text-text-tertiary mt-1">成功处理文件</div>
            </div>
            <div className="p-3 bg-bg-secondary rounded-lg border border-border-default text-center">
              <div className="text-2xl font-semibold text-text-primary">
                {executionSummary.total}
              </div>
              <div className="text-xs text-text-tertiary mt-1">总文件数</div>
            </div>
          </div>
          {executionSummary.total > 0 && (
            <div className="p-3 bg-bg-secondary rounded-lg">
              <div className="flex items-center justify-between text-sm">
                <span className="text-text-secondary">成功率</span>
                <span className="font-medium text-text-primary">
                  {Math.round((executionSummary.success / executionSummary.total) * 100)}%
                </span>
              </div>
              <div className="mt-2 h-2 bg-bg-tertiary rounded-full overflow-hidden">
                <div
                  className="h-full bg-status-success rounded-full transition-all"
                  style={{
                    width: `${(executionSummary.success / executionSummary.total) * 100}%`
                  }}
                />
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
