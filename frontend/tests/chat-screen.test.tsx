import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query';
import { act, fireEvent, render as renderComponent, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { ChatScreen } from '@/components/chat-screen';
import { ChatPreferenceCard, type PreferenceCard } from '@/components/chat-preference-card';
import { ChatPieceActionCard, type PieceActionCard } from '@/components/chat-piece-action-card';
import { ChatClearOutCard } from '@/components/chat-clear-out-card';
import { ChatInspirationCard, type InspirationCard } from '@/components/chat-inspiration-card';
import { ChatPiecePhotoCard, type PiecePhotoCard } from '@/components/chat-piece-photo-card';
import { ChatPhotoEditCard } from '@/components/chat-photo-edit-card';
import { ChatPictureCard } from '@/components/chat-picture-card';
import { ChatWishlistCard, type WishlistCard } from '@/components/chat-wishlist-card';
import { ChatTripDeleteCard, type TripDeleteCard } from '@/components/chat-trip-delete-card';
import { api, ApiError } from '@/lib/api';
import { queryKeys } from '@/lib/hooks/query-keys';
import { createQueryClient } from '@/lib/query-client';
import { toast } from 'sonner';

vi.mock('next-intl', () => ({
  useLocale: () => 'en',
  useTranslations: () => {
    const translate = (key: string, values?: { value?: string; type?: string; clean?: number; total?: number }) => key === 'rules.anyType' ? `${values?.type} (any)` : key === 'rules.theirsForType' ? values?.type : key === 'cleanCount' ? `${values?.clean}/${values?.total}` : values?.value ?? key;
    translate.has = () => true;
    translate.rich = (_key: string, values: { settings: (label: string) => React.ReactNode }) => values.settings('settings');
    return translate;
  },
}));

const saved = [{ kind: 'own_key', key_status: 'saved' }];

function render(element: React.ReactElement, client = new QueryClient()) {
  return renderComponent(<QueryClientProvider client={client}>{element}</QueryClientProvider>);
}

it.each([
  ['created', '/dashboard/wardrobe?item=piece'],
  ['wishlist_duplicate', '/dashboard/considering/piece'],
] as const)('opens the %s result when the card response was lost', async (status, href) => {
  let reading = 0;
  vi.mocked(api.get).mockImplementation(async () => (++reading === 1 ? { result: null } : { kind: 'piece_photo_create', status, item_id: 'piece' }) as never);
  vi.spyOn(api, 'post').mockRejectedValue(new Error('connection lost'));
  const close = vi.fn();
  render(<ChatPiecePhotoCard id={7} card={{ version: 1, kind: 'piece_photo_create', photo_id: 'photo' }} photo={null} onClose={close} />);
  const confirm = await screen.findByRole('button');
  await waitFor(() => expect(confirm).toBeEnabled());
  fireEvent.click(confirm);
  const link = await screen.findByRole('link');
  expect(link).toHaveAttribute('href', href);
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  link.addEventListener('click', (event) => event.preventDefault());
  fireEvent.click(link);
  expect(close).toHaveBeenCalledOnce();
});

it.each(['piece_photo_create', 'wishlist_photo_create'] as const)(
  'lets you read all the notes before confirming %s', async (kind) => {
    const lastLine = 'Check the stitching near the left cuff.';
    const notes = `Check the measurements. ${'Compare with the blue shirt. '.repeat(20)}${lastLine}`;
    const card: PiecePhotoCard = { version: 1, kind, photo_id: 'photo', notes, currency: 'USD' };
    render(<ChatPiecePhotoCard id={7} card={card} photo={null} onClose={vi.fn()} />);
    const open = screen.getByRole('button', { expanded: false });
    expect(screen.queryByText(lastLine, { exact: false })).toBeNull();
    fireEvent.click(open);
    expect(screen.getByText(notes, { exact: false })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { expanded: true }));
    expect(screen.queryByText(lastLine, { exact: false })).toBeNull();
  },
);

it.each(['extra', 'changed', 'job'] as const)('handles an existing piece photo card: %s', async (scenario) => {
  let saved = false;
  const savedResult = { kind: 'piece_photo_attach', purpose: 'extra', item_id: 'piece' };
  vi.mocked(api.get).mockImplementation(async (path) => (path === '/items/piece'
    ? { id: 'piece', name: 'Shirt', type: 't-shirt', image_url: '/photos/images/current.jpg' } : saved ? savedResult : { result: null }) as never);
  vi.spyOn(api, 'post').mockImplementation(async () => {
    if (scenario !== 'extra') {
      const detail = scenario === 'changed' ? 'This has changed. Ask again.' : 'Item has a background job in progress';
      throw new ApiError(detail, 409, { detail });
    }
    saved = true;
    return savedResult as never;
  });
  const close = vi.fn();
  const { container } = render(<ChatPiecePhotoCard id={7} card={{ version: 1, kind: 'piece_photo_attach', photo_id: 'photo', item_id: 'piece', purpose: scenario === 'extra' ? 'extra' : 'primary', piece_name: 'Shirt', piece_type: 't-shirt', piece_image_url: '/photos/images/piece.jpg', piece_photo_source: 'photo' }} photo={null} onClose={close} />);
  const confirm = await screen.findByRole('button');
  await waitFor(() => expect(confirm).toBeEnabled());
  if (scenario === 'extra') expect(container.querySelector('img')?.getAttribute('src')).toContain(encodeURIComponent('/photos/images/current.jpg'));
  fireEvent.click(confirm);
  if (scenario !== 'extra') {
    await screen.findByRole('alert');
    if (scenario === 'changed') expect(screen.queryByRole('button')).not.toBeInTheDocument();
    else await waitFor(() => expect(confirm).toBeEnabled());
    return;
  }
  const link = await screen.findByRole('link');
  expect(link).toHaveAttribute('href', '/dashboard/wardrobe?item=piece');
  link.addEventListener('click', (event) => event.preventDefault());
  fireEvent.click(link);
  expect(close).toHaveBeenCalledOnce();
});

it('closes chat when opening the outfit from an inspiration card', async () => {
  vi.mocked(api.get).mockResolvedValue({ result: null } as never);
  const close = vi.fn();
  const card: InspirationCard = { version: 1, kind: 'inspiration_delete', import_id: 'look', look: { id: 'look', outfit_id: 'outfit', image_url: '/look.jpg', slots: [], items: [] } };
  render(<ChatInspirationCard id={7} card={card} onClose={close} />);
  const link = await screen.findByRole('link');
  link.addEventListener('click', (event) => event.preventDefault());
  fireEvent.click(link);
  expect(close).toHaveBeenCalledOnce();
});

it('loads the current piece photo after confirming an edit and after reopening the card', async () => {
  let confirmed = false;
  let imageUrl = '/photos/images/offered.jpg';
  const savedResult = { kind: 'photo_edit', status: 'done', item_id: 'piece', wishlist: false };
  vi.mocked(api.get).mockImplementation(async path => (path === '/items/piece'
    ? { image_url: imageUrl } : confirmed ? savedResult : { result: null }) as never);
  vi.spyOn(api, 'post').mockImplementation(async () => {
    confirmed = true;
    imageUrl = '/photos/images/rotated.jpg';
    return savedResult as never;
  });
  const card = <ChatPhotoEditCard id={7} card={{
    kind: 'photo_edit', version: 1, item_id: 'piece', action: 'rotate_right',
    piece_name: 'Shirt', piece_type: 't-shirt', piece_image_url: imageUrl,
  }} onClose={vi.fn()} />;
  const first = render(card);
  const confirm = await screen.findByRole('button');
  await waitFor(() => expect(confirm).toBeEnabled());
  expect(first.container.querySelector('img')?.src).toContain(encodeURIComponent(imageUrl));
  fireEvent.click(confirm);
  await screen.findByRole('link');
  await waitFor(() => expect(first.container.querySelector('img')?.src).toContain(encodeURIComponent(imageUrl)));
  first.unmount();
  imageUrl = '/photos/images/current.jpg';
  const reopened = render(card);
  await waitFor(() => expect(reopened.container.querySelector('img')?.src).toContain(encodeURIComponent(imageUrl)));
});

it('clears an error once the inspiration card has a result', async () => {
  let reading = 0;
  vi.mocked(api.get).mockImplementation(async () => (++reading === 1 ? { result: null } : { kind: 'inspiration_add', status: 'running' }) as never);
  vi.spyOn(api, 'post').mockRejectedValue(new Error('connection lost'));
  render(<ChatInspirationCard id={7} card={{ version: 1, kind: 'inspiration_add', photo_id: 'photo' }} onClose={vi.fn()} />);
  const confirm = await screen.findByRole('button');
  await waitFor(() => expect(confirm).toBeEnabled());
  fireEvent.click(confirm);
  await waitFor(() => expect(screen.queryByRole('button')).not.toBeInTheDocument());
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
});

it.each(['cached', 'previously drawn', 'finishes while open'])('opens a picture that is %s and refreshes only after visible drawing', async (state) => {
  const picture = '/photos/picture.jpg';
  const ready = { kind: 'picture', status: 'ready', image_url: picture, outfit_id: 'outfit', may_have_paid: state !== 'cached' };
  const drawing = state === 'finishes while open';
  vi.mocked(api.get).mockResolvedValue((drawing ? { kind: 'picture', status: 'running', may_have_paid: true } : ready) as never);
  const client = new QueryClient();
  const readOutfit = vi.fn().mockResolvedValue({ id: 'outfit' });
  function OutfitScreen() {
    useQuery({ queryKey: queryKeys.outfitPreview('outfit'), queryFn: readOutfit });
    return null;
  }
  const close = vi.fn();
  renderComponent(<QueryClientProvider client={client}>
    <OutfitScreen />
    <ChatPictureCard id={9} card={{ version: 1, kind: 'picture', piece_ids: [], ...(state === 'cached' && { cached_revision: 'current' }) }} onClose={close} />
  </QueryClientProvider>);
  if (drawing) {
    await screen.findByRole('status');
    vi.mocked(api.get).mockResolvedValue(ready as never);
    act(() => client.setQueryData(queryKeys.chatCardResult.card(9), ready));
  }
  expect(await screen.findByRole('img')).toHaveAttribute('src', picture);
  if (drawing) await waitFor(() => expect(readOutfit).toHaveBeenCalledTimes(2));
  else expect(readOutfit).toHaveBeenCalledTimes(1);
  const link = screen.getByRole('link');
  expect(link).toHaveAttribute('href', '/dashboard/outfits/outfit');
  link.addEventListener('click', (event) => event.preventDefault());
  fireEvent.click(link);
  expect(close).toHaveBeenCalledOnce();
  expect(screen.queryByRole('button')).not.toBeInTheDocument();
});

it.each(['wishlist', 'trip'] as const)('shows a saved %s result after its confirmation response is lost', async (kind) => {
  let reads = 0;
  let finishRefetch: () => void = () => {};
  const refetched = new Promise<void>((resolve) => { finishRefetch = resolve; });
  const savedResult = kind === 'wishlist' ? { kind: 'wishlist_action', combined: 2 } : { kind: 'trip_delete' };
  vi.mocked(api.get).mockImplementation(async () => {
    if (++reads === 1) return { result: null } as never;
    finishRefetch();
    return savedResult as never;
  });
  vi.spyOn(api, 'post').mockRejectedValue(new Error('connection lost'));
  const card: WishlistCard = { version: 1, kind: 'wishlist_action', action: { kind: 'bought', piece_id: 'piece' }, piece_name: 'Coat', old_values: {} };
  const trip: TripDeleteCard = { version: 1, kind: 'trip_delete', trip_id: 'trip', destination: 'Paris', start_date: '2027-01-01', end_date: '2027-01-02', planned_days: 2, unused_outfits: 1 };
  render(kind === 'wishlist' ? <ChatWishlistCard id={7} card={card} /> : <ChatTripDeleteCard id={7} card={trip} />);
  const confirm = await screen.findByRole('button');
  await waitFor(() => expect(confirm).toBeEnabled());
  fireEvent.click(confirm);
  await act(async () => { await refetched; });
  expect(screen.queryByRole('button')).not.toBeInTheDocument();
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
});
const earlier = [
  { id: 'chat-1', first_message: 'Hello', last_message_at: '2026-01-01T00:00:00Z' },
  { id: 'old-chat', first_message: 'Old connection', last_message_at: '2026-01-01T00:00:00Z' },
];
const firstPage = {
  latest_turn: { id: 'turn-1', status: 'finished' },
  events: [
    { id: 1, turn_id: 'turn-1', kind: 'user_message', payload: { text: 'Hello' } },
    { id: 2, turn_id: 'turn-1', kind: 'text', payload: { text: 'Scripted ' } },
  ],
  next_after: 2,
  has_more: true,
};
const lastPage = {
  latest_turn: { id: 'turn-1', status: 'finished' },
  events: [
    { id: 3, turn_id: 'turn-1', kind: 'text', payload: { text: 'reply' } },
    { id: 4, turn_id: 'turn-1', kind: 'turn_done', payload: { status: 'finished' } },
  ],
  next_after: 4,
  has_more: false,
};

beforeEach(() => {
  vi.spyOn(api, 'get').mockImplementation(async (path, options) => {
    if (path === '/users/me/chat-connections') return saved as never;
    if (path === '/chats') return earlier as never;
    if (path === '/chats/old-chat/events') return {
      latest_turn: { id: 'old-turn', status: 'failed' },
      events: [
        { id: 5, turn_id: 'old-turn', kind: 'user_message', payload: { text: 'Old connection' } },
        { id: 6, turn_id: 'old-turn', kind: 'error', payload: { code: 'not_configured' } },
        { id: 7, turn_id: 'key-turn', kind: 'user_message', payload: { text: 'Key question' } },
        { id: 8, turn_id: 'key-turn', kind: 'error', payload: { code: 'key_refused' } },
        { id: 9, turn_id: 'model-turn', kind: 'user_message', payload: { text: 'Model question' } },
        { id: 10, turn_id: 'model-turn', kind: 'error', payload: { code: 'model_unavailable' } },
        { id: 11, turn_id: 'unknown-turn', kind: 'user_message', payload: { text: 'Unknown question' } },
        { id: 12, turn_id: 'unknown-turn', kind: 'error', payload: { code: 'future_error_code' } },
      ],
      next_after: 12,
      has_more: false,
    } as never;
    if (path.endsWith('/events')) return (options?.params?.after === '0' ? firstPage : lastPage) as never;
    throw new Error(`Unexpected path ${path}`);
  });
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.useRealTimers();
  localStorage.clear();
});

it.each([
  [{ kind: 'body_measurement', name: 'waist', value: 32, unit: 'in' }, 76.2, 81.3, '30 in', '32 in'],
  [{ kind: 'cold_threshold', value: 30, unit: 'F' }, 10, -1, '50°F', '30°F'],
])('shows preference values in Settings units', async (change, oldValue, newValue, before, after) => {
  localStorage.setItem('wardrowbe_unit_system', 'imperial');
  vi.mocked(api.get).mockImplementation(async (path) => {
    if (path === '/users/me') return { id: 'person' } as never;
    if (path === '/users/me/preferences') return { temperature_unit: 'fahrenheit' } as never;
    if (path === '/chats/cards/7/result') return { result: null } as never;
    throw new Error(`Unexpected path ${path}`);
  });
  const card = { version: 1, kind: 'preference_change', change, old_value: oldValue, new_value: newValue } as PreferenceCard;
  render(<ChatPreferenceCard id={7} card={card} />);
  await waitFor(() => expect(screen.getByRole('button', { name: 'confirm' })).toBeEnabled());
  expect(screen.getByText(before as string)).toBeInTheDocument();
  expect(screen.getByText(after as string)).toBeInTheDocument();
});

it('confirms a piece change and keeps its result after reopening', async () => {
  let savedResult = false;
  vi.mocked(api.get).mockImplementation(async (path) => {
    if (path === '/items/piece') return { id: 'piece', type: 't-shirt', name: 'Old name' } as never;
    if (path === '/chats/cards/7/result') return (savedResult ? { kind: 'piece_action', action: 'edit' } : { result: null }) as never;
    throw new Error(`Unexpected path ${path}`);
  });
  vi.spyOn(api, 'post').mockImplementation(async () => {
    savedResult = true;
    return { kind: 'piece_action', action: 'edit' } as never;
  });
  const card: PieceActionCard = { version: 1, kind: 'piece_action', action: { kind: 'edit', piece_id: 'piece', changes: { name: 'New name' } }, old_values: { name: 'Old name' }, piece_name: 'Old name' };
  const view = render(<ChatPieceActionCard id={7} card={card} />);
  await waitFor(() => expect(screen.getByRole('button', { name: 'confirm' })).toBeEnabled());
  expect(screen.getByText('New name')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'confirm' }));
  expect(api.post).toHaveBeenCalledWith('/chats/cards/7/log');
  await waitFor(() => expect(screen.queryByRole('button', { name: 'confirm' })).not.toBeInTheDocument());
  view.unmount();
  render(<ChatPieceActionCard id={7} card={card} />);
  await waitFor(() => expect(screen.queryByRole('button', { name: 'confirm' })).not.toBeInTheDocument());
});

it('keeps the deleted piece name after reopening', () => {
  const client = new QueryClient();
  client.setQueryData(queryKeys.chatCardResult.card(7), { kind: 'piece_action', action: 'delete' });
  const card: PieceActionCard = {
    version: 1, kind: 'piece_action', action: { kind: 'delete', piece_id: 'piece' },
    old_values: { token: 'snapshot', outfits: [], more_outfits: 0, photo_count: 1, history_count: 0 }, piece_name: 'Torn shirt',
  };
  renderComponent(<QueryClientProvider client={client}><ChatPieceActionCard id={7} card={card} /></QueryClientProvider>);
  expect(screen.getByText('Torn shirt')).toBeInTheDocument();
  expect(screen.queryByText('pieceGone')).not.toBeInTheDocument();
  expect(screen.queryByRole('button')).not.toBeInTheDocument();
});

it('shows the holder and type when removing a rule owned by another piece', async () => {
  vi.mocked(api.get).mockImplementation(async (path) => {
    if (path === '/items/piece') return { id: 'piece', type: 'jeans', name: 'Personal piece' } as never;
    if (path === '/items/holder') return { id: 'holder', type: 't-shirt', name: 'Holder' } as never;
    if (path === '/chats/cards/7/result') return { result: null } as never;
    throw new Error(`Unexpected path ${path}`);
  });
  const card: PieceActionCard = { version: 1, kind: 'piece_action', action: { kind: 'remove_rule', piece_id: 'piece', rule_id: 'rule' }, old_values: { piece_id: 'holder', target_type: 'jeans', kind: 'never' }, piece_name: 'Personal piece' };
  const client = new QueryClient();
  client.setQueryData(queryKeys.item('piece'), { id: 'piece', type: 'jeans', name: 'Personal piece' });
  client.setQueryData(queryKeys.item('holder'), { id: 'holder', type: 't-shirt', name: 'Holder' });
  renderComponent(<QueryClientProvider client={client}><ChatPieceActionCard id={7} card={card} /></QueryClientProvider>);
  expect(screen.getAllByText(/Holder/).length).toBeGreaterThan(0);
  expect(screen.getByText(/jeans \(any\)/)).toBeInTheDocument();
});

it.each([
  [2, 2, 1, 1, '2/2', '1/1'],
  [3, 1, 2, undefined, '1/3', '1/2'],
])('shows clean copies on a quantity edit', (oldQuantity, oldClean, nextQuantity, nextClean, before, after) => {
  const client = new QueryClient();
  client.setQueryData(queryKeys.item('piece'), { id: 'piece', type: 't-shirt', name: 'Shirt' });
  const card: PieceActionCard = { version: 1, kind: 'piece_action', action: { kind: 'edit', piece_id: 'piece', changes: { quantity: nextQuantity } }, old_values: { quantity: oldQuantity, clean_count: oldClean }, effects: nextClean === undefined ? {} : { clean_count: nextClean }, piece_name: 'Shirt' };
  renderComponent(<QueryClientProvider client={client}><ChatPieceActionCard id={7} card={card} /></QueryClientProvider>);
  expect(screen.getByText(before as string)).toBeInTheDocument();
  expect(screen.getByText(after as string)).toBeInTheDocument();
});

it('opens outfit suggestions for a piece marked to wear more', async () => {
  vi.mocked(api.get).mockImplementation(async (path) => {
    if (path === '/chats/cards/7/result') return { kind: 'clear_out' } as never;
    if (path === '/items/piece-1') return { id: 'piece-1', type: 'shirt', image_path: '' } as never;
    throw new Error(`Unexpected path ${path}`);
  });
  const close = vi.fn();
  render(<ChatClearOutCard id={7} card={{ version: 1, kind: 'clear_out', item_id: 'piece-1', outcome: 'wear_more', reason: null, old_answer: null }} onClose={close} />);
  await screen.findByRole('button', { name: 'undo' });
  const link = screen.getByRole('link', { name: 'titles.suggestOutfit' });
  expect(link).toHaveAttribute('href', '/dashboard/suggest?item=piece-1');
  link.addEventListener('click', (event) => event.preventDefault());
  fireEvent.click(link);
  expect(close).toHaveBeenCalledOnce();
});

it('joins paged answer pieces once and restores them when reopening the chat', async () => {
  render(<ChatScreen open onOpenChange={vi.fn()} />);
  await waitFor(() => expect(api.get).toHaveBeenCalledWith('/chats'));
  fireEvent.click(screen.getByRole('button', { name: 'history' }));
  fireEvent.click(screen.getByRole('button', { name: /Hello/ }));
  await waitFor(() => expect(api.get).toHaveBeenCalledWith('/chats/chat-1/events', { params: { after: '2' } }));
  await act(async () => {});
  expect(screen.getByText('Scripted reply')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'new' }));
  fireEvent.click(screen.getByRole('button', { name: 'history' }));
  fireEvent.click(screen.getByRole('button', { name: /Hello/ }));
  expect(await screen.findByText('Scripted reply')).toBeInTheDocument();
  expect(screen.getAllByText('Scripted reply')).toHaveLength(1);
  fireEvent.click(screen.getByRole('button', { name: 'history' }));
  fireEvent.click(screen.getByRole('button', { name: /Old connection/ }));
  await screen.findByText('Unknown question');
  const links = screen.getAllByRole('link', { name: 'settings' });
  expect(links).toHaveLength(3);
  for (const link of links) expect(link).toHaveAttribute('href', '/dashboard/settings/account');
  const alerts = screen.getAllByRole('alert');
  expect(alerts).toHaveLength(4);
  expect(alerts[3]).not.toBeEmptyDOMElement();
  expect(alerts[3]).not.toHaveTextContent('future_error_code');
  expect(screen.getAllByRole('button', { name: 'new' })).toHaveLength(2);
});

it.each([
  ['own_key', true],
  ['harborwall', false],
  ['harborwall', true],
] as const)('retries a new %s chat with the same message ID (photos: %s)', async (kind, images) => {
  if (kind === 'harborwall') {
    const get = vi.mocked(api.get);
    const read = get.getMockImplementation()!;
    get.mockImplementation(async (path, options) => {
      if (path === '/users/me/chat-connections') return [...saved, { kind: 'harborwall', key_status: 'saved', preferred: true }] as never;
      if (path === '/chats/harborwall-capabilities') return { images } as never;
      return read(path, options);
    });
  }
  const originalTimeout = globalThis.setTimeout;
  let retrySend: (() => void) | undefined;
  vi.spyOn(globalThis, 'setTimeout').mockImplementation(((callback: TimerHandler, delay?: number) => {
    if (delay === 1000 && typeof callback === 'function') {
      retrySend = callback as () => void;
      return 1;
    }
    return originalTimeout(callback, delay);
  }) as typeof setTimeout);
  const post = vi.spyOn(api, 'post').mockImplementation(async (path) => {
    if (path.endsWith('/messages') && post.mock.calls.filter(([called]) => called.endsWith('/messages')).length === 1) {
      throw new ApiError('Bad gateway', 502, {});
    }
    return (path.endsWith('/messages') ? { turn_id: 'turn-1' } : {}) as never;
  });
  render(<ChatScreen open onOpenChange={vi.fn()} />);
  await waitFor(() => expect(screen.getByRole('textbox', { name: 'message' })).toBeEnabled());
  if (images) {
    const photo = new File(['made-up picture'], 'jacket.jpg', { type: 'image/jpeg' });
    fireEvent.change(await screen.findByLabelText('addPhoto'), { target: { files: [photo] } });
  } else {
    expect(screen.queryByLabelText('addPhoto')).toBeNull();
  }
  fireEvent.change(screen.getByRole('textbox', { name: 'message' }), { target: { value: 'Hello' } });
  fireEvent.click(screen.getByRole('button', { name: 'send' }));
  await waitFor(() => expect(post.mock.calls.some(([path]) => path.endsWith('/messages'))).toBe(true));
  await act(async () => {});
  expect(retrySend).toBeDefined();
  await act(async () => { retrySend?.(); });
  await waitFor(() => expect(post.mock.calls.filter(([path]) => path.endsWith('/messages'))).toHaveLength(2));
  expect(post.mock.calls.find(([path]) => path === '/chats')?.[1]).toMatchObject({ connection_kind: kind });
  const bodies = post.mock.calls.filter(([path]) => path.endsWith('/messages')).map(([, body]) => body);
  if (images) {
    const first = bodies[0] as FormData;
    const second = bodies[1] as FormData;
    expect(second.get('client_message_id')).toEqual(first.get('client_message_id'));
    expect(second.get('photos')).toEqual(first.get('photos'));
  } else {
    expect(bodies[1]).toEqual(bodies[0]);
  }
});

it.each([
  ['harborwall_photo_chat_old', 422, true],
  ['harborwall_photo_chat_full', 422, true],
  ['key_refused', 422, false],
  ['setup_missing', 422, false],
  ['quota_reached', 429, false],
  ['harborwall_unreachable', 503, false],
] as const)('keeps the draft when Harborwall refuses photos (%s)', async (code, status, needsNewChat) => {
  const get = vi.mocked(api.get);
  const read = get.getMockImplementation()!;
  let showPhotos: (value: { images: boolean }) => void = () => {};
  const capability = new Promise<{ images: boolean }>((resolve) => { showPhotos = resolve; });
  get.mockImplementation(async (path, options) => {
    if (path === '/users/me/chat-connections') return [{ kind: 'harborwall', key_status: 'saved' }] as never;
    if (path === '/chats/harborwall-capabilities') return await capability as never;
    return read(path, options);
  });
  vi.spyOn(api, 'post').mockImplementation(async (path) => {
    if (path.endsWith('/messages')) throw new ApiError(code, status, { detail: code });
    return {} as never;
  });
  render(<ChatScreen open onOpenChange={vi.fn()} />);
  const message = screen.getByRole('textbox', { name: 'message' });
  await waitFor(() => expect(message).toBeEnabled());
  fireEvent.change(message, { target: { value: 'What color is this?' } });
  expect(screen.getByRole('button', { name: 'send' })).toBeEnabled();
  expect(screen.queryByLabelText('addPhoto')).toBeNull();
  await act(async () => showPhotos({ images: true }));
  const photo = new File(['made-up picture'], 'jacket.jpg', { type: 'image/jpeg' });
  fireEvent.change(await screen.findByLabelText('addPhoto'), { target: { files: [photo] } });
  fireEvent.click(screen.getByRole('button', { name: 'send' }));
  await screen.findByRole('button', { name: 'removePhoto' });
  expect(message).toHaveValue('What color is this?');
  expect(screen.getByRole('alert')).toBeInTheDocument();
  if (code === 'key_refused' || code === 'setup_missing') {
    expect(screen.getByRole('link', { name: 'settings' })).toHaveAttribute('href', '/dashboard/settings/account');
  }
  if (needsNewChat) {
    fireEvent.click(screen.getAllByRole('button', { name: 'new' }).at(-1)!);
    expect(message).toHaveValue('What color is this?');
    expect(screen.getByRole('button', { name: 'removePhoto' })).toBeInTheDocument();
    expect(screen.queryByRole('alert')).toBeNull();
  }
});

it('keeps text chat usable when the photo capability cannot be checked', async () => {
  const get = vi.mocked(api.get);
  const read = get.getMockImplementation()!;
  get.mockImplementation(async (path, options) => {
    if (path === '/users/me/chat-connections') return [{ kind: 'harborwall', key_status: 'saved' }] as never;
    if (path === '/chats/harborwall-capabilities') throw new ApiError('harborwall_unreachable', 503, {});
    return read(path, options);
  });
  const showError = vi.spyOn(toast, 'error');
  const post = vi.spyOn(api, 'post').mockResolvedValue({ turn_id: 'turn-1' } as never);
  const client = createQueryClient();
  render(<ChatScreen open onOpenChange={vi.fn()} />, client);
  await waitFor(() => expect(client.getQueryState(['chat-harborwall-capabilities'])?.status).toBe('error'));
  fireEvent.change(screen.getByRole('textbox', { name: 'message' }), { target: { value: 'Hello' } });
  fireEvent.click(screen.getByRole('button', { name: 'send' }));
  await waitFor(() => expect(post.mock.calls.some(([path]) => path.endsWith('/messages'))).toBe(true));
  expect(showError).not.toHaveBeenCalled();
});

it.each(['harborwall_photo_size', 'harborwall_photo_rejected'])('edits a saved photo message after %s', async (code) => {
  vi.mocked(api.get).mockImplementation(async (path) => {
    if (path === '/users/me/chat-connections') return [{ kind: 'harborwall', key_status: 'saved' }] as never;
    if (path === '/chats/harborwall-capabilities') return { images: true } as never;
    if (path === '/chats') return [{ ...earlier[0], connection_kind: 'harborwall' }] as never;
    return {
      latest_turn: { id: 'failed', status: 'failed' },
      events: [
        { id: 1, turn_id: 'failed', kind: 'user_message', payload: { text: 'Photo question', photo_ids: ['photo-1'] } },
        { id: 2, turn_id: 'failed', kind: 'error', payload: { code } },
      ],
      next_after: 2,
      has_more: false,
    } as never;
  });
  vi.spyOn(api, 'blob').mockResolvedValue(new Blob(['test photo']));
  const post = vi.spyOn(api, 'post').mockResolvedValue({ turn_id: 'turn-1' } as never);
  render(<ChatScreen open onOpenChange={vi.fn()} />);
  fireEvent.click(screen.getByRole('button', { name: 'history' }));
  fireEvent.click(await screen.findByRole('button', { name: /Hello/ }));
  fireEvent.click(await screen.findByRole('button', { name: 'edit' }));
  fireEvent.click(await screen.findByRole('button', { name: 'removePhoto' }));
  expect(screen.getByRole('textbox', { name: 'message' })).toHaveValue('Photo question');
  expect(post).not.toHaveBeenCalled();
});

it('closes the delete question on navigation and keeps the newly opened chat after deletion', async () => {
  let finishDelete: () => void = () => {};
  const deleting = new Promise<void>((resolve) => { finishDelete = resolve; });
  vi.spyOn(api, 'delete').mockImplementation(async () => deleting as never);
  render(<ChatScreen open onOpenChange={vi.fn()} />);
  await waitFor(() => expect(api.get).toHaveBeenCalledWith('/chats'));
  fireEvent.click(screen.getByRole('button', { name: 'history' }));
  fireEvent.click(screen.getAllByRole('button', { name: 'delete' })[0]);
  expect(screen.getByText('deleteQuestion')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: /Old connection/ }));
  await screen.findByText('Unknown question');
  expect(screen.queryByText('deleteQuestion')).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'history' }));
  fireEvent.click(screen.getAllByRole('button', { name: 'delete' })[0]);
  fireEvent.click(screen.getAllByRole('button', { name: 'delete' }).at(-1)!);
  fireEvent.click(screen.getByRole('button', { name: /Old connection/ }));
  await screen.findByText('Unknown question');
  await act(async () => { finishDelete(); });
  expect(screen.getByText('Unknown question')).toBeInTheDocument();
});

it('returns a refused message to the field so it can be sent again', async () => {
  let messages = 0;
  let connectionRemoved = false;
  let refuse: (error: ApiError) => void = () => {};
  const firstSend = new Promise<never>((_resolve, reject) => { refuse = reject; });
  const post = vi.spyOn(api, 'post').mockImplementation(async (path) => {
    if (path === '/chats' && connectionRemoved) throw new ApiError('not_configured', 409, { detail: 'not_configured' });
    if (path.endsWith('/messages') && ++messages === 1) return firstSend;
    return (path.endsWith('/messages') ? { turn_id: 'turn-1' } : {}) as never;
  });
  render(<ChatScreen open onOpenChange={vi.fn()} />);
  await waitFor(() => expect(api.get).toHaveBeenCalledWith('/chats'));
  fireEvent.click(screen.getByRole('button', { name: 'history' }));
  fireEvent.click(screen.getByRole('button', { name: /Hello/ }));
  await screen.findByText('Scripted reply');
  const input = screen.getByRole('textbox', { name: 'message' });
  await waitFor(() => expect(input).toBeEnabled());
  const photo = new File(['made-up picture'], 'jacket.jpg', { type: 'image/jpeg' });
  fireEvent.change(screen.getByLabelText('addPhoto'), { target: { files: [photo] } });
  fireEvent.change(input, { target: { value: 'Hello' } });
  fireEvent.click(screen.getByRole('button', { name: 'send' }));
  await waitFor(() => expect(post.mock.calls.some(([path]) => path.endsWith('/messages'))).toBe(true));
  fireEvent.click(screen.getByRole('button', { name: 'history' }));
  fireEvent.click(screen.getByRole('button', { name: /Old connection/ }));
  await act(async () => { refuse(new ApiError('rate limited', 429, {})); });
  await screen.findByText('Unknown question');
  fireEvent.click(screen.getByRole('button', { name: 'history' }));
  fireEvent.click(screen.getByRole('button', { name: /Hello/ }));
  await screen.findByRole('alert');
  expect(input).toBeEnabled();
  expect(input).toHaveValue('Hello');
  expect(screen.getByRole('button', { name: 'removePhoto' })).toBeInTheDocument();
  const get = vi.mocked(api.get);
  const read = get.getMockImplementation()!;
  get.mockImplementation((path, options) => path === '/chats/chat-1/events'
    ? Promise.resolve({
      latest_turn: { id: 'turn-1', status: 'failed' },
      events: [
        { id: 100, turn_id: 'turn-1', kind: 'user_message', payload: { text: 'Hello', photo_ids: ['photo-1'] } },
        { id: 101, turn_id: 'turn-1', kind: 'error', payload: { code: 'service_down' } },
      ],
      next_after: 101,
      has_more: false,
    }) as never : read(path, options));
  fireEvent.click(screen.getByRole('button', { name: 'send' }));
  await waitFor(() => expect(post.mock.calls.filter(([path]) => path.endsWith('/messages'))).toHaveLength(2));
  const paths = post.mock.calls.filter(([path]) => path.endsWith('/messages')).map(([path]) => path);
  expect(paths[1]).toBe(paths[0]);
  await screen.findByText('errors.service_down');
  expect(input).toHaveValue('');
  expect(screen.queryByRole('button', { name: 'removePhoto' })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'new' }));
  connectionRemoved = true;
  fireEvent.change(screen.getByRole('textbox', { name: 'message' }), { target: { value: 'Another message' } });
  fireEvent.click(screen.getByRole('button', { name: 'send' }));
  await waitFor(() => expect(screen.getByRole('textbox', { name: 'message' })).toHaveValue('Another message'));
  expect(screen.getByRole('link', { name: 'settings' })).toHaveAttribute('href', '/dashboard/settings/account');
  expect(screen.getByRole('textbox', { name: 'message' })).toHaveValue('Another message');
  expect(screen.getByRole('textbox', { name: 'message' })).toBeEnabled();
  expect(screen.getByRole('button', { name: 'send' })).toBeDisabled();
});

it('shows stopped and interrupted earlier turns and retries the interrupted message', async () => {
  vi.mocked(api.get).mockImplementation(async (path) => {
    if (path === '/users/me/chat-connections') return saved as never;
    if (path === '/chats') return earlier as never;
    if (path.endsWith('/events')) return {
      latest_turn: { id: 'last', status: 'finished' },
      events: [
        { id: 1, turn_id: 'interrupted', kind: 'user_message', payload: { text: 'First message', photo_ids: ['photo-1'] } },
        { id: 2, turn_id: 'interrupted', kind: 'turn_done', payload: { status: 'interrupted' } },
        { id: 3, turn_id: 'stopped', kind: 'user_message', payload: { text: 'Second message' } },
        { id: 4, turn_id: 'stopped', kind: 'turn_done', payload: { status: 'stopped' } },
        { id: 5, turn_id: 'last', kind: 'user_message', payload: { text: 'Latest message' } },
        { id: 6, turn_id: 'last', kind: 'turn_done', payload: { status: 'finished' } },
      ],
      next_after: 6,
      has_more: false,
    } as never;
    throw new Error(`Unexpected path ${path}`);
  });
  const photo = new Blob(['made-up picture'], { type: 'image/jpeg' });
  let failPhoto: (error: Error) => void = () => {};
  const failedPhoto = new Promise<Blob>((_resolve, reject) => { failPhoto = reject; });
  let finishSwitchedPhoto: (value: Blob) => void = () => {};
  const switchedPhoto = new Promise<Blob>((resolve) => { finishSwitchedPhoto = resolve; });
  let finishPhoto: (value: Blob) => void = () => {};
  const waitingPhoto = new Promise<Blob>((resolve) => { finishPhoto = resolve; });
  const loadPhoto = vi.spyOn(api, 'blob').mockResolvedValue(photo);
  const post = vi.spyOn(api, 'post').mockResolvedValue({ turn_id: 'retry-turn' } as never);
  render(<ChatScreen open onOpenChange={vi.fn()} />);
  await waitFor(() => expect(api.get).toHaveBeenCalledWith('/chats'));
  fireEvent.click(screen.getByRole('button', { name: 'history' }));
  fireEvent.click(screen.getByRole('button', { name: /Hello/ }));
  await screen.findByText('Latest message');
  expect(screen.getAllByRole('status')).toHaveLength(2);
  await waitFor(() => expect(loadPhoto).toHaveBeenCalledTimes(1));
  fireEvent.change(screen.getByRole('textbox', { name: 'message' }), { target: { value: 'Another question' } });
  loadPhoto.mockReturnValueOnce(failedPhoto);
  fireEvent.click(screen.getByRole('button', { name: 'tryAgain' }));
  expect(screen.getByRole('button', { name: 'send' })).toBeDisabled();
  await act(async () => { failPhoto(new Error('Photo unavailable')); });
  await screen.findByText('networkError');
  expect(screen.getByRole('button', { name: 'send' })).toBeEnabled();

  loadPhoto.mockReturnValueOnce(switchedPhoto);
  fireEvent.click(screen.getByRole('button', { name: 'tryAgain' }));
  const switchedSignal = loadPhoto.mock.calls.at(-1)?.[1];
  fireEvent.click(screen.getByRole('button', { name: 'new' }));
  expect(switchedSignal?.aborted).toBe(true);
  fireEvent.click(screen.getByRole('button', { name: 'history' }));
  fireEvent.click(screen.getByRole('button', { name: /Hello/ }));
  await screen.findByText('Latest message');
  await waitFor(() => expect(loadPhoto).toHaveBeenCalledTimes(4));
  expect(screen.getByRole('button', { name: 'send' })).toBeEnabled();

  loadPhoto.mockReturnValue(waitingPhoto);
  fireEvent.click(screen.getByRole('button', { name: 'tryAgain' }));
  fireEvent.click(screen.getByRole('button', { name: 'tryAgain' }));
  expect(loadPhoto).toHaveBeenCalledTimes(5);
  expect(screen.getByRole('button', { name: 'send' })).toBeDisabled();
  const input = screen.getByRole('textbox', { name: 'message' });
  fireEvent.submit(input.closest('form')!);
  expect(post).not.toHaveBeenCalled();
  expect(input).toHaveValue('Another question');
  await act(async () => { finishSwitchedPhoto(photo); });
  expect(post).not.toHaveBeenCalled();
  expect(screen.getByRole('button', { name: 'send' })).toBeDisabled();
  await act(async () => { finishPhoto(photo); });
  await waitFor(() => expect(post).toHaveBeenCalled());
  expect(post).toHaveBeenCalledTimes(1);
  const body = post.mock.calls.find(([path]) => path.endsWith('/messages'))?.[1] as FormData;
  expect(body).toBeInstanceOf(FormData);
  expect(body.get('message')).toBe('First message');
  expect(body.get('photos')).toBeInstanceOf(File);
});
