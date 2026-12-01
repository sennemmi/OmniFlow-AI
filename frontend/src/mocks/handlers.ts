import { http, HttpResponse } from 'msw';
import type {
  ApiResponse, CodeReviewResponse, DeliveryOutput, HarnessSummary, HarnessTrajectory, Pipeline, PipelineListResponse, PipelineStage, TestingResult,
} from '@types';
import { canDeliver } from '@utils/pipelineQuality';

const timestamp = '2026-12-01T10:00:00Z';
const manifest = [{
  file_path: 'backend/app/example.py', change_type: 'modify',
  old_hash: '1'.repeat(64), new_hash: '2'.repeat(64),
}] as const;

export const passingTests: TestingResult = {
  test_generated: true,
  test_run_success: true,
  overall_success: true,
  contract_check: { success: true, violations: [], warnings: [] },
  test_run_layers: [
    { layer: 'defense', passed: true, status: 'PASS', summary: '12 passed', failed_tests: [], logs: '12 passed' },
    { layer: 'regression', passed: true, status: 'PASS', summary: '24 passed', failed_tests: [], logs: '24 passed' },
    { layer: 'new_tests', passed: true, status: 'PASS', summary: '3 passed', failed_tests: [], logs: '3 passed' },
  ],
  baseline_commit: 'a'.repeat(40),
  change_manifest: [...manifest],
  validated_code_files: [{ ...manifest[0], content: 'def example():\n    return 2\n' }],
  write_receipts: [{
    file_path: 'backend/tests/ai_generated/test_example.py',
    old_hash: null, new_hash: '3'.repeat(64),
  }],
  test_details: { layers: {}, repairs: [] },
};

export const protectedFailure: TestingResult = {
  test_generated: true,
  test_run_success: false,
  overall_success: false,
  requires_user_decision: true,
  failure_cause: 'regression_broken',
  protected_layer: 'regression',
  blocked_writes: ['backend/tests/unit/test_example.py'],
  defense_violations: [],
  error: 'Protected baseline failed',
  contract_check: { success: true, violations: [], warnings: ['Interface has a deprecated field'] },
  test_run_layers: [
    { layer: 'defense', passed: true, status: 'PASS', summary: '12 passed' },
    { layer: 'regression', passed: false, status: 'FAIL', summary: '1 failed',
      failed_tests: ['backend/tests/unit/test_example.py::test_baseline'] },
  ],
};

export const failedDelivery: DeliveryOutput = {
  pr_created: false, retryable: true, git_branch: 'omniflow/pipeline-2',
  commit_hash: 'b'.repeat(40), pr_url: null, error_message: 'Git provider is unavailable',
  execution_summary: { success: 1, total: 1 }, change_manifest: [...manifest],
};

const exampleRun: HarnessTrajectory = {
  tool_calls_count: 14, parallel_read_batches: 3, compaction_count: 2,
  diagnostics_runs: 2, cached_tokens: 3072, input_tokens: 8192, wall_time_ms: 1260,
  first_pass_success: true,
};
const exampleSummary: HarnessSummary = {
  ...exampleRun, runs: 1, checked_runs: 1, first_pass_successes: 1,
};

function makePipeline(id: number, testing: TestingResult, delivery?: DeliveryOutput): Pipeline {
  const stages: PipelineStage[] = [
    { id: id * 10 + 1, name: 'CODING', status: 'success', output_data: {
      harness: exampleSummary, harness_trajectories: [exampleRun],
      files_count: 1, file_names: [manifest[0].file_path], write_receipts: [...manifest],
    } },
    { id: id * 10 + 2, name: 'UNIT_TESTING', status: testing.test_run_success ? 'success' : 'failed',
      output_data: { testing_result: testing } },
    { id: id * 10 + 3, name: 'CODE_REVIEW', status: 'running', output_data: { testing_result: testing } },
  ];
  if (delivery) stages.push({ id: id * 10 + 4, name: 'DELIVERY', status: 'failed', output_data: { ...delivery } });
  return {
    id, description: '升级示例测试流水线', status: 'paused', current_stage: 'CODE_REVIEW',
    current_stage_index: 4, created_at: timestamp, updated_at: timestamp, stages, container_status: 'running',
    delivery: delivery ? { ...delivery, pr_created: false, summary: '', files_changed: delivery.execution_summary ?? {} } : undefined,
  };
}

function success<T>(data: T) {
  return HttpResponse.json<ApiResponse<T>>({ success: true, data, request_id: 'mock' });
}

function failure(error: string, status = 200) {
  return HttpResponse.json({ success: false, data: null, error, request_id: 'mock' }, { status });
}

export function createPipelineHandlers() {
  const pipelines = new Map([
    [1, makePipeline(1, protectedFailure)], [2, makePipeline(2, passingTests, failedDelivery)],
  ]);

  return [
    http.get('*/api/v1/system/stats', () => {
      const values = [...pipelines.values()];
      return success({
        cpu_usage: 0, memory_usage: 0, total_pipelines: values.length,
        running_pipelines: values.filter(p => p.status === 'running').length,
        completed_pipelines: values.filter(p => p.status === 'success').length,
        failed_pipelines: values.filter(p => p.status === 'failed').length,
        avg_duration: null,
        harness: {
          tool_calls_count: exampleSummary.tool_calls_count * values.length,
          parallel_read_batches: exampleSummary.parallel_read_batches * values.length,
          compaction_count: exampleSummary.compaction_count * values.length,
          diagnostics_runs: exampleSummary.diagnostics_runs * values.length,
          cached_tokens: exampleSummary.cached_tokens * values.length,
          input_tokens: exampleSummary.input_tokens * values.length,
          wall_time_ms: exampleSummary.wall_time_ms * values.length,
          runs: values.length, checked_runs: values.length, first_pass_successes: values.length,
        },
      });
    }),
    http.get('*/api/v1/pipelines', () => {
      const items = [...pipelines.values()].map(pipeline => ({
        id: pipeline.id, description: pipeline.description, status: pipeline.status,
        current_stage: pipeline.current_stage, created_at: pipeline.created_at, updated_at: pipeline.updated_at,
      }));
      return success<PipelineListResponse>({ total: items.length, pipelines: items });
    }),
    http.get('*/api/v1/pipeline/:id/status', ({ params }) => {
      const pipeline = pipelines.get(Number(params.id));
      return pipeline ? success(pipeline) : failure('Pipeline not found', 404);
    }),
    http.get('*/api/v1/pipeline/:id/diff', ({ params }) => pipelines.has(Number(params.id))
      ? success({ files: passingTests.validated_code_files ?? [], summary: 'Update example' })
      : failure('Pipeline not found', 404)),
    http.post<{ id: string }, { approve_coding: boolean; approve_testing: boolean; feedback: string }>(
      '*/api/v1/pipeline/:id/approve-code-review', async ({ params, request }) => {
        const pipeline = pipelines.get(Number(params.id));
        if (!pipeline || pipeline.status !== 'paused') return failure('No paused review found');
        const { approve_coding, approve_testing } = await request.json();
        const result = pipeline.stages.find(stage => stage.name === 'UNIT_TESTING')?.output_data?.testing_result;
        if (approve_coding && approve_testing) {
          if (!canDeliver(result)) return failure('Quality gates must pass before delivery');
          const delivery = { ...failedDelivery, pr_created: true, retryable: false,
            error_message: null, pr_url: 'https://example.com/pull/2' };
          pipeline.status = 'success';
          pipeline.current_stage = 'DELIVERY';
          pipeline.current_stage_index = 5;
          for (const stage of pipeline.stages) {
            stage.status = 'success';
            if (stage.name === 'DELIVERY') stage.output_data = delivery;
          }
          pipeline.delivery = { ...delivery, summary: '', files_changed: delivery.execution_summary ?? {} };
          return success<CodeReviewResponse>({
            ...delivery, pipeline_id: pipeline.id, action: 'proceed_to_delivery', status: 'success', message: 'Delivery completed',
          });
        }
        const action = approve_coding ? 'retry_testing' : approve_testing ? 'retry_coding' : 'retry_both';
        pipeline.status = 'running';
        for (const stage of pipeline.stages) {
          if ((stage.name === 'CODING' && !approve_coding) || (stage.name === 'UNIT_TESTING' && !approve_testing)) {
            stage.status = 'running';
          }
        }
        return success<CodeReviewResponse>({
          pipeline_id: pipeline.id, action, status: 'running', async: true, message: '重新生成后将重新执行质量门禁',
        });
      }
    ),
    http.delete('*/api/v1/pipeline/:id', ({ params }) => {
      const id = Number(params.id);
      return pipelines.delete(id) ? success({ pipeline_id: id, deleted: true }) : failure('Pipeline not found', 404);
    }),
  ];
}

export const handlers = createPipelineHandlers();
