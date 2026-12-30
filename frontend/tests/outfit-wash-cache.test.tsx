import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, renderHook } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { api } from '@/lib/api'
import { queryKeys } from '@/lib/hooks/query-keys'
import { useLogWash, useLogWear, useUpdateItem } from '@/lib/hooks/use-items'

vi.mock('@/lib/api', () => ({
  api: { get: vi.fn(), post: vi.fn(), patch: vi.fn() },
  setAccessToken: vi.fn(),
}))

afterEach(() => {
  vi.mocked(api.get).mockReset()
})

describe('wash outfit caches', () => {
  it.each(['wash', 'wear', 'update'] as const)('invalidates outfit lists and calendar after %s', async operation => {
    vi.mocked(api.post).mockResolvedValue({})
    const client = new QueryClient({ defaultOptions: { mutations: { retry: false } } })
    const spy = vi.spyOn(client, 'invalidateQueries')
    const { result } = renderHook(() => ({ wash: useLogWash(), wear: useLogWear(), update: useUpdateItem() }), {
      wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
    })
    if (operation === 'update') {
      await act(() => result.current.update.mutateAsync({ id: 'item', data: { needs_wash: true } }))
    } else {
      await act(() => result.current[operation].mutateAsync({ id: 'item' }))
    }
    expect(spy).toHaveBeenCalledWith({ queryKey: queryKeys.outfits.all })
    expect(spy).toHaveBeenCalledWith({ queryKey: queryKeys.outfitWearHistory })
  })
})
