import { describe, it, expect, vi, beforeEach } from 'vitest'
import { act, renderHook, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query'
import React from 'react'
import { queryKeys } from '@/lib/hooks/query-keys'
import { api } from '@/lib/api'
import {
  useAddItemImage,
  useArchiveItem,
  useBulkCancelAnalysis,
  useBulkDeleteItems,
  useDeleteItem,
  useDeleteItemImage,
  useLogWash,
  useLogWear,
  useRemoveBackground,
  useReplaceItemImage,
  useRestoreItem,
  useRestoreOriginal,
  useRotateImage,
  useSetPrimaryImage,
  useUpdateItem,
} from '@/lib/hooks/use-items'
import {
  useAcceptOutfit,
  useBulkDeleteOutfits,
  useDeleteOutfit,
  useRejectOutfit,
  useSubmitFeedback,
} from '@/lib/hooks/use-outfits'
import { useSplitItem } from '@/lib/hooks/use-split'
import { useDismissDaySuggestion } from '@/lib/hooks/use-day-outfits'
import {
  useCreateStudioOutfit,
  useCreateWoreInstead,
  usePatchOutfit,
} from '@/lib/hooks/use-studio'
import { useLogDayWear } from '@/lib/hooks/use-day-outfits'
import { useAnswerClearOut, useUndoClearOut } from '@/lib/hooks/use-clear-out'

vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  api: {
    get: vi.fn().mockResolvedValue({}),
    post: vi.fn().mockResolvedValue({}),
    patch: vi.fn().mockResolvedValue({}),
    put: vi.fn().mockResolvedValue({}),
    delete: vi.fn().mockResolvedValue({}),
  },
}))

async function invalidatedKeys<V>(
  useHook: () => { mutateAsync: (vars: V) => Promise<unknown> },
  vars: V,
) {
  const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } })
  queryClient.setQueryData(queryKeys.outfitWearHistory, [])
  const spy = vi.spyOn(queryClient, 'invalidateQueries')
  const wrapper = ({ children }: { children: React.ReactNode }) =>
    React.createElement(QueryClientProvider, { client: queryClient }, children)
  const { result } = renderHook(useHook, { wrapper })
  await act(() => result.current.mutateAsync(vars))
  return {
    keys: spy.mock.calls.map(([filters]) => filters?.queryKey),
    historyInvalidated: queryClient.getQueryState(queryKeys.outfitWearHistory)?.isInvalidated,
  }
}

const ITEM_ONLY = [['items'], ['item', 'i1']]
// Everything that draws an outfit; the wears sit under the wear history key.
const VIEWS = [
  ['outfits'],
  queryKeys.outfitWearHistory,
  ['outfit'],
  queryKeys.daySuggestions.all,
  ['pendingOutfits'],
]
const PHOTO_CHANGE = [...ITEM_ONLY, ...VIEWS, ['familyOutfits'], ['learning'], ['analytics'], ['wear-history'], ['item-rules']]

// A deleted item leaves its outfits, so every view that draws them goes stale.
const ITEM_DELETED = [['items'], ['item-types'], ...PHOTO_CHANGE.slice(2)]
const OUTFIT_LISTS = [
  ['outfits'],
  queryKeys.outfitWearHistory,
  ['day-suggestions'],
  ['pendingOutfits'],
  ['analytics'],
]
const ITEM_WEAR = [['items'], ['item', 'i1'], ['wear-stats', 'i1'], ['wear-history', 'i1']]
const EVERY_ITEM_WEAR = [['items'], ['item'], ['wear-stats'], ['wear-history']]
const OUTFIT_AND_LISTS = [...OUTFIT_LISTS, ['outfit', 'o1']]

describe('mutation cache invalidation', () => {
  const file = new File(['x'], 'x.jpg', { type: 'image/jpeg' })

  beforeEach(() => {
    vi.mocked(fetch).mockResolvedValue({ ok: true, json: async () => ({}) } as Response)
  })

  it.each([
    ['useUpdateItem', () => invalidatedKeys(useUpdateItem, { id: 'i1', data: {} }), [...ITEM_ONLY, ...VIEWS, ['item-rules']]],
    [
      'useUpdateItem (name)',
      () => invalidatedKeys(useUpdateItem, { id: 'i1', data: { name: 'Renamed shirt' } }),
      [...ITEM_ONLY, ...VIEWS, ['item-rules']],
    ],
    ['useArchiveItem', () => invalidatedKeys(useArchiveItem, { id: 'i1' }), [['item-types'], ...PHOTO_CHANGE]],
    ['useRestoreItem', () => invalidatedKeys(useRestoreItem, 'i1'), [['item-types'], ...PHOTO_CHANGE, queryKeys.chatCardResult.all]],
    [
      'useSplitItem',
      () => invalidatedKeys(useSplitItem, { itemId: 'i1', boxes: [] }),
      [...ITEM_ONLY, ...VIEWS, ['tagging-progress'], ['item-rules']],
    ],
    ['useDeleteItem', () => invalidatedKeys(useDeleteItem, 'i1'), ITEM_DELETED],
    [
      'useBulkDeleteItems',
      () => {
        vi.mocked(api.post).mockResolvedValueOnce({ deleted_ids: ['i1'], deleted: 1, failed: 0, errors: [], failed_ids: [], archive_only: [], skipped_ids: [] })
        return invalidatedKeys(useBulkDeleteItems, { item_ids: ['i1'] })
      },
      ITEM_DELETED,
    ],
    [
      'useLogWear',
      () => invalidatedKeys(useLogWear, { id: 'i1' }),
      [...ITEM_WEAR, ...VIEWS],
    ],
    ['useAddItemImage', () => invalidatedKeys(useAddItemImage, { itemId: 'i1', file }), ITEM_ONLY],
    [
      'useDeleteItemImage',
      () => invalidatedKeys(useDeleteItemImage, { itemId: 'i1', imageId: 'm1', shown: 'photo.jpg' }),
      PHOTO_CHANGE,
    ],
    [
      'useSetPrimaryImage',
      () => invalidatedKeys(useSetPrimaryImage, { itemId: 'i1', imageId: 'm1' }),
      PHOTO_CHANGE,
    ],
    [
      'useLogWash',
      () => invalidatedKeys(useLogWash, { id: 'i1' }),
      [...ITEM_ONLY, ['wash-history', 'i1'], ...VIEWS],
    ],
    [
      'useRemoveBackground',
      () => invalidatedKeys(useRemoveBackground, { id: 'i1' }),
      [['items']],
    ],
    ['useRestoreOriginal', () => invalidatedKeys(useRestoreOriginal, 'i1'), PHOTO_CHANGE],
    [
      'useReplaceItemImage',
      () => invalidatedKeys(useReplaceItemImage, { itemId: 'i1', file }),
      PHOTO_CHANGE,
    ],
    [
      'useRotateImage',
      () => invalidatedKeys(useRotateImage, { id: 'i1', direction: 'cw' as const }),
      PHOTO_CHANGE,
    ],
    ['useAcceptOutfit', () => invalidatedKeys(useAcceptOutfit, 'o1'), OUTFIT_AND_LISTS],
    ['useRejectOutfit', () => invalidatedKeys(useRejectOutfit, 'o1'), OUTFIT_AND_LISTS],
    [
      'useSubmitFeedback (worn)',
      () => invalidatedKeys(useSubmitFeedback, { outfitId: 'o1', feedback: { worn: true } }),
      [...OUTFIT_AND_LISTS, ...EVERY_ITEM_WEAR],
    ],
    [
      'useCreateStudioOutfit',
      () => invalidatedKeys(useCreateStudioOutfit, { items: ['i1'], occasion: 'casual' }),
      [...VIEWS, ['analytics'], ['learning'], queryKeys.trips.all],
    ],
    [
      'useCreateStudioOutfit (worn)',
      () =>
        invalidatedKeys(useCreateStudioOutfit, {
          items: ['i1'],
          occasion: 'casual',
          mark_worn: true,
        }),
      [...VIEWS, ['analytics'], ['learning'], queryKeys.trips.all, ...EVERY_ITEM_WEAR],
    ],
    [
      'useCreateWoreInstead',
      () => invalidatedKeys(() => useCreateWoreInstead('o1'), { items: ['i1'] }),
      [...VIEWS, ['analytics'], ['learning'], ...EVERY_ITEM_WEAR],
    ],
    [
      'useLogDayWear',
      () => {
        vi.mocked(api.post).mockResolvedValueOnce({ id: 'o2' })
        return invalidatedKeys(useLogDayWear, { outfitId: 'o1', date: '2026-10-05' })
      },
      [...VIEWS, ['analytics'], ['learning'], ...EVERY_ITEM_WEAR],
    ],
    [
      'usePatchOutfit',
      () => {
        vi.mocked(api.patch).mockResolvedValueOnce({ id: 'o1' })
        return invalidatedKeys(usePatchOutfit, { id: 'o1', payload: { name: 'New outfit name', items: ['i1', 'i2'] } })
      },
      [...VIEWS, queryKeys.trips.all],
    ],
    [
      'useDismissDaySuggestion',
      () => invalidatedKeys(useDismissDaySuggestion, { suggestionId: 's1', action: 'never' as const }),
      [...VIEWS, ['learning'], queryKeys.trips.all],
    ],
    ['useDeleteOutfit', () => invalidatedKeys(useDeleteOutfit, { outfitId: 'o1', undoWears: false }), OUTFIT_LISTS],
    [
      'useDeleteOutfit (undoing its wears)',
      () => invalidatedKeys(useDeleteOutfit, { outfitId: 'o1', undoWears: true }),
      [...OUTFIT_LISTS, queryKeys.everyOutfit, ['items'], ['item'], ['wear-stats'], ['wear-history'], ['learning']],
    ],
    [
      'useBulkCancelAnalysis',
      () => invalidatedKeys(useBulkCancelAnalysis, { item_ids: ['i1'] }),
      [['items'], ['tagging-progress']],
    ],
    [
      'useBulkDeleteOutfits',
      () => invalidatedKeys(useBulkDeleteOutfits, { outfit_ids: ['o1'] }),
      OUTFIT_LISTS,
    ],
  ])('%s invalidates the same keys', async (_name, run, expected) => {
    const { keys, historyInvalidated } = await run()
    expect(historyInvalidated).toBe(expected.includes(queryKeys.outfitWearHistory))
    // Order does not matter; a missing or an extra refresh both fail.
    const distinct = (list: unknown[]) => Array.from(new Set(list.map((key) => JSON.stringify(key)))).sort()
    expect(distinct(keys)).toEqual(distinct(expected))
  })
})

const screenChanges = {
  answer: () => {
    const mutation = useAnswerClearOut()
    return () => mutation.mutateAsync({ id: 'i1', answer: { outcome: 'keep' } })
  },
  undo: () => {
    const mutation = useUndoClearOut()
    return () => mutation.mutateAsync({ item_id: 'i1', answered_at: '2026-03-04T12:00:00Z' })
  },
  restore: () => {
    const mutation = useRestoreItem()
    return () => mutation.mutateAsync('i1')
  },
}

it.each(Object.keys(screenChanges) as (keyof typeof screenChanges)[])(
  'refreshes the chat card after a screen %s',
  async (change) => {
    let undone = false
    vi.mocked(api.get).mockImplementation(async () => ({ undone }) as never)
    const save = async () => { undone = true; return {} as never }
    vi.mocked(api.put).mockImplementation(save)
    vi.mocked(api.delete).mockImplementation(save)
    vi.mocked(api.post).mockImplementation(save)
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const wrapper = ({ children }: { children: React.ReactNode }) =>
      React.createElement(QueryClientProvider, { client }, children)
    const { result, unmount } = renderHook(() => {
      const card = useQuery({
        queryKey: queryKeys.chatCardResult.card(7),
        queryFn: () => api.get<{ undone: boolean }>('/chats/cards/7/result'),
        staleTime: Infinity,
      })
      return { card, change: screenChanges[change]() }
    }, { wrapper })
    await waitFor(() => expect(result.current.card.data?.undone).toBe(false))
    await act(async () => { await result.current.change() })
    expect(client.getQueryData<{ undone: boolean }>(queryKeys.chatCardResult.card(7))?.undone).toBe(true)
    unmount()
    client.clear()
  },
)
