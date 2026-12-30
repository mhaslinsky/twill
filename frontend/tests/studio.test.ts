import { describe, it, expect, vi, beforeEach } from 'vitest';

import { canonicalItemOrder, ITEM_ROLE, slotsForType } from '@/lib/studio/canonical-order';
import { computeWarnings } from '@/lib/studio/warnings';
import {
  studioReducer,
  INITIAL_STUDIO_STATE,
  type StudioItem,
} from '@/lib/studio/editor-state';
import { mergeAiAssist } from '@/lib/studio/ai-assist-merge';
import { saveDraft, loadDraft, clearDraft } from '@/lib/studio/draft-storage';
import { computeEditLoadPhase } from '@/lib/studio/edit-load';

function makeItem(id: string, type: string): StudioItem {
  return { id, type, name: `${type} item`, thumbnail_url: null, image_url: null, primary_color: null };
}

describe('canonicalItemOrder', () => {
  it('sorts known roles before unknown types', () => {
    const items = [
      makeItem('1', 'sneakers'),
      makeItem('2', 'jeans'),
      makeItem('3', 't-shirt'),
      makeItem('4', 'dress'),
      makeItem('5', 'suit'),
      makeItem('6', 'unknown-thing'),
      makeItem('7', 'shirt'),
    ];
    const sorted = canonicalItemOrder(items);
    expect(sorted.map((item) => item.type)).toEqual(['dress', 't-shirt', 'shirt', 'suit', 'jeans', 'sneakers', 'unknown-thing']);
  });

  it('preserves original order within the same role', () => {
    const items = [makeItem('a', 'hat'), makeItem('b', 'scarf'), makeItem('c', 'belt')];
    const sorted = canonicalItemOrder(items);
    expect(sorted.map((i) => i.id)).toEqual(['a', 'b', 'c']);
  });

  it('gives tights a separate slot from a skirt, dress, and socks', () => {
    expect(ITEM_ROLE.tights).toBe('legwear');
    expect(slotsForType('tights')).toEqual(['legwear']);
    for (const type of ['skirt', 'dress', 'socks']) {
      expect(slotsForType(type)).not.toContain('legwear');
    }
    const sorted = canonicalItemOrder([
      makeItem('1', 'socks'),
      makeItem('2', 'tights'),
      makeItem('3', 'skirt'),
    ]);
    expect(sorted.map((item) => item.type)).toEqual(['skirt', 'tights', 'socks']);
  });

  it('does not count tights as a bottom or a second bottom', () => {
    const t = (key: string) => key;
    expect(computeWarnings([makeItem('1', 'shirt'), makeItem('2', 'tights')], t))
      .toContain('warnings.noBottoms');
    expect(computeWarnings([makeItem('1', 'skirt'), makeItem('2', 'tights')], t))
      .not.toContain('warnings.multipleBottoms');
  });
});

describe('studioReducer', () => {
  it('sets name', () => {
    const state = studioReducer(INITIAL_STUDIO_STATE, { type: 'SET_NAME', name: 'My look' });
    expect(state.name).toBe('My look');
    expect(state.isDirty).toBe(true);
  });

  it('sets occasion', () => {
    const state = studioReducer(INITIAL_STUDIO_STATE, { type: 'SET_OCCASION', occasion: 'casual' });
    expect(state.occasion).toBe('casual');
  });

  it('replaces canvas', () => {
    const items = [makeItem('1', 'shirt'), makeItem('2', 'jeans')];
    const state = studioReducer(INITIAL_STUDIO_STATE, { type: 'REPLACE_CANVAS', items });
    expect(state.items).toHaveLength(2);
  });

  it('loads state without marking dirty', () => {
    const state = studioReducer(INITIAL_STUDIO_STATE, {
      type: 'LOAD',
      state: { name: 'Loaded', occasion: 'formal' },
    });
    expect(state.name).toBe('Loaded');
    expect(state.occasion).toBe('formal');
    expect(state.isDirty).toBe(false);
  });

});

describe('mergeAiAssist', () => {
  it('adds tights to an outfit with a skirt and socks', () => {
    const canvas = [makeItem('1', 'skirt'), makeItem('2', 'socks')];
    const { merged, skipped } = mergeAiAssist(canvas, [makeItem('3', 'tights')]);
    expect(merged.map((item) => item.type)).toEqual(['skirt', 'tights', 'socks']);
    expect(skipped).toHaveLength(0);
  });

  it('adds AI items in empty roles and multiple accessories', () => {
    const canvas = [makeItem('1', 'shirt'), makeItem('4', 'hat')];
    const aiItems = [makeItem('2', 'jeans'), makeItem('3', 'sneakers'), makeItem('5', 'scarf'), makeItem('6', 'belt')];
    const { merged, skipped } = mergeAiAssist(canvas, aiItems);
    expect(merged).toHaveLength(6);
    expect(merged.map((item) => item.id)).toEqual(expect.arrayContaining(['1', '2', '3', '4', '5', '6']));
    expect(skipped).toHaveLength(0);
  });

  it('skips AI items already present or conflicting with existing roles', () => {
    const canvas = [makeItem('1', 'shirt')];
    const aiItems = [makeItem('1', 'shirt'), makeItem('2', 't-shirt'), makeItem('3', 'jeans')];
    const { merged, skipped } = mergeAiAssist(canvas, aiItems);
    expect(merged).toHaveLength(2);
    expect(skipped).toHaveLength(1);
    expect(skipped[0].item.id).toBe('2');
    expect(skipped[0].reason).toContain('base top');
    const dress = mergeAiAssist([makeItem('1', 'dress')], [makeItem('2', 'shirt')]);
    expect(dress.merged).toHaveLength(1);
    expect(dress.skipped[0].reason).toContain('base top');
  });

  it('returns canonical order', () => {
    const canvas = [makeItem('1', 'sneakers')];
    const aiItems = [makeItem('2', 'shirt'), makeItem('3', 'jeans')];
    const { merged } = mergeAiAssist(canvas, aiItems);
    expect(merged[0].type).toBe('shirt');
    expect(merged[1].type).toBe('jeans');
    expect(merged[2].type).toBe('sneakers');
  });
});

describe('draft-storage', () => {
  let store: Record<string, string>;

  beforeEach(() => {
    store = {};
    const mockStorage = {
      getItem: vi.fn((key: string) => store[key] ?? null),
      setItem: vi.fn((key: string, value: string) => { store[key] = value; }),
      removeItem: vi.fn((key: string) => { delete store[key]; }),
    };
    Object.defineProperty(window, 'localStorage', { value: mockStorage, writable: true });
  });

  it('loads a draft after saving it', () => {
    expect(loadDraft('me')).toBeNull();
    saveDraft('me', { items: ['a', 'b'], name: 'My draft', occasion: 'casual' });
    const loaded = loadDraft('me');
    expect(loaded).not.toBeNull();
    expect(loaded!.items).toEqual(['a', 'b']);
    expect(loaded!.name).toBe('My draft');
    expect(loaded!.occasion).toBe('casual');
  });

  it('keeps each account its own draft', () => {
    saveDraft('me', { items: ['a'], name: '', occasion: null });
    expect(loadDraft('other')).toBeNull();
  });

  it('drops a draft that names no account', () => {
    store['studio_draft_v1'] = JSON.stringify({ items: ['a'], name: '', occasion: null, timestamp: Date.now() });
    expect(loadDraft('me')).toBeNull();
    expect(store['studio_draft_v1']).toBeUndefined();
  });

  it('clears draft', () => {
    saveDraft('me', { items: ['a'], name: '', occasion: null });
    clearDraft('me');
    expect(loadDraft('me')).toBeNull();
  });

  it('expired drafts return null', () => {
    saveDraft('me', { items: ['a'], name: '', occasion: null });
    const raw = JSON.parse(store['studio_draft_v2:me']);
    raw.timestamp = Date.now() - 25 * 60 * 60 * 1000;
    store['studio_draft_v2:me'] = JSON.stringify(raw);
    expect(loadDraft('me')).toBeNull();
  });
});

describe('computeEditLoadPhase', () => {
  it.each([
    { phase: 'ready', isLoading: false, isError: false, errorStatus: null, hasData: true, editLoaded: true },
    { phase: 'missing', isLoading: false, isError: true, errorStatus: 404, hasData: false, editLoaded: false },
    { phase: 'error', isLoading: false, isError: true, errorStatus: 500, hasData: false, editLoaded: false },
    { phase: 'loading', isLoading: true, isError: false, errorStatus: null, hasData: false, editLoaded: false },
  ])('returns $phase for the edit state', ({ phase, ...input }) => {
    expect(computeEditLoadPhase(input)).toBe(phase);
  });
});
