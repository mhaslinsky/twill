import { describe, it, expect } from 'vitest';

import { mergeAiAssist } from '@/lib/studio/ai-assist-merge';
import { computeWarnings } from '@/lib/studio/warnings';
import type { StudioItem } from '@/lib/studio/editor-state';

function makeItem(id: string, type: string): StudioItem {
  return { id, type, name: `${type} item`, thumbnail_url: null, image_url: null, primary_color: null };
}

const t = (key: string) => key;

describe('mergeAiAssist with multi-slot items', () => {
  it('keeps a shirt under a suit already on the canvas', () => {
    const { merged, skipped } = mergeAiAssist([makeItem('1', 'suit')], [makeItem('2', 'shirt')]);
    expect(merged.map((i) => i.type)).toEqual(['shirt', 'suit']);
    expect(skipped).toHaveLength(0);
  });

  it.each([
    { name: 'trousers after a suit', canvas: [makeItem('1', 'suit')], suggestion: makeItem('2', 'pants'), count: 1, skippedId: '2' },
    { name: 'a suit after trousers', canvas: [makeItem('1', 'shirt'), makeItem('2', 'jeans')], suggestion: makeItem('3', 'suit'), count: 2, skippedId: '3' },
  ])('skips $name', ({ canvas, suggestion, count, skippedId }) => {
    const { merged, skipped } = mergeAiAssist(canvas, [suggestion]);
    expect(merged).toHaveLength(count);
    expect(skipped.map((entry) => entry.item.id)).toEqual([skippedId]);
  });

  it('skips a shirt when a dress is already on the canvas', () => {
    const { merged, skipped } = mergeAiAssist([makeItem('1', 'dress')], [makeItem('2', 'shirt')]);
    expect(merged).toHaveLength(1);
    expect(skipped[0].reason).toContain('base top');
  });
});

describe('computeWarnings', () => {
  it('does not ask for bottoms when a suit covers them', () => {
    const warnings = computeWarnings([makeItem('1', 'shirt'), makeItem('2', 'suit')], t);
    expect(warnings).not.toContain('warnings.noBottoms');
    expect(warnings).not.toContain('warnings.multipleBottoms');
  });

  it.each([['suit', 'pants'], ['dress', 'jeans']])('warns when %s is combined with %s', (fullBody, bottoms) => {
    const warnings = computeWarnings([makeItem('1', fullBody), makeItem('2', bottoms)], t);
    expect(warnings).toContain('warnings.multipleBottoms');
  });

  it.each([['shirt', 'warnings.noBottoms'], ['jeans', 'warnings.noTop']])('warns when %s lacks its other half', (type, warning) => {
    expect(computeWarnings([makeItem('1', type)], t)).toContain(warning);
  });
});
