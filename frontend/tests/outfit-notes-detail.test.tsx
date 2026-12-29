import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { useState } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { NextIntlClientProvider } from 'next-intl'
import { beforeEach, expect, it, vi } from 'vitest'
import { toast } from 'sonner'
import OutfitDetailPage from '@/app/dashboard/outfits/[id]/page'
import { OutfitCardRating } from '@/components/outfits/outfit-card-rating'
import { OutfitHistoryCard } from '@/components/outfit-history-card'
import { RatingProvider } from '@/components/outfits/rating-provider'
import type { Outfit } from '@/lib/hooks/use-outfits'

const saveRating = vi.hoisted(() => vi.fn<(rating: number | null) => Promise<void>>())
const ratingError = vi.hoisted(() => ({ current: () => {} }))
const pendingRating = vi.hoisted(() => ({ rating: undefined as number | undefined, request: undefined as Promise<void> | undefined }))
vi.mock('@/lib/hooks/use-latest-rating', () => ({
  useLatestRating: (_id: string, saved: number | null, onError: () => void) => {
    const [rating, setRating] = useState(pendingRating.rating ?? saved)
    ratingError.current = () => { setRating(saved); onError() }
    return { rating, save: (next: number | null) => {
      pendingRating.rating = next ?? undefined
      setRating(next)
      pendingRating.request = saveRating(next)
      return pendingRating.request
    } }
  },
}))
vi.mock('sonner', () => ({ toast: { error: vi.fn(), success: vi.fn() } }))
vi.mock('@/lib/hooks/use-outfit-preview', () => ({ useOutfitPreview: () => ({ preview: null, draw: vi.fn() }) }))
vi.mock('@/lib/hooks/use-outfit-record', () => ({ useOutfitRecord: () => ({ data: null }) }))
vi.mock('@/components/outfit-photo', () => ({ OutfitPhoto: () => null }))

vi.unmock('next-intl')

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn() }),
  useParams: () => ({ id: 'o1' }),
}))

const outfit = vi.hoisted(() => ({
  replaces_outfit_id: null as string | null,
  id: 'o1',
  scheduled_for: '2026-10-05' as string | null,
  source: 'on_demand',
  occasion: 'casual',
  name: 'Look' as string | null,
  items: [
    { id: 'shirt-1', name: 'Blue shirt', type: 'top' },
    { id: 'trousers-2', name: 'Black trousers', type: 'bottom' },
  ],
  feedback: null as Outfit['feedback'],
}))
const submitFeedback = vi.hoisted(() => vi.fn().mockResolvedValue({}))

vi.mock('@/lib/hooks/use-outfits', () => ({
  useOutfit: () => ({ data: outfit, isLoading: false }),
  useSubmitFeedback: (target?: object) => ({
    mutateAsync: async (payload: unknown) => {
      if (target) await pendingRating.request
      return submitFeedback(payload)
    },
    isPending: false,
  }),
  useDeleteOutfit: () => ({ mutateAsync: vi.fn(), isPending: false }),
}))
vi.mock('@/lib/hooks/use-day-outfits', async (original) => ({ ...await original<typeof import('@/lib/hooks/use-day-outfits')>(), useLogDayWear: () => ({ mutateAsync: vi.fn(), isPending: false }),
}))
vi.mock('@/lib/hooks/use-user', () => ({ useUserToday: () => () => '2026-10-05' }))
vi.mock('@/components/shared/lineage-card', () => ({ LineageCard: () => null }))
vi.mock('@/components/shared/clone-to-lookbook-dialog', () => ({
  CloneToLookbookDialog: () => null,
}))

function messages(locale: string, namespace: string) {
  return JSON.parse(
    readFileSync(resolve(__dirname, '..', 'messages', locale, `${namespace}.json`), 'utf8'),
  )
}

function choose(name: string) {
  fireEvent.keyDown(screen.getByRole('button', { name: 'More actions' }), { key: 'Enter' })
  fireEvent.click(screen.getByRole('menuitem', { name }))
}

function outfitView(element: React.ReactElement, scope = 'outfit') {
  const en = Object.fromEntries(['outfits', 'common', 'history', 'constants', 'suggest', 'wardrobe'].map(namespace => [namespace, messages('en', namespace)]))
  return <NextIntlClientProvider locale="en" messages={en}>
    <QueryClientProvider client={new QueryClient()}><RatingProvider scope={scope}>{element}</RatingProvider></QueryClientProvider>
  </NextIntlClientProvider>
}

function renderOutfit(element = <OutfitDetailPage />) {
  return render(outfitView(element))
}

function wornOutfit(id: string, wornAt: string, rating: number | null): Outfit {
  return {
    ...outfit,
    id,
    scheduled_for: wornAt,
    feedback: {
      worn_at: wornAt,
      rating,
      comment: null,
      actually_worn: true,
      worn_with_modifications: false,
    },
  } as unknown as Outfit
}

beforeEach(() => {
  outfit.scheduled_for = '2026-10-05'
  outfit.feedback = null
  pendingRating.rating = undefined
  pendingRating.request = undefined
  submitFeedback.mockClear()
  saveRating.mockReset().mockResolvedValue(undefined)
  vi.mocked(toast.error).mockClear()
})

it.each([null, '2026-10-05'])('opens note feedback for outfit dated %s', (scheduled) => {
  outfit.scheduled_for = scheduled
  renderOutfit()
  choose('Add note')
  expect(screen.getByRole('dialog')).toBeVisible()
  expect(screen.queryByText('Overall Rating')).not.toBeInTheDocument()
})

it.each([[null, 0], [4, 1]] as const)('marks the saved stars on the page for rating %s', (rating, pressed) => {
  outfit.feedback = wornOutfit('o1', '2026-10-05', rating).feedback
  renderOutfit()
  const stars = within(screen.getByRole('group', { name: 'Your rating' })).getAllByRole('button')
  expect(stars).toHaveLength(5)
  expect(stars.filter((star) => star.getAttribute('aria-pressed') === 'true')).toHaveLength(pressed)
})

it.each([[null, 'Rate'], [4, 'Change rating']] as const)('opens stars from a worn outfit card with rating %s', (rating, label) => {
  renderOutfit(<QueryClientProvider client={new QueryClient()}><OutfitCardRating outfitId="o1" rating={rating} /></QueryClientProvider>)
  const action = screen.getByRole('button', { name: label })
  expect(action.closest('a')).toBeNull()
  fireEvent.click(action)
  expect(within(screen.getByRole('dialog')).getByRole('button', { name: 'Rate 5 stars' })).toBeVisible()
})

vi.mock('@/components/outfit-preview', () => ({ OutfitPreview: ({ children }: { children: React.ReactNode }) => children }))

it('sends a note from a worn outfit page to the outfit, starting empty and naming no wear', async () => {
  outfit.feedback = { worn_at: '2026-10-05', comment: 'what that wear said', rating: null } as Outfit['feedback']
  renderOutfit()
  choose('Add note')
  const field = within(screen.getByRole('dialog')).getByRole('textbox')
  expect(field).toHaveValue('')
  fireEvent.change(field, { target: { value: 'Runs warm' } })
  fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Submit' }))
  await waitFor(() => expect(submitFeedback).toHaveBeenCalledWith({ outfitId: 'o1', feedback: { comment: 'Runs warm' } }))
})

it('still offers Edit on a worn outfit', () => {
  outfit.feedback = { worn_at: '2026-10-05' } as Outfit['feedback']
  renderOutfit()
  fireEvent.keyDown(screen.getByRole('button', { name: 'More actions' }), { key: 'Enter' })
  expect(screen.getByRole('menuitem', { name: 'Edit' })).toHaveAttribute('href', '/dashboard/outfits/new?edit=o1')
})

function tapStar(count: number) {
  const star = screen.getByRole('button', { name: `Rate ${count} ${count === 1 ? 'star' : 'stars'}` })
  fireEvent.click(star)
  return star
}

function why() {
  return within(screen.getByRole('dialog', { name: /^Why / }))
}

function typeReason(comment: string) {
  fireEvent.change(why().getByRole('textbox'), { target: { value: comment } })
}

it('saves on tap and sends only the outfit note after the rating settles', async () => {
  let settle = () => {}
  saveRating.mockReturnValue(new Promise((resolve) => { settle = resolve }))
  renderOutfit()
  tapStar(1)
  expect(saveRating).toHaveBeenCalledWith(1)
  expect(why().getByRole('heading')).toHaveTextContent('Why 1 star?')
  const submit = why().getByRole('button', { name: 'Save' })
  expect(submit).toBeDisabled()
  typeReason('   ')
  expect(submit).toBeDisabled()
  typeReason('Difficult to layer')
  fireEvent.click(submit)
  expect(submitFeedback).not.toHaveBeenCalled()
  await act(async () => settle())
  await waitFor(() => expect(submitFeedback).toHaveBeenCalledWith({ outfitId: 'o1', feedback: { comment: 'Difficult to layer' } }))
})

it.each(['Skip', 'Escape', 'outside'])('keeps the rating and sends no note on %s', async (dismissal) => {
  renderOutfit()
  const star = tapStar(4)
  typeReason('Unsent draft')
  if (dismissal === 'Skip') fireEvent.click(why().getByRole('button', { name: 'Skip' }))
  else if (dismissal === 'Escape') fireEvent.keyDown(why().getByRole('textbox'), { key: 'Escape' })
  else await waitFor(() => {
    const overlay = screen.getByRole('dialog').previousElementSibling
    if (!overlay) throw new Error('Dialog overlay is missing')
    fireEvent(overlay, new MouseEvent('pointerdown', { bubbles: true, button: 0 }))
    fireEvent.click(overlay)
    expect(screen.queryByRole('dialog')).toBeNull()
  })
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(saveRating.mock.calls).toEqual([[4]])
  expect(submitFeedback).not.toHaveBeenCalled()
  await waitFor(() => expect(star).toHaveFocus())
})

it('asks on changing a rating and skips the prompt for the same star or clearing', () => {
  outfit.feedback = wornOutfit('o1', '2026-10-05', 2).feedback
  renderOutfit()
  tapStar(2)
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(saveRating).not.toHaveBeenCalled()
  choose('Clear rating')
  expect(saveRating.mock.calls).toEqual([[null]])
  expect(screen.queryByRole('dialog')).toBeNull()
  tapStar(5)
  expect(why().getByRole('heading')).toHaveTextContent('Why 5 stars?')
})

it('keeps the words after a note fails', async () => {
  submitFeedback.mockRejectedValueOnce(new Error('Note failed'))
  renderOutfit()
  tapStar(2)
  typeReason('It pinches')
  fireEvent.click(why().getByRole('button', { name: 'Save' }))
  await waitFor(() => expect(toast.error).toHaveBeenCalled())
  expect(why().getByRole('textbox')).toHaveValue('It pinches')
})

it('shows a rating failure and keeps the words through an outfit refresh', () => {
  const view = renderOutfit()
  tapStar(5)
  typeReason('Easy to layer')
  act(() => ratingError.current())
  expect(toast.error).toHaveBeenCalledWith('Could not save rating')
  outfit.feedback = wornOutfit('o1', '2026-10-05', 5).feedback
  view.rerender(outfitView(<OutfitDetailPage />))
  expect(within(screen.getByRole('dialog', { name: 'Rate' })).getByRole('textbox')).toHaveValue('Easy to layer')
})

it('keeps the card prompt open after its card is removed and focuses the page on close', async () => {
  const client = new QueryClient()
  const tree = (show: boolean) => outfitView(<QueryClientProvider client={client}>
    <main><h1>Outfit list</h1>{show && <OutfitCardRating outfitId="o1" rating={null} />}</main>
  </QueryClientProvider>)
  const view = render(tree(true))
  fireEvent.click(screen.getByRole('button', { name: 'Rate' }))
  tapStar(4)
  expect(saveRating).toHaveBeenCalledWith(4)
  typeReason('Good for work')
  view.rerender(tree(false))
  expect(why().getByRole('textbox')).toHaveValue('Good for work')
  fireEvent.click(why().getByRole('button', { name: 'Skip' }))
  await waitFor(() => expect(screen.getByRole('heading', { name: 'Outfit list' })).toHaveFocus())
})

it('edits just the named History wear note after saving the stars', async () => {
  const wear = { id: 'wear-1', local_date: '2026-10-05', items: [], photos: [], note: 'Old reason' }
  renderOutfit(<QueryClientProvider client={new QueryClient()}>
    <OutfitHistoryCard outfit={{ id: 'o1', name: 'Look', rating: null, wears: [wear] }} wear={wear} />
  </QueryClientProvider>)
  fireEvent.click(screen.getByRole('button', { name: 'Rate' }))
  tapStar(3)
  expect(saveRating).toHaveBeenCalledWith(3)
  expect(why().getByRole('textbox')).toHaveValue('Old reason')
  expect(why().getByRole('button', { name: 'Save' })).toBeDisabled()
  typeReason('New reason')
  fireEvent.click(why().getByRole('button', { name: 'Save' }))
  await waitFor(() => expect(submitFeedback).toHaveBeenCalledWith({ outfitId: 'o1', feedback: { wear_id: 'wear-1', comment: 'New reason' } }))
})

it.each(['Escape', 'navigation', 'failed note after Escape'])('honors Save when dismissal precedes the rating response: %s', async (dismissal) => {
  let settle = () => {}
  saveRating.mockReturnValue(new Promise((resolve) => { settle = resolve }))
  const fails = dismissal === 'failed note after Escape'
  if (fails) submitFeedback.mockRejectedValueOnce(new Error('Note failed'))
  const view = renderOutfit()
  tapStar(4)
  typeReason('Worth saving')
  fireEvent.click(why().getByRole('button', { name: 'Save' }))
  if (dismissal === 'navigation') view.rerender(outfitView(<main>Next page</main>, 'next'))
  else fireEvent.keyDown(why().getByRole('textbox'), { key: 'Escape' })
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(submitFeedback).not.toHaveBeenCalled()
  await act(async () => settle())
  expect(submitFeedback).toHaveBeenCalledWith({ outfitId: 'o1', feedback: { comment: 'Worth saving' } })
  if (fails) expect(toast.error).toHaveBeenCalled()
})

it('sends an empty comment to remove the saved History wear note', async () => {
  const wear = { id: 'wear-1', local_date: '2026-10-05', items: [], photos: [], note: 'Old reason' }
  renderOutfit(<QueryClientProvider client={new QueryClient()}>
    <OutfitHistoryCard outfit={{ id: 'o1', name: 'Look', rating: 4, wears: [wear] }} wear={wear} />
  </QueryClientProvider>)
  fireEvent.click(screen.getByRole('button', { name: 'Rate' }))
  typeReason('  ')
  const submit = why().getByRole('button', { name: 'Save' })
  expect(submit).toBeEnabled()
  fireEvent.click(submit)
  await waitFor(() => expect(submitFeedback).toHaveBeenCalledWith({ outfitId: 'o1', feedback: { wear_id: 'wear-1', comment: '' } }))
})

it('restores the last saved stars when a rating fails and keeps the draft', () => {
  renderOutfit(<QueryClientProvider client={new QueryClient()}>
    <OutfitCardRating outfitId="o1" rating={2} />
  </QueryClientProvider>)
  fireEvent.click(screen.getByRole('button', { name: 'Change rating' }))
  tapStar(3)
  typeReason('A draft to keep')
  act(() => ratingError.current())
  expect(why().getByRole('heading')).toHaveTextContent('Why 2 stars?')
  expect(why().getByRole('button', { name: 'Rate 2 stars' })).toHaveAttribute('aria-pressed', 'true')
  expect(why().getByRole('textbox')).toHaveValue('A draft to keep')
})
