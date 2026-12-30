// @vitest-environment node
// @ts-expect-error ESLint 8 ships no types
import { ESLint } from 'eslint';
import { describe, expect, it } from 'vitest';

const eslint = new ESLint();

async function refused(code: string): Promise<boolean> {
  const [result] = await eslint.lintText(code, { filePath: 'components/sample.tsx' });
  expect(result.fatalErrorCount).toBe(0);
  return result.messages.some((message: { ruleId: string | null }) => message.ruleId === 'no-restricted-syntax');
}

describe('the fixed color lint rule', () => {
  it('refuses fixed colors in strings and templates', async () => {
    for (const name of [
      'text-green-600', 'dark:bg-red-950', '[&>div]:bg-amber-500', 'hover:!border-blue-400',
      'bg-black/60', 'border-t-zinc-200', 'bg-[#ff0000]', 'text-[rgb(0,0,0)]',
    ]) {
      expect(await refused(`export const classes = '${name}';`), name).toBe(true);
      expect(await refused(`export const classes = (extra: string) => \`${name} \${extra}\`;`), name).toBe(true);
    }
  });

  it('allows theme tokens and unrelated strings', async () => {
    for (const name of ['text-success', 'bg-photo-ink/60', 'bg-[hsl(var(--plate))]', 'whitespace-nowrap', '#C44536']) {
      expect(await refused(`export const classes = '${name}';`), name).toBe(false);
    }
  });
});
