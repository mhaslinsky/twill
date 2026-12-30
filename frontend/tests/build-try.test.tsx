import { LightboxProvider } from '@/lib/lightbox-context';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import StudioEditorPage from '@/app/dashboard/outfits/new/page';
import { ApiError } from '@/lib/api';
import { queryKeys } from '@/lib/hooks/query-keys';

type Fake = { id: string; type: string; name: string };
type Record_ = { id: string; items: string[]; saved: boolean; drawing?: boolean; picture?: { image_url: string; medium_url: string; created_at: string; stale: boolean; stale_reasons?: string[]; comment: string } };

const server = vi.hoisted(() => ({
  records: [] as any[],
  calls: [] as string[],
  drawn: 0,
  sent: [] as unknown[],
  refuseNote: false,
  failDraw: false,
  noPhoto: false,
  differ: false,
  /** The record takes other pieces right after the try answers. */
  drift: false,
  /** The try route answers only once this settles, and then refuses. */
  refusal: undefined as Promise<void> | undefined,
  hold: undefined as Promise<void> | undefined,
}));

vi.mock('sonner', () => ({ toast: { error: vi.fn(), success: vi.fn(), info: vi.fn() } }));
vi.mock('next/image', () => ({ default: ({ fill, ...props }: any) => <img {...props} /> }));
vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }), useSearchParams: () => new URLSearchParams() }));
vi.mock('@/lib/hooks/use-user', () => ({ useUserToday: () => () => '2026-12-23' }));
vi.mock('@/lib/hooks/use-translated-constants', () => ({ useTypeLabel: () => (value: string) => value, useSubtypeLabel: () => (value: string) => value, useColorLabel: () => (value: string) => value }));
vi.mock('@/components/shared/occasion-chips', () => ({
  OccasionChips: ({ onSelect }: { onSelect: (value: string) => void }) => (
    <button type="button" onClick={() => onSelect('casual')}>casual</button>
  ),
}));
vi.mock('@/components/shared/item-picker', () => ({ ItemPicker: () => null }));
vi.mock('@/components/shared/clone-to-lookbook-dialog', () => ({ CloneToLookbookDialog: () => null }));

const wardrobe: Record<string, Fake[]> = {
  tops: [{ id: 'tee', type: 't-shirt', name: 'Tee' }, { id: 'polo', type: 'polo', name: 'Polo' }],
  bottoms: [{ id: 'jeans', type: 'jeans', name: 'Jeans' }],
  socks: [{ id: 'grey', type: 'socks', name: 'Grey socks' }, { id: 'red', type: 'socks', name: 'Red socks' }],
};
/** The pieces that tell one record from another; small ones such as socks do not. */
const core = (ids: string[]) => ids.filter((id) => !wardrobe.socks.some((sock) => sock.id === id));
const every = () => Object.values(wardrobe).flat();
const fail = (status: number, detail: string) => new ApiError(detail, status, { detail });
const same = (first: string[], second: string[]) => [...first].sort().join() === [...second].sort().join();

vi.mock('@/lib/api', async (importOriginal) => {
  const real = await importOriginal<typeof import('@/lib/api')>();
  const recordOf = (url: string) => server.records.find((record) => url.includes(`/outfits/${record.id}/`));
  const checkPieces = (record: Record_, asked: string[]) => {
    if (!same(asked, record.items)) throw new real.ApiError('changed', 409, { detail: 'PREVIEW_PIECES_CHANGED' });
  };
  return {
    ...real,
    api: {
      get: async (url: string, options?: { params: Record<string, string> }) => {
        if (url === '/items') {
          const items = options!.params.type ? every().filter((item) => item.type === options!.params.type) : wardrobe[options!.params.group] ?? [];
          return { items, page: 1, has_more: false, total: items.length, page_size: 20 };
        }
        if (url.startsWith('/items/')) return every().find((item) => `/items/${item.id}` === url);
        server.calls.push(`GET ${url}`);
        const record = recordOf(url)!;
        checkPieces(record, new URLSearchParams(url.split('?')[1]).getAll('item_ids'));
        if (!record.picture) throw new real.ApiError('none', 404, { detail: record.drawing ? { code: 'NO_PREVIEW', drawing: true } : 'NO_PREVIEW' });
        return record.picture;
      },
      post: async (url: string, body?: any) => {
        if (url === '/outfits/suggest-name') return { name: null };
        server.calls.push(`POST ${url}`);
        if (url === '/outfits/try') {
          if (server.refusal) {
            await server.refusal;
            throw fail(500, 'BROKEN');
          }
          let record = server.records.find((entry) => same(core(entry.items), core(body.items)));
          // A try takes the new small pieces, and its picture is then older than they are.
          if (record && !record.saved && !server.differ && !same(record.items, body.items)) {
            record.items = body.items;
            if (record.picture) record.picture = { ...record.picture, stale: true, stale_reasons: ['clothes'] };
          }
          if (!record) {
            record = { id: `try-${server.records.length + 1}`, items: server.differ ? [...body.items, 'belt'] : body.items, saved: false };
            server.records.push(record);
          }
          const items = record.items.map((id: string) => every().find((item) => item.id === id) ?? { id, type: 'belt', name: 'Belt' });
          if (server.drift) record.items = ['polo'];
          return { outfit: { id: record.id, items }, only_try: !record.saved, saved: record.saved, small_pieces_differ: server.differ };
        }
        if (url === '/outfits/studio') {
          server.records.find((record) => same(record.items, body.items))!.saved = true;
          return { id: 'saved' };
        }
        const record = recordOf(url)!;
        checkPieces(record, body.item_ids);
        server.sent.push(body);
        if (server.noPhoto) throw fail(409, 'NO_PREVIEW_PHOTO');
        record.drawing = true;
        await server.hold;
        record.drawing = false;
        if (server.refuseNote) throw fail(422, 'PREVIEW_REFUSED');
        if (server.failDraw) throw fail(500, 'BROKEN');
        server.drawn += 1;
        record.picture = { image_url: `/${record.id}-${server.drawn}.jpg`, medium_url: `/${record.id}-${server.drawn}.jpg`, created_at: `${server.drawn}`, stale: false, comment: '' };
        return record.picture;
      },
    },
  };
});

const SLIDE = 236;
const scrolled = new WeakMap<Element, number>();

beforeEach(() => {
  vi.spyOn(Element.prototype, 'clientWidth', 'get').mockReturnValue(SLIDE);
  Object.defineProperty(Element.prototype, 'scrollLeft', {
    configurable: true,
    get() { return scrolled.get(this) ?? 0; },
    set(value: number) { scrolled.set(this, value); },
  });
  window.localStorage.clear();
  window.sessionStorage.clear();
  Object.assign(server, { records: [], calls: [], drawn: 0, sent: [], refuseNote: false, failDraw: false, noPhoto: false, differ: false, drift: false, refusal: undefined, hold: undefined });
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  delete (Element.prototype as { scrollLeft?: number }).scrollLeft;
});

const lane = (row: string) => document.querySelector(`[data-row="${row}"]`) as HTMLElement;
const shown = (row: string) => lane(row)?.querySelector('[aria-current="true"]')?.textContent;
function swipeTo(row: string, name: string) {
  const list = lane(row).querySelector('ul')!;
  const position = Array.from(list.children).findIndex((slide) => slide.textContent === name);
  act(() => {
    list.scrollLeft = position * SLIDE;
    fireEvent.scroll(list);
  });
}
async function open(client = new QueryClient()) {
  render(<QueryClientProvider client={client}><LightboxProvider><StudioEditorPage /></LightboxProvider></QueryClientProvider>);
  await waitFor(() => expect(shown('top')).toBe('Tee'));
  await waitFor(() => expect(shown('bottom')).toBe('Jeans'));
}
const button = (name: string) => screen.getByRole('button', { name });
const tap = (name: string) => fireEvent.click(button(name));
const picture = () => screen.queryByRole('img', { name: 'preview' })?.getAttribute('src') ?? null;
const pictured = (source: string) => waitFor(() => expect(picture()).toBe(source));
const tries = () => server.calls.filter((call) => call === 'POST /outfits/try').length;
const draws = () => server.calls.filter((call) => /^POST \/outfits\/try-\d+\/preview/.test(call));
function gate() {
  let release = () => {};
  server.hold = new Promise<void>((resolve) => { release = resolve; });
  return () => act(async () => release());
}


async function sendBox(label = 'see') {
  const box = within(await screen.findByRole('dialog', { name: label }));
  fireEvent.click(box.getByRole('button', { name: label }));
}
async function drawFromBuild(action = 'seeOnMe', label = 'see') {
  tap(action);
  await sendBox(label);
}

it('tries on, tries again with a changed piece, and saves with the picture', async () => {
  await open();
  await drawFromBuild();
  await pictured('/try-1-1.jpg');
  tap('changePieces');
  await waitFor(() => expect(shown('top')).toBe('Tee'));
  swipeTo('top', 'Polo');
  await drawFromBuild();
  await pictured('/try-2-2.jpg');

  fireEvent.click(button('save'));
  const sheet = await screen.findByRole('dialog');
  fireEvent.change(within(sheet).getByLabelText(/^name/), { target: { value: 'Friday' } });
  fireEvent.click(within(sheet).getByRole('button', { name: 'casual' }));
  fireEvent.click(within(sheet).getByRole('button', { name: 'save' }));
  await waitFor(() => expect(server.records.filter((record) => record.saved)).toHaveLength(1));
  expect(server.records.find((record) => record.saved).picture.image_url).toBe('/try-2-2.jpg');
});

it('asks nothing on a swipe', async () => {
  await open();
  swipeTo('top', 'Polo');
  swipeTo('top', 'Tee');
  expect(server.calls).toEqual([]);
});

it('keeps a picture drawn for other pieces off the screen, and finds it again', async () => {
  const release = gate();
  await open();
  await drawFromBuild();
  await waitFor(() => expect(draws()).toHaveLength(1));
  tap('changePieces');
  await waitFor(() => expect(shown('top')).toBe('Tee'));
  swipeTo('top', 'Polo');
  expect(button('seeOnMe')).toBeEnabled();
  await release();
  await waitFor(() => expect(server.drawn).toBe(1));
  await act(async () => {});
  expect(picture()).toBeNull();
  expect(shown('top')).toBe('Polo');
  swipeTo('top', 'Tee');
  expect(picture()).toBeNull();
  tap('seeOnMe');
  await pictured('/try-1-1.jpg');
  expect(draws()).toHaveLength(1);
});

it('shows the drawing that lands after its pieces are back', async () => {
  const release = gate();
  await open();
  await drawFromBuild();
  await waitFor(() => expect(draws()).toHaveLength(1));
  tap('changePieces');
  await waitFor(() => expect(shown('top')).toBe('Tee'));
  swipeTo('top', 'Polo');
  swipeTo('top', 'Tee');
  expect(screen.getAllByRole('status').map((region) => region.textContent)).toContain('drawing');
  await release();
  await pictured('/try-1-1.jpg');
});

it('holds the picture’s place while it is drawn, and gives the rows back on request', async () => {
  const release = gate();
  await open();
  await drawFromBuild();
  await waitFor(() => expect(draws()).toHaveLength(1));
  expect(lane('top')).toBeNull();
  expect(screen.getByRole('status')).toHaveTextContent('drawingTime');
  await waitFor(() => expect(screen.getByRole('link', { name: /Jeans/ })).toBeInTheDocument());
  tap('changePieces');
  await waitFor(() => expect(shown('top')).toBe('Tee'));
  expect(screen.getAllByRole('status').map((region) => region.textContent)).toContain('drawing');
  tap('drawing');
  expect(screen.getByRole('status')).toHaveTextContent('drawingTime');
  tap('changePieces');
  await release();
  await pictured('/try-1-1.jpg');
  expect(draws()).toHaveLength(1);
});

it('finds the drawing again after the page was left, without asking for another', async () => {
  const release = gate();
  await open();
  await drawFromBuild();
  await waitFor(() => expect(draws()).toHaveLength(1));
  cleanup();
  render(<QueryClientProvider client={new QueryClient()}><LightboxProvider><StudioEditorPage /></LightboxProvider></QueryClientProvider>);
  await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('drawingTime'));
  await waitFor(() => expect(tries()).toBe(2));
  await release();
  await waitFor(() => expect(picture()).toBe('/try-1-1.jpg'), { timeout: 4000 });
  expect(draws()).toHaveLength(1);
});

it('shows a redraw again over the old picture after the page was left', async () => {
  server.records.push({ id: 'try-1', items: ['tee', 'jeans'], saved: true, picture: { image_url: '/old.jpg', medium_url: '/old.jpg', created_at: '0', stale: true, stale_reasons: ['person'], comment: '' } });
  const release = gate();
  await open();
  tap('seeOnMe');
  await pictured('/old.jpg');
  await drawFromBuild('redraw', 'redraw');
  await waitFor(() => expect(draws()).toHaveLength(1));
  // The server answers a read with its picture and says that it is drawing.
  server.records[0].picture.drawing = true;
  cleanup();
  render(<QueryClientProvider client={new QueryClient()}><LightboxProvider><StudioEditorPage /></LightboxProvider></QueryClientProvider>);
  await pictured('/old.jpg');
  expect(screen.getByRole('status')).toHaveTextContent('drawingTime');
  await release();
  await waitFor(() => expect(picture()).toBe('/try-1-1.jpg'), { timeout: 4000 });
  expect(draws()).toHaveLength(1);
});

it('follows a redraw that was started on the outfit page', async () => {
  server.records.push({ id: 'try-1', items: ['tee', 'jeans'], saved: true, picture: { image_url: '/old.jpg', medium_url: '/old.jpg', created_at: '0', stale: false, comment: '', drawing: true } as any });
  await open();
  tap('seeOnMe');
  await pictured('/old.jpg');
  expect(await screen.findByRole('status')).toHaveTextContent('drawingTime');
  server.records[0].picture = { image_url: '/new.jpg', medium_url: '/new.jpg', created_at: '1', stale: false, comment: '' };
  await waitFor(() => expect(picture()).toBe('/new.jpg'), { timeout: 4000 });
  expect(screen.queryByRole('status')).toBeNull();
  expect(draws()).toEqual([]);
});

it('draws nothing by itself when the drawing had failed by the return', async () => {
  const release = gate();
  server.failDraw = true;
  await open();
  await drawFromBuild();
  await waitFor(() => expect(draws()).toHaveLength(1));
  cleanup();
  await release();
  await open();
  await waitFor(() => expect(button('seeOnMe')).toBeEnabled());
  expect(draws()).toHaveLength(1);
  expect(window.sessionStorage.getItem('try_on_waiting_v1')).toBe('[]');
});

it('shows a picture that exists without drawing, and redraws an old one only on Redraw', async () => {
  server.records.push({ id: 'try-1', items: ['tee', 'jeans'], saved: true, picture: { image_url: '/old.jpg', medium_url: '/old.jpg', created_at: '0', stale: true, stale_reasons: ['person'], comment: '' } });
  await open();
  tap('seeOnMe');
  await pictured('/old.jpg');
  expect(screen.getByText('personChanged')).toBeInTheDocument();
  expect(draws()).toEqual([]);
  await drawFromBuild('redraw', 'redraw');
  await pictured('/try-1-1.jpg');
  expect(screen.queryByText('personChanged')).toBeNull();
  expect(draws()).toEqual(['POST /outfits/try-1/preview?regenerate=true']);
});

it('says the picture shows other small pieces, and asks about the pieces it holds', async () => {
  server.differ = true;
  await open();
  await drawFromBuild();
  await pictured('/try-1-1.jpg');
  expect(screen.getByText('otherSmallPieces')).toBeInTheDocument();
  expect(server.calls).toContain('GET /outfits/try-1/preview?item_ids=belt&item_ids=jeans&item_ids=tee');
});

it('leads to the body photo when there is none', async () => {
  server.noPhoto = true;
  await open();
  await drawFromBuild();
  expect(await screen.findByRole('link', { name: 'addPhoto' })).toHaveAttribute('href', '/dashboard/settings/preview#preview-photo');
});

it('says a drawing failed and tries again', async () => {
  server.failDraw = true;
  await open();
  await drawFromBuild();
  expect(await screen.findByRole('alert')).toHaveTextContent('failed');
  server.failDraw = false;
  await drawFromBuild('tryAgain');
  await pictured('/try-1-1.jpg');
});

it('gets its own line when the record holds other pieces by now', async () => {
  server.drift = true;
  await open();
  tap('seeOnMe');
  expect(await screen.findByText('piecesChanged')).toBeInTheDocument();
  expect(picture()).toBeNull();
  expect(server.drawn).toBe(0);
});

it('sends one request for two quick taps', async () => {
  const release = gate();
  await open();
  const see = button('seeOnMe');
  act(() => { fireEvent.click(see); fireEvent.click(see); });
  await sendBox();
  await release();
  await pictured('/try-1-1.jpg');
  expect(tries()).toBe(1);
  expect(draws()).toHaveLength(1);
});

it('works from the typing screen', async () => {
  await open();
  tap('typeAPiece');
  await drawFromBuild();
  await pictured('/try-1-1.jpg');
  tap('changePieces');
  expect(screen.getByRole('textbox', { name: 'typeAPiece' })).toBeInTheDocument();
});

/** Picks socks, which goes back to the rows by itself. */
async function wear(socks: string) {
  tap('add.socks');
  fireEvent.click((await screen.findByText(socks)).closest('button')!);
}

it('shows the earlier picture as old, with Redraw, for other socks, and draws nothing', async () => {
  await open();
  await wear('Grey socks');
  await drawFromBuild();
  await pictured('/try-1-1.jpg');
  tap('changePieces');
  tap('remove');
  await wear('Red socks');
  tap('seeOnMe');
  expect(await screen.findByText('clothesChanged')).toBeInTheDocument();
  expect(button('redraw')).toBeEnabled();
  expect(picture()).toBe('/try-1-1.jpg');
  expect(draws()).toHaveLength(1);
});

it('drops a finished drawing once its pieces are off the screen', async () => {
  const client = new QueryClient();
  const reads = () => server.calls.filter((call) => call.startsWith('GET ')).length;
  const refetch = () => act(() => client.refetchQueries({ queryKey: ['outfit-preview'], type: 'active' }));
  await open(client);
  await drawFromBuild();
  await pictured('/try-1-1.jpg');
  tap('changePieces');
  await waitFor(() => expect(shown('top')).toBe('Tee'));
  let before = reads();
  await refetch();
  expect(reads()).toBe(before + 1);
  swipeTo('top', 'Polo');
  before = reads();
  await refetch();
  expect(reads()).toBe(before);
});

it('drops a refusal that arrives after the pieces changed', async () => {
  let release = () => {};
  server.refusal = new Promise<void>((resolve) => { release = resolve; });
  await open();
  tap('seeOnMe');
  tap('changePieces');
  await waitFor(() => expect(shown('top')).toBe('Tee'));
  swipeTo('top', 'Polo');
  await act(async () => release());
  swipeTo('top', 'Tee');
  expect(screen.queryByRole('alert')).toBeNull();
  expect(button('seeOnMe')).toBeEnabled();
});

it('opens the box without drawing and leaves no waiting drawing after cancel and return', async () => {
  await open();
  tap('seeOnMe');
  const dialog = within(await screen.findByRole('dialog'));
  expect(draws()).toEqual([]);
  fireEvent.click(dialog.getByRole('button', { name: 'cancel' }));
  expect(screen.queryByRole('dialog')).toBeNull();
  cleanup();
  await open();
  expect(tries()).toBe(1);
  expect(draws()).toEqual([]);
  expect(button('seeOnMe')).toBeEnabled();
});

it('sends the note and pose once for the selected pieces and preserves a refused note', async () => {
  const client = new QueryClient();
  client.setQueryDefaults(queryKeys.preferences, { staleTime: Infinity });
  client.setQueryData(queryKeys.preferences, { preview_preferences: { pose: 'casual' } });
  server.refuseNote = true;
  await open(client);
  tap('seeOnMe');
  const dialog = within(await screen.findByRole('dialog', { name: 'see' }));
  fireEvent.change(dialog.getByRole('textbox'), { target: { value: 'Show the shoes' } });
  fireEvent.change(dialog.getByRole('combobox'), { target: { value: 'walking' } });
  await sendBox();
  expect(await screen.findByRole('alert')).toHaveTextContent('refused');
  expect(screen.getByRole('textbox')).toHaveValue('Show the shoes');
  expect(server.sent).toEqual([{ item_ids: ['jeans', 'tee'], note: 'Show the shoes', pose: 'walking' }]);
});

it('drops the unsent box when the pieces change', async () => {
  await open();
  tap('seeOnMe');
  const dialog = within(await screen.findByRole('dialog', { name: 'see' }));
  fireEvent.change(dialog.getByRole('textbox'), { target: { value: 'Show the tee' } });
  swipeTo('top', 'Polo');
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(draws()).toEqual([]);
  tap('seeOnMe');
  expect(within(await screen.findByRole('dialog', { name: 'see' })).getByRole('textbox')).toHaveValue('');
});

it.each([true, false])('keeps the typing dialog interactive on a phone (starts at phone width: %s)', async (startsOnPhone) => {
  const query = new EventTarget() as EventTarget & { matches: boolean };
  query.matches = startsOnPhone;
  vi.spyOn(window, 'matchMedia').mockImplementation(() => query as MediaQueryList);
  server.refuseNote = true;
  const outside = document.createElement('aside');
  document.body.append(outside);
  await open();
  tap('typeAPiece');
  if (startsOnPhone) await waitFor(() => expect(outside).toHaveAttribute('inert'));
  tap('seeOnMe');
  const box = await screen.findByRole('dialog', { name: 'see' });
  if (!startsOnPhone) {
    query.matches = true;
    act(() => query.dispatchEvent(new Event('change')));
  }
  await waitFor(() => expect(outside).not.toHaveAttribute('inert'));
  fireEvent.click(within(box).getByRole('button', { name: 'cancel' }));
  await waitFor(() => expect(outside).toHaveAttribute('inert'));
  outside.remove();
  tap('seeOnMe');
  const retry = await screen.findByRole('dialog', { name: 'see' });
  await waitFor(() => expect(retry.closest('[inert]')).toBeNull());
  fireEvent.change(within(retry).getByRole('textbox'), { target: { value: 'Show the shoes' } });
  await sendBox();
  expect(await screen.findByRole('alert')).toHaveTextContent('refused');
  const reopened = await screen.findByRole('dialog', { name: 'see' });
  await waitFor(() => expect(reopened.closest('[inert]')).toBeNull());
  expect(within(reopened).getByRole('textbox')).toHaveValue('Show the shoes');
  fireEvent.click(within(reopened).getByRole('button', { name: 'cancel' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
});

it.each(['refused', 'failed'])('restores the note when returning to a drawing that %s offscreen', async (failure) => {
  const release = gate();
  await open();
  tap('seeOnMe');
  const box = within(await screen.findByRole('dialog', { name: 'see' }));
  fireEvent.change(box.getByRole('textbox'), { target: { value: 'Show the tee' } });
  await sendBox();
  await waitFor(() => expect(draws()).toHaveLength(1));
  tap('changePieces');
  swipeTo('top', 'Polo');
  server.refuseNote = failure === 'refused';
  server.failDraw = failure === 'failed';
  await release();
  swipeTo('top', 'Tee');
  const restored = within(await screen.findByRole('dialog', { name: 'see' }));
  expect(restored.getByRole('textbox')).toHaveValue('Show the tee');
  expect(restored.getByRole('alert')).toHaveTextContent(failure);
  server.refuseNote = false;
  server.failDraw = false;
  await sendBox();
  await pictured('/try-1-1.jpg');
});

it('keeps the note and refreshes the try on the next tap after the server changes small pieces', async () => {
  await open();
  await wear('Grey socks');
  tap('seeOnMe');
  const box = within(await screen.findByRole('dialog', { name: 'see' }));
  fireEvent.change(box.getByRole('textbox'), { target: { value: 'Show the socks' } });
  server.records[0].items = ['tee', 'jeans', 'red'];
  await sendBox();
  expect(await screen.findByRole('textbox', { name: 'note' })).toHaveValue('Show the socks');
  expect(screen.getByRole('alert')).toHaveTextContent('piecesChanged');
  expect(draws()).toHaveLength(0);
  await sendBox();
  await waitFor(() => expect(tries()).toBe(2));
  expect(await screen.findByRole('textbox', { name: 'note' })).toHaveValue('Show the socks');
  expect(draws()).toHaveLength(0);
  await sendBox();
  await pictured('/try-1-1.jpg');
  expect(server.sent).toEqual([{ item_ids: ['grey', 'jeans', 'tee'], note: 'Show the socks' }]);
});

it('shows loading rather than drawing while the free lookup is held', async () => {
  let release = () => {};
  server.refusal = new Promise<void>((resolve) => { release = resolve; });
  await open();
  tap('seeOnMe');
  expect(screen.getByRole('status')).toHaveTextContent('loading');
  expect(screen.getByRole('status')).not.toHaveTextContent('drawingTime');
  expect(draws()).toEqual([]);
  await act(async () => release());
});
