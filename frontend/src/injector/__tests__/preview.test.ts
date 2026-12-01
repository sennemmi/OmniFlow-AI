/// <reference types="node" />
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createHash } from 'node:crypto';
import { api, APIError } from '../api';
import { bus } from '../events';
import { PreviewManager } from '../preview';

const path = 'src/App.tsx';
const original = '原始\r\n';
const previewContent = '预览\r\n';
const hash = (content: string) => createHash('sha256').update(content).digest('hex');

describe('PreviewManager', () => {
  let manager: PreviewManager;
  let content: string;

  beforeEach(() => {
    content = previewContent;
    manager = new PreviewManager();
    manager.init();
    vi.spyOn(window, 'confirm').mockReturnValue(false);
    vi.spyOn(api, 'readFile').mockImplementation(async file => ({
      path: file, content, content_hash: hash(content),
    }));
    vi.spyOn(api, 'writeFile').mockImplementation(async (file, next, expected) => {
      if (hash(content) !== expected) throw new APIError('File changed', 409);
      content = next;
      return { path: file, content_hash: hash(next) };
    });
    bus.emit('ui:preview-controls:show', {
      files: [{ filePath: path, originalContent: original, originalHash: hash(original), previewHash: hash(previewContent) }],
    });
  });

  afterEach(() => {
    manager.dispose();
    vi.restoreAllMocks();
  });

  it('restores the original exactly once on ESC while the preview hash matches', async () => {
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', cancelable: true }));
    await vi.waitFor(() => expect(manager.getPreviewState().isPreviewing).toBe(false));
    expect(api.readFile).toHaveBeenCalledWith(path);
    expect(api.writeFile).toHaveBeenCalledExactlyOnceWith(path, original, hash(previewContent));
    expect(content).toBe(original);
    expect(window.confirm).not.toHaveBeenCalled();
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', cancelable: true }));
    expect(api.readFile).toHaveBeenCalledTimes(1);
  });

  it('preserves an external edit when the user declines overwrite and discards recovery', async () => {
    content = 'external edit';
    document.querySelector<HTMLButtonElement>('#omni-preview-cancel-btn')?.click();
    const discard = document.querySelector<HTMLButtonElement>('#omni-preview-discard-btn');
    await vi.waitFor(() => expect(discard?.hidden).toBe(false));
    expect(window.confirm).toHaveBeenCalledWith(expect.stringContaining(path));
    expect(api.writeFile).not.toHaveBeenCalled();
    expect(document.querySelector('[role="status"]')).toHaveTextContent('存在外部修改');
    discard?.click();
    expect(content).toBe('external edit');
    expect(manager.getPreviewState().isPreviewing).toBe(false);
  });

  it('binds an explicit overwrite to the newly observed hash', async () => {
    content = 'external edit';
    vi.mocked(window.confirm).mockReturnValue(true);
    await manager.cancel();
    expect(api.writeFile).toHaveBeenCalledExactlyOnceWith(path, original, hash('external edit'));
    expect(content).toBe(original);
  });

  it('reports a second concurrent edit and leaves recovery available', async () => {
    vi.mocked(api.writeFile).mockImplementationOnce(async () => {
      content = 'changed during restore';
      throw new APIError('File changed', 409);
    });
    await manager.cancel();
    expect(document.querySelector('[role="status"]')).toHaveTextContent('文件在恢复期间再次发生变化');
    expect(manager.getPreviewState().isPreviewing).toBe(true);
    expect(content).toBe('changed during restore');
  });
});
