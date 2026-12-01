import { act, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';

const mounted = new Map<HTMLElement, Root>();

export function renderView(node: ReactNode) {
  const element = document.createElement('div');
  document.body.append(element);
  const root = createRoot(element);
  mounted.set(element, root);

  const rerender = (next: ReactNode) => act(() => root.render(next));
  const unmount = () => {
    act(() => root.unmount());
    mounted.delete(element);
    element.remove();
  };
  rerender(node);
  return { element, rerender, unmount };
}

export function cleanupViews() {
  for (const [element, root] of mounted) {
    act(() => root.unmount());
    element.remove();
  }
  mounted.clear();
}

export function exactText(text: string) {
  return [...document.body.querySelectorAll('*')].filter(node =>
    node.textContent?.trim() === text &&
    ![...node.children].some(child => child.textContent?.trim() === text)
  );
}
