import { afterEach, expect, it } from 'vitest';
import { dom, reactSourceMapper } from '../core';
import { SearchReplaceEngine } from '../searchReplace';

afterEach(() => { document.body.replaceChildren(); });

it('prefers valid ancestor metadata to an incomplete attribute or an inferred fiber', () => {
  const parent = document.createElement('div');
  const child = document.createElement('button');
  parent.setAttribute('data-source', 'D:/repo/src/Dialog.tsx:28:7');
  child.setAttribute('data-source-file', 'src/Incomplete.tsx');
  Object.assign(child, { '__reactFiber$test': { _debugSource: { fileName: 'src/Fiber.tsx', lineNumber: 5 } } });
  parent.append(child);
  document.body.append(parent);

  expect(dom.getElementInfo(child)).toMatchObject({
    sourceFile: 'D:/repo/src/Dialog.tsx', sourceLine: 28, sourceColumn: 7,
  });
});

it('locates React owner metadata even with cycles and function components', () => {
  function Dialog() { return null; }
  interface TestFiber { return?: TestFiber; _debugOwner?: object }
  const host: TestFiber = {};
  host.return = host;
  host._debugOwner = { type: Dialog, _debugSource: { fileName: 'src/Dialog.tsx', lineNumber: 12 } };
  expect(reactSourceMapper.getComponentNameFromFiber(host)).toBe('Dialog');
  expect(reactSourceMapper.getSourceLocationFromFiber(host)).toMatchObject({
    fileName: 'src/Dialog.tsx', lineNumber: 12,
  });
});

it('maps a unique whitespace fallback to the right lines, preserving literal replacement text', () => {
  expect(SearchReplaceEngine.applySearchReplace('before\r\n\r\n  const value = 1;\r\nafter', 'const value = 1;', '  const value = "$&";'))
    .toBe('before\r\n\r\n    const value = "$&";\r\nafter');
  expect(SearchReplaceEngine.applySearchReplace('before\n  find me\nafter', 'find me ', 'replacement'))
    .toBe('before\nreplacement\nafter');
  expect(SearchReplaceEngine.applySearchReplace('  find me\n  find me', 'find me ', 'replacement')).toBeNull();
});
