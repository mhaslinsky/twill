import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { NextIntlClientProvider } from 'next-intl'
import { beforeEach, expect, it, vi } from 'vitest'
import OutfitDetailPage from '@/app/dashboard/outfits/[id]/page'
import { OutfitStage } from '@/components/look/outfit-stage'
import { OutfitPreview } from '@/components/outfit-preview'
import { LightboxProvider } from '@/lib/lightbox-context'
import type { Outfit } from '@/lib/hooks/use-outfits'

vi.unmock('next-intl')
const ai = vi.hoisted(() => ({ preview: null as null | Record<string, unknown>, drawing: false, pending: false, error: false, refused: false, conflict: false, drawingFailed: false, draw: vi.fn(), compare: vi.fn() }))
const page = vi.hoisted(() => ({ outfit: {} as Record<string, unknown> }))
vi.mock('@/lib/hooks/use-outfit-preview', () => ({ useOutfitPreview: () => ai }))
vi.mock('@/lib/hooks/use-preferences', () => ({ usePreferences: () => ({ data: { preview_preferences: { pose: 'casual' } } }) }))
vi.mock('@/lib/hooks/use-outfits', () => ({ useOutfit: () => ({ data: page.outfit }) }))
const recorded = vi.hoisted(() => ({ data: null as unknown }))
vi.mock('@/lib/hooks/use-outfit-record', () => ({ useOutfitRecord: () => recorded }))
vi.mock('@/lib/hooks/use-latest-rating', () => ({ useLatestRating: () => ({ rating: null, save: vi.fn() }) }))
vi.mock('@/lib/hooks/use-day-outfits', async (original) => ({ ...await original<typeof import('@/lib/hooks/use-day-outfits')>(), useLogDayWear: () => ({}) }))
vi.mock('@/lib/hooks/use-logged-wear', () => ({ useLoggedWear: () => ({ logged: vi.fn() }) }))
vi.mock('@/lib/hooks/use-user', () => ({ useUserToday: () => () => '2026-10-05' }))
vi.mock('next/navigation', () => ({ useRouter: () => ({ replace: vi.fn(), push: vi.fn() }), useParams: () => ({ id: 'o1' }) }))
vi.mock('next-auth/react', () => ({ useSession: () => ({ data: null, status: 'authenticated' }) }))
vi.mock('@tanstack/react-query', async (original) => ({ ...(await original<typeof import('@tanstack/react-query')>()), useQueryClient: () => ({}), useMutation: () => ({ mutate: vi.fn(), isPending: false }) }))
vi.mock('@/components/shared/lineage-card', () => ({ LineageCard: () => null }))
vi.mock('@/components/look/fresh-or-wash', () => ({ FreshOrWash: () => null }))
vi.mock('@/components/look/outfit/delete-dialog', () => ({ DeleteOutfitDialog: () => null }))
vi.mock('@/components/shared/clone-to-lookbook-dialog', () => ({ CloneToLookbookDialog: () => null }))

const messages = Object.fromEntries(['outfits', 'common', 'history', 'constants', 'suggest', 'dashboard', 'wardrobe', 'settings'].map((namespace) => [
  namespace, JSON.parse(readFileSync(resolve(__dirname, '..', 'messages', 'en', `${namespace}.json`), 'utf8')),
]))
const show = (ui: React.ReactElement) => render(
  <NextIntlClientProvider locale="en" messages={messages}><LightboxProvider>{ui}</LightboxProvider></NextIntlClientProvider>,
)

const own = { image_url: '/own.jpg', medium_url: '/own_medium.jpg' }
const drawn = { image_url: '/ai.jpg', medium_url: '/ai_medium.jpg', stale: false, created_at: 'now' }
const base = { id: 'o1', name: 'Look', occasion: 'casual', source: 'on_demand', scheduled_for: null, items: [], feedback: null }
const box = () => within(screen.getByRole('dialog'))
const large = () => document.querySelector('[data-layout="picture-beside"] button img')!.getAttribute('src')

beforeEach(() => {
  page.outfit = { ...base }
  ai.preview = null
  ai.refused = false
  ai.error = false
  ai.conflict = false
  recorded.data = null
  ai.draw.mockReset().mockResolvedValue(true)
})

it.each([
  ['automatic', '/own_medium.jpg', '/ai_medium.jpg'],
  ['photo', '/own_medium.jpg', '/ai_medium.jpg'],
  ['preview', '/ai_medium.jpg', '/own_medium.jpg'],
])('shows the large picture the choice "%s" names, and the other one once', (choice, src, other) => {
  page.outfit = { ...base, selfie_photo: own, card_image_choice: choice }
  ai.preview = drawn
  show(<OutfitDetailPage />)
  expect(large()).toBe(src)
  expect(document.querySelectorAll(`img[src="${other}"]`)).toHaveLength(1)
  expect(document.querySelectorAll(`img[src="${src}"]`)).toHaveLength(1)
})

it.each(['automatic', 'preview'])('shows Redraw and Delete preview directly under "%s", with no button that opens them', (choice) => {
  page.outfit = { ...base, selfie_photo: own, card_image_choice: choice }
  ai.preview = drawn
  show(<OutfitDetailPage />)
  expect(screen.getByRole('button', { name: 'Redraw' })).toBeVisible()
  expect(screen.getByRole('button', { name: 'Delete preview' })).toBeVisible()
  expect(screen.queryByRole('button', { name: /AI preview/ })).not.toBeInTheDocument()
})

it('has no Comment among the controls of an AI picture', () => {
  ai.preview = drawn
  show(<OutfitPreview outfitId="o1" cardImageIsPreview={false} />)
  expect(screen.getByRole('button', { name: 'Redraw' })).toBeVisible()
  expect(screen.queryByRole('button', { name: 'Comment' })).not.toBeInTheDocument()
})

it('offers the picture to show only with both pictures', () => {
  page.outfit = { ...base, selfie_photo: own }
  ai.preview = drawn
  const view = show(<OutfitDetailPage />)
  expect(screen.getByRole('combobox', { name: 'Picture to show' }).closest('details')).toBeNull()
  view.unmount()
  ai.preview = null
  ai.refused = false
  show(<OutfitDetailPage />)
  expect(screen.queryByRole('combobox', { name: 'Picture to show' })).not.toBeInTheDocument()
  expect(screen.getByLabelText('Add photo')).toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Delete photo' })).toBeVisible()
})

it('puts See it on me on the page of an outfit with only a photo, and draws from the box with an empty note', () => {
  page.outfit = { ...base, selfie_photo: own }
  show(<OutfitDetailPage />)
  fireEvent.click(screen.getByRole('button', { name: 'See it on me' }))
  expect(ai.draw).not.toHaveBeenCalled()
  expect(box().getByRole('textbox', { name: 'Note' })).toHaveValue('')
  expect(box().getByRole('combobox', { name: 'Pose' })).toHaveValue('casual')
  fireEvent.click(box().getByRole('button', { name: 'See it on me' }))
  expect(ai.draw).toHaveBeenCalledWith(false, '', undefined, 'casual')
})

it('opens the box again with the note after a failed drawing', async () => {
  ai.draw.mockResolvedValue(false)
  show(<OutfitDetailPage />)
  fireEvent.click(screen.getByRole('button', { name: 'See it on me' }))
  fireEvent.change(box().getByRole('textbox'), { target: { value: 'Longer hem' } })
  fireEvent.click(box().getByRole('button', { name: 'See it on me' }))
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  expect(await screen.findByRole('dialog')).toBeVisible()
  expect(box().getByRole('textbox')).toHaveValue('Longer hem')
})

const stage = (fields: Partial<Outfit>, onFlick = vi.fn()) => (
  <OutfitStage onFlick={onFlick} onSwap={vi.fn()} current={{ id: 's1', label: 'label', outfit: { ...base, ...fields } as unknown as Outfit }} />
)

it('keeps the Today failure visible after opening and canceling a fresh redraw', async () => {
  ai.preview = drawn
  ai.error = true
  ai.draw.mockResolvedValue(false)
  show(stage({}))
  fireEvent.click(screen.getByRole('button', { name: 'Redraw' }))
  fireEvent.click(box().getByRole('button', { name: 'Redraw' }))
  expect(await screen.findByText('Preview failed')).toBeVisible()
  fireEvent.click(screen.getByRole('button', { name: 'Redraw' }))
  expect(box().queryByRole('alert')).toBeNull()
  fireEvent.click(box().getByRole('button', { name: 'Cancel' }))
  expect(screen.getByText('Preview failed')).toBeVisible()
})

it('omits a previous redraw conflict when opening a fresh box', () => {
  ai.preview = drawn
  ai.conflict = true
  show(<OutfitPreview outfitId="o1" cardImageIsPreview={false} />)
  fireEvent.click(screen.getByRole('button', { name: 'Redraw' }))
  expect(box().queryByRole('alert')).toBeNull()
})

it('opens the box from See it on me on Today, and nothing done in it answers the outfit', async () => {
  const onFlick = vi.fn()
  show(stage({}, onFlick))
  fireEvent.click(screen.getByRole('button', { name: 'See it on me' }))
  expect(ai.draw).not.toHaveBeenCalled()
  const field = box().getByRole('textbox')
  fireEvent.keyDown(field, { key: 'ArrowRight' })
  fireEvent.keyDown(screen.getByRole('dialog'), { key: 'ArrowRight' })
  fireEvent.pointerDown(field, { isPrimary: true, button: 0, pointerId: 1, clientX: 0 })
  fireEvent.pointerMove(field, { pointerId: 1, clientX: 300 })
  fireEvent.pointerUp(field, { pointerId: 1, clientX: 300 })
  expect(onFlick).not.toHaveBeenCalled()
  fireEvent.click(box().getByRole('button', { name: 'See it on me' }))
  await waitFor(() => expect(ai.draw).toHaveBeenCalledWith(false, '', undefined, 'casual'))
})

it('puts Redraw under Swap one only over an AI picture', () => {
  const view = show(stage({ card_image_url: '/ai.webp', card_image_choice: 'preview', card_image_drawn: true }))
  const redraw = screen.getByRole('button', { name: 'Redraw' })
  expect(screen.getByRole('button', { name: 'Swap one' }).compareDocumentPosition(redraw)).toBe(Node.DOCUMENT_POSITION_FOLLOWING)
  expect(redraw.closest('[data-words="br"]')).not.toBeNull()
  fireEvent.click(redraw)
  expect(ai.draw).not.toHaveBeenCalled()
  expect(box().getByRole('textbox', { name: 'What should change?' })).toBeInTheDocument()
  view.unmount()
  show(stage({ card_image_url: '/own.webp', card_image_choice: 'automatic' }))
  expect(screen.queryByRole('button', { name: 'Redraw' })).not.toBeInTheDocument()
})

it.each([
  ['preview', own, null],
  ['photo', null, drawn],
  ['preview', null, null],
  ['photo', null, null],
])('keeps the choice "%s" reachable when its picture is gone', (choice, photo, preview) => {
  page.outfit = { ...base, selfie_photo: photo, card_image_choice: choice }
  ai.preview = preview
  show(<OutfitDetailPage />)
  expect(screen.getByRole('combobox', { name: 'Picture to show' })).toHaveValue(choice)
})

it('does not list the own photo again under its wear when the AI picture is large', () => {
  page.outfit = { ...base, selfie_photo: own, card_image_url: drawn.medium_url, card_image_choice: 'preview', card_image_drawn: true }
  ai.preview = drawn
  const photos = [{ id: 'p1', urls: own }]
  recorded.data = { id: 'o1', notes: null, rating: null, pieces: [], ride_along_item_ids: [], suggested_dates: [], similar: [], photos,
    wears: [{ id: 'w1', local_date: '2026-10-01', note: null, modification_notes: null, items: [], photos }] }
  show(<OutfitDetailPage />)
  expect(document.querySelectorAll('img[src^="/own"]')).toHaveLength(1)
})

it('still opens the box with a comparison when the choice changed while it ran', async () => {
  ai.preview = drawn
  let answer = (_result: { note: string; call_id: string }) => {}
  ai.compare.mockReturnValue(new Promise((resolve) => { answer = resolve }))
  const section = (isPreview: boolean) => (
    <NextIntlClientProvider locale="en" messages={messages}><LightboxProvider>
      <OutfitPreview outfitId="o1" detail hasRealPhoto cardImageUrl={isPreview ? '/ai.jpg' : '/own.jpg'} cardImageIsPreview={isPreview} />
    </LightboxProvider></NextIntlClientProvider>
  )
  const view = render(section(false))
  fireEvent.click(screen.getByRole('button', { name: 'Compare with my photo' }))
  fireEvent.click(screen.getByRole('button', { name: 'Confirm' }))
  view.rerender(section(true))
  await act(async () => { answer({ note: 'Longer hem', call_id: 'c1' }) })
  expect(box().getByRole('textbox')).toHaveValue('Longer hem')
})

it('does not offer Redraw while Today is answering', () => {
  show(<OutfitStage disabled onSwap={vi.fn()} current={{ label: 'label', outfit: { ...base, card_image_url: '/ai.webp', card_image_choice: 'preview', card_image_drawn: true } as unknown as Outfit }} />)
  expect(screen.getByRole('button', { name: 'Redraw' })).toBeDisabled()
})

it('offers Redraw on Today over a drawn picture on Automatic, not over a photo from another day', () => {
  const drawnCard = { card_image_url: '/ai.webp', card_image_choice: 'automatic' as const, card_image_drawn: true }
  const view = show(stage(drawnCard))
  expect(screen.getByRole('button', { name: 'Redraw' })).toBeVisible()
  view.unmount()
  show(stage({ ...drawnCard, other_day_photo_url: '/other-day.webp' }))
  expect(document.querySelector('[data-stage="current"] img')).toHaveAttribute('src', '/other-day.webp')
  expect(screen.queryByRole('button', { name: 'Redraw' })).not.toBeInTheDocument()
})

const REFUSED = "The AI won't draw that. Try other words."
const drawnCard = { card_image_url: '/ai.webp', card_image_choice: 'preview' as const, card_image_drawn: true }
const places = [
  ['the outfit page', 'See it on me', () => <OutfitDetailPage />],
  ['the preview section', 'Redraw', () => <OutfitPreview outfitId="o1" detail cardImageIsPreview={false} />],
  ['Today without a picture', 'See it on me', () => stage({})],
  ['Today over a drawn picture', 'Redraw', () => stage(drawnCard)],
] as const

it.each(places)('says on %s that the AI would not draw the note, until the words change', async (_place, label, ui) => {
  if (label === 'Redraw') ai.preview = drawn
  ai.draw.mockImplementation(async () => { ai.refused = true; return null })
  show(ui())
  fireEvent.click(screen.getByRole('button', { name: label }))
  fireEvent.change(box().getByRole('textbox'), { target: { value: 'a fist fight' } })
  fireEvent.click(box().getByRole('button', { name: label }))

  await screen.findByRole('dialog')
  expect(box().getByRole('alert')).toHaveTextContent(REFUSED)
  expect(box().getByRole('textbox')).toHaveValue('a fist fight')
  expect(screen.queryByText('Preview failed')).not.toBeInTheDocument()

  fireEvent.change(box().getByRole('textbox'), { target: { value: 'a smile' } })
  expect(screen.queryByText(REFUSED)).not.toBeInTheDocument()
})

it.each(places)('does not repeat the refusal on %s when the box is closed and opened again', async (_place, label, ui) => {
  if (label === 'Redraw') ai.preview = drawn
  ai.draw.mockImplementation(async () => { ai.refused = true; return null })
  show(ui())
  fireEvent.click(screen.getByRole('button', { name: label }))
  fireEvent.change(box().getByRole('textbox'), { target: { value: 'a fist fight' } })
  fireEvent.click(box().getByRole('button', { name: label }))
  await screen.findByText(REFUSED)
  fireEvent.click(box().getByRole('button', { name: 'Cancel' }))
  expect(screen.queryByText(REFUSED)).not.toBeInTheDocument()

  fireEvent.click(screen.getByRole('button', { name: label }))
  expect(box().queryByRole('alert')).not.toBeInTheDocument()
})

it('leaves the pieces and See it on me on Today after a refused first drawing', async () => {
  ai.draw.mockImplementation(async () => { ai.refused = true; return null })
  show(stage({ items: [{ id: 'shirt', type: 'shirt', name: 'Shirt', image_url: '/shirt.webp' }] as Outfit['items'] }))
  fireEvent.click(screen.getByRole('button', { name: 'See it on me' }))
  fireEvent.change(box().getByRole('textbox'), { target: { value: 'a fist fight' } })
  fireEvent.click(box().getByRole('button', { name: 'See it on me' }))
  await screen.findByText(REFUSED)
  fireEvent.click(box().getByRole('button', { name: 'Cancel' }))

  expect(screen.getByRole('img', { name: 'Shirt' })).toBeVisible()
  expect(screen.getByRole('button', { name: 'See it on me' })).toBeEnabled()
  expect(screen.queryByRole('alert')).not.toBeInTheDocument()
})

it.each(places)('closes the box on %s at a press outside it', async (_place, label, ui) => {
  if (label === 'Redraw') ai.preview = drawn
  show(ui())
  fireEvent.click(screen.getByRole('button', { name: label }))
  // The dialog starts to listen a task after it opens, so the press is repeated until it is heard.
  await waitFor(() => {
    const overlay = screen.getByRole('dialog').previousElementSibling!
    fireEvent.pointerDown(overlay, { isPrimary: true, button: 0, pointerId: 1, pointerType: 'mouse' })
    fireEvent.click(overlay)
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })
  expect(ai.draw).not.toHaveBeenCalled()
})

it('neither flicks nor answers Today with the press that closes the box', async () => {
  const onFlick = vi.fn()
  show(stage({}, onFlick))
  fireEvent.click(screen.getByRole('button', { name: 'See it on me' }))
  const overlay = screen.getByRole('dialog').previousElementSibling!
  fireEvent.pointerDown(overlay, { isPrimary: true, button: 0, pointerId: 1, clientX: 0 })
  fireEvent.pointerMove(overlay, { pointerId: 1, clientX: 300 })
  fireEvent.pointerUp(overlay, { pointerId: 1, clientX: 300 })
  expect(onFlick).not.toHaveBeenCalled()
})

it('keeps the comparison linked to the try after a refusal', async () => {
  ai.preview = drawn
  ai.compare.mockResolvedValue({ note: 'a fist fight', call_id: 'c1' })
  ai.draw.mockImplementationOnce(async () => { ai.refused = true; return null }).mockResolvedValue(false)
  show(<OutfitPreview outfitId="o1" detail hasRealPhoto cardImageIsPreview={false} />)
  fireEvent.click(screen.getByRole('button', { name: 'Compare with my photo' }))
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Confirm' })) })
  fireEvent.click(box().getByRole('button', { name: 'Redraw' }))
  await screen.findByText(REFUSED)
  ai.refused = false
  fireEvent.change(box().getByRole('textbox'), { target: { value: 'a longer hem' } })
  expect(screen.queryByText(/comparison/i)).not.toBeInTheDocument()
  fireEvent.click(box().getByRole('button', { name: 'Redraw' }))
  await waitFor(() => expect(ai.draw).toHaveBeenLastCalledWith(true, 'a longer hem', 'c1', 'casual'))
})
