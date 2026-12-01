import { AlertTriangle } from 'lucide-react';

interface UserDecisionPanelProps {
  protectedLayer?: 'defense' | 'regression';
  title?: string;
  onReview?: () => void;
}

export function UserDecisionPanel({ protectedLayer, title = '质量门禁未通过', onReview }: UserDecisionPanelProps) {
  const layer = protectedLayer === 'defense' ? '防御' : '回归';
  return (
    <section role="alert" className="p-4 bg-status-warning/10 border border-status-warning/30 rounded-xl">
      <div className="flex items-start gap-3">
        <AlertTriangle className="w-5 h-5 text-status-warning shrink-0" />
        <div>
          <h4 className="text-sm font-medium">{protectedLayer ? '受保护基线需人工裁决' : title}</h4>
          <p className="text-xs text-text-secondary mt-1">
            {protectedLayer
              ? layer + '基线校验未通过或写入已拦截。系统未自动修改受保护测试，交付已暂停。'
              : '请在代码审查中核对失败诊断，并选择需要重新生成的分支。'}
          </p>
          {onReview && <button type="button" className="btn-secondary mt-3" onClick={onReview}>打开代码审查</button>}
        </div>
      </div>
    </section>
  );
}
