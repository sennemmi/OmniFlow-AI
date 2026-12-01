import type { TestingResult } from '@types';
import { getLayerResults, getProtectedLayer } from '@utils/pipelineQuality';

export function QualityGateDetails({ result }: { result?: TestingResult }) {
  if (!result) return null;
  const check = result.contract_check;
  const paths = [...new Set([...(result.blocked_writes ?? []), ...(result.defense_violations ?? [])])];
  const hasDiagnostics = Boolean(check || result.test_run_layers || result.layers || result.test_details || result.failure_cause);
  return (
    <div className="space-y-3 text-sm">
      {check && (
        <section className="p-3 rounded-lg border border-border-default">
          <h4 className="font-medium">{(check.success ?? check.passed) ? '契约检查通过' : '契约检查失败'}</h4>
          {check.type && <p className="text-xs text-text-secondary">{check.type}</p>}
          <ul className="text-xs text-status-error mt-1">
            {[...(check.violations ?? []), ...(check.missing_symbols ?? [])].map((issue, index) => <li key={index}>{issue}</li>)}
          </ul>
          <ul className="text-xs text-status-warning mt-1">
            {check.warnings?.map((warning, index) => <li key={index}>{warning}</li>)}
          </ul>
        </section>
      )}
      {hasDiagnostics && (
        <section className="p-3 rounded-lg border border-border-default">
          <h4 className="font-medium mb-2">分层测试结果</h4>
          <ul className="space-y-2">
            {getLayerResults(result).map(({ id, label, layer, attempts }) => (
              <li key={id} className="rounded bg-bg-secondary p-2">
                <div className="flex justify-between gap-2">
                  <span>{label}</span>
                  <span>{!layer ? '未运行' : layer.status === 'SKIP' ? '已跳过' : layer.passed ? '通过' : '失败'}</span>
                </div>
                {layer?.summary && <p className="text-xs text-text-secondary">{layer.summary}</p>}
                {layer?.failed_tests?.map((test, index) => <p key={index} className="text-xs break-all text-status-error">{test}</p>)}
                {attempts.length > 1 && (
                  <details className="text-xs mt-1">
                    <summary>执行记录（{attempts.length} 次）</summary>
                    <ol>{attempts.map((entry, index) => <li key={index}>{entry.status ?? (entry.passed ? 'PASS' : 'FAIL')} · {entry.summary}</li>)}</ol>
                  </details>
                )}
              </li>
            ))}
          </ul>
        </section>
      )}
      {getProtectedLayer(result) && paths.length > 0 && (
        <section className="p-3 rounded-lg border border-status-warning/30">
          <h4 className="font-medium">受保护路径诊断</h4>
          <ul>{paths.map(path => <li key={path} className="font-mono text-xs break-all">{path}</li>)}</ul>
        </section>
      )}
      {Boolean(result.write_receipts?.length) && (
        <details className="rounded-lg border border-border-default p-3">
          <summary>Tester 写入回执</summary>
          <ul className="font-mono text-xs break-all">
            {result.write_receipts?.map(file => (
              <li key={file.file_path}>{file.file_path}<br />{file.old_hash ?? '∅'} → {file.new_hash ?? '∅'}</li>
            ))}
          </ul>
        </details>
      )}
      {Boolean(result.change_manifest?.length) && (
        <details className="rounded-lg border border-border-default p-3">
          <summary>已验证变更清单（{result.change_manifest?.length} 个文件）</summary>
          {result.baseline_commit && <p className="font-mono text-xs break-all">基线 {result.baseline_commit}</p>}
          <ul className="text-xs font-mono">
            {result.change_manifest?.map(file => (
              <li className="break-all" key={file.file_path}>
                {file.change_type} {file.file_path}<br />{file.old_hash ?? '∅'} → {file.new_hash ?? '∅'}
              </li>
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}
