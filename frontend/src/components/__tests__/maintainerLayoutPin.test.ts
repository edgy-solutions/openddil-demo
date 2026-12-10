import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';

// The browser layout harness copies these class strings from MaintainerApp.
// If they change here, update SourcesPane.layout.browser.test.tsx too.
describe('maintainer layout pin', () => {
  const src = readFileSync(resolve(__dirname, '../../MaintainerApp.tsx'), 'utf-8');
  it.each([
    'font-mono h-full flex flex-col overflow-hidden bg-slate-950 text-slate-200',
    'flex-1 grid grid-cols-3 grid-rows-[minmax(0,1fr)] gap-4 p-4 overflow-hidden min-h-0',
    'col-span-2 flex flex-col gap-4 overflow-hidden',
    'col-span-1 flex flex-col gap-4 overflow-y-auto pr-2 pb-4 min-h-0 max-h-[calc(100vh-140px)]',
  ])('keeps class string: %s', (cls) => {
    expect(src).toContain(`className="${cls}"`);
  });
});
