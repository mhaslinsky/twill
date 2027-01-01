import { useSyncExternalStore } from 'react'
import { QueryClientProvider } from '@tanstack/react-query'
import { act, fireEvent, render, renderHook, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import PlanPage from '@/app/dashboard/plan/page'
import { ChatOutfitCard } from '@/components/chat-outfit-card'
import { ChatLogCard } from '@/components/chat-log-card'
import { ChatOutfitActionCard } from '@/components/chat-outfit-action-card'
import { ApiError } from '@/lib/api'
import { queryKeys } from '@/lib/hooks/query-keys'
import { useBulkDeleteItems, useDeleteItem } from '@/lib/hooks/use-items'
import { createQueryClient } from '@/lib/query-client'
import { sessionMock } from './setup'

type Row = { id: string; origin: string; status: string; occasion?: string; suggested_for: string; outfit: { id: string; name: string } }

const state = vi.hoisted(() => ({
  rows: [] as Row[],
  records: [] as Record<string, unknown>[],
  fail: [] as string[],
  deleted: false,
  perDay: undefined as number | undefined,
  profile: null as Promise<void> | null,
  preferences: null as Promise<void> | null,
  cardResult: null as Record<string, unknown> | null,
  // Keeps the next read of a day waiting, with the rows of when it was asked.
  hold: null as Promise<void> | null,
  get: vi.fn(),
  post: vi.fn(),
  toast: vi.fn(),
  heard: new Set<() => void>(),
}))

vi.mock('sonner', () => ({ toast: { error: state.toast, success: state.toast } }))
vi.mock('next/image', () => ({ default: ({ fill, unoptimized, ...props }: any) => <img {...props} /> }))
vi.mock('next/navigation', () => {
  const go = (change: 'pushState' | 'replaceState') => (address: string) => {
    window.history[change]({}, '', address)
    state.heard.forEach((hear) => hear())
  }
  const router = { push: go('pushState'), replace: go('replaceState') }
  const listen = (hear: () => void) => {
    state.heard.add(hear)
    window.addEventListener('popstate', hear)
    return () => { state.heard.delete(hear); window.removeEventListener('popstate', hear) }
  }
  return {
    useRouter: () => router,
    useSearchParams: () => new URLSearchParams(useSyncExternalStore(listen, () => window.location.search)),
  }
})
vi.mock('next-intl', () => ({
  useLocale: () => 'en',
  useTranslations: () => Object.assign(
    (key: string, values?: object) => (values ? `${key} ${Object.values(values).join(' ')}` : key),
    { has: () => true },
  ),
}))
vi.mock('@/lib/api', async (original) => {
  const actual = await original<typeof import('@/lib/api')>()
  return {
    ...actual,
    api: {
      get: async (path: string, options: { params: Record<string, string> }) => {
        state.get(path, options?.params)
        if (path.startsWith('/chats/cards/') && path.endsWith('/result')) return state.cardResult
        if (path === '/users/me') {
          await state.profile
          return { timezone: 'America/New_York' }
        }
        if (path === '/users/me/preferences') {
          await state.preferences
          return { default_occasion: 'office', options_per_day: state.perDay }
        }
        if (path === '/items') return { items: [piece('other'), piece('card')], total: 2, has_more: false }
        if (path === '/items/card-shirt' && !state.deleted) return piece('card')
        if (path === '/items/archived-shirt') return { ...piece('archived'), is_archived: true }
        if (path === '/items/unowned-shirt') return piece('unowned')
        if (path === '/considering/unowned-shirt') return { state: 'considering', item: piece('unowned') }
        if (state.fail.includes(path)) throw new actual.ApiError('Down', 400, {})
        // The day alone names a planned outfit once, plans first; a range has every row, the oldest first.
        if (path === '/suggestions' && state.hold) {
          const [held, rows] = [state.hold, state.rows]
          state.hold = null
          await held
          return rows
        }
        if (path === '/suggestions' && options.params.date_from) return state.rows.filter((row) => row.suggested_for === options.params.date_from).reverse()
        if (path === '/suggestions') {
          const plans = new Set(state.rows.filter((row) => row.origin === 'manual').map((row) => row.outfit.id))
          return state.rows.filter((row, index) => row.suggested_for === options.params.date && (!plans.has(row.outfit.id) || index === state.rows.findIndex((other) => other.outfit.id === row.outfit.id)))
        }
        if (path === '/outfit-records') {
          const { is_lookbook: saved, search = '', page } = options.params
          const found = state.records.filter((record) => (!saved || record.ready) && String(record.name).includes(search))
          const start = Number(page) - 1
          return saved
            ? { outfits: found, total: found.length, page: 1, has_more: false }
            : { outfits: found.slice(start * 3, start * 3 + 3), total: found.length, page: Number(page), has_more: start * 3 + 3 < found.length }
        }
        throw new actual.ApiError('Unknown', 404, {})
      },
      post: (...args: unknown[]) => state.post(...args),
      delete: async () => { state.deleted = true },
    },
  }
})

const piece = (id: string, needsWash = false) => ({ id: `${id}-shirt`, name: `${id} shirt`, type: 'shirt', thumbnail_url: `/${id}.webp`, needs_wash: needsWash })
const row = (id: string, origin: string, date: string): Row => {
  const outfit = { id, name: id, occasion: 'casual', items: [piece(id)] }
  return { id: `s-${id}`, outfit_id: id, origin, status: 'suggested', suggested_for: date, proposed_items: [], outfit, outfit_rating: null } as Row
}
const record = (name: string, extra: object = {}) => ({
  id: name, name, occasion: 'casual', card_image_url: null, pieces: [piece(name)], rating: null, wears: [], unowned_item_ids: [], never_at: null, ready: false, ...extra,
})
const TOMORROW = '2026-12-23'
const answers = async (path: string, body?: { outfit_id: string; date: string }) => {
  if (path === '/suggestions/plan') {
    state.rows = [row(body!.outfit_id, 'manual', body!.date), ...state.rows.filter((other) => other.origin !== 'manual' && other.outfit.id !== body!.outfit_id)]
    return state.rows[0]
  }
  state.rows = state.rows.filter((other) => path !== `/suggestions/${other.id}/skip`)
  return {}
}

const show = (query = `?date=${TOMORROW}`) => {
  window.history.pushState({}, '', `/dashboard/plan${query}`)
  const client = createQueryClient()
  return { client, ...render(<QueryClientProvider client={client}><PlanPage /></QueryClientProvider>) }
}
const title = (name: string) => screen.findByRole('heading', { level: 1, name })
const region = (name: string) => screen.findByRole('region', { name })
const planned = () => region('planned')
const tile = async (name: string) => (await screen.findByRole('link', { name })).closest('li') as HTMLElement
const planButton = async (name: string) => within(await tile(name)).getByRole('button')
/** The button once it can be pressed: the day has been read and nothing is on its way. */
const ready = async (name: string) => {
  await waitFor(async () => expect(await planButton(name)).not.toHaveAttribute('aria-disabled'))
  return planButton(name)
}
const later = () => {
  let open = () => {}
  const wait = new Promise<void>((resolve) => { open = resolve })
  return { wait, open: () => open() }
}
const searched = () => state.get.mock.calls.map(([, params]) => params?.search)
/** Types, and steps the clock over the rest after the last key and on until `shown` holds. */
const search = async (words: string, shown: () => void) => {
  vi.useFakeTimers({ toFake: ['Date', 'setTimeout', 'clearTimeout'], now: Date.now() })
  fireEvent.change(screen.getByRole('searchbox', { name: 'search' }), { target: { value: words } })
  await act(() => vi.advanceTimersByTimeAsync(299))
  expect(searched()).not.toContain(words)
  await act(() => vi.advanceTimersByTimeAsync(1))
  expect(searched()).toContain(words)
  // React Query passes its answers on through timers too.
  await vi.waitFor(async () => {
    await act(() => vi.advanceTimersByTimeAsync(0))
    shown()
  })
  const now = Date.now()
  vi.useRealTimers()
  vi.useFakeTimers({ toFake: ['Date'], now })
}
const posted = () => state.post.mock.calls.map(([path]) => path)
const refused = (status: number, code?: string) => new ApiError('Refused', status, { detail: { error_code: code } })

beforeEach(() => {
  // 10 PM on Dec 22 in New York, already Dec 23 in UTC.
  vi.useFakeTimers({ toFake: ['Date'] })
  vi.setSystemTime(new Date('2026-12-23T03:00:00Z'))
  state.perDay = undefined
  sessionMock.status = 'authenticated'
  window.localStorage.clear()
  state.rows = [row('Idea', 'on_demand', TOMORROW)]
  state.records = [record('Blue day'), record('Ready look', { ready: true })]
  state.fail = []
  state.deleted = false
  state.profile = null
  state.preferences = null
  state.cardResult = null
  state.hold = null
  state.get.mockReset()
  state.toast.mockReset()
  state.post.mockReset().mockImplementation(answers)
})
afterEach(() => {
  vi.useRealTimers()
  sessionMock.status = 'unauthenticated'
})

it('keeps the washed question open during undo and does not undo an earlier wear', async () => {
  const pending = later()
  state.cardResult = { kind: 'wear', outfit_id: 'outfit', wear_id: 'wear', day: TOMORROW, undone: false, already_logged: false }
  state.post.mockImplementationOnce(async () => {
    await pending.wait
    throw new ApiError('Washed', 409, { detail: { error_code: 'WASH_SINCE_WEAR', items: [{ id: 'card-shirt', name: 'card shirt', washed_at: TOMORROW }] } })
  })
  state.post.mockImplementationOnce(async () => {
    state.cardResult = { ...state.cardResult, undone: true }
    return { learning_stale: false }
  })
  const card = { version: 1 as const, kind: 'wear' as const, day: TOMORROW, piece_ids: ['card-shirt'] }
  const client = createQueryClient()
  const view = render(<QueryClientProvider client={client}><ChatLogCard id={42} card={card} onClose={() => {}} /></QueryClientProvider>)
  const undo = await screen.findByRole('button', { name: /undoWearOn/ })
  fireEvent.click(undo)
  await waitFor(() => expect(client.isMutating()).toBe(1))
  view.rerender(<QueryClientProvider client={client}><ChatLogCard id={42} card={card} onClose={() => {}} /></QueryClientProvider>)
  await act(async () => pending.open())
  await waitFor(() => expect(client.isMutating()).toBe(0))
  expect(screen.getByRole('dialog')).toHaveTextContent('card shirt')
  fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'confirm' }))
  await waitFor(() => expect(client.isMutating()).toBe(0))
  expect(await screen.findByText('wearUndone')).toBeInTheDocument()
  expect(screen.queryByRole('button', { name: /undoWearOn/ })).not.toBeInTheDocument()
  await waitFor(() => expect(client.isFetching()).toBe(0))
  view.unmount()
  client.getMutationCache().clear()
  const reopened = render(<QueryClientProvider client={client}><ChatLogCard id={42} card={card} onClose={() => {}} /></QueryClientProvider>)
  expect(screen.getByText('wearUndone')).toBeInTheDocument()
  reopened.unmount()
  state.cardResult = { kind: 'wear', outfit_id: 'outfit', wear_id: 'earlier', day: TOMORROW, undone: false, already_logged: true }
  render(<QueryClientProvider client={createQueryClient()}><ChatLogCard id={43} card={card} onClose={() => {}} /></QueryClientProvider>)
  await screen.findByRole('link', { name: 'wearLogged' })
  expect(screen.queryByRole('button', { name: /undoWearOn/ })).not.toBeInTheDocument()
})

it('does not offer to log a card with a deleted piece', async () => {
  state.deleted = true
  state.cardResult = { result: null, day_logged: false }
  const card = { version: 1 as const, kind: 'wash' as const, piece_ids: ['card-shirt'] }
  const client = createQueryClient()
  render(<QueryClientProvider client={client}><ChatLogCard id={42} card={card} onClose={() => {}} /></QueryClientProvider>)
  await waitFor(() => expect(state.get).toHaveBeenCalledWith('/items/card-shirt', undefined))
  await waitFor(() => expect(client.isFetching()).toBe(0))
  expect(screen.getByText('pieceGone')).toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'logWash' })).toBeDisabled()
})

it('opens the outfit returned by a piece change after reloading the card', async () => {
  state.cardResult = { kind: 'outfit_action', action: 'change_pieces', outfit_id: 'new-outfit' }
  const card = {
    version: 1 as const, kind: 'outfit_action' as const, outfit_id: 'old-outfit',
    piece_ids: ['card-shirt'], separates: true,
    action: { kind: 'change_pieces' as const, outfit_id: 'old-outfit', piece_ids: ['card-shirt'], name: 'Lunch' },
  }
  render(<QueryClientProvider client={createQueryClient()}><ChatOutfitActionCard id={42} card={card} onClose={() => {}} /></QueryClientProvider>)
  await screen.findByText('savedSeparately')
  expect(screen.getByRole('link')).toHaveAttribute('href', '/dashboard/outfits/new-outfit')
})

it('shows the matching outfit name and link after reloading a piece change', async () => {
  state.cardResult = { kind: 'outfit_action', action: 'change_pieces', outfit_id: 'matched', matched_outfit: true, matched_name: 'Other' }
  const card = {
    version: 1 as const, kind: 'outfit_action' as const, outfit_id: 'old',
    piece_ids: ['card-shirt'], separates: true, old_name: 'Dinner',
    action: { kind: 'change_pieces' as const, outfit_id: 'old', piece_ids: ['card-shirt'], name: 'Lunch' },
  }
  render(<QueryClientProvider client={createQueryClient()}><ChatOutfitActionCard id={42} card={card} onClose={() => {}} /></QueryClientProvider>)
  await screen.findByText('matchedOutfit')
  expect(screen.getByText('oldName Other')).toBeInTheDocument()
  expect(screen.queryByText('newName Lunch')).not.toBeInTheDocument()
  expect(screen.getByRole('link')).toHaveAttribute('href', '/dashboard/outfits/matched')
})

it.each(['log', 'undo'] as const)('reads the card result again after %s returns 409', async (action) => {
  state.cardResult = action === 'log'
    ? { result: null }
    : { kind: 'outfit_action', action: 'not_today', undone: false }
  state.post.mockImplementationOnce(async () => {
    state.cardResult = { kind: 'outfit_action', action: 'not_today', undone: action === 'undo' }
    throw refused(409)
  })
  const card = {
    version: 1 as const,
    kind: 'outfit_action' as const,
    outfit_id: 'outfit',
    piece_ids: ['card-shirt'],
    action: { kind: 'not_today' as const, suggestion_id: 'suggestion', day: TOMORROW },
  }
  render(
    <QueryClientProvider client={createQueryClient()}>
      <ChatOutfitActionCard id={42} card={card} onClose={() => {}} />
    </QueryClientProvider>,
  )
  const button = await screen.findByRole('button', { name: action === 'log' ? 'confirm' : 'undo' })
  await waitFor(() => expect(button).toBeEnabled())
  fireEvent.click(button)
  if (action === 'log') {
    expect(await screen.findByRole('button', { name: 'undo' })).toBeInTheDocument()
  } else {
    await waitFor(() => expect(screen.queryByRole('button', { name: 'undo' })).not.toBeInTheDocument())
  }
})

it('keeps a chat card planned after reopening and enables it when the plan changes', async () => {
  state.rows = []
  const pending = later()
  const plannedRow = { ...row('Blue', 'manual', TOMORROW), proposed_items: [{ item_id: 'card-shirt' }] }
  state.post.mockImplementation(async () => {
    await pending.wait
    state.rows = [plannedRow]
    return plannedRow
  })
  const card = { version: 1 as const, kind: 'outfit' as const, day: TOMORROW, name: 'Blue', reason: 'For the day', piece_ids: ['card-shirt'] }
  const firstClient = createQueryClient()
  const first = render(<QueryClientProvider client={firstClient}><ChatOutfitCard id={42} card={card} onClose={() => {}} /></QueryClientProvider>)
  await screen.findByText('card shirt')
  expect(screen.queryByText('other shirt')).not.toBeInTheDocument()
  const button = await screen.findByRole('button')
  await waitFor(() => expect(button).toBeEnabled())
  fireEvent.click(button)
  fireEvent.click(button)
  await waitFor(() => expect(state.post).toHaveBeenCalledTimes(1))
  await act(async () => pending.open())
  await waitFor(() => expect(firstClient.isMutating()).toBe(0))
  expect(screen.getByRole('link', { name: 'planned' })).toBeInTheDocument()
  first.unmount()
  const secondClient = createQueryClient()
  const reopened = render(<QueryClientProvider client={secondClient}><ChatOutfitCard id={42} card={card} onClose={() => {}} /></QueryClientProvider>)
  expect(await screen.findByRole('link', { name: 'planned' })).toBeInTheDocument()
  state.rows = []
  await act(async () => { await secondClient.invalidateQueries({ queryKey: queryKeys.daySuggestions.forDate(TOMORROW) }) })
  expect(await screen.findByRole('button')).toBeEnabled()
  const past = '2026-12-21'
  state.rows = [row('Other', 'manual', past)]
  reopened.rerender(<QueryClientProvider client={secondClient}><ChatOutfitCard id={42} card={{ ...card, day: past }} onClose={() => {}} /></QueryClientProvider>)
  await waitFor(() => expect(state.get).toHaveBeenCalledWith('/suggestions', expect.objectContaining({ date: past })))
  await waitFor(() => expect(secondClient.isFetching()).toBe(0))
  expect(screen.queryByRole('button')).not.toBeInTheDocument()
  expect(screen.queryByText('replacesPlan')).not.toBeInTheDocument()
  reopened.rerender(<QueryClientProvider client={secondClient}><ChatOutfitCard id={42} card={{ ...card, piece_ids: ['card-shirt', 'archived-shirt', 'unowned-shirt', 'missing-shirt'] }} onClose={() => {}} /></QueryClientProvider>)
  await waitFor(() => expect(state.get).toHaveBeenCalledWith('/items/missing-shirt', undefined))
  await waitFor(() => expect(secondClient.isFetching()).toBe(0))
  expect(screen.getByText('pieceGone')).toBeInTheDocument()
  expect(screen.queryByText('archived shirt')).not.toBeInTheDocument()
  expect(screen.queryByText('unowned shirt')).not.toBeInTheDocument()
  expect(screen.getByRole('button')).toBeDisabled()
})

it.each(['single', 'bulk'])('shows a deleted piece as gone after %s deletion', async (method) => {
  state.rows = []
  const client = createQueryClient()
  const wrapper = ({ children }: { children: React.ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>
  const card = { version: 1 as const, kind: 'outfit' as const, day: TOMORROW, name: 'Blue', reason: 'For the day', piece_ids: ['card-shirt'] }
  const first = render(<ChatOutfitCard id={42} card={card} onClose={() => {}} />, { wrapper })
  await screen.findByText('card shirt')
  first.unmount()
  const mutations = renderHook(() => ({ single: useDeleteItem(), bulk: useBulkDeleteItems() }), { wrapper })
  state.post.mockImplementation(async () => {
    state.deleted = true
    return { deleted: 1, failed: 0, deleted_ids: ['card-shirt'], failed_ids: [], errors: [], archive_only: [], skipped_ids: [] }
  })
  await act(async () => {
    if (method === 'single') await mutations.result.current.single.mutateAsync('card-shirt')
    else await mutations.result.current.bulk.mutateAsync({ item_ids: ['card-shirt'] })
  })
  render(<ChatOutfitCard id={42} card={card} onClose={() => {}} />, { wrapper })
  await waitFor(() => expect(client.isFetching()).toBe(0))
  expect(screen.getByText('pieceGone')).toBeInTheDocument()
  expect(screen.queryByText('card shirt')).not.toBeInTheDocument()
})

describe('the day', () => {
  it.each(['', '?date=soon', '?date=2027-02-30', '?date=2026-12-01', '?date=2026-12-22', '?date=2027-12-24'])('goes to tomorrow for "%s"', async (query) => {
    show(query)
    expect(await title('tomorrow')).toBeInTheDocument()
    await waitFor(() => expect(window.location.search).toBe(`?date=${TOMORROW}`))
  })
  it('waits for the person’s own time zone before it corrects a date', async () => {
    let known = () => {}
    state.profile = new Promise((resolve) => { known = resolve })
    show()
    await waitFor(() => expect(state.get).toHaveBeenCalledWith('/users/me', undefined))
    expect(window.location.search).toBe(`?date=${TOMORROW}`)
    await act(async () => known())
    expect(await title('tomorrow')).toBeInTheDocument()
    expect(window.location.search).toBe(`?date=${TOMORROW}`)
  })
  it('steps through the days, never before tomorrow, and Back returns', async () => {
    show()
    await title('tomorrow')
    expect(screen.getByRole('button', { name: 'previous' })).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: 'next' }))
    expect(await title('Thu, Dec 24')).toBeInTheDocument()
    expect(window.location.search).toBe('?date=2026-12-24')
    act(() => window.history.back())
    expect(await title('tomorrow')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'today' })).toHaveAttribute('href', '/dashboard')
  })
  it('ends 366 days ahead', async () => {
    show('?date=2027-12-23')
    expect(await title('Thu, Dec 23')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'next' })).toBeDisabled()
  })
})

describe('planning', () => {
  it('plans a suggestion or one of the outfits, each in place of the plan before', async () => {
    show()
    expect(await within(await planned()).findByText('nothing')).toBeInTheDocument()
    fireEvent.click(await ready('Idea'))
    expect(await within(await planned()).findByRole('link', { name: 'Idea' })).toHaveAttribute('href', '/dashboard/outfits/Idea')
    expect(state.post).toHaveBeenCalledWith('/suggestions/plan', { outfit_id: 'Idea', date: TOMORROW, suggestion_id: 's-Idea' })
    expect(screen.getByRole('status')).toHaveTextContent('plannedNamed Idea')
    fireEvent.click(await ready('Blue day'))
    expect(await within(await planned()).findByRole('link', { name: 'Blue day' })).toBeInTheDocument()
    expect(within(await planned()).queryByRole('link', { name: 'Idea' })).not.toBeInTheDocument()
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })
  it('shows both variants and plans the selected suggestion', async () => {
    const complaints = vi.spyOn(console, 'error')
    state.rows = [row('Idea', 'on_demand', TOMORROW), { ...row('Idea', 'on_demand', TOMORROW), id: 's-variant' }]
    show()
    await screen.findAllByRole('link', { name: 'Idea' })
    expect(within(await region('options')).getAllByRole('link', { name: 'Idea' })).toHaveLength(2)
    expect(complaints.mock.calls.filter(([line]) => String(line).includes('same key'))).toEqual([])
    complaints.mockRestore()
    const second = async () => within(await region('options')).getAllByRole('button', { name: 'planNamed Idea' })[1]
    await waitFor(async () => expect(await second()).not.toHaveAttribute('aria-disabled'))
    fireEvent.click(await second())
    await waitFor(() => expect(state.post).toHaveBeenCalled())
    expect(state.post.mock.calls).toEqual([['/suggestions/plan', { outfit_id: 'Idea', date: TOMORROW, suggestion_id: 's-variant' }]])
  })
  it('says on its tile which outfit is planned, and does not plan it again', async () => {
    state.rows = [row('Blue day', 'manual', TOMORROW)]
    show()
    await within(await planned()).findByRole('link', { name: 'Blue day' })
    const button = await screen.findByRole('button', { name: 'plannedNamed Blue day' })
    expect(button).toHaveAttribute('aria-disabled', 'true')
    fireEvent.click(button)
    fireEvent.click(await ready('Ready look'))
    await waitFor(() => expect(state.post).toHaveBeenCalled())
    expect(state.post.mock.calls).toEqual([['/suggestions/plan', { outfit_id: 'Ready look', date: TOMORROW }]])
  })
  it('sends one request for a double tap and holds the other buttons until it is answered', async () => {
    let answer = () => {}
    state.post.mockImplementationOnce((path, body) => new Promise((resolve) => { answer = () => resolve(answers(path, body)) }))
    show()
    const button = await ready('Blue day')
    act(() => { button.click(); button.click() })
    await waitFor(() => expect(state.post).toHaveBeenCalled())
    fireEvent.click(await planButton('Idea'))
    expect(await planButton('Idea')).toHaveAttribute('aria-disabled', 'true')
    expect(state.post).toHaveBeenCalledTimes(1)
    await act(async () => answer())
    await waitFor(async () => expect(await planButton('Idea')).not.toHaveAttribute('aria-disabled', 'true'))
    expect(state.post).toHaveBeenCalledTimes(1)
  })
  it('removes the plan, with any earlier one under it', async () => {
    state.rows = [row('Newest', 'manual', TOMORROW), row('Earlier', 'manual', TOMORROW), row('Idea', 'on_demand', TOMORROW)]
    show()
    await within(await planned()).findByRole('link', { name: 'Newest' })
    expect(within(await region('options')).queryByRole('link', { name: 'Earlier' })).not.toBeInTheDocument()
    const remove = within(await planned()).getByRole('button', { name: 'remove' })
    remove.focus()
    fireEvent.click(remove)
    expect(await within(await planned()).findByText('nothing')).toBeInTheDocument()
    expect(posted()).toEqual(['/suggestions/s-Earlier/skip', '/suggestions/s-Newest/skip'])
    expect(screen.getByRole('status')).toHaveTextContent('removed')
    await waitFor(async () => expect(await planned()).toHaveFocus())
  })
  it('plans nothing before the day has been read', async () => {
    const read = later()
    state.hold = read.wait
    show()
    fireEvent.click(await planButton('Blue day'))
    expect(await planButton('Blue day')).toHaveAttribute('aria-disabled', 'true')
    await act(async () => read.open())
    fireEvent.click(await ready('Ready look'))
    await waitFor(() => expect(state.post).toHaveBeenCalled())
    expect(state.post.mock.calls).toEqual([['/suggestions/plan', { outfit_id: 'Ready look', date: TOMORROW }]])
  })
  it('forgets a pressed button once its request has settled on another outfit', async () => {
    state.post.mockImplementationOnce(async (path, body) => answers(path, { ...body, outfit_id: 'Ready look' }))
    const { client } = show()
    const blue = await ready('Blue day')
    blue.focus()
    fireEvent.click(blue)
    await within(await planned()).findByRole('heading', { name: 'Ready look' })
    await ready('Blue day')
    // The button goes away later, and the outfit it asked for is planned from elsewhere.
    await search('Ready', () => expect(screen.queryByRole('link', { name: 'Blue day' })).not.toBeInTheDocument())
    expect(document.body).toHaveFocus()
    state.rows = [row('Blue day', 'manual', TOMORROW)]
    await act(async () => { await client.invalidateQueries({ queryKey: queryKeys.daySuggestions.all }) })
    expect(await within(await planned()).findByRole('heading', { name: 'Blue day' })).not.toHaveFocus()
  })
  it('drops a read from before the plan', async () => {
    const [read, answer] = [later(), later()]
    const { client } = show()
    state.post.mockImplementationOnce(async (path, body) => { await answer.wait; return answers(path, body) })
    fireEvent.click(await ready('Blue day'))
    await waitFor(() => expect(state.post).toHaveBeenCalled())
    state.hold = read.wait
    act(() => { void client.resetQueries({ queryKey: queryKeys.daySuggestions.forDate(TOMORROW) }) })
    await waitFor(() => expect(state.hold).toBeNull())
    await act(async () => answer.open())
    await act(async () => read.open())
    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('plannedNamed Blue day'))
    expect(within(await planned()).getByRole('link', { name: 'Blue day' })).toBeInTheDocument()
  })
  it('moves the focus of a suggestion that is gone to the planned outfit, and leaves another where it is', async () => {
    show()
    const idea = await ready('Idea')
    idea.focus()
    fireEvent.click(idea)
    await waitFor(async () => expect(within(await planned()).getByRole('heading', { name: 'Idea' })).toHaveFocus())
    const blue = await ready('Blue day')
    blue.focus()
    fireEvent.click(blue)
    await within(await planned()).findByRole('heading', { name: 'Blue day' })
    await ready('Ready look')
    expect(blue).toHaveFocus()
  })
  it('leaves the focus alone, and names the day of a refusal, once another day is shown', async () => {
    state.rows = [row('Newest', 'manual', TOMORROW)]
    const answer = later()
    state.post.mockImplementationOnce(async () => { await answer.wait; throw refused(500) })
    show()
    await within(await planned()).findByRole('link', { name: 'Newest' })
    fireEvent.click(within(await planned()).getByRole('button', { name: 'remove' }))
    await waitFor(() => expect(state.post).toHaveBeenCalled())
    fireEvent.click(screen.getByRole('button', { name: 'next' }))
    await title('Thu, Dec 24')
    await act(async () => answer.open())
    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('onDay tomorrow removeFailed'))
    fireEvent.click(screen.getByRole('button', { name: 'previous' }))
    await title('tomorrow')
    expect(screen.getByRole('status')).toBeEmptyDOMElement()
  })
  it('does not take the focus on another day when a plan is removed late', async () => {
    state.rows = [row('Newest', 'manual', TOMORROW)]
    const answer = later()
    state.post.mockImplementationOnce(async (path) => { await answer.wait; return answers(path) })
    show()
    await within(await planned()).findByRole('link', { name: 'Newest' })
    const remove = within(await planned()).getByRole('button', { name: 'remove' })
    remove.focus()
    fireEvent.click(remove)
    await waitFor(() => expect(state.post).toHaveBeenCalled())
    fireEvent.click(screen.getByRole('button', { name: 'next' }))
    await title('Thu, Dec 24')
    await act(async () => answer.open())
    await ready('Blue day')
    expect(await planned()).not.toHaveFocus()
  })
  it.each([
    ['server error', 'failed', refused(500)],
    ['unknown conflict', 'failed', refused(409, 'SOMETHING_NEW')],
    ['invalid input', 'failed', refused(422)],
    ['missing outfit', 'failed', refused(404, 'OUTFIT_NOT_FOUND')],
    ['unowned item', 'unavailable', refused(403, 'OUTFIT_ITEM_OWNERSHIP')],
    ['marked Never', 'never', refused(409, 'OUTFIT_MARKED_NEVER')],
    ['day already logged', 'detail.alreadyLogged', refused(409, 'DAY_LOGGED')],
  ])('handles %s with "%s" and stays usable', async (_case, line, error) => {
    state.post.mockRejectedValueOnce(error)
    show()
    fireEvent.click(await ready('Blue day'))
    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent(line))
    expect(state.toast).not.toHaveBeenCalled()
    fireEvent.click(await ready('Blue day'))
    expect(await within(await planned()).findByRole('link', { name: 'Blue day' })).toBeInTheDocument()
  })
  it('keeps the plan when it cannot be removed', async () => {
    state.rows = [row('Newest', 'manual', TOMORROW)]
    state.post.mockRejectedValueOnce(refused(500))
    show()
    await within(await planned()).findByRole('link', { name: 'Newest' })
    fireEvent.click(within(await planned()).getByRole('button', { name: 'remove' }))
    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('removeFailed'))
    expect(within(await planned()).getByRole('link', { name: 'Newest' })).toBeInTheDocument()
  })
  it('makes the strip, Today, the month and the outfit lists read again', async () => {
    const { client } = show()
    const keys = [
      queryKeys.daySuggestions.cards(TOMORROW, '2026-12-24'), queryKeys.daySuggestions.forDate('2026-12-22'),
      queryKeys.daySuggestions.range('2026-12-01', '2026-12-31'), queryKeys.outfits.list({}, 1, 20),
    ]
    const stale = () => keys.map((key) => client.getQueryState(key)?.isInvalidated)
    for (const act of [async () => ready('Blue day'), async () => within(await planned()).getByRole('button', { name: 'remove' })]) {
      keys.forEach((key) => client.setQueryData(key, []))
      expect(stale()).toEqual([false, false, false, false])
      fireEvent.click(await act())
      await waitFor(() => expect(stale()).toEqual([true, true, true, true]))
      await ready('Ready look')
    }
  })
})

describe('a full day', () => {
  const skips = () => posted().filter((path) => path.endsWith('/skip')).sort()
  const ask = async (name: string) => {
    await waitFor(() => expect(screen.getByRole('button', { name })).toBeEnabled())
    await act(async () => { fireEvent.click(screen.getByRole('button', { name })) })
  }

  it('offers New suggestions in place of Get options, and passes over the open ones first', async () => {
    state.rows = ['One', 'Two', 'Three'].map((id) => row(id, 'on_demand', TOMORROW))
    state.post.mockImplementation(async (path: string) => {
      if (path !== '/outfits/suggest-options') return answers(path)
      state.rows.push(row('Fresh', 'on_demand', TOMORROW))
      return []
    })
    show()
    await tile('One')
    expect(screen.queryByRole('button', { name: 'generate' })).not.toBeInTheDocument()
    await ask('options.generateNew')
    expect(skips()).toEqual(['/suggestions/s-One/skip', '/suggestions/s-Three/skip', '/suggestions/s-Two/skip'])
    expect(state.post).toHaveBeenLastCalledWith('/outfits/suggest-options', { date: TOMORROW, occasion: 'office' })
    expect(await tile('Fresh')).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: 'One' })).not.toBeInTheDocument()
  })
  it('counts an option hidden by the plan, passes over it and keeps the plan', async () => {
    state.rows = [row('Two', 'manual', TOMORROW), ...['One', 'Two', 'Three'].map((id) => ({ ...row(id, 'on_demand', TOMORROW), id: `o-${id}` }))]
    show()
    await within(await planned()).findByRole('link', { name: 'Two' })
    await screen.findByRole('button', { name: 'options.generateNew' })
    expect(screen.queryByRole('button', { name: 'generate' })).toBeNull()
    await ask('options.generateNew')
    expect(skips()).toEqual(['/suggestions/o-One/skip', '/suggestions/o-Three/skip', '/suggestions/o-Two/skip'])
    expect(within(await planned()).getByRole('link', { name: 'Two' })).toBeInTheDocument()
  })
  it('asks for another when the only option of the day is also the plan', async () => {
    state.perDay = 1
    state.rows = [row('Two', 'manual', TOMORROW), { ...row('Two', 'on_demand', TOMORROW), id: 'hidden' }]
    state.post.mockImplementation(async (path: string) => {
      if (path !== '/outfits/suggest-options') return answers(path)
      // As the server does: a day with its one option gets no other.
      if (!state.rows.some((other) => other.id === 'hidden')) state.rows.push(row('Fresh', 'on_demand', TOMORROW))
      return []
    })
    show()
    await ask('options.generateNew')
    expect(await tile('Fresh')).toBeInTheDocument()
    expect(within(await planned()).getByRole('link', { name: 'Two' })).toBeInTheDocument()
    expect(skips()).toEqual(['/suggestions/hidden/skip'])
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })
  it('holds only the day that was asked about', async () => {
    let release = () => {}
    state.post.mockImplementationOnce(() => new Promise((resolve) => { release = () => resolve([]) }))
    show()
    await tile('Idea')
    await ask('generate')
    expect(screen.getByRole('button', { name: 'loading' })).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: 'next' }))
    await title('Thu, Dec 24')
    expect(await screen.findByRole('button', { name: 'generate' })).toBeEnabled()
    await act(async () => release())
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })
  it('asks nothing before it knows how many options a day takes', async () => {
    const preferences = later()
    state.preferences = preferences.wait
    state.perDay = 5
    state.rows = ['One', 'Two', 'Three'].map((id) => row(id, 'on_demand', TOMORROW))
    show()
    await tile('One')
    expect(screen.getByRole('button', { name: 'options.generateNew' })).toBeDisabled()
    await act(async () => preferences.open())
    await waitFor(() => expect(screen.getByRole('button', { name: 'generate' })).toBeEnabled())
  })
  it('says nothing about a day that was left while its list was read again', async () => {
    state.post.mockImplementation(async (path: string) => {
      if (path !== '/outfits/suggest-options') return answers(path)
      state.rows.push(row('Fresh', 'on_demand', TOMORROW))
      return []
    })
    show()
    await tile('Idea')
    const again = later()
    state.hold = again.wait
    await ask('generate')
    await waitFor(() => expect(state.hold).toBeNull())
    fireEvent.click(screen.getByRole('button', { name: 'next' }))
    await title('Thu, Dec 24')
    await act(async () => again.open())
    await waitFor(() => expect(screen.getByRole('button', { name: 'generate' })).toBeEnabled())
    fireEvent.click(screen.getByRole('button', { name: 'previous' }))
    expect(await tile('Fresh')).toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })
  it('reads the day again only once every option has answered, when one cannot be passed over', async () => {
    state.rows = ['One', 'Two', 'Three'].map((id) => row(id, 'on_demand', TOMORROW))
    const slow = later()
    state.post.mockImplementation(async (path: string) => {
      if (path === '/suggestions/s-One/skip') throw new ApiError('Down', 500, {})
      if (path === '/suggestions/s-Two/skip') await slow.wait
      return answers(path)
    })
    show()
    await tile('Two')
    await ask('options.generateNew')
    await act(async () => slow.open())
    expect(await screen.findByRole('alert')).toBeInTheDocument()
    await waitFor(() => expect(screen.queryByRole('link', { name: 'Two' })).not.toBeInTheDocument())
    expect(screen.getByRole('link', { name: 'One' })).toBeInTheDocument()
  })
  it('says when asking brought nothing', async () => {
    state.post.mockImplementation(async (path: string) => (path === '/outfits/suggest-options' ? [] : answers(path)))
    show()
    await tile('Idea')
    await ask('generate')
    expect(await screen.findByRole('alert')).toHaveTextContent('nothingNew')
  })
})

describe('Get options', () => {
  it('asks for that day with the usual occasion', async () => {
    state.rows = []
    show('?date=2026-12-29')
    expect(await screen.findByText('noSuggestions')).toBeInTheDocument()
    await waitFor(() => expect(state.get).toHaveBeenCalledWith('/users/me/preferences', undefined))
    const ask = screen.getByRole('button', { name: 'generate' })
    act(() => { ask.click(); ask.click() })
    await waitFor(() => expect(state.post).toHaveBeenCalledWith('/outfits/suggest-options', { date: '2026-12-29', occasion: 'office' }))
    expect(state.post).toHaveBeenCalledTimes(1)
  })
  it('is not there more than 7 days ahead', async () => {
    show('?date=2026-12-30')
    await title('Wed, Dec 30')
    await tile('Blue day')
    expect(screen.queryByRole('button', { name: 'generate' })).not.toBeInTheDocument()
    expect(screen.queryByText('noSuggestions')).not.toBeInTheDocument()
  })
})

describe('your outfits', () => {
  const names = async () => within(await region('yours')).getAllByRole('listitem').map((item) => within(item).getByRole('link').textContent)

  it('lists saved ones that are ready first and each outfit once, and loads more', async () => {
    state.records = [record('One'), record('Two'), record('Ready look', { ready: true }), record('Three')]
    show()
    await tile('Two')
    expect(await names()).toEqual(['Ready look', 'One', 'Two'])
    fireEvent.click(screen.getByRole('button', { name: 'loadMore' }))
    await tile('Three')
    expect(await names()).toEqual(['Ready look', 'One', 'Two', 'Three'])
    expect(screen.queryByRole('button', { name: 'loadMore' })).not.toBeInTheDocument()
  })
  it('leaves out Never and pieces the person does not own, and names pieces in the wash', async () => {
    state.records = [record('Wished', { unowned_item_ids: ['x'] }), record('Refused', { never_at: '2026-12-01T00:00:00Z' }), record('Dirty', { pieces: [piece('Dirty', true)] })]
    show()
    expect(within(await tile('Dirty')).getByText('piecesInWash 1')).toBeInTheDocument()
    expect(await names()).toEqual(['Dirty'])
  })
  it('finds outfits by words, and says when none match', async () => {
    show()
    await tile('Ready look')
    await search('Blue', () => expect(screen.getByRole('link', { name: 'Blue day' })).toBeInTheDocument())
    expect(screen.queryByRole('link', { name: 'Ready look' })).not.toBeInTheDocument()
    await search('zebra', () => expect(screen.getByText('list.noMatch')).toBeInTheDocument())
  })
  it('says when there are none, and offers to build one for the day', async () => {
    state.records = []
    show('?date=2026-12-25')
    expect(await within(await region('yours')).findByText('day.empty')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'build' })).toHaveAttribute('href', '/dashboard/outfits/new?day=2026-12-25')
  })
  it('offers to build one only once the day has been read', async () => {
    const read = later()
    state.hold = read.wait
    show()
    const build = await screen.findByRole('link', { name: 'build' })
    build.focus()
    expect(build).toHaveAttribute('aria-disabled', 'true')
    // False when the page kept the press from going anywhere.
    expect(fireEvent.click(build)).toBe(false)
    expect(build).toHaveFocus()
    expect(window.location.pathname).toBe('/dashboard/plan')
    await act(async () => read.open())
    await waitFor(() => expect(build).not.toHaveAttribute('aria-disabled'))
    expect(build).toHaveFocus()
  })
  it('keeps the plan and the outfits apart when one of them cannot be read', async () => {
    state.fail = ['/suggestions']
    show()
    fireEvent.click(await planButton('Blue day'))
    expect(await planButton('Blue day')).toHaveAttribute('aria-disabled', 'true')
    expect(screen.getByRole('link', { name: 'build' })).toHaveAttribute('aria-disabled', 'true')
    state.fail = []
    fireEvent.click(await screen.findByRole('button', { name: 'tryAgain' }))
    expect(await tile('Idea')).toBeInTheDocument()
  })
})

it('sends the mood from Plan a day ahead', async () => {
  show()
  const mood = await screen.findByRole('textbox', { name: 'mood' })
  fireEvent.change(mood, { target: { value: 'relaxed and green' } })
  const generate = await screen.findByRole('button', { name: 'generate' })
  expect(generate.parentElement).toBe(screen.getByRole('heading', { name: 'options' }).parentElement)
  expect(screen.getByText('mood', { selector: 'label span' })).toBeVisible()
  expect(mood.closest('label')).toHaveClass('w-full')
  await waitFor(() => expect(generate).toBeEnabled())
  fireEvent.click(generate)
  await waitFor(() => expect(state.post).toHaveBeenCalledWith('/outfits/suggest-options', {
    date: TOMORROW, occasion: 'office', mood: 'relaxed and green',
  }))
})
