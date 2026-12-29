import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { toast } from 'sonner';
import { HistoryList } from '@/components/look/month/history-list';
import { OutfitRecordSections } from '@/components/outfit-record-sections';
import { api, ApiError } from '@/lib/api';
import { queryKeys } from '@/lib/hooks/query-keys';
import type { OutfitRecordDetail } from '@/lib/hooks/use-outfit-record';

vi.mock('@/lib/api', async (original) => ({
  ...await original<typeof import('@/lib/api')>(),
  api: { get: vi.fn(), post: vi.fn() },
}));
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

const date = '2026-10-01';
const wear = { id: 'wear-one', local_date: date, items: [], photos: [], note: null, modification_notes: null };
const outfit = { id: 'outfit-one', name: 'Look', rating: null, wears: [wear] };
const record: OutfitRecordDetail = {
  ...outfit, notes: null, pieces: [], photos: [], ride_along_item_ids: [], suggested_dates: [], similar: [],
};
const undoPath = '/wears/wear-one/undo';
const reply = { learning_stale: false };
const washConflict = new ApiError('Washed', 409, { detail: { error_code: 'WASH_SINCE_WEAR', items: [
  { id: 'shirt', name: 'Shirt', washed_at: '2026-10-02' },
  { id: 'pants', name: 'Pants', washed_at: '2026-10-02' },
] } });

describe.each(['history', 'outfit page'])('undo on the %s', (surface) => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.get).mockResolvedValue({ outfits: [], has_more: false });
    vi.mocked(api.post).mockResolvedValue(reply);
  });

  function mount() {
    const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } });
    client.setQueryData(queryKeys.outfitWearHistory, [{ outfit, wear }]);
    const outfitPage = (current: OutfitRecordDetail) => <QueryClientProvider client={client}>
      <OutfitRecordSections record={current} outfitId={outfit.id} />
    </QueryClientProvider>;
    const view = surface === 'history'
      ? render(<QueryClientProvider client={client}><HistoryList /></QueryClientProvider>)
      : render(outfitPage(record));
    return { client, finishRead: () => view.rerender(outfitPage({ ...record, wears: [] })) };
  }

  const button = () => screen.getByRole('button', { name: 'undoWearOn' });
  const question = () => screen.findByRole('dialog', { name: 'washedSince' });

  it('sends one request for two quick taps and keeps the wear gone through the refresh', async () => {
    let accept!: (data: typeof reply) => void;
    let refresh!: (data: { outfits: []; has_more: false }) => void;
    vi.mocked(api.post).mockReturnValueOnce(new Promise((resolve) => { accept = resolve; }));
    vi.mocked(api.get).mockReturnValueOnce(new Promise((resolve) => { refresh = resolve; }));
    const { client, finishRead } = mount();
    const invalidate = vi.spyOn(client, 'invalidateQueries');
    const undo = button();
    act(() => {
      undo.click();
      undo.click();
    });
    await waitFor(() => expect(undo).toBeDisabled());
    await waitFor(() => expect(api.post).toHaveBeenCalledExactlyOnceWith(undoPath, {}));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    await act(async () => accept(reply));
    expect(toast.success).toHaveBeenCalledWith('undone');
    expect(client.getQueryData(queryKeys.outfitWearHistory)).toEqual([]);
    for (const queryKey of [queryKeys.outfitWearHistory, queryKeys.everyOutfit, queryKeys.learning.all, queryKeys.wearHistory.all]) {
      expect(invalidate).toHaveBeenCalledWith({ queryKey });
    }
    if (surface === 'history') {
      await waitFor(() => expect(undo).not.toBeInTheDocument());
      await act(async () => refresh({ outfits: [], has_more: false }));
    } else {
      expect(undo).toBeDisabled();
      finishRead();
    }
    expect(undo).not.toBeInTheDocument();
  });

  it('confirms only the washed pieces still checked', async () => {
    vi.mocked(api.post).mockRejectedValueOnce(washConflict);
    mount();
    fireEvent.click(button());
    const dialog = within(await question());
    expect(dialog.getByRole('checkbox', { name: 'Shirt' })).toBeChecked();
    expect(dialog.getByRole('checkbox', { name: 'Pants' })).toBeChecked();
    fireEvent.click(dialog.getByRole('checkbox', { name: 'Pants' }));
    fireEvent.click(dialog.getByRole('button', { name: 'confirm' }));
    await waitFor(() => expect(toast.success).toHaveBeenCalledWith('undone'));
    expect(api.post).toHaveBeenLastCalledWith(undoPath, { washed_item_ids: ['shirt'] });
  });

  it('closes without undoing and resets the checked pieces on reopening', async () => {
    vi.mocked(api.post).mockRejectedValue(washConflict);
    const { client } = mount();
    fireEvent.click(button());
    const dialog = await question();
    fireEvent.click(within(dialog).getByRole('checkbox', { name: 'Pants' }));
    fireEvent.keyDown(dialog, { key: 'Escape' });
    await waitFor(() => expect(dialog).not.toBeInTheDocument());
    expect(api.post).toHaveBeenCalledTimes(1);
    expect(client.getQueryData(queryKeys.outfitWearHistory)).toEqual([{ outfit, wear }]);
    fireEvent.click(button());
    expect(within(await question()).getByRole('checkbox', { name: 'Pants' })).toBeChecked();
  });

  it('reports a failure and leaves the wear available for another try', async () => {
    vi.mocked(api.post).mockRejectedValueOnce(new Error('offline'));
    const { client } = mount();
    fireEvent.click(button());
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith('undoError'));
    expect(button()).toBeEnabled();
    expect(client.getQueryData(queryKeys.outfitWearHistory)).toEqual([{ outfit, wear }]);
  });
});
