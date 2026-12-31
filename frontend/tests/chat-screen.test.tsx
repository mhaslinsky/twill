import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { ChatScreen } from '@/components/chat-screen';
import { api, ApiError, NetworkError } from '@/lib/api';

vi.mock('next-intl', () => ({
  useLocale: () => 'en',
  useTranslations: () => {
    const translate = (key: string) => key;
    translate.rich = (_key: string, values: { settings: (label: string) => React.ReactNode }) => values.settings('settings');
    return translate;
  },
}));

const saved = [{ kind: 'own_key', key_status: 'saved' }];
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
      ],
      next_after: 6,
      has_more: false,
    } as never;
    if (path.endsWith('/events')) return (options?.params?.after === '0' ? firstPage : lastPage) as never;
    throw new Error(`Unexpected path ${path}`);
  });
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.useRealTimers();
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
  await screen.findByRole('alert');
  expect(screen.getByRole('link', { name: 'settings' })).toHaveAttribute('href', '/dashboard/settings/account');
  expect(screen.getAllByRole('button', { name: 'new' })).toHaveLength(2);
});

it('reuses the message ID when a dropped connection is retried', async () => {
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
      throw new NetworkError();
    }
    return {} as never;
  });
  render(<ChatScreen open onOpenChange={vi.fn()} />);
  await waitFor(() => expect(screen.getByRole('textbox', { name: 'message' })).toBeEnabled());
  fireEvent.change(screen.getByRole('textbox', { name: 'message' }), { target: { value: 'Hello' } });
  fireEvent.click(screen.getByRole('button', { name: 'send' }));
  await waitFor(() => expect(post.mock.calls.some(([path]) => path.endsWith('/messages'))).toBe(true));
  await waitFor(() => expect(retrySend).toBeDefined());
  await act(async () => { retrySend?.(); });
  await waitFor(() => expect(post.mock.calls.filter(([path]) => path.endsWith('/messages'))).toHaveLength(2));
  expect(post.mock.calls.find(([path]) => path === '/chats')?.[1]).toMatchObject({ connection_kind: 'own_key' });
  const bodies = post.mock.calls.filter(([path]) => path.endsWith('/messages')).map(([, body]) => body);
  expect(bodies[1]).toEqual(bodies[0]);
});

it('returns a refused message to the field so it can be sent again', async () => {
  let messages = 0;
  let refuse: (error: ApiError) => void = () => {};
  const firstSend = new Promise<never>((_resolve, reject) => { refuse = reject; });
  const post = vi.spyOn(api, 'post').mockImplementation(async (path) => {
    if (path.endsWith('/messages') && ++messages === 1) return firstSend;
    return {} as never;
  });
  render(<ChatScreen open onOpenChange={vi.fn()} />);
  const input = screen.getByRole('textbox', { name: 'message' });
  await waitFor(() => expect(input).toBeEnabled());
  fireEvent.change(input, { target: { value: 'Hello' } });
  fireEvent.click(screen.getByRole('button', { name: 'send' }));
  await waitFor(() => expect(post.mock.calls.some(([path]) => path.endsWith('/messages'))).toBe(true));
  fireEvent.click(screen.getByRole('button', { name: 'history' }));
  fireEvent.click(screen.getByRole('button', { name: /Hello/ }));
  await act(async () => { refuse(new ApiError('rate limited', 429, {})); });
  await screen.findByRole('alert');
  expect(input).toBeEnabled();
  expect(input).toHaveValue('Hello');
  fireEvent.click(screen.getByRole('button', { name: 'send' }));
  await waitFor(() => expect(post.mock.calls.filter(([path]) => path.endsWith('/messages'))).toHaveLength(2));
  const paths = post.mock.calls.filter(([path]) => path.endsWith('/messages')).map(([path]) => path);
  expect(paths[1]).toBe(paths[0]);
  await waitFor(() => expect(input).toHaveValue(''));
});

it('shows stopped and interrupted earlier turns and retries the interrupted message', async () => {
  vi.mocked(api.get).mockImplementation(async (path) => {
    if (path === '/users/me/chat-connections') return saved as never;
    if (path === '/chats') return earlier as never;
    if (path.endsWith('/events')) return {
      latest_turn: { id: 'last', status: 'finished' },
      events: [
        { id: 1, turn_id: 'interrupted', kind: 'user_message', payload: { text: 'First message' } },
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
  const post = vi.spyOn(api, 'post').mockResolvedValue({} as never);
  render(<ChatScreen open onOpenChange={vi.fn()} />);
  await waitFor(() => expect(api.get).toHaveBeenCalledWith('/chats'));
  fireEvent.click(screen.getByRole('button', { name: 'history' }));
  fireEvent.click(screen.getByRole('button', { name: /Hello/ }));
  await screen.findByText('Latest message');
  expect(screen.getAllByRole('status')).toHaveLength(2);
  fireEvent.click(screen.getByRole('button', { name: 'tryAgain' }));
  await waitFor(() => expect(post).toHaveBeenCalledWith('/chats/chat-1/messages', expect.objectContaining({ message: 'First message' })));
});
