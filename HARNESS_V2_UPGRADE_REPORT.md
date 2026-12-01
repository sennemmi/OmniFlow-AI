# Harness 2.0 升级报告

验收日期为 2026-12-01。测试使用 Python 3.12.15、Git 2.42.0.windows.2、Node.js 22.22.1 和 npm 10.9.4。

## 交付结果

1. **长程 Agent 循环。** 默认预算为 32 次实际工具调用，每轮默认预留 8,192 个输出 Token。相邻只读调用通过 `asyncio.gather` 并发执行，工具回执按模型调用顺序返回。写入和测试工具等待前面的读取完成。写入复用沙箱文件锁、路径守卫和哈希比对。连续无进展或调用预算耗尽时保留工具定义，关闭调用权限并请模型输出结论。
2. **上下文与诊断。** 平时只追加消息。达到字符或估算 Token 阈值后，将旧工具响应折叠为结构化摘要，保留文件路径、读写凭证、诊断位置及工具调用 ID。系统提示、初始用户提示、工具定义和最近完整轮次保留。缓存 Token 从提供方用量字段归一化。Python 优先使用可用的 Ruff、Pyright 或 mypy，缺少外部工具时使用 `ast`、`symtable` 和 `compile`。TS/TSX 使用可用的 `tsc --noEmit`。Python 符号引用由 AST 定位。Coder 和 Repairer 在工具循环内取得写入回执及即时诊断，并可对通过契约检查的已验真生成用例运行 pytest。沙箱内的 `semantic_search` 使用当前容器工作区关键词搜索，本地模式继续使用项目索引。
3. **隔离与观测。** Git 模式解析固定基线、创建独立 detached worktree，然后以提交归档将相同字节导入容器。沙箱释放、导入失败及正常服务关闭时清理 checkout。Redis Streams 适配器以原子序号追加事件，通过 `XRANGE` 重放并以 Pub/Sub 唤醒订阅者。默认内存后端保留 500 条环形缓冲及多订阅广播。Agent 轨迹随阶段结果持久化，流水线详情显示阶段汇总和单次运行，Analytics 读取数据库汇总。前端按路由拆分流水线详情，CSS 前缀处理由 Tailwind 承担，移除了重复的 Autoprefixer 构建步骤。

`InterfaceSpec` 继续驱动代码与测试两条生成分支。即时 pytest 和正式测试共用契约检查。正式测试顺序继续包含 `defense`、`regression` 和 `new_tests`，拒绝写入会进入人工审查流程。交付继续核对 `change_manifest`、基线提交与实际字节。SSE 继续支持数字事件 ID、`Last-Event-ID`、缺口通知和慢订阅者重连。前端视觉注入器的 `expected_hash` 校验由原有测试覆盖。

## 配置与验证范围

- `HARNESS_MAX_TOOL_CALLS=32`、`HARNESS_NO_PROGRESS_ROUNDS=3`、`HARNESS_OUTPUT_TOKENS=8192`、`HARNESS_LLM_TIMEOUT_SECONDS=180`。
- `HARNESS_CONTEXT_CHARS=100000`、`HARNESS_CONTEXT_TOKENS=24000`、`HARNESS_CONTEXT_KEEP_ROUNDS=3`、`HARNESS_CONTEXT_WINDOW_TOKENS=64000`。前两个值触发折叠。最后一个值限制估算输入与预留输出的总量。
- `SANDBOX_GIT_WORKTREE=true` 默认启用。关闭后 Git 仓库直接从固定提交导入归档，普通目录使用现有拷贝路径。`SandboxManager.start(..., baseline=...)` 可显式固定基线。
- `SSE_REDIS_URL` 留空使用内存后端。部署环境安装 `backend/requirements.txt` 后可配置 Redis URL。Redis 每条流水线保留最近 500 条事件。跨 Redis 服务重启的持久性取决于部署的 AOF 或 RDB 配置。
- 本机实际运行 Ruff 0.17.6 和 TypeScript 6.0.3，验证结构化错误位置及 `--noEmit`。Git 测试创建两个真实 worktree，验证固定提交、独立编辑、源目录保留和清理。Docker 导入使用进程替身。Redis 使用共享协议替身覆盖跨客户端广播、断线续传、事件缺口、删除和 HTTP `Last-Event-ID`。本机没有 Docker CLI，未连接真实 Redis 或远程模型。

## 最终验收

- `backend/tests` 共 **150 passed，0 failed，0 skipped，0 errors**。退出码 `0`，143 条 Python 警告。
- 根目录 `tests/unit tests/defense` 共 **95 passed，0 failed，0 skipped，0 errors**。退出码 `0`，2 条 `high_roi` 标签警告。
- `python -m compileall -q backend/app` 退出码 `0`，无输出。编译检查无测试计数。
- `git diff --check` 退出码 `0`，无输出。差异检查无测试计数。
- `frontend` 的 `npm test -- --run` 共 **10 个测试文件、81 passed，0 failed，0 skipped**。退出码 `0`，0 错误、0 警告。
- `frontend` 的 `npm run build` 退出码 `0`，0 错误、0 警告。构建无测试计数。
- `frontend` 的 `npm run lint` 退出码 `0`，0 错误、0 警告。Lint 无测试计数。

PowerShell 复现命令如下。根目录测试通过 `PYTHONPATH` 导入 `backend/app`。LiteLLM 使用本地模型配置表。

~~~powershell
$harnessPython = 'D:\LLMstudy\resume_audit_codex\.venv_omniflow\Scripts\python.exe'
$env:LITELLM_LOCAL_MODEL_COST_MAP = 'True'
& $harnessPython -m pytest backend/tests -o addopts='' -q -s -p no:cacheprovider --basetemp="$env:TEMP/omniflow-harness-v2-backend-final"
$env:PYTHONPATH = Join-Path (Get-Location) 'backend'
& $harnessPython -m pytest tests/unit tests/defense -o addopts='' -q -p no:cacheprovider --basetemp="$env:TEMP/omniflow-harness-v2-root-final"
& $harnessPython -m compileall -q backend/app
git diff --check
Push-Location frontend
npm.cmd test -- --run
npm.cmd run build
npm.cmd run lint
Pop-Location
~~~

## Harness v1 与 v2 离线对照

`test_offline_v1_v2_comparison` 使用同一个脚本化模型和异步工具替身。v1 复现 10 轮、串行执行、工具轮 1,000 输出 Token 和最终请求移除工具定义。v2 运行新内核，测试将折叠阈值设为 7,500 字符，并保留最近 2 轮。任务需要完成 12 批双查询读取、应用修改、识别失败诊断，再修正并复验。

| 指标 | v1 | v2 |
| --- | ---: | ---: |
| 完成任务 | 否，耗尽 10 轮 | 是 |
| `tool_calls_count` | 20 | 28 |
| `parallel_read_batches` | 0 | 12 |
| 读取峰值并发 | 1 | 2 |
| 读取执行波次 | 20 | 12 |
| `compaction_count` | 0 | 8 |
| `diagnostics_runs` | 0 | 2 |
| `first_pass_success` | 无校验 | 否，第二次通过 |
| 输入 Token，离线估算 | 26,795 | 33,866 |
| `cached_tokens`，模拟前缀复用 | 17,651 | 22,091 |
| 模拟缓存率 | 65.87% | 65.23% |
| `wall_time_ms`，本次运行 | 10 | 36 |

`first_pass_success` 记录该 Agent 首次完成的诊断或检查结果。缓存计数来自脚本化提供方对相同序列化前缀的估算。墙钟包含测试替身和本机调度，两个模式完成的工作量不同。读取波次、峰值并发及最终复验结果由测试断言。

## 修改文件清单

- `HARNESS_V2_UPGRADE_REPORT.md`
- `backend/app/agents/agent_tools_advanced.py`
- `backend/app/agents/agent_tools_core.py`
- `backend/app/agents/coder.py`
- `backend/app/agents/context_compaction.py`
- `backend/app/agents/llm_providers.py`
- `backend/app/agents/repairer_with_tools.py`
- `backend/app/agents/token_budget_allocator.py`
- `backend/app/agents/tool_agent.py`
- `backend/app/agents/tools.py`
- `backend/app/api/v1/pipeline.py`
- `backend/app/api/v1/system.py`
- `backend/app/core/config.py`
- `backend/app/core/contract_checker.py`
- `backend/app/core/harness_trajectory.py`
- `backend/app/core/sse_log_buffer.py`
- `backend/app/models/stats_response.py`
- `backend/app/service/code_generation_service.py`
- `backend/app/service/diagnostics_service.py`
- `backend/app/service/git_provider.py`
- `backend/app/service/pipeline.py`
- `backend/app/service/repair_service.py`
- `backend/app/service/sandbox_manager.py`
- `backend/app/service/sandbox_workspace.py`
- `backend/app/service/stage_handlers/base.py`
- `backend/app/service/system_stats.py`
- `backend/app/utils/test_execution.py`
- `backend/main.py`
- `backend/requirements.txt`
- `backend/tests/unit/test_harness_infrastructure.py`
- `backend/tests/unit/test_harness_v2.py`
- `frontend/postcss.config.js`
- `frontend/src/App.tsx`
- `frontend/src/components/Pipeline/HarnessMetrics.tsx`
- `frontend/src/components/Pipeline/__tests__/HarnessMetrics.test.tsx`
- `frontend/src/mocks/handlers.ts`
- `frontend/src/pages/Analytics.tsx`
- `frontend/src/pages/PipelineDetail.tsx`
- `frontend/src/types/index.ts`
