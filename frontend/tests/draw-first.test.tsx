import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, renderHook } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import { useOutfitPreview } from '@/lib/hooks/use-outfit-preview'

it('sends the note and pose of a first drawing without calling it a redraw', async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  vi.mocked(fetch).mockReset().mockImplementation(async (_url, options) => {
    const drawn = options?.method === 'POST'
    return { ok: drawn, status: drawn ? 200 : 404, json: async () => (drawn ? { image_url: '/ai.jpg', medium_url: '/m.jpg' } : { detail: 'NO_PREVIEW' }) } as Response
  })
  const { result } = renderHook(() => useOutfitPreview('one'), {
    wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  })
  await act(async () => { await result.current.draw(false, 'Longer hem', undefined, 'power') })
  expect(fetch).toHaveBeenCalledWith('/api/v1/outfits/one/preview', expect.objectContaining({ method: 'POST', body: JSON.stringify({ note: 'Longer hem', pose: 'power' }) }))
})
