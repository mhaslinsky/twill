// @vitest-environment node
import { describe, expect, it } from 'vitest'
import {
  applyItemEdits,
  colorsFrom,
  diffTags,
  draftFromTags,
  primaryColorOf,
  primaryColorOfItem,
  subtypeAfterTypeChange,
} from '@/lib/tag-edits'
import type { Item, ItemTags } from '@/lib/types'

const tags: ItemTags = {
  colors: ['navy', 'white'],
  primary_color: 'navy',
  pattern: 'striped',
  material: 'cotton',
  formality: 'casual',
  fit: 'slim',
  style: ['preppy'],
  season: ['spring', 'summer'],
}

describe('draftFromTags', () => {
  it('copies the tags and lists the colours after the displayed primary', () => {
    expect(draftFromTags(tags)).toEqual({
      pattern: 'striped',
      material: 'cotton',
      formality: 'casual',
      fit: 'slim',
      leg_length: null,
      sock_height: null,
      style: ['preppy'],
      season: ['spring', 'summer'],
      extraColors: ['white'],
    })
    expect(draftFromTags({ ...tags, colors: ['black', 'white'], primary_color: 'black' }, 'navy').extraColors)
      .toEqual(['black', 'white'])
  })

  it('handles an item with no tags yet', () => {
    expect(draftFromTags({ colors: [], style: [], season: [] })).toEqual({
      pattern: null,
      material: null,
      formality: null,
      fit: null,
      leg_length: null,
      sock_height: null,
      style: [],
      season: [],
      extraColors: [],
    })
  })

  it('does not share its lists with the item', () => {
    const draft = draftFromTags(tags)
    draft.style.push('sporty')
    expect(tags.style).toEqual(['preppy'])
  })

})

describe('primaryColorOfItem', () => {
  it('falls back to the tags when the column is empty', () => {
    const item = { primary_color: null, tags: { colors: ['red', 'blue'], style: [], season: [] } }
    expect(primaryColorOfItem(item as unknown as Item)).toBe('red')
    expect(primaryColorOf(item.tags)).toBe('red')
  })

})

describe('colorsFrom', () => {
  it('puts the primary first and drops repeats when present', () => {
    expect(colorsFrom('navy', ['white', 'navy', 'white'])).toEqual(['navy', 'white'])
    expect(colorsFrom(undefined, ['white'])).toEqual(['white'])
  })
})

describe('diffTags', () => {
  it('reports only the keys that changed', () => {
    expect(diffTags(tags, draftFromTags(tags), 'navy')).toEqual({})
    const draft = { ...draftFromTags(tags), pattern: 'plaid', fit: 'relaxed' }
    expect(diffTags(tags, draft, 'navy')).toEqual({ pattern: 'plaid', fit: 'relaxed' })
  })

  it('uses null to clear a tag', () => {
    const draft = { ...draftFromTags(tags), material: null }
    expect(diffTags(tags, draft, 'navy')).toEqual({ material: null })
  })

  it('reports a changed list in full, including emptying it', () => {
    const draft = { ...draftFromTags(tags), style: ['preppy', 'classic'], season: [] as string[] }
    expect(diffTags(tags, draft, 'navy')).toEqual({ style: ['preppy', 'classic'], season: [] })
  })

  it('does not treat a style or season list in a different order as a change', () => {
    const draft = { ...draftFromTags(tags), season: ['summer', 'spring'] }
    expect(diffTags(tags, draft, 'navy')).toEqual({})
  })


  it('leaves a primary-only change to the primary colour field', () => {
    // The server puts the new primary at the front of the list it holds when the save lands.
    expect(diffTags(tags, draftFromTags(tags), 'red')).toEqual({})
    const draft = { ...draftFromTags(tags), extraColors: ['navy', 'white'] }
    expect(diffTags(tags, draft, 'navy').colors).toBeUndefined()
  })

  it('sends the whole list when secondary colours change', () => {
    const draft = { ...draftFromTags(tags), extraColors: ['white', 'red'] }
    expect(diffTags(tags, draft, 'black')).toEqual({ colors: ['black', 'white', 'red'] })
    const base = { colors: ['navy'], primary_color: 'navy', style: [], season: [] }
    expect(diffTags(base, { ...draftFromTags(base), extraColors: ['white'] }, 'navy')).toEqual({ colors: ['navy', 'white'] })
    expect(diffTags(tags, { ...draftFromTags(tags), extraColors: [] }, 'navy')).toEqual({ colors: ['navy'] })
  })

  it('sends no colour change for untouched items with different primary sources', () => {
    const base = { colors: ['red', 'blue'], style: [], season: [] }
    expect(diffTags(base, draftFromTags(base, 'red'), 'red', 'red')).toEqual({})
    const disagreeing = { colors: ['black', 'white'], primary_color: 'black', style: [], season: [] }
    expect(diffTags(disagreeing, draftFromTags(disagreeing, 'navy'), 'navy', 'navy')).toEqual({})
    const empty = { colors: [], style: [], season: [] }
    expect(diffTags(empty, draftFromTags(empty), 'navy', 'navy')).toEqual({})
  })

  it('keeps colours past the third', () => {
    const base = { colors: ['navy', 'white', 'red', 'gold'], primary_color: 'navy', style: [], season: [] }
    const draft = draftFromTags(base)
    draft.extraColors[0] = 'green'
    expect(diffTags(base, draft, 'navy').colors).toEqual(['navy', 'green', 'red', 'gold'])
  })

})

describe('applyItemEdits', () => {
  const item = {
    id: 'i1',
    type: 'shirt',
    name: 'Oxford',
    colors: ['navy', 'white'],
    primary_color: 'navy',
    pattern: 'striped',
    tags: { ...tags, size: 'M' },
  } as unknown as Item

  it('changes plain fields and leaves tags alone when none were edited', () => {
    const next = applyItemEdits(item, { name: 'Blue oxford' })
    expect(next.name).toBe('Blue oxford')
    expect(next.tags).toEqual(item.tags)
  })

  it('merges edited tags into the existing ones instead of replacing them', () => {
    const next = applyItemEdits(item, { tags: { fit: 'relaxed' } })
    expect(next.tags).toEqual({ ...item.tags, fit: 'relaxed' })
    expect(next.tags.size).toBe('M')
  })

  it('removes a cleared tag from the tags and the item', () => {
    const next = applyItemEdits(item, { tags: { pattern: null } })
    expect('pattern' in next.tags).toBe(false)
    expect((next as unknown as Record<string, unknown>).pattern).toBeUndefined()
  })

  it('mirrors edited colours onto the item', () => {
    const next = applyItemEdits(item, { tags: { colors: ['red'], primary_color: 'red' } })
    expect(next.colors).toEqual(['red'])
    expect(next.primary_color).toBe('red')
  })

  it('does not modify the item it was given', () => {
    const before = JSON.stringify(item)
    applyItemEdits(item, { name: 'x', tags: { pattern: null, style: ['a'] } })
    expect(JSON.stringify(item)).toBe(before)
  })
})

describe('subtypeAfterTypeChange', () => {
  it('keeps a subtype that belongs to the new type', () => {
    expect(subtypeAfterTypeChange('shirt', 'button-down')).toBe('button-down')
    expect(subtypeAfterTypeChange('socks', 'ankle')).toBe('ankle')
    expect(subtypeAfterTypeChange('boots', 'ankle')).toBe('ankle')
    expect(subtypeAfterTypeChange('socks', 'dress')).toBe('dress')
    expect(subtypeAfterTypeChange('jacket', 'puffer')).toBe('puffer')
    expect(subtypeAfterTypeChange('coat', 'puffer')).toBe('puffer')
    expect(subtypeAfterTypeChange('vest', 'puffer')).toBe('puffer')
  })

  it('drops a subtype that belongs to a different type', () => {
    expect(subtypeAfterTypeChange('t-shirt', 'button-down')).toBe('')
    expect(subtypeAfterTypeChange('dress', 'button-down')).toBe('')
    expect(subtypeAfterTypeChange('leggings', 'leggings')).toBe('')
    expect(subtypeAfterTypeChange('sneakers', 'heels')).toBe('')
    expect(subtypeAfterTypeChange('shoes', 'Flats')).toBe('')
    expect(subtypeAfterTypeChange('coat', 'waistcoat')).toBe('')
    expect(subtypeAfterTypeChange('cardigan', 'Sweater vest')).toBe('')
    expect(subtypeAfterTypeChange('t-shirt', ' Button Down ')).toBe('')
  })

  it('keeps free text the app has no list for', () => {
    expect(subtypeAfterTypeChange('shirt', 'Italian collar')).toBe('Italian collar')
  })

})
