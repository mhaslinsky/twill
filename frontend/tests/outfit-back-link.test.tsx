import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, fireEvent, render, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

const get = vi.hoisted(() => vi.fn())
vi.mock('@/lib/api', async (original) => ({
  ...(await original<typeof import('@/lib/api')>()),
  api: { get, post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}))
vi.mock('next/navigation', () => ({
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
  useParams: () => ({ id: window.location.pathname.split('/').pop() }),
  usePathname: () => window.location.pathname,
}))
vi.mock('@/lib/hooks/use-outfit-preview', () => ({
  useOutfitPreview: () => ({ preview: null, drawing: false, draw: vi.fn() }),
}))
vi.mock('@/components/outfit-photo', () => ({ OutfitPhoto: () => null }))
vi.mock('@/components/shared/lineage-card', () => ({ LineageCard: () => null }))
vi.mock('@/lib/hooks/use-user', () => ({ useUserToday: () => () => '2026-10-05' }))

// Imported on each call, so that a reload can start from fresh modules.
async function open() {
  const { default: Page } = await import('@/app/dashboard/outfits/[id]/page')
  const { TopNav } = await import('@/components/top-nav')
  const { PhoneNav } = await import('@/components/phone-nav')
  const { LightboxProvider } = await import('@/lib/lightbox-context')
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <LightboxProvider><TopNav /><Page /><PhoneNav /></LightboxProvider>
    </QueryClientProvider>,
  )
}

const go = (address: string) => window.history.pushState({}, '', address)
const address = () => window.location.pathname + window.location.search
const backLink = () =>
  waitFor(() => {
    const icon = document.querySelector('svg.lucide-arrow-left')
    expect(icon).not.toBeNull()
    return icon!.closest('a')!
  })
const marked = () => Array.from(document.querySelectorAll('nav [aria-current="page"]'), (link) => link.textContent)

// Pressed twice, as an impatient thumb does.
async function pressBack() {
  const link = await backLink()
  const landed = new Promise((resolve) => window.addEventListener('popstate', resolve, { once: true }))
  await act(async () => {
    fireEvent.click(link)
    fireEvent.click(link)
    await landed
  })
}

async function expectBackTo(place: string, href: string) {
  const link = await backLink()
  expect(link).toHaveTextContent(place)
  expect(link).toHaveAttribute('href', href)
}

beforeEach(async () => {
  get.mockReset().mockImplementation(async (path: string) => {
    const id = path.split('/').pop()
    if (path.startsWith('/outfit-records/')) {
      return { id, notes: null, rating: null, pieces: [], wears: [], ride_along_item_ids: [], photos: [], suggested_dates: [], similar: [] }
    }
    return { id, name: 'Look', occasion: 'casual', source: 'on_demand', scheduled_for: null, items: [], feedback: null }
  })
  // Loading the bars is what starts watching the history, as the app's layout does.
  await import('@/components/top-nav')
  go('/login')
})
afterEach(() => vi.restoreAllMocks())

it('names Build and returns to the outfit list with its filters and place', async () => {
  go('/dashboard/outfits?filter=worn&ai=true')
  window.history.replaceState({ listEntry: { path: '/dashboard/outfits', id: 'kept' } }, '')
  go('/dashboard/outfits/a')
  await open()
  await expectBackTo('build', '/dashboard/outfits?filter=worn&ai=true')
  expect(marked()).toEqual(['build', 'build'])
  await pressBack()
  expect(address()).toBe('/dashboard/outfits?filter=worn&ai=true')
  expect(window.history.state.listEntry.id).toBe('kept')
})

it.each([
  ['today', '/dashboard'],
  ['history', '/dashboard/history?month=2026-09'],
  ['trips', '/dashboard/trips'],
])('names %s when the outfit was opened from there', async (place, from) => {
  go(from)
  go('/dashboard/outfits/a')
  await open()
  await expectBackTo(place, from)
  await pressBack()
  expect(address()).toBe(from)
})

it('keeps the first place from one outfit to another', async () => {
  go('/dashboard')
  go('/dashboard/outfits/a')
  go('/dashboard/outfits/b')
  await open()
  await expectBackTo('today', '/dashboard')
  expect(marked()).toEqual(['today', 'today'])
  await pressBack()
  expect(address()).toBe('/dashboard')
})

it.each(['edit', 'from'])('keeps the first place through the builder opened with %s', async (opened) => {
  go('/dashboard/wardrobe')
  go('/dashboard/outfits/a')
  go(`/dashboard/outfits/new?${opened}=a`)
  go('/dashboard/outfits/b')
  await open()
  await expectBackTo('closet', '/dashboard/wardrobe')
  await pressBack()
  expect(address()).toBe('/dashboard/wardrobe')
})

it('keeps the place when an old id is replaced by the outfit it merged into', async () => {
  go('/dashboard')
  go('/dashboard/outfits/old')
  window.history.replaceState({}, '', '/dashboard/outfits/a')
  await open()
  await expectBackTo('today', '/dashboard')
  await pressBack()
  expect(address()).toBe('/dashboard')
})

it('counts from under an open view when an outfit takes its entry', async () => {
  go('/dashboard/wardrobe')
  window.history.pushState({ photoViewer: 'auto' }, '')
  window.history.replaceState({}, '', '/dashboard/outfits/a')
  await open()
  await expectBackTo('closet', '/dashboard/wardrobe')
  await pressBack()
  expect(address()).toBe('/dashboard/wardrobe')
})

it('keeps the place over a reload', async () => {
  go('/dashboard')
  go('/dashboard/outfits/a')
  vi.resetModules()
  await open()
  await expectBackTo('today', '/dashboard')
  await pressBack()
  expect(address()).toBe('/dashboard')
})

it('says History for a link opened directly, and after moving on from it', async () => {
  go('/dashboard/outfits/a')
  go('/dashboard/outfits/b')
  await open()
  await expectBackTo('history', '/dashboard/history')
  expect(marked()).toEqual(['history', 'history'])
})

it('works with storage blocked', async () => {
  const blocked = () => { throw new DOMException('blocked', 'SecurityError') }
  vi.spyOn(Storage.prototype, 'getItem').mockImplementation(blocked)
  vi.spyOn(Storage.prototype, 'setItem').mockImplementation(blocked)
  go('/dashboard')
  go('/dashboard/outfits/a')
  await open()
  await expectBackTo('today', '/dashboard')
})

it('scrolls to the pieces on Today without adding a history entry', async () => {
  const { OutfitStage } = await import('@/components/look/outfit-stage')
  go('/dashboard')
  const scrolled = vi.fn()
  const today = render(
    <>
      <OutfitStage current={{ label: 'label', outfit: { id: 'a', name: 'Look', occasion: 'casual', items: [] } as never }} />
      <section id="pieces" />
    </>,
  )
  const pieces = document.getElementById('pieces')!
  pieces.scrollIntoView = scrolled
  const link = today.getByRole('link', { name: 'pieceCount' })
  const entries = window.history.length
  fireEvent.click(link)
  // jsdom follows a fragment link in a queued task; this runs behind it.
  await new Promise((queued) => setTimeout(queued))
  expect(window.history.length).toBe(entries)
  expect(scrolled).toHaveBeenCalled()
  expect(pieces).toHaveFocus()
  // A modified click stays the browser's to follow.
  expect(fireEvent.click(link, { ctrlKey: true })).toBe(true)
  await new Promise((queued) => setTimeout(queued))
  go('/dashboard')
  today.unmount()
  go('/dashboard/outfits/a')
  await open()
  await expectBackTo('today', '/dashboard')
})
