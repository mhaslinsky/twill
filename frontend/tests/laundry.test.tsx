import { QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { ClosetLaundryLink, Laundry } from '@/components/look/laundry';
import { NetworkError } from '@/lib/api';
import { createQueryClient } from '@/lib/query-client';
import { queryKeys } from '@/lib/hooks/query-keys';
import { MAX_PAGE_SIZE } from '@/lib/pagination';
import { toast } from 'sonner';
import type { Item } from '@/lib/types';

const peer = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock('next-intl', async (importOriginal) => ({
  ...await importOriginal<typeof import('next-intl')>(),
  useLocale: () => 'en',
  useTranslations: () => Object.assign(
    (key: string, values?: { count?: number }) => values?.count === undefined ? key : `${key}:${values.count}`,
    { has: () => true },
  ),
}));
vi.mock('sonner', () => ({ toast: { error: vi.fn(), success: vi.fn() } }));
vi.mock('@/lib/api', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  api: peer,
}));

function piece(id: string, type = 'shirt', extra: Partial<Item> = {}) {
  return { id, name: id, type, quantity: 1, clean_count: 0, wears_since_wash: 1,
    effective_wash_interval: 2, ...extra };
}

let wash: ReturnType<typeof piece>[];
let worn: ReturnType<typeof piece>[];

beforeEach(() => {
  wash = [piece('Shirt'), piece('Jeans', 'jeans'), piece('Shoes', 'sneakers')];
  worn = [];
  vi.mocked(toast.error).mockClear();
  peer.get.mockReset().mockImplementation(async (_path, { params }) => {
    const items = params.in_wash ? wash : params.worn_since_wash ? worn : [...worn, ...wash];
    const page = Number(params.page);
    const size = Number(params.page_size);
    return { items: items.slice((page - 1) * size, page * size), total: items.length, has_more: page * size < items.length };
  });
  peer.post.mockReset().mockImplementation(async (_path, { item_ids }) => {
    wash = wash.filter((item) => !item_ids.includes(item.id));
    return { washed_ids: item_ids, failed: [] };
  });
});

function show(component = <Laundry />) {
  const queries = createQueryClient();
  queries.setDefaultOptions({ queries: { retry: false } });
  render(<QueryClientProvider client={queries}>{component}</QueryClientProvider>);
  return queries;
}

const tick = (name: string) => screen.getByRole('checkbox', { name });
const mark = (count: number) => screen.getByRole('button', { name: `markWashed:${count}` });

it.each([false, true])('clears a dirty copy without washing it (offline: %s)', async (offline) => {
  wash = [piece('Socks', 'socks', { quantity: 2, clean_count: 1 })];
  vi.mocked(toast.success).mockClear();
  peer.post.mockImplementationOnce(async () => {
    if (offline) throw new NetworkError('offline');
    const clean = { ...wash[0], clean_count: 2 };
    wash = [];
    worn = [clean];
    return clean;
  });
  show();
  const button = await screen.findByRole('button', { name: 'itemDetail.actions.stillClean: Socks' });
  fireEvent.click(button);
  await waitFor(() => expect(offline ? toast.error : toast.success).toHaveBeenCalledTimes(1));
  expect(peer.post.mock.calls).toEqual([['/items/Socks/still-clean']]);
  if (offline) {
    expect(tick('Socks')).toBeChecked();
    expect(screen.getByText('noneWorn')).toBeInTheDocument();
  } else {
    await screen.findByRole('button', { name: 'itemDetail.actions.putInWash: Socks' });
    expect(screen.queryByRole('checkbox', { name: 'Socks' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'itemDetail.actions.stillClean: Socks' })).toBeNull();
  }
});

it('starts with footwear unticked and sends only the checked pieces', async () => {
  show();
  await screen.findByRole('checkbox', { name: 'Shirt' });
  expect(tick('Shirt')).toBeChecked();
  expect(tick('Jeans')).toBeChecked();
  expect(tick('Shoes')).not.toBeChecked();
  fireEvent.click(tick('Jeans'));
  fireEvent.click(mark(1));
  await waitFor(() => expect(tick('Jeans')).not.toBeChecked());
  await waitFor(() => expect(screen.queryByRole('checkbox', { name: 'Shirt' })).toBeNull());
  expect(peer.post).toHaveBeenCalledWith('/items/laundry-done', { item_ids: ['Shirt'] });
  expect(mark(0)).toBeDisabled();
});

it('keeps ticks on failure and reports the actual number on retry', async () => {
  peer.post.mockRejectedValueOnce(new Error('failed')).mockResolvedValueOnce({ washed_ids: ['Shirt'], failed: [] });
  show();
  await screen.findByRole('checkbox', { name: 'Shirt' });
  fireEvent.click(mark(2));
  expect(await screen.findByRole('alert')).toHaveTextContent('washError');
  expect(tick('Shirt')).toBeChecked();
  expect(tick('Jeans')).toBeChecked();
  fireEvent.click(mark(2));
  expect(await screen.findByText('washed:1')).toBeInTheDocument();
});

it.each([false, true])('distinguishes an empty wash from a failed load (%s)', async (failed) => {
  wash = [];
  if (failed) peer.get.mockRejectedValue(new Error('offline'));
  show();
  expect(await screen.findByText(failed ? 'loadError' : 'empty')).toBeInTheDocument();
  if (failed) expect(screen.queryByText('empty')).toBeNull();
  else {
    expect(screen.getByRole('button', { name: 'addPieces' })).toBeEnabled();
    expect(screen.queryByRole('button', { name: 'markWashed:0' })).toBeNull();
  }
});

it('shows the washed count after clearing the last piece', async () => {
  wash = [piece('Shirt')];
  show();
  fireEvent.click(await screen.findByRole('button', { name: 'markWashed:1' }));
  expect(await screen.findByText('washed:1')).toBeInTheDocument();
  expect(screen.getByText('empty')).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'markWashed:0' })).toBeNull();
});

it('keeps the list and ticks when a refresh fails', async () => {
  const queries = show();
  await screen.findByRole('checkbox', { name: 'Shirt' });
  fireEvent.click(tick('Shirt'));
  peer.get.mockRejectedValueOnce(new Error('offline'));
  const key = queryKeys.items.list({ in_wash: true }, 1, MAX_PAGE_SIZE);
  await queries.invalidateQueries({ queryKey: key });
  await waitFor(() => expect(queries.getQueryState(key)?.status).toBe('error'));
  expect(await screen.findByRole('checkbox', { name: 'Shirt' })).not.toBeChecked();
  expect(screen.queryByText('loadError')).toBeNull();
});

it('starts a washed shoe unticked when it comes back', async () => {
  wash = [piece('Shoes', 'sneakers')];
  const queries = show();
  fireEvent.click(await screen.findByRole('checkbox', { name: 'Shoes' }));
  fireEvent.click(mark(1));
  await screen.findByText('washed:1');
  wash = [piece('Shoes', 'sneakers')];
  await queries.invalidateQueries();
  expect(await screen.findByRole('checkbox', { name: 'Shoes' })).not.toBeChecked();
});

it.each([false, true])('fills a sparse picker and accepts clean copies (%s)', async (hasManualMark) => {
  wash = Array.from({ length: 22 }, (_, index) => piece(`Dirty ${index}`));
  worn = [piece('Coat', 'coat', { clean_count: 1 }), piece('Jeans', 'jeans', { clean_count: 1 })];
  const spare = piece('Spare', 'shirt', { quantity: 2, clean_count: 1, needs_wash: hasManualMark });
  if (hasManualMark) wash.unshift(spare);
  else wash.push(spare);
  show();
  fireEvent.click(await screen.findByRole('button', { name: 'addPieces' }));
  expect(await within(screen.getByRole('dialog')).findByRole('button', { name: 'Spare' })).toBeEnabled();
});

it('says a failed picker add once and keeps the unsent choices selected', async () => {
  worn = ['Coat', 'Sweater', 'Scarf'].map((name) => piece(name, 'shirt', { clean_count: 1 }));
  peer.post.mockResolvedValueOnce(worn[0]).mockRejectedValueOnce(new NetworkError('Offline'));
  show();
  fireEvent.click(await screen.findByRole('button', { name: 'addPieces' }));
  const picker = within(await screen.findByRole('dialog'));
  const choice = (name: string) => picker.getByRole('button', { name });
  await picker.findByRole('button', { name: 'Coat' });
  for (const name of ['Coat', 'Sweater', 'Scarf']) fireEvent.click(choice(name));
  fireEvent.click(choice('itemDetail.actions.putInWash'));
  await waitFor(() => expect(choice('itemDetail.actions.putInWash')).toBeEnabled());
  expect(toast.error).toHaveBeenCalledExactlyOnceWith('Offline');
  expect(screen.queryByText('itemDetail.actions.putInWashError')).toBeNull();
  expect(choice('Coat')).toHaveAttribute('aria-pressed', 'false');
  expect(choice('Sweater')).toHaveAttribute('aria-pressed', 'true');
  expect(choice('Scarf')).toHaveAttribute('aria-pressed', 'true');
  expect(peer.post.mock.calls).toEqual([['/items/Coat/in-the-wash'], ['/items/Sweater/in-the-wash']]);
});

it('loads all pages and ticks newly arrived pieces without undoing manual choices', async () => {
  wash = Array.from({ length: MAX_PAGE_SIZE + 1 }, (_, index) => piece(`Piece ${index}`));
  const queries = show();
  expect(await screen.findByRole('checkbox', { name: `Piece ${MAX_PAGE_SIZE}` })).toBeChecked();
  fireEvent.click(tick('Piece 0'));
  wash.push(piece('New piece'));
  await queries.invalidateQueries();
  expect(await screen.findByRole('checkbox', { name: 'New piece' })).toBeChecked();
  expect(tick('Piece 0')).not.toBeChecked();
  expect(mark(MAX_PAGE_SIZE + 1)).toBeEnabled();
});

it('orders worn pieces by urgency and latest wear and moves a piece into the wash', async () => {
  worn = [
    piece('Never', 'shirt', { effective_wash_interval: 999, wears_since_wash: 5000 }),
    piece('Older', 'shirt', { last_worn_at: '2026-12-26' }),
    piece('Recent', 'shirt', { last_worn_at: '2026-12-27' }),
    piece('Due', 'shirt', { wears_since_wash: 2 }),
  ];
  peer.post.mockImplementationOnce(async () => {
    wash.push(worn.pop()!);
    return wash.at(-1);
  });
  show();
  const due = await screen.findByRole('link', { name: /Due/ });
  const list = due.closest('ul')!;
  expect(within(list).getAllByRole('link').map((link) => link.querySelector('p')?.textContent)).toEqual(['Due', 'Recent', 'Older', 'Never']);
  fireEvent.click(within(due.closest('li')!).getByRole('button', { name: 'itemDetail.actions.putInWash: Due' }));
  expect(await screen.findByRole('checkbox', { name: 'Due' })).toBeChecked();
  await waitFor(() => expect(within(list).queryByRole('link', { name: /Due/ })).toBeNull());
  expect(peer.post).toHaveBeenCalledWith('/items/Due/in-the-wash');
});

it('shows the Closet link only for a positive laundry count', async () => {
  const queries = show(<ClosetLaundryLink />);
  expect(await screen.findByRole('link', { name: 'closetCount:3' })).toHaveAttribute('href', '/dashboard/laundry');
  wash = [];
  await queries.invalidateQueries();
  await waitFor(() => expect(screen.queryByRole('link')).toBeNull());
});
