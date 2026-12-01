// ============================================
// OmniFlowAI 类型定义
// ============================================

// ---------- 全局 Window 扩展 ----------
declare global {
  interface Window {
    __OMNIFLOW_API_URL__?: string;
    OmniFlowAI?: {
      toggle: () => void;
      isActive: () => boolean;
      version: string;
      config: Record<string, unknown>;
    };
  }
}

// ---------- API 响应类型 ----------
export interface ApiResponse<T> {
  success: boolean;
  data: T;
  error?: string;
  request_id: string;
}

// ---------- 流水线类型 ----------
// 与后端 PipelineStatus 枚举保持一致: running, paused, success, failed
export type PipelineStatus = 'running' | 'paused' | 'success' | 'failed';

// 阶段状态: pending, running, success, failed
export type StageStatus = 'pending' | 'running' | 'success' | 'failed';

export interface WriteReceipt {
  file_path: string;
  old_hash?: string | null;
  new_hash: string | null;
}

export interface ChangeManifestEntry extends WriteReceipt {
  old_hash: string | null;
  change_type: 'add' | 'modify' | 'delete';
}

export interface ChangedFile {
  file_path: string;
  content: string;
  original_content?: string | null;
  change_type?: ChangeManifestEntry['change_type'];
  old_hash?: string | null;
  new_hash?: string | null;
}

export interface PipelineDiff {
  files: ChangedFile[];
  summary: string;
}

export interface ContractCheck {
  success?: boolean;
  violations?: string[];
  warnings?: string[];
  type?: string;
  // Legacy persisted results.
  passed?: boolean;
  missing_symbols?: string[];
  total_symbols?: number;
}

export type QualityLayer = 'defense' | 'regression' | 'new_tests';

export interface LayerResult {
  layer: QualityLayer;
  passed: boolean;
  summary: string;
  failed_tests?: string[];
  logs?: string;
  status?: 'PASS' | 'FAIL' | 'SKIP';
  error_type?: string | null;
}

export interface TestingResult {
  test_generated?: boolean;
  test_run_success?: boolean;
  overall_success?: boolean;
  test_error?: string;
  error?: string | null;
  failure_cause?: string | null;
  warning?: string;
  summary?: string;
  retry_count?: number;
  requires_user_decision?: boolean;
  protected_layer?: 'defense' | 'regression' | null;
  blocked_writes?: string[];
  defense_violations?: string[];
  failed_tests?: string[];
  contract_check?: ContractCheck | null;
  test_run_layers?: LayerResult[];
  layers?: LayerResult[];
  test_run_logs?: string;
  test_details?: {
    layers?: Partial<Record<QualityLayer, LayerResult[]>>;
    repairs?: Array<{ type?: string; success?: boolean; error?: string }>;
  };
  test_files?: ChangedFile[];
  validated_code_files?: ChangedFile[];
  change_manifest?: ChangeManifestEntry[];
  write_receipts?: WriteReceipt[];
  baseline_commit?: string | null;
}

export interface DeliveryOutput {
  git_branch?: string | null;
  commit_hash?: string | null;
  pr_url?: string | null;
  pr_created?: boolean;
  retryable?: boolean;
  error?: string | null;
  error_message?: string | null;
  execution_summary?: { success: number; total: number };
  change_manifest?: ChangeManifestEntry[];
}

export interface PipelineDeliveryInfo extends DeliveryOutput {
  pr_created: boolean;
  summary: string;
  files_changed: Record<string, number>;
  diff_summary?: string | null;
}

export interface HarnessTrajectory {
  tool_calls_count: number;
  parallel_read_batches: number;
  compaction_count: number;
  diagnostics_runs: number;
  cached_tokens: number;
  input_tokens: number;
  wall_time_ms: number;
  first_pass_success: boolean | null;
}

export interface HarnessSummary extends Omit<HarnessTrajectory, 'first_pass_success'> {
  runs: number;
  checked_runs: number;
  first_pass_successes: number;
}

export interface PipelineStageOutput extends TestingResult, DeliveryOutput, Record<string, unknown> {
  testing_result?: TestingResult;
  harness?: HarnessSummary;
  harness_trajectories?: HarnessTrajectory[];
  coder_output?: { files?: ChangedFile[]; summary?: string };
  multi_agent_output?: { files?: ChangedFile[]; summary?: string };
  files?: ChangedFile[];
  file_names?: string[];
  files_count?: number;
  review_report?: ReviewReport;
  technical_design?: string;
  feature_description?: string;
}

export type CodeReviewAction = 'proceed_to_delivery' | 'retry_coding' | 'retry_testing' | 'retry_both';

export interface CodeReviewResponse extends DeliveryOutput {
  pipeline_id: number;
  action: CodeReviewAction;
  status: PipelineStatus;
  message: string;
  async?: boolean;
}

// 阶段信息（与后端 PipelineStageInfo 对齐）
// 注意：icon, description, technical_design, duration 是前端扩展字段
export interface PipelineStage {
  id: number;
  name: string;
  status: StageStatus;
  icon?: string; // 前端扩展：图标名称
  description?: string; // 前端扩展：阶段描述
  technical_design?: string; // 前端扩展：从 output_data 提取的技术设计
  input_data?: Record<string, unknown> | null;
  output_data?: PipelineStageOutput | null;
  created_at?: string;
  completed_at?: string;
  duration?: number; // 前端扩展：阶段耗时（秒）

  // 可观测性指标（与后端 PipelineStageRead 对齐）
  input_tokens?: number;
  output_tokens?: number;
  duration_ms?: number;
  retry_count?: number;
  reasoning?: string;
}

// Pipeline 列表项（与后端 PipelineListItem 对齐）
export interface PipelineListItem {
  id: number;
  description: string;
  status: PipelineStatus;
  current_stage: string | null;
  created_at: string;
  updated_at?: string | null;
}

// Pipeline 详情（与后端 PipelineStatusResponse 对齐）
export interface Pipeline {
  id: number;
  description: string;
  status: PipelineStatus;
  stages: PipelineStage[];
  current_stage: string | null;
  current_stage_index: number;
  created_at: string;
  updated_at: string;
  delivery?: PipelineDeliveryInfo | null;
  container_status?: 'running' | 'missing' | 'not_required';
}

// Pipeline 列表响应（与后端 PipelineListResponse 对齐）
export interface PipelineListResponse {
  total: number;
  pipelines: PipelineListItem[];
}

// 创建 Pipeline 请求（与后端 PipelineCreateRequest 对齐）
export interface CreatePipelineRequest {
  requirement: string;
  elementContext?: Record<string, unknown>;
}

// 创建 Pipeline 响应（与后端 PipelineCreateResponse 对齐）
export interface CreatePipelineResponse {
  pipeline_id: number;
  status: PipelineStatus;
  current_stage: string | null;
  created_at: string;
}

// ---------- 系统统计类型 ----------
export interface SystemStats {
  cpu_usage: number;
  memory_usage: number;
  total_pipelines: number;
  running_pipelines: number;
  completed_pipelines: number;
  failed_pipelines: number;
  avg_duration: number | null;
  harness?: HarnessSummary;
}

// ---------- 审批类型 ----------
// 审批请求（与后端 PipelineApproveRequest 对齐）
export interface ApproveRequest {
  notes?: string;
  feedback?: string;
}

// 审批响应（与后端 PipelineApproveResponse 对齐）
export interface ApproveResponse {
  pipeline_id: number;
  action: string;
  previous_stage: string | null;
  next_stage: string | null;
  notes?: string;
}

// 驳回请求（与后端 PipelineRejectRequest 对齐）
export interface RejectRequest {
  reason: string;
  suggested_changes?: string;
}

// 驳回响应（与后端 PipelineRejectResponse 对齐）
export interface RejectResponse {
  pipeline_id: number;
  action: string;
  current_stage: string | null;
  reason: string;
  retry_count: number;
}

// ---------- React Flow 节点类型 ----------
export interface PipelineNodeData {
  [key: string]: unknown;
  label: string;
  icon: string;
  status: PipelineStatus | StageStatus;
  description?: string;
  stageId: string;
  onClick?: () => void;
  isClickable?: boolean;
  isPendingApproval?: boolean;
  backendStage?: PipelineStage;
}

// ---------- 导航类型 ----------
export interface NavItem {
  id: string;
  label: string;
  icon: string;
  path: string;
}

// ---------- Feature 展示类型 ----------
export interface FeatureItem {
  id: string;
  title: string;
  description: string;
  icon: string;
  image?: string;
}

// ---------- 代码审查报告类型 ----------
export interface ReviewIssue {
  description: string;
  category: 'bug' | 'security' | 'performance' | 'style' | 'maintainability';
  severity: 'critical' | 'high' | 'medium' | 'low';
  file_path?: string;
  line_number?: number;
  suggestion: string;
  code_snippet?: string;
}

export interface ReviewReport {
  issues: ReviewIssue[];
  overall_assessment: string;
  summary: string;
  improvement_suggestions: string[];
  risk_level: 'low' | 'medium' | 'high' | 'critical';
  approval_recommendation: 'approve' | 'approve_with_caution' | 'reject';
}
