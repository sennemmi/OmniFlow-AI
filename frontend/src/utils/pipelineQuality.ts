import type { Pipeline, PipelineStageOutput, QualityLayer, TestingResult } from '@types';

export const qualityLayers: ReadonlyArray<{ id: QualityLayer; label: string }> = [
  { id: 'defense', label: '防御测试' },
  { id: 'regression', label: '回归测试' },
  { id: 'new_tests', label: '新增测试' },
];

export function getTestingResult(output: PipelineStageOutput | null | undefined): TestingResult | undefined {
  return output?.testing_result ?? output ?? undefined;
}

export function getProtectedLayer(result: TestingResult | undefined) {
  if (result?.protected_layer) return result.protected_layer;
  if (result?.blocked_writes?.length || result?.defense_violations?.length || result?.failure_cause === 'defense_broken') {
    return 'defense';
  }
  if (result?.failure_cause === 'regression_broken') return 'regression';
  return undefined;
}

export function getLayerResults(result: TestingResult) {
  const current = result.test_run_layers ?? result.layers ?? [];
  return qualityLayers.map(({ id, label }) => {
    const attempts = result.test_details?.layers?.[id] ?? [];
    const layer = current.find(entry => entry.layer === id);
    return { id, label, layer, attempts };
  });
}

export function canDeliver(result: TestingResult | undefined) {
  return result?.test_run_success === true && Boolean(result.change_manifest?.length) && !getProtectedLayer(result);
}

export function getRetryableDelivery(pipeline: Pipeline | null | undefined) {
  if (pipeline?.status !== 'paused' || pipeline.current_stage !== 'CODE_REVIEW') return undefined;
  const testStage = pipeline.stages.findLast(stage => stage.name === 'UNIT_TESTING');
  if (testStage && !canDeliver(getTestingResult(testStage.output_data))) return undefined;
  const delivery = pipeline.stages.findLast(stage => stage.name === 'DELIVERY')?.output_data ?? pipeline.delivery;
  return delivery?.pr_created === false && delivery.retryable ? delivery : undefined;
}
