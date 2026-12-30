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

  it('skips trousers when a suit is already on the canvas', () => {
    const { merged, skipped } = mergeAiAssist([makeItem('1', 'suit')], [makeItem('2', 'pants')]);
    expect(merged).toHaveLength(1);
    expect(skipped.map((s) => s.item.id)).toEqual(['2']);
  });

  it('skips a suit when the canvas already has trousers', () => {
    const { merged, skipped } = mergeAiAssist(
      [makeItem('1', 'shirt'), makeItem('2', 'jeans')],
      [makeItem('3', 'suit')]
    );
    expect(merged).toHaveLength(2);
    expect(skipped.map((s) => s.item.id)).toEqual(['3']);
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
