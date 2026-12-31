import type { ReactNode } from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, renderHook, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useOutfitPreview } from '@/lib/hooks/use-outfit-preview';
import { PictureFollower } from '@/components/picture-follower';
import { toast } from 'sonner';

vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }));
const navigation = vi.hoisted(() => ({ push: vi.fn() }));
vi.mock('next/navigation', () => ({ useRouter: () => navigation }));

const saved = { image_url: '/full.jpg', medium_url: '/medium.jpg', stale: false, created_at: 'first', comment: '', drawing: false };
const response = (data: unknown, status = 200) => ({ ok: status < 400, status, json: async () => data }) as Response;
const none = (drawing: boolean) => response({ detail: drawing ? { code: 'NO_PREVIEW', drawing } : 'NO_PREVIEW' }, 404);

let client: QueryClient;
let answer: () => Response;
let finish: (value: Response) => void;
beforeEach(() => {
  vi.useFakeTimers();
  localStorage.clear();
  vi.mocked(toast.success).mockClear();
  vi.mocked(toast.error).mockClear();
  navigation.push.mockClear();
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  answer = () => none(false);
  vi.mocked(fetch).mockReset().mockImplementation(async (_url, options) => (
    options?.method === 'POST' ? new Promise((resolve) => { finish = resolve; }) : answer()
  ));
});

it('recovers a drawing after reload, keeps it from another account, and reports it once', async () => {
  let status = 'running';
  let destination = 'one';
  vi.mocked(fetch).mockImplementation(async (url, options) => {
    if (options?.method === 'POST') return new Promise((resolve) => { finish = resolve; });
    if (String(url).includes('/requests/other')) return response({ status: 'running', outfit_id: 'two' });
    if (String(url).includes('/preview/requests/')) return response({ status, outfit_id: destination });
    return none(false);
  });
  function Drawing() {
    const picture = useOutfitPreview('one');
    return <button onClick={() => { void picture.draw(); }}>Draw</button>;
  }
  const tree = (account: string, show: boolean) => (
    <QueryClientProvider client={client}>
      <PictureFollower key={account} accountId={account}>{show && <Drawing />}</PictureFollower>
    </QueryClientProvider>
  );
  const view = render(tree('first', true));
  await wait();
  localStorage.setItem('picture_requests_v1:first', JSON.stringify([{ id: 'other', outfitId: 'two', pieces: [], startedAt: Date.now(), previousCreatedAt: null }]));
  fireEvent.click(screen.getByRole('button', { name: 'Draw' }));
  await wait();
  expect(posts()).toBe(1);
  view.rerender(tree('second', false));
  status = 'ready';
  destination = 'combined';
  await act(async () => { finish(response(saved)); await vi.advanceTimersByTimeAsync(2001); });
  expect(toast.success).not.toHaveBeenCalled();
  view.rerender(tree('first', false));
  await wait();
  expect(toast.success).toHaveBeenCalledTimes(1);
  const action = vi.mocked(toast.success).mock.calls[0][1]?.action as unknown as { onClick: () => void };
  action.onClick();
  expect(navigation.push).toHaveBeenCalledWith('/dashboard/outfits/combined');
  await wait(4001);
  expect(toast.success).toHaveBeenCalledTimes(1);
  view.rerender(tree('second', false));
  view.rerender(tree('first', false));
  await wait();
  expect(toast.success).toHaveBeenCalledTimes(1);
  expect(posts()).toBe(1);
  expect(JSON.parse(localStorage.getItem('picture_requests_v1:first') ?? '[]').map((request: { id: string }) => request.id)).toEqual(['other']);
});

it('does not notify when the open screen already shows the new picture', async () => {
  let status = 'running';
  let picture: Response = none(false);
  vi.mocked(fetch).mockImplementation(async (url, options) => {
    if (options?.method === 'POST') return new Promise((resolve) => { finish = resolve; });
    if (String(url).includes('/preview/requests/')) return response({ status, outfit_id: 'one' });
    return picture;
  });
  const wrapperWithFollower = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}><PictureFollower accountId="first">{children}</PictureFollower></QueryClientProvider>
  );
  const { result } = renderHook(() => useOutfitPreview('one'), { wrapper: wrapperWithFollower });
  await wait();
  await act(async () => { void result.current.draw(); await vi.advanceTimersByTimeAsync(1); });
  picture = response(saved);
  status = 'ready';
  await act(async () => { finish(picture); await vi.advanceTimersByTimeAsync(1); });
  expect(result.current.preview).toEqual(saved);
  await wait(2001);
  expect(toast.success).not.toHaveBeenCalled();
});

it('reports a failed drawing after leaving the screen', async () => {
  let status = 'running';
  vi.mocked(fetch).mockImplementation(async (url, options) => {
    if (options?.method === 'POST') return new Promise((resolve) => { finish = resolve; });
    if (String(url).includes('/preview/requests/')) return response({ status, outfit_id: 'one' });
    return none(false);
  });
  function Drawing() {
    const picture = useOutfitPreview('one');
    return <button onClick={() => { void picture.draw(); }}>Draw</button>;
  }
  const tree = (show: boolean) => <QueryClientProvider client={client}><PictureFollower accountId="first">{show && <Drawing />}</PictureFollower></QueryClientProvider>;
  const view = render(tree(true));
  await wait();
  fireEvent.click(screen.getByRole('button', { name: 'Draw' }));
  await wait();
  view.rerender(tree(false));
  status = 'failed';
  await act(async () => { finish(response({ detail: 'PREVIEW_FAILED' }, 502)); await vi.advanceTimersByTimeAsync(1); });
  await wait(2001);
  expect(toast.error).toHaveBeenCalledTimes(1);
  const action = vi.mocked(toast.error).mock.calls[0][1]?.action as unknown as { onClick: () => void };
  action.onClick();
  expect(navigation.push).toHaveBeenCalledWith('/dashboard/outfits/one');
  expect(posts()).toBe(1);
});

it.each([
  ['the server has not seen the request', () => response({ detail: 'PREVIEW_REQUEST_NOT_FOUND' }, 404), false, false],
  ['the network is unavailable', () => { throw new TypeError('offline'); }, true, false],
  ['the session needs to refresh', () => response({}, 401), true, false],
  ['the server is unavailable', () => response({}, 502), true, false],
  ['the server response is malformed', () => response({ status: 'unknown' }), true, false],
  ['the network is unavailable for a day', () => { throw new TypeError('offline'); }, true, true],
])('handles %s after a minute without sending another drawing', async (_name, statusResponse, follows, expires) => {
  let recovered = false;
  vi.mocked(fetch).mockImplementation(async (url, options) => {
    if (options?.method === 'POST') return new Promise((resolve) => { finish = resolve; });
    if (String(url).includes('/preview/requests/')) return recovered ? response({ status: 'ready', outfit_id: 'one' }) : statusResponse();
    return none(false);
  });
  function Drawing() {
    const picture = useOutfitPreview('one');
    return <button onClick={() => { void picture.draw(); }}>Draw</button>;
  }
  const tree = (show: boolean) => <QueryClientProvider client={client}><PictureFollower accountId="first">{show && <Drawing />}</PictureFollower></QueryClientProvider>;
  const view = render(tree(true));
  await wait();
  fireEvent.click(screen.getByRole('button', { name: 'Draw' }));
  await wait();
  view.rerender(tree(false));
  expect(toast.error).not.toHaveBeenCalled();
  vi.setSystemTime(Date.now() + 60_001);
  await act(async () => { window.dispatchEvent(new Event('focus')); await vi.advanceTimersByTimeAsync(1); });
  expect(toast.error).not.toHaveBeenCalled();
  vi.setSystemTime(Date.now() + 14 * 60 * 1000);
  await act(async () => { window.dispatchEvent(new Event('focus')); await vi.advanceTimersByTimeAsync(1); });
  expect(toast.error).not.toHaveBeenCalled();
  expect(JSON.parse(localStorage.getItem('picture_requests_v1:first') ?? '[]')).toHaveLength(follows ? 1 : 0);
  if (follows) {
    if (expires) vi.setSystemTime(Date.now() + 24 * 60 * 60 * 1000);
    else recovered = true;
    await act(async () => { window.dispatchEvent(new Event('focus')); await vi.advanceTimersByTimeAsync(1); });
    expect(toast.error).not.toHaveBeenCalled();
    expect(toast.success).toHaveBeenCalledTimes(expires ? 0 : 1);
    expect(JSON.parse(localStorage.getItem('picture_requests_v1:first') ?? '[]')).toHaveLength(0);
  }
  expect(posts()).toBe(1);
  await act(async () => { finish(response(saved)); await vi.advanceTimersByTimeAsync(1); });
});

it('reports a server-expired drawing when the app returns after the claim limit', async () => {
  let status = 'running';
  vi.mocked(fetch).mockImplementation(async (url, options) => {
    if (options?.method === 'POST') return new Promise((resolve) => { finish = resolve; });
    if (String(url).includes('/preview/requests/')) return response({ status, outfit_id: 'one' });
    return none(false);
  });
  function Drawing() {
    const picture = useOutfitPreview('one');
    return <button onClick={() => { void picture.draw(); }}>Draw</button>;
  }
  const tree = (show: boolean) => <QueryClientProvider client={client}><PictureFollower accountId="first">{show && <Drawing />}</PictureFollower></QueryClientProvider>;
  const view = render(tree(true));
  await wait();
  fireEvent.click(screen.getByRole('button', { name: 'Draw' }));
  await wait();
  view.rerender(tree(false));
  status = 'failed';
  vi.setSystemTime(Date.now() + 15 * 60 * 1000 + 1);
  await act(async () => { window.dispatchEvent(new Event('focus')); await vi.advanceTimersByTimeAsync(1); });
  expect(toast.error).toHaveBeenCalledTimes(1);
  expect(posts()).toBe(1);
  await act(async () => { finish(response(saved)); await vi.advanceTimersByTimeAsync(1); });
});

it('reports a refusal after the drawing screen closes', async () => {
  let status = 'running';
  vi.mocked(fetch).mockImplementation(async (url, options) => {
    if (options?.method === 'POST') return new Promise((resolve) => { finish = resolve; });
    if (String(url).includes('/preview/requests/')) return response({ status, outfit_id: 'one' });
    return none(false);
  });
  function Drawing() {
    const picture = useOutfitPreview('one');
    return <button onClick={() => { void picture.draw(true, 'a note'); }}>Draw</button>;
  }
  const tree = (show: boolean) => <QueryClientProvider client={client}><PictureFollower accountId="first">{show && <Drawing />}</PictureFollower></QueryClientProvider>;
  const view = render(tree(true));
  await wait();
  fireEvent.click(screen.getByRole('button', { name: 'Draw' }));
  await wait();
  view.rerender(tree(false));
  status = 'refused';
  await act(async () => { finish(response({ detail: 'PREVIEW_REFUSED' }, 422)); await vi.advanceTimersByTimeAsync(2001); });
  expect(toast.error).toHaveBeenCalledTimes(1);
  expect(posts()).toBe(1);
});

it('keeps a finished picture until the app is visible after the phone is locked', async () => {
  let status = 'running';
  let visibility: DocumentVisibilityState = 'visible';
  const visibilityState = vi.spyOn(document, 'visibilityState', 'get').mockImplementation(() => visibility);
  vi.mocked(fetch).mockImplementation(async (url, options) => {
    if (options?.method === 'POST') return new Promise((resolve) => { finish = resolve; });
    if (String(url).includes('/preview/requests/')) return response({ status, outfit_id: 'one' });
    return none(false);
  });
  function Drawing() {
    const picture = useOutfitPreview('one');
    return <button onClick={() => { void picture.draw(); }}>Draw</button>;
  }
  const tree = (show: boolean) => <QueryClientProvider client={client}><PictureFollower accountId="first">{show && <Drawing />}</PictureFollower></QueryClientProvider>;
  const view = render(tree(true));
  await wait();
  fireEvent.click(screen.getByRole('button', { name: 'Draw' }));
  await wait();
  view.rerender(tree(false));
  visibility = 'hidden';
  status = 'ready';
  await act(async () => { finish(response(saved)); await vi.advanceTimersByTimeAsync(2001); });
  expect(toast.success).not.toHaveBeenCalled();
  visibility = 'visible';
  await act(async () => { document.dispatchEvent(new Event('visibilitychange')); await vi.advanceTimersByTimeAsync(1); });
  expect(toast.success).toHaveBeenCalledTimes(1);
  visibilityState.mockRestore();
});

it('checks again after a long lock even if an earlier status read has not returned', async () => {
  let visibility: DocumentVisibilityState = 'visible';
  const visibilityState = vi.spyOn(document, 'visibilityState', 'get').mockImplementation(() => visibility);
  let reads = 0;
  vi.mocked(fetch).mockImplementation(async (url) => {
    if (String(url).includes('/preview/requests/')) {
      reads += 1;
      if (reads === 1) return new Promise(() => {});
      return response({ status: 'ready', outfit_id: 'one' });
    }
    return none(false);
  });
  localStorage.setItem('picture_requests_v1:first', JSON.stringify([{ id: 'request', outfitId: 'one', pieces: [], previousCreatedAt: null, startedAt: Date.now() }]));
  render(<QueryClientProvider client={client}><PictureFollower accountId="first">{null}</PictureFollower></QueryClientProvider>);
  await wait();
  visibility = 'hidden';
  vi.setSystemTime(Date.now() + 16 * 60 * 1000);
  visibility = 'visible';
  await act(async () => { document.dispatchEvent(new Event('visibilitychange')); await vi.advanceTimersByTimeAsync(1); });
  expect(toast.success).toHaveBeenCalledTimes(1);
  visibilityState.mockRestore();
});

it('warns when the browser cannot save a drawing for later', async () => {
  const storage = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new Error('Storage unavailable'); });
  const wrapperWithFollower = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}><PictureFollower accountId="first">{children}</PictureFollower></QueryClientProvider>
  );
  const { result } = renderHook(() => useOutfitPreview('one'), { wrapper: wrapperWithFollower });
  await wait();
  await act(async () => { void result.current.draw(); await vi.advanceTimersByTimeAsync(1); });
  expect(toast.error).toHaveBeenCalledTimes(1);
  expect(posts()).toBe(1);
  await act(async () => { finish(response(saved)); await vi.advanceTimersByTimeAsync(1); });
  storage.mockRestore();
});
afterEach(() => { client.clear(); vi.useRealTimers(); });

const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;
const screenOf = () => renderHook(() => useOutfitPreview('one'), { wrapper });
const wait = (milliseconds = 1) => act(async () => { await vi.advanceTimersByTimeAsync(milliseconds); });
const posts = () => vi.mocked(fetch).mock.calls.filter(([, options]) => options?.method === 'POST').length;

it('follows a drawing it did not start until the picture is there', async () => {
  answer = () => none(true);
  const { result } = screenOf();
  await wait();
  expect(result.current).toMatchObject({ preview: null, drawing: true, pending: true });
  const invalidate = vi.spyOn(client, 'invalidateQueries');
  answer = () => response(saved);
  await wait(2001);
  expect(result.current).toMatchObject({ preview: saved, drawing: false, error: false });
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ['outfit', 'one'] });
  const reads = vi.mocked(fetch).mock.calls.length;
  await wait(10_000);
  expect(fetch).toHaveBeenCalledTimes(reads);
  expect(posts()).toBe(0);
});

it('keeps the failed redraw and old picture until the next try', async () => {
  answer = () => response({ ...saved, drawing: true });
  const { result } = screenOf();
  await wait();
  expect(result.current).toMatchObject({ drawing: true, error: false });
  expect(result.current.preview?.created_at).toBe('first');
  answer = () => response(saved);
  await wait(2001);
  expect(result.current).toMatchObject({ preview: saved, drawing: false, error: true });
  await act(async () => { await client.refetchQueries({ queryKey: ['outfit-preview', 'one'] }); });
  await wait();
  expect(result.current.error).toBe(true);
  await act(async () => { void result.current.draw(true); await vi.advanceTimersByTimeAsync(1); });
  expect(result.current).toMatchObject({ drawing: true, error: false });
  await act(async () => { finish(response({ ...saved, created_at: 'second' })); await vi.advanceTimersByTimeAsync(1); });
  expect(result.current).toMatchObject({ drawing: false, error: false });
});

it('waits for a running drawing instead of asking for another', async () => {
  answer = () => none(true);
  const { result } = screenOf();
  await wait();
  let outcome!: Promise<boolean | null>;
  await act(async () => { outcome = result.current.draw(); await vi.advanceTimersByTimeAsync(1); });
  answer = () => response(saved);
  await wait(2001);
  expect(await outcome).toBe(true);
  expect(result.current.preview).toEqual(saved);
  expect(posts()).toBe(0);
});

it('shows one drawing on two screens and sends one request', async () => {
  const first = screenOf();
  const second = screenOf();
  await wait();
  await act(async () => {
    void first.result.current.draw();
    expect(await second.result.current.draw()).toBe(false);
    await vi.advanceTimersByTimeAsync(1);
  });
  expect([first, second].map(({ result }) => result.current.drawing)).toEqual([true, true]);
  await act(async () => { finish(response(saved)); await vi.advanceTimersByTimeAsync(1); });
  expect([first, second].map(({ result }) => result.current)).toMatchObject([{ preview: saved, drawing: false }, { preview: saved, drawing: false }]);
  expect(posts()).toBe(1);
});

it('sends one drawing when the screen closes during the saved-picture read', async () => {
  const { result, unmount } = screenOf();
  await wait();
  let releaseRead!: (value: Response) => void;
  let readStarted!: () => void;
  const started = new Promise<void>((resolve) => { readStarted = resolve; });
  vi.mocked(fetch).mockImplementation(async (_url, options) => {
    if (options?.method === 'POST') return response(saved);
    readStarted();
    return new Promise<Response>((resolve, reject) => {
      releaseRead = resolve;
      options?.signal?.addEventListener('abort', () => reject(new Error('aborted')));
    });
  });
  let outcome!: Promise<boolean | null>;
  act(() => { outcome = result.current.draw(); });
  await act(async () => { await started; });
  unmount();
  await act(async () => { releaseRead(none(false)); await outcome; });
  expect(posts()).toBe(1);
});

it('does not send another paid request when the client retries failed mutations', async () => {
  client.setDefaultOptions({ queries: { retry: false }, mutations: { retry: 1 } });
  vi.mocked(fetch).mockImplementation(async (_url, options) => options?.method === 'POST' ? response({}, 500) : none(false));
  const { result } = screenOf();
  await wait();
  let outcome!: Promise<boolean | null>;
  await act(async () => { outcome = result.current.draw(true); await vi.advanceTimersByTimeAsync(4000); });
  expect(await outcome).toBe(false);
  expect(posts()).toBe(1);
});

it('goes on showing the drawing on the other screen, and on a return, after its own screen closed', async () => {
  const first = screenOf();
  const second = screenOf();
  await wait();
  await act(async () => { void first.result.current.draw(); await vi.advanceTimersByTimeAsync(1); });
  answer = () => none(true);
  first.unmount();
  await wait();
  expect(second.result.current.drawing).toBe(true);
  second.unmount();
  const back = screenOf();
  await wait();
  expect(back.result.current.drawing).toBe(true);
  answer = () => response(saved);
  await wait(2001);
  expect(back.result.current.preview).toEqual(saved);
  expect(posts()).toBe(1);
});

it('follows a redraw started elsewhere when asked for the picture', async () => {
  answer = () => response({ ...saved, drawing: true });
  const { result } = screenOf();
  await act(async () => { expect(await result.current.draw()).toBe(true); });
  await wait();
  expect(result.current).toMatchObject({ drawing: true, pending: true });
  expect(result.current.preview?.created_at).toBe('first');
  // Longer than one request may take: the server still says that it draws.
  await wait(210_000);
  expect(result.current).toMatchObject({ drawing: true, error: false });
  answer = () => response({ ...saved, created_at: 'second' });
  await wait(2001);
  expect(result.current).toMatchObject({ drawing: false, error: false });
  expect(result.current.preview?.created_at).toBe('second');
  expect(posts()).toBe(0);
});

it('says that a drawing it followed ended without a picture', async () => {
  answer = () => response({ ...saved, drawing: true });
  const { result } = screenOf();
  await wait();
  expect(result.current).toMatchObject({ drawing: true, drawingFailed: false });
  answer = () => response(saved);
  await wait(2001);
  expect(result.current).toMatchObject({ drawing: false, drawingFailed: true, error: true });
});

it.each([
  ['the outfit is gone', 404, 'Outfit not found', false],
  ['the outfit holds other pieces', 409, 'PREVIEW_PIECES_CHANGED', true],
])('stops following a drawing when %s', async (_name, status, detail, piecesChanged) => {
  answer = () => none(true);
  const { result } = screenOf();
  await wait();
  answer = () => response({ detail }, status);
  await wait(2001);
  expect(result.current).toMatchObject({ drawing: false, pending: false, error: true, piecesChanged });
  const reads = vi.mocked(fetch).mock.calls.length;
  await wait(10_000);
  expect(fetch).toHaveBeenCalledTimes(reads);
});

const unreachable = () => { throw new TypeError('Network failed'); };

it.each([['a network drop', unreachable], ['a busy server', () => response({}, 503)]])('keeps following a drawing through %s', async (_name, broken) => {
  answer = () => none(true);
  const { result } = screenOf();
  await wait();
  answer = broken;
  await wait(8001);
  expect(result.current).toMatchObject({ drawing: true, error: false });
  answer = () => response(saved);
  await wait(2001);
  expect(result.current).toMatchObject({ preview: saved, drawing: false, error: false });
});

it('gives up on a drawing when every read fails', async () => {
  answer = () => response({ ...saved, drawing: true });
  const { result } = screenOf();
  await wait();
  answer = () => response({}, 503);
  await wait(30_000);
  expect(result.current).toMatchObject({ drawing: false, drawingFailed: false, pending: false, error: true });
  expect(result.current.preview?.created_at).toBe('first');
  const reads = vi.mocked(fetch).mock.calls.length;
  await wait(10_000);
  expect(fetch).toHaveBeenCalledTimes(reads);
});

it('drops the failure when a new picture turns up', async () => {
  answer = () => none(true);
  const { result } = screenOf();
  await wait();
  answer = () => none(false);
  await wait(2001);
  expect(result.current.error).toBe(true);
  answer = () => response(saved);
  await act(async () => { await client.refetchQueries({ queryKey: ['outfit-preview', 'one'] }); });
  await wait();
  expect(result.current).toMatchObject({ preview: saved, error: false });
  await act(async () => { void result.current.draw(true); await vi.advanceTimersByTimeAsync(1); });
  await act(async () => { finish(response({ detail: 'PREVIEW_FAILED' }, 502)); await vi.advanceTimersByTimeAsync(1); });
  expect(result.current.error).toBe(true);
  answer = () => response({ ...saved, created_at: 'second' });
  await act(async () => { await client.refetchQueries({ queryKey: ['outfit-preview', 'one'] }); });
  await wait();
  expect(result.current).toMatchObject({ preview: { ...saved, created_at: 'second' }, error: false });
});

it('says the drawing was refused, and not that it failed', async () => {
  const { result } = screenOf();
  await wait();
  await act(async () => { void result.current.draw(true, 'a fist fight'); await vi.advanceTimersByTimeAsync(1); });
  await act(async () => { finish(response({ detail: 'PREVIEW_REFUSED' }, 422)); await vi.advanceTimersByTimeAsync(1); });
  expect(result.current).toMatchObject({ refused: true, error: false, drawing: false });
});

it('keeps a refusal from also reading as a failed drawing that was followed', async () => {
  answer = () => response({ ...saved, drawing: false });
  const { result } = screenOf();
  await wait();
  await act(async () => { void result.current.draw(true, 'a fist fight'); await vi.advanceTimersByTimeAsync(1); });
  // A read during the drawing sees it, and the next one sees that it ended without a picture.
  answer = () => response({ ...saved, drawing: true });
  await act(async () => { await client.refetchQueries({ queryKey: ['outfit-preview', 'one'] }); });
  answer = () => response(saved);
  await wait(2001);
  await act(async () => { finish(response({ detail: 'PREVIEW_REFUSED' }, 422)); await vi.advanceTimersByTimeAsync(1); });
  expect(result.current).toMatchObject({ refused: true, error: false, drawingFailed: false });
});

it('answers a refused drawing apart from a failed one', async () => {
  const { result } = screenOf();
  await wait();
  let outcome!: Promise<boolean | null>;
  await act(async () => { outcome = result.current.draw(true, 'a fist fight'); await vi.advanceTimersByTimeAsync(1); });
  await act(async () => { finish(response({ detail: 'PREVIEW_REFUSED' }, 422)); await vi.advanceTimersByTimeAsync(1); });
  expect(await outcome).toBeNull();
});
