import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { ItemPicker } from '@/components/shared/item-picker';

const mock = vi.hoisted(() => ({
  pages: [[{ id: 'shirt', name: 'Blue shirt', type: 'shirt' },
    { id: 'socks', name: 'Blue socks', type: 'socks' },
    { id: 'dress', name: 'Blue dress', type: 'dress' }]],
  filters: {} as { search?: string },
  page: 1,
  cache: new Map(),
}));
vi.mock('@/lib/hooks/use-items', () => ({
  useItems: (filters: { search?: string }, page: number) => {
    mock.filters = filters;
    mock.page = page;
    const key = JSON.stringify([filters, page]);
    if (!mock.cache.has(key)) {
      const items = mock.pages[page - 1] ?? [];
      mock.cache.set(key, { data: { items: items.filter((item) => !filters.search || item.name.includes(filters.search)),
        has_more: page < mock.pages.length }, isLoading: false, isFetching: false });
    }
    return mock.cache.get(key);
  },
}));
vi.mock('@/lib/hooks/use-translated-constants', () => ({ useTypeLabel: () => (value: string) => value }));
afterEach(() => { cleanup(); vi.useRealTimers(); vi.restoreAllMocks(); });
beforeEach(() => {
  mock.cache.clear();
  vi.spyOn(HTMLElement.prototype, 'scrollHeight', 'get').mockReturnValue(1000);
  vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(300);
  mock.pages = [[{ id: 'shirt', name: 'Blue shirt', type: 'shirt' },
    { id: 'socks', name: 'Blue socks', type: 'socks' },
    { id: 'dress', name: 'Blue dress', type: 'dress' }]];
});
function picker() {
  return render(<ItemPicker selectedIds={new Set()} onToggle={vi.fn()} slotFilters heightClass="flex-1 min-h-0 basis-0" />);
}
it('combines vocabulary roles and search, then resets to all', async () => {
  picker();
  fireEvent.click(screen.getByRole('button', { name: 'slots.tops' }));
  expect(screen.getByText('Blue dress')).toBeInTheDocument();
  expect(screen.queryByText('Blue socks')).not.toBeInTheDocument();
  fireEvent.change(screen.getByPlaceholderText('search'), { target: { value: 'dress' } });
  await waitFor(() => expect(mock.filters.search).toBe('dress'));
  await waitFor(() => expect(screen.queryByText('Blue shirt')).not.toBeInTheDocument());
  expect(screen.getByText('Blue dress')).toBeInTheDocument();
  fireEvent.change(screen.getByPlaceholderText('search'), { target: { value: '' } });
  fireEvent.click(screen.getByRole('button', { name: 'slots.all' }));
  await waitFor(() => expect(screen.getByText('Blue socks')).toBeInTheDocument());
});
it('loads through pages hidden by the selected slot', async () => {
  mock.pages = [mock.pages[0].slice(0, 1), [{ id: 'socks', name: 'Later socks', type: 'socks' }]];
  picker();
  fireEvent.click(screen.getByRole('button', { name: 'slots.socks' }));
  await waitFor(() => expect(screen.getByText('Later socks')).toBeInTheDocument());
  expect(mock.page).toBe(2);
});
it.each([
  { name: 'unknown type', items: [{ id: 'unknown', name: 'Mystery', type: 'unknown' }] },
  { name: 'empty wardrobe', items: [] },
])('handles $name without requesting more pages', ({ items }) => {
  mock.pages = [items];
  picker();
  if (items.length) {
    expect(screen.getByText('Mystery')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'slots.layers' }));
    expect(screen.getByText('noItems')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'slots.all' }));
    expect(screen.getByText('Mystery')).toBeInTheDocument();
  } else expect(screen.getByText('noItems')).toBeInTheDocument();
  expect(mock.page).toBe(1);
});
it('lists hoodies under Layers and keeps them out of Jackets', () => {
  mock.pages = [[{ id: 'hoodie', name: 'Waffle hoodie', type: 'hoodie' },
    { id: 'jacket', name: 'Bomber', type: 'jacket' }]];
  picker();
  fireEvent.click(screen.getByRole('button', { name: 'slots.jackets' }));
  expect(screen.getByText('Bomber')).toBeInTheDocument();
  expect(screen.queryByText('Waffle hoodie')).not.toBeInTheDocument();
});
it('keeps loaded pages when the initial search debounce would expire', async () => {
  vi.useFakeTimers();
  mock.pages = [mock.pages[0], [{ id: 'later', name: 'Later socks', type: 'socks' }]];
  const { container } = picker();
  const list = container.querySelector('div.overflow-y-auto')!;
  fireEvent.scroll(list, { target: { scrollTop: 1000 } });
  expect(screen.getByText('Later socks')).toBeInTheDocument();
  await act(() => vi.advanceTimersByTimeAsync(300));
  expect(screen.getByText('Later socks')).toBeInTheDocument();
  expect(mock.page).toBe(2);
});

it('loads cached page two again after searching and clearing search', async () => {
  vi.useFakeTimers();
  mock.pages = [mock.pages[0], [{ id: 'later', name: 'Later socks', type: 'socks' }]];
  const { container } = picker();
  const list = container.querySelector('div.overflow-y-auto')!;
  fireEvent.scroll(list, { target: { scrollTop: 1000 } });
  expect(screen.getByText('Later socks')).toBeInTheDocument();
  mock.pages = [mock.pages[0]];
  fireEvent.change(screen.getByPlaceholderText('search'), { target: { value: 'dress' } });
  await act(() => vi.advanceTimersByTimeAsync(300));
  expect(mock.page).toBe(1);
  expect(screen.queryByText('Later socks')).not.toBeInTheDocument();
  mock.pages.push([{ id: 'later', name: 'Later socks', type: 'socks' }]);
  fireEvent.change(screen.getByPlaceholderText('search'), { target: { value: '' } });
  await act(() => vi.advanceTimersByTimeAsync(300));
  fireEvent.scroll(list, { target: { scrollTop: 1000 } });
  expect(screen.getByText('Later socks')).toBeInTheDocument();
  expect(mock.page).toBe(2);
});

it('measures list fill after the fetched page renders', () => {
  vi.spyOn(HTMLElement.prototype, 'scrollHeight', 'get').mockImplementation(function(this: HTMLElement) {
    return this.querySelectorAll('button').length * 200;
  });
  mock.pages = [mock.pages[0].slice(0, 1), [
    { id: 'second', name: 'Second shirt', type: 'shirt' },
    { id: 'third', name: 'Third shirt', type: 'shirt' },
    { id: 'fourth', name: 'Fourth shirt', type: 'shirt' },
  ], [{ id: 'unneeded', name: 'Unneeded shirt', type: 'shirt' }]];
  picker();
  expect(screen.getByText('Fourth shirt')).toBeInTheDocument();
  expect(mock.page).toBe(2);
  expect(screen.queryByText('Unneeded shirt')).not.toBeInTheDocument();
});
