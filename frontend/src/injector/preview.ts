import { bus } from './events';
import { APIError, api } from './api';
import type { PreviewFile, PreviewState } from './types';

export class PreviewManager {
  private files: PreviewFile[] = [];
  private banner: HTMLElement | null = null;
  private listeners: Array<() => void> = [];
  private controls: AbortController | null = null;
  private restoring = false;

  init(): void {
    if (this.listeners.length) return;
    this.listeners = [
      bus.on('ui:preview-controls:show', ({ files, failedCount }) => this.show(files, failedCount)),
      bus.on('ui:preview-controls:hide', () => this.clearControls()),
    ];
    if (this.files.length) this.show(this.files);
  }

  dispose(): void {
    this.listeners.splice(0).forEach(unsubscribe => unsubscribe());
    this.clearControls();
  }

  private clearControls(): void {
    this.controls?.abort();
    this.controls = null;
    this.banner?.remove();
    this.banner = null;
  }

  private finish(): void {
    this.files = [];
    this.clearControls();
  }

  private show(files: PreviewFile[], failedCount = 0): void {
    if (!files.length) return;
    this.clearControls();
    this.files = [...files];
    this.controls = new AbortController();
    const { signal } = this.controls;

    const banner = document.createElement('section');
    banner.id = 'omni-preview-banner';
    banner.setAttribute('aria-label', '源码预览');
    banner.style.cssText = 'position:fixed;top:16px;left:50%;transform:translateX(-50%);z-index:2147483647;max-width:min(88vw,760px);background:#0f172a;color:white;border-radius:12px;padding:16px;box-shadow:0 12px 24px #0005;font:14px system-ui';
    this.banner = banner;
    const status = document.createElement('p');
    status.setAttribute('role', 'status');
    status.textContent = '已应用 ' + files.length + ' 个预览文件' + (failedCount ? '，' + failedCount + ' 个文件未能应用' : '');
    banner.append(status);

    const actions = document.createElement('div');
    actions.style.cssText = 'display:flex;gap:8px;flex-wrap:wrap;margin-top:10px';
    banner.append(actions);
    const cancel = this.button(actions, '取消恢复', 'omni-preview-cancel-btn');
    const keep = this.button(actions, '确认保持', 'omni-preview-confirm-btn');
    const discard = this.button(actions, '放弃恢复，保留工作区文件', 'omni-preview-discard-btn');
    discard.hidden = true;
    discard.style.display = 'none';

    cancel.addEventListener('click', () => { void this.cancel(); }, { signal });
    document.addEventListener('keydown', event => {
      if (event.key !== 'Escape' || event.defaultPrevented || !this.banner) return;
      event.preventDefault();
      void this.cancel();
    }, { signal });
    keep.addEventListener('click', () => {
      if (this.restoring) return;
      const filePaths = this.files.map(file => file.filePath);
      this.finish();
      bus.emit('action:preview:confirm', { filePaths });
    }, { signal });
    discard.addEventListener('click', () => {
      if (this.restoring) return;
      this.finish();
      bus.emit('action:preview:cancel', { discarded: true });
    }, { signal });
    document.body.append(banner);
  }

  private button(container: HTMLElement, text: string, id: string): HTMLButtonElement {
    const button = document.createElement('button');
    button.type = 'button';
    button.id = id;
    button.textContent = text;
    button.style.cssText = 'border:1px solid #64748b;border-radius:6px;padding:6px 10px;background:#1e293b;color:white;cursor:pointer';
    container.append(button);
    return button;
  }

  async cancel(): Promise<void> {
    if (this.restoring || !this.files.length) return;
    this.restoring = true;
    const buttons = this.banner?.querySelectorAll('button');
    buttons?.forEach(button => { button.disabled = true; });
    const pending: PreviewFile[] = [];
    const problems: string[] = [];
    try {
      for (const file of this.files) {
        try {
          const current = await api.readFile(file.filePath);
          if (current.content_hash === file.originalHash) continue;

          if (current.content_hash !== file.previewHash &&
              !window.confirm('恢复冲突：' + file.filePath + ' 在预览写入后已发生变化。确认覆盖当前内容并恢复原文件？点击取消保留当前文件。')) {
            pending.push(file);
            problems.push(file.filePath + ' 存在外部修改');
            continue;
          }
          // Even after explicit confirmation, require the version just shown to the user.
          await api.writeFile(file.filePath, file.originalContent, current.content_hash);
        } catch (error) {
          pending.push(file);
          const reason = error instanceof APIError && error.statusCode === 409
            ? '文件在恢复期间再次发生变化'
            : error instanceof Error ? error.message : '未知错误';
          problems.push(file.filePath + '：' + reason);
        }
      }
      this.files = pending;
      if (!pending.length) {
        this.finish();
        bus.emit('action:preview:cancel', { discarded: false });
      } else {
        const status = this.banner?.querySelector('[role="status"]');
        const keep = this.banner?.querySelector<HTMLButtonElement>('#omni-preview-confirm-btn');
        const discard = this.banner?.querySelector<HTMLButtonElement>('#omni-preview-discard-btn');
        if (status) status.textContent = '以下文件未恢复：' + problems.join('；');
        if (keep) keep.hidden = true;
        if (discard) {
          discard.hidden = false;
          discard.style.display = '';
        }
        bus.emit('ui:toast', { message: '部分文件尚未恢复，请处理恢复冲突。', type: 'warning' });
      }
    } finally {
      this.restoring = false;
      buttons?.forEach(button => { button.disabled = false; });
    }
  }

  getPreviewState(): PreviewState {
    return { isPreviewing: Boolean(this.files.length), files: [...this.files] };
  }
}

export const preview = new PreviewManager();
export const PreviewModule = preview;
export default preview;
