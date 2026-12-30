import { expect, it } from 'vitest'
import { isWornSuggestion, type CalendarSuggestion, type WearEntry } from '@/lib/hooks/use-wears'

const suggestion = (id: string, pieces: string[], status = 'skipped') => ({
  id, outfit_id: 'look', suggested_for: '2026-10-15', occasion: 'casual', status, origin: 'on_demand',
  proposed_items: pieces.map((item_id, position) => ({ item_id, position, layer_type: null })),
}) as CalendarSuggestion
const wear = (pieces: string[], suggestion_id: string | null, swapped_suggestion_id: string | null = null) => ({
  wear_id: 'wear', local_date: '2026-10-15', suggestion_id, swapped_suggestion_id,
  outfit: { id: 'look', items: pieces.map((id) => ({ id })) },
}) as unknown as WearEntry

it('identifies worn suggestions by their wear or status', () => {
  expect(isWornSuggestion(suggestion('one', ['shirt', 'gone']), [wear(['shirt'], 'one')])).toBe(true)
  expect(isWornSuggestion(suggestion('one', ['shirt', 'red']), [wear(['shirt', 'blue'], 'one')])).toBe(true)
  expect(isWornSuggestion(suggestion('two', ['shirt', 'blue']), [wear(['shirt', 'red'], 'one')])).toBe(false)
  expect(isWornSuggestion(suggestion('one', ['shirt'], 'swapped'), [wear(['coat'], 'two', 'one')])).toBe(true)
  expect(isWornSuggestion(suggestion('one', ['shirt']), [wear(['shirt'], null)])).toBe(false)
})

it('recognizes an old worn row with no wear record', () => {
  expect(isWornSuggestion(suggestion('one', ['shirt'], 'worn'), [])).toBe(true)
})
