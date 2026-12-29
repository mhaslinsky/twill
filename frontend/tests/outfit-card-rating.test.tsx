import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { QueryClientProvider, QueryObserver, useQuery } from '@tanstack/react-query'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { NextIntlClientProvider } from 'next-intl'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { OutfitCardRating } from '@/components/outfits/outfit-card-rating'
import { LookSheet } from '@/components/look/day/look-sheet'
import { FeedbackDialog } from '@/components/feedback-dialog'
import { RatingProvider } from '@/components/outfits/rating-provider'
import { api } from '@/lib/api'
import { queryKeys } from '@/lib/hooks/query-keys'
import { acceptedRatingKey } from '@/lib/hooks/use-history'
import type { Outfit } from '@/lib/hooks/use-outfits'
import { toast } from 'sonner'
import { createQueryClient } from '@/lib/query-client'

vi.unmock('next-intl')
vi.mock('sonner', () => ({ toast: { error: vi.fn(), success: vi.fn() } }))
vi.mock('@/lib/hooks/use-user', () => ({ useUserToday: () => () => '2026-12-18' }))
vi.mock('@/lib/hooks/use-outfit-title', () => ({ useOutfitTitle: () => () => 'Blue look' }))
vi.mock('@/lib/hooks/use-translated-constants', () => ({
  useTypeLabel: () => (value: string) => value,
  useOccasionLabel: () => (value: string) => value,
  useRoleLabel: () => (value: string) => value,
  useWeatherConditionLabel: () => (value: string) => value,
}))

const LOCALES = ['de', 'en', 'fr', 'it', 'ja', 'ko', 'zh-CN', 'zh-TW']
const RATING_KEYS = ['rate', 'changeRating', 'clearRating', 'ratingError']

function messages(locale: string, namespace: string) {
  return JSON.parse(readFileSync(resolve(__dirname, '..', 'messages', locale, `${namespace}.json`), 'utf8'))
}

type CardOutfit = Outfit & { rating: number | null }

let record: CardOutfit
let requests: ReturnType<typeof vi.fn<(url: string, options?: RequestInit) => Promise<Response>>>

function unwornRecord(rating: number | null): CardOutfit {
  return {
    id: 'outfit-one', source: 'on_demand', occasion: 'casual', name: 'Blue look', scheduled_for: null,
    reasoning: null, highlights: null, card_image_url: null, unowned_item_ids: [], wear_count: 0,
    hidden_member_ids: [], items: [{ id: 'shirt', type: 'shirt', needs_wash: false }] as Outfit['items'],
    feedback: null, rating,
  }
}

function ListedCard() {
  const { data } = useQuery({
    queryKey: queryKeys.outfit('outfit-one'),
    queryFn: () => api.get<CardOutfit>('/outfit-records/outfit-one'),
  })
  return data ? <OutfitCardRating outfitId={data.id} rating={data.rating} /> : null
}

function mount(client = createQueryClient(), content: React.ReactNode = <ListedCard />) {
  const en = { outfits: messages('en', 'outfits'), common: messages('en', 'common'), suggest: messages('en', 'suggest') }
  return render(
    <NextIntlClientProvider locale="en" messages={en}>
      <QueryClientProvider client={client}><RatingProvider scope="list">{content}</RatingProvider></QueryClientProvider>
    </NextIntlClientProvider>,
  )
}

beforeEach(() => {
  vi.mocked(toast.error).mockClear()
  record = unwornRecord(null)
  requests = vi.fn(async (url: string, options: RequestInit = {}) => {
    if (url === '/api/v1/outfit-records/outfit-one') return Response.json(record)
    if (url === '/api/v1/outfits/outfit-one/rating' && options.method === 'PUT') {
      record = { ...record, rating: JSON.parse(String(options.body)).rating }
      return Response.json({ outfit_id: 'outfit-one', rating: record.rating, rated_at: null, never_at: null })
    }
    if (url === '/api/v1/outfits/outfit-one/feedback' && options.method === 'POST') return Response.json({ outfit_id: 'outfit-one' })
    throw new Error(`Unexpected request: ${url}`)
  })
  vi.stubGlobal('fetch', requests)
})

afterEach(() => vi.unstubAllGlobals())

const stars = () => screen.queryByRole('img', { name: /^Rated \d stars? out of/ })

describe('card Rate control', () => {
  it('closes the rating box on browser history navigation within the same path', async () => {
    mount()
    fireEvent.click(await screen.findByRole('button', { name: 'Rate' }))
    expect(screen.getByRole('dialog')).toBeVisible()
    act(() => window.dispatchEvent(new PopStateEvent('popstate')))
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('returns to the Look sheet after Skip', () => {
    mount(createQueryClient(), <LookSheet look={{ key: 'one', outfit: unwornRecord(null), rating: null }}
      disabled={false} onDismiss={vi.fn()} onClose={vi.fn()} onCloseAutoFocus={vi.fn()} />)
    fireEvent.click(screen.getByRole('button', { name: 'Rate' }))
    fireEvent.click(screen.getByRole('button', { name: 'Skip' }))
    expect(screen.getByRole('dialog', { name: 'Blue look' })).toBeVisible()
  })
  it('shows Rate and no stars on a card for an unrated outfit', async () => {
    mount()
    const rate = await screen.findByRole('button', { name: 'Rate' })
    expect(rate.closest('a')).toBeNull()
    expect(stars()).toBeNull()
  })

  it('rates an unworn outfit from its card and the card shows the new rating', async () => {
    mount()
    fireEvent.click(await screen.findByRole('button', { name: 'Rate' }))
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Rate 4 stars' }))
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Skip' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(requests).toHaveBeenCalledWith('/api/v1/outfits/outfit-one/rating', expect.objectContaining({
      method: 'PUT', body: JSON.stringify({ rating: 4 }),
    }))
    expect(await screen.findByRole('img', { name: 'Rated 4 stars out of 5' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Change rating' })).toBeInTheDocument()
  })

  const sent = (path: string) => requests.mock.calls.filter(([url, options]) => url.endsWith(path) && options?.method)
    .map(([, options]) => JSON.parse(String(options?.body)))

  it('keeps the accepted card rating until close and reads the server value when reopened', async () => {
    const client = createQueryClient()
    mount(client)
    fireEvent.click(await screen.findByRole('button', { name: 'Rate' }))
    fireEvent.click(screen.getByRole('button', { name: 'Rate 4 stars' }))
    await waitFor(() => expect(sent('/rating')).toEqual([{ rating: 4 }]))
    await waitFor(() => expect(client.isMutating()).toBe(0))
    expect(screen.getByRole('dialog', { name: 'Why 4 stars?' })).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: 'Skip' }))
    record = unwornRecord(2)
    await act(async () => { await client.invalidateQueries({ queryKey: queryKeys.outfit('outfit-one') }) })
    await screen.findByRole('img', { name: 'Rated 2 stars out of 5' })
    fireEvent.click(screen.getByRole('button', { name: 'Change rating' }))
    expect(screen.getByRole('dialog', { name: 'Why 2 stars?' })).toBeVisible()
  })

  function holdWrites(read: boolean) {
    let release = () => {}
    const held = new Promise<void>((resolve) => { release = resolve })
    const answer = requests.getMockImplementation()!
    requests.mockImplementation(async (url, options) => {
      if (url.endsWith('/rating') && JSON.parse(String(options?.body)).rating === 4 && !read) await held
      if (url.endsWith('/outfit-records/outfit-one') && record.rating === 4 && read) await held
      return answer(url, options)
    })
    return release
  }

  it('holds a pressed Save behind the real rating PUT and orders Add note after it', async () => {
    const release = holdWrites(false)
    const outfit = unwornRecord(null)
    const client = createQueryClient()
    const view = mount(client)
    fireEvent.click(await screen.findByRole('button', { name: 'Rate' }))
    fireEvent.click(screen.getByRole('button', { name: 'Rate 4 stars' }))
    await waitFor(() => expect(sent('/rating')).toEqual([{ rating: 4 }]))
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'First' } })
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Save' })) })
    expect(sent('/feedback')).toEqual([])
    view.unmount()
    mount(client, <FeedbackDialog outfit={outfit} open onClose={vi.fn()} />)
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Second' } })
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Submit' })) })
    try { expect(sent('/feedback')).toEqual([]) } finally { release() }
    await waitFor(() => expect(sent('/feedback')).toEqual([{ comment: 'First' }, { comment: 'Second' }]))
  })

  it.each([false, true])('reopens on the pending choice and lets the previous star win (read held: %s)', async (read) => {
    record = unwornRecord(2)
    const release = holdWrites(read)
    mount()
    fireEvent.click(await screen.findByRole('button', { name: 'Change rating' }))
    fireEvent.click(screen.getByRole('button', { name: 'Rate 4 stars' }))
    await waitFor(() => expect(sent('/rating')).toEqual([{ rating: 4 }]))
    if (read) await waitFor(() => expect(record.rating).toBe(4))
    expect(screen.getByRole('img', { name: 'Rated 4 stars out of 5', hidden: true })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Skip' }))
    fireEvent.click(screen.getByRole('button', { name: 'Change rating' }))
    const reopened = screen.getByRole('heading').textContent
    fireEvent.click(screen.getByRole('button', { name: 'Rate 2 stars' }))
    release()
    expect(reopened).toBe('Why 4 stars?')
    await waitFor(() => expect(sent('/rating')).toEqual([{ rating: 4 }, { rating: 2 }]))
    expect(record.rating).toBe(2)
  })

  it('keeps a successful write visible until a failed day read succeeds', async () => {
    const client = createQueryClient()
    const queryKey = queryKeys.daySuggestions.forDate('2026-12-18')
    const read = vi.fn().mockResolvedValueOnce([]).mockRejectedValueOnce(new Error('Read failed')).mockResolvedValue([])
    const observe = new QueryObserver(client, { queryKey, queryFn: read, retry: false })
    const unsubscribe = observe.subscribe(() => {})
    try {
      await waitFor(() => expect(observe.getCurrentResult().isSuccess).toBe(true))
      mount(client)
      fireEvent.click(await screen.findByRole('button', { name: 'Rate' }))
      fireEvent.click(screen.getByRole('button', { name: 'Rate 4 stars' }))
      await waitFor(() => expect(client.isMutating()).toBe(0))
      expect(client.getQueryData(acceptedRatingKey('outfit-one'))).toMatchObject({ rating: 4 })
      await act(async () => { await observe.refetch() })
      expect(client.getQueryData(acceptedRatingKey('outfit-one'))).toBeNull()
    } finally { unsubscribe() }
  })

  it('restores the first accepted rating when the next write fails during its read', async () => {
    record = unwornRecord(2)
    const release = holdWrites(true)
    const answer = requests.getMockImplementation()!
    requests.mockImplementation(async (url, options) =>
      url.endsWith('/rating') && JSON.parse(String(options?.body)).rating === 5
        ? new Response(null, { status: 500 }) : answer(url, options))
    mount()
    fireEvent.click(await screen.findByRole('button', { name: 'Change rating' }))
    fireEvent.click(screen.getByRole('button', { name: 'Rate 4 stars' }))
    await waitFor(() => expect(record.rating).toBe(4))
    fireEvent.click(screen.getByRole('button', { name: 'Rate 5 stars' }))
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith('Could not save rating'))
    const restored = screen.getByRole('heading').textContent
    release()
    expect(restored).toBe('Why 4 stars?')
  })

  it('starts the first note before the rating read settles and keeps a second Save behind it', async () => {
    const releaseRead = holdWrites(true)
    let releaseNote = () => {}
    const firstNote = new Promise<void>((resolve) => { releaseNote = resolve })
    const answer = requests.getMockImplementation()!
    requests.mockImplementation(async (url, options) => {
      if (url.endsWith('/feedback') && JSON.parse(String(options?.body)).comment === 'First') await firstNote
      return answer(url, options)
    })
    mount()
    fireEvent.click(await screen.findByRole('button', { name: 'Rate' }))
    fireEvent.click(screen.getByRole('button', { name: 'Rate 4 stars' }))
    await waitFor(() => expect(record.rating).toBe(4))
    const submit = (comment: string) => {
      fireEvent.change(screen.getByRole('textbox'), { target: { value: comment } })
      fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    }
    submit('First')
    let early: unknown
    try {
      await waitFor(() => expect(sent('/feedback')).toEqual([{ comment: 'First' }]), { timeout: 500 })
    } catch (error) { early = error }
    fireEvent.keyDown(screen.getByRole('textbox'), { key: 'Escape' })
    fireEvent.click(screen.getByRole('button', { name: 'Change rating' }))
    await act(async () => { submit('Second'); releaseRead() })
    try {
      await waitFor(() => expect(sent('/feedback')).toEqual([{ comment: 'First' }]))
      expect(early).toBeUndefined()
    } finally { releaseNote() }
    await waitFor(() => expect(sent('/feedback')).toEqual([{ comment: 'First' }, { comment: 'Second' }]))
  })

  it('saves the stars immediately and sends the comment separately', async () => {
    mount()
    fireEvent.click(await screen.findByRole('button', { name: 'Rate' }))
    const dialog = within(screen.getByRole('dialog'))
    expect(dialog.getByRole('button', { name: 'Save' })).toBeDisabled()
    fireEvent.click(dialog.getByRole('button', { name: 'Rate 4 stars' }))
    await waitFor(() => expect(sent('/rating')).toEqual([{ rating: 4 }]))
    fireEvent.change(dialog.getByRole('textbox'), { target: { value: ' Felt great ' } })
    fireEvent.click(dialog.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(sent('/rating')).toEqual([{ rating: 4 }])
    expect(sent('/feedback')).toEqual([{ comment: 'Felt great' }])
  })

  it('saves a comment alone and leaves the rating', async () => {
    record = unwornRecord(3)
    mount()
    fireEvent.click(await screen.findByRole('button', { name: 'Change rating' }))
    const dialog = within(screen.getByRole('dialog'))
    fireEvent.change(dialog.getByRole('textbox'), { target: { value: 'Too warm' } })
    fireEvent.click(dialog.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(sent('/feedback')).toEqual([{ comment: 'Too warm' }])
    expect(sent('/rating')).toEqual([])
  })

  it('keeps the comment when it fails and retries it without resending the rating', async () => {
    mount()
    fireEvent.click(await screen.findByRole('button', { name: 'Rate' }))
    const dialog = within(screen.getByRole('dialog'))
    fireEvent.click(dialog.getByRole('button', { name: 'Rate 4 stars' }))
    fireEvent.change(dialog.getByRole('textbox'), { target: { value: 'Felt great' } })
    const answer = requests.getMockImplementation() as (url: string, options?: RequestInit) => Promise<Response>
    requests.mockImplementation(async (url: string, options: RequestInit = {}) =>
      url.endsWith('/feedback') ? new Response(null, { status: 500 }) : answer(url, options))
    fireEvent.click(dialog.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(toast.error).toHaveBeenCalled())
    expect(toast.error).toHaveBeenCalledTimes(1)
    expect(dialog.getByRole('textbox')).toHaveValue('Felt great')
    expect(sent('/rating')).toEqual([{ rating: 4 }])
    requests.mockImplementation(answer)
    fireEvent.click(dialog.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(sent('/rating')).toEqual([{ rating: 4 }])
  })

  it('does not clear the rating while a comment is unsaved', async () => {
    record = unwornRecord(3)
    mount()
    fireEvent.click(await screen.findByRole('button', { name: 'Change rating' }))
    const dialog = within(screen.getByRole('dialog'))
    expect(dialog.getByRole('button', { name: 'Clear rating' })).toBeEnabled()
    fireEvent.change(dialog.getByRole('textbox'), { target: { value: 'Not sure' } })
    expect(dialog.getByRole('button', { name: 'Clear rating' })).toBeDisabled()
  })

  it('changes a rating from the card', async () => {
    record = unwornRecord(2)
    mount()
    expect(await screen.findByRole('img', { name: 'Rated 2 stars out of 5' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Change rating' }))
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Rate 5 stars' }))
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Skip' }))
    expect(await screen.findByRole('img', { name: 'Rated 5 stars out of 5' })).toBeInTheDocument()
  })

  it('clears a rating from the card and removes the stars', async () => {
    record = unwornRecord(3)
    mount()
    expect(await screen.findByRole('img', { name: 'Rated 3 stars out of 5' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Change rating' }))
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Clear rating' }))
    expect(await screen.findByRole('button', { name: 'Rate' })).toBeInTheDocument()
    expect(requests).toHaveBeenCalledWith('/api/v1/outfits/outfit-one/rating', expect.objectContaining({
      body: JSON.stringify({ rating: null }),
    }))
    await waitFor(() => expect(stars()).toBeNull())
  })

  it('keeps the dialog open and leaves the rating when the save fails', async () => {
    requests.mockImplementation(async (url: string, options: RequestInit = {}) => {
      if (options.method === 'PUT') return new Response(null, { status: 500 })
      if (url === '/api/v1/outfit-records/outfit-one') return Response.json(record)
      throw new Error(`Unexpected request: ${url}`)
    })
    mount()
    fireEvent.click(await screen.findByRole('button', { name: 'Rate' }))
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Rate 4 stars' }))
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith('Could not save rating'))
    expect(within(screen.getByRole('dialog')).getByRole('button', { name: 'Rate 4 stars' })).toBeEnabled()
    expect(screen.getByRole('dialog')).toBeInTheDocument()
    expect(stars()).toBeNull()
  })

  it('asks why when the outfit already has a rating', async () => {
    record = unwornRecord(2)
    mount()
    fireEvent.click(await screen.findByRole('button', { name: 'Change rating' }))
    expect(within(screen.getByRole('dialog')).getByRole('heading', { name: 'Why 2 stars?' })).toBeInTheDocument()
  })
})

describe('card rating strings', () => {
  it.each(LOCALES)('%s carries every card rating string', (locale) => {
    const cards = messages(locale, 'outfits').cards
    for (const key of RATING_KEYS) expect(typeof cards[key] === 'string' && cards[key].length > 0, key).toBe(true)
    const feedback = messages(locale, 'suggest').feedback
    for (const key of ['howDidItWork', 'overallRating', 'rateThisOutfit']) expect(feedback[key], key).toBeUndefined()
  })
})
