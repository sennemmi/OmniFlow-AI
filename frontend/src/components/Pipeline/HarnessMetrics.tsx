import type { HarnessSummary, HarnessTrajectory } from '@types';

const number = (value: number) => value.toLocaleString();

export function HarnessMetrics({ summary, runs }: {
  summary: HarnessSummary;
  runs?: HarnessTrajectory[];
}) {
  const cacheRate = summary.input_tokens ? (summary.cached_tokens / summary.input_tokens * 100).toFixed(1) : null;
  const metrics = [
    ['运行次数', number(summary.runs)],
    ['工具调用', number(summary.tool_calls_count)],
    ['并发读取批次', number(summary.parallel_read_batches)],
    ['上下文折叠', number(summary.compaction_count)],
    ['诊断次数', number(summary.diagnostics_runs)],
    ['缓存 Token', cacheRate === null ? number(summary.cached_tokens) : number(summary.cached_tokens) + ' (' + cacheRate + '%)'],
    ['累计运行耗时', number(summary.wall_time_ms) + ' ms'],
    ['首次校验通过', summary.checked_runs ? summary.first_pass_successes + ' / ' + summary.checked_runs : '无校验记录'],
  ];
  return (
    <section className="rounded-xl border border-slate-200 bg-white p-4" aria-label="Harness 运行轨迹">
      <h3 className="text-sm font-semibold text-slate-900">Harness 运行轨迹</h3>
      <dl className="mt-3 grid grid-cols-2 gap-3 sm:grid-cols-4">
        {metrics.map(([label, value]) => (
          <div key={label}>
            <dt className="text-xs text-slate-500">{label}</dt>
            <dd className="text-sm font-semibold tabular-nums text-slate-900">{value}</dd>
          </div>
        ))}
      </dl>
      {!!runs?.length && (
        <details className="mt-3 text-xs text-slate-600">
          <summary className="cursor-pointer font-medium">每次运行</summary>
          <ol className="mt-2 list-decimal space-y-1 pl-5">
            {runs.map((run, index) => (
              <li key={index}>
                {number(run.tool_calls_count)} 次调用 · {number(run.parallel_read_batches)} 批并发
                {' · '}{number(run.compaction_count)} 次折叠 · {number(run.diagnostics_runs)} 次诊断
                {' · '}{number(run.cached_tokens)} 缓存 Token · {number(run.wall_time_ms)} ms
                {' · '}{run.first_pass_success === null ? '无校验记录' : run.first_pass_success ? '首次校验通过' : '首次校验失败'}
              </li>
            ))}
          </ol>
        </details>
      )}
    </section>
  );
}
