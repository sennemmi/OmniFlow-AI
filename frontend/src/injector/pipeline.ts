import { dom } from './core';
import { bus } from './events';
import { api } from './api';
import { preview } from './preview';
import { stateManager } from './state';
import { ui } from './ui';
import { SearchReplaceEngine } from './searchReplace';
import type { ElementInfo, PreviewFile } from './types';

interface CreateMrResponse {
  success: boolean;
  data?: { pr_url?: string; pr_number?: number; branch?: string };
  error?: string;
}

type FileSnapshot = Awaited<ReturnType<typeof api.readFile>>;
type ProposedChange = {
  search_block?: string;
  replace_block?: string;
  change_type?: string;
  new_content?: string;
};

class PipelineManager {
  private isProcessing = false;
  private listeners: Array<() => void> = [];
  private progressTimer: number | undefined;
  private review: { instruction: string; summary: string } | null = null;

  init(): void {
    if (this.listeners.length) return;
    this.listeners = [
      bus.on('action:modify:submit', ({ elementInfo, feedback }) => {
        void this.runPreview([elementInfo], feedback, false);
      }),
      bus.on('action:area-modify:submit', ({ elements, feedback }) => {
        void this.runPreview(elements.map(element => dom.getElementInfo(element)), feedback, true);
      }),
      bus.on('action:preview:confirm', ({ filePaths }) => { void this.createMergeRequest(filePaths); }),
      bus.on('action:preview:cancel', ({ discarded }) => {
        this.review = null;
        this.hideProgress();
        stateManager.clearAllHighlights();
        stateManager.resetSelectionState();
        ui.createToast(discarded ? '已放弃恢复，保留工作区文件' : '已恢复原始文件', 'info');
      }),
    ];
  }

  dispose(): void {
    this.listeners.splice(0).forEach(unsubscribe => unsubscribe());
    this.hideProgress();
  }

  private hideProgress(): void {
    window.clearTimeout(this.progressTimer);
    this.progressTimer = undefined;
    bus.emit('ui:progress:hide', undefined);
  }

  private async runPreview(elements: ElementInfo[], feedback: string, batch: boolean): Promise<void> {
    if (this.isProcessing || preview.getPreviewState().isPreviewing) {
      ui.createToast('请先完成当前操作或结束预览', 'warning');
      return;
    }
    if (!elements.length) return;
    this.hideProgress();
    this.isProcessing = true;
    this.review = null;
    bus.emit('ui:progress:show', {});
    bus.emit('ui:progress:update', { status: '正在读取源文件版本…', percent: 10 });

    const files: PreviewFile[] = [];
    let failures = 0;
    let summary = feedback;
    try {
      const snapshots = new Map<string, FileSnapshot>();
      for (const element of elements) {
        if (!element.sourceFile || element.sourceLine < 1) {
          throw new Error('找不到可验证的源码位置，请选择带有源码定位的组件');
        }
        if (!snapshots.has(element.sourceFile)) {
          snapshots.set(element.sourceFile, await api.readFile(element.sourceFile));
        }
      }
      bus.emit('ui:progress:update', { status: 'AI 正在生成修改…', percent: 40 });

      let changes: Array<ProposedChange & { file: string; success: boolean }>;
      if (batch) {
        const response = await api.modifyBatch({
          files: elements.map(element => ({
            file: element.sourceFile, line: element.sourceLine, column: element.sourceColumn,
            element_tag: element.tag, element_id: element.id, element_class: element.class,
            element_html: element.outerHTML, element_text: element.text,
          })),
          user_instruction: feedback, auto_apply: false,
        });
        if (!response.success || !response.data) throw new Error(response.error || '批量修改失败');
        changes = response.data.results;
        summary = response.data.summary || feedback;
      } else {
        const [element] = elements;
        const response = await api.modifyCode({
          source_context: { file: element.sourceFile, line: element.sourceLine, column: element.sourceColumn },
          element_context: {
            tag: element.tag, id: element.id, class_name: element.class,
            outer_html: element.outerHTML, text: element.text, xpath: element.xpath, selector: element.selector,
          },
          user_instruction: feedback, auto_apply: false,
        });
        if (!response.success || !response.data) throw new Error(response.error || 'AI 生成失败');
        changes = [{ ...response.data, file: element.sourceFile, success: true }];
        summary = response.data.summary || feedback;
      }

      bus.emit('ui:progress:update', { status: '正在校验版本并写入预览…', percent: 80 });
      for (const change of changes) {
        if (!change.success) {
          failures += 1;
          continue;
        }
        try {
          const original = snapshots.get(change.file);
          if (!original) throw new Error('变更指向未读取的文件');
          const content = this.applyChange(original.content, change);
          // The backend compares this exact snapshot hash immediately before replacing the file.
          const receipt = await api.writeFile(change.file, content, original.content_hash);
          files.push({
            filePath: change.file, originalContent: original.content,
            originalHash: original.content_hash, previewHash: receipt.content_hash,
          });
        } catch (error) {
          failures += 1;
          ui.createToast(change.file + '：' + this.message(error), 'warning');
        }
      }
      if (!files.length) throw new Error('没有文件成功写入预览');
    } catch (error) {
      const message = this.message(error);
      ui.createToast('预览失败：' + message, 'error');
      bus.emit('pipeline:error', { error: message });
    } finally {
      if (files.length) {
        this.review = { instruction: feedback, summary };
        bus.emit('ui:preview-controls:show', { files, failedCount: failures });
        bus.emit('ui:progress:update', { status: '预览已应用', percent: 100 });
        this.progressTimer = window.setTimeout(() => this.hideProgress(), 1000);
      } else {
        this.hideProgress();
      }
      this.isProcessing = false;
    }
  }

  private applyChange(original: string, change: ProposedChange): string {
    if (change.change_type === 'modify' && change.search_block && change.replace_block !== undefined) {
      const patched = SearchReplaceEngine.applySearchReplace(original, change.search_block, change.replace_block);
      if (patched === null) throw new Error('无法在已读取的源码中唯一定位修改块');
      return patched;
    }
    if (typeof change.new_content !== 'string') throw new Error('缺少预览内容');
    return change.new_content;
  }

  private async createMergeRequest(filePaths: string[]): Promise<void> {
    this.hideProgress();
    const review = this.review;
    this.review = null;
    stateManager.exitSelectionMode();
    if (!review || !filePaths.length) return;

    this.isProcessing = true;
    try {
      const batch = filePaths.length > 1;
      const filePayload = batch ? { files: filePaths.map(file_path => ({ file_path })) } : { file_path: filePaths[0] };
      const response = await api.request<CreateMrResponse>(batch ? '/api/v1/code/create-mr-batch' : '/api/v1/code/create-mr', {
        method: 'POST',
        body: JSON.stringify({ ...review, ...filePayload }),
      });
      if (!response.success || !response.data?.pr_url) throw new Error(response.error || '未返回 PR 链接');
      const { pr_url, pr_number, branch } = response.data;
      ui.createToast('PR 创建成功', 'success');
      bus.emit('ui:notification:show', { prUrl: pr_url, prNumber: pr_number, branch, filePath: filePaths[0] });
    } catch (error) {
      ui.createToast('修改已保留，PR 创建失败：' + this.message(error), 'warning');
    } finally {
      this.isProcessing = false;
    }
  }

  private message(error: unknown): string {
    return error instanceof Error ? error.message : '未知错误';
  }
}

export const pipeline = new PipelineManager();
export const PipelineModule = pipeline;
export default pipeline;
