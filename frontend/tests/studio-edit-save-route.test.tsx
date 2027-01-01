import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import StudioEditorPage from '@/app/dashboard/outfits/new/page';
import { ApiError } from '@/lib/api';

const state = vi.hoisted(() => ({
  push: vi.fn(),
  patch: vi.fn(),
  warning: vi.fn(),
  cloneSource: '',
  outfit: {
    id: 'rated-outfit',
    name: 'Office look',
    occasion: 'office',
    feedback: { rating: 4, worn_at: null },
    items: [{ id: 'shirt', type: 'shirt', name: 'Blue shirt' }],
  },
}));
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: state.push }),
  useSearchParams: () => new URLSearchParams('edit=rated-outfit'),
}));
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }));
vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>();
  return {
    ...actual,
    api: {
      ...actual.api,
      get: (url: string) => {
        if (url.includes('/edit-warning?')) return state.warning();
        if (url === '/items/shirt') return Promise.resolve(state.outfit.items[0]);
        return actual.api.get(url);
      },
    },
  };
});
vi.mock('@/lib/hooks/use-outfits', () => ({
  useOutfit: () => ({ data: state.outfit, isLoading: false, isError: false, error: null, refetch: vi.fn() }),
}));
vi.mock('@/lib/hooks/use-studio', () => ({
  useCreateStudioOutfit: () => ({ mutateAsync: vi.fn(), isPending: false }),
  usePatchOutfit: () => ({ mutateAsync: state.patch, isPending: false }),
}));
vi.mock('@/lib/hooks/use-user', () => ({ useUserToday: () => () => '2026-12-18' }));
vi.mock('@/components/look/build/swipe-row', () => ({ SwipeRow: () => null }));
vi.mock('@/components/studio/details-panel', () => ({ DetailsPanel: () => null }));
vi.mock('@/components/shared/item-picker', () => ({ ItemPicker: () => null }));
vi.mock('@/components/shared/clone-to-lookbook-dialog', () => ({
  CloneToLookbookDialog: ({ sourceOutfitId }: { sourceOutfitId: string }) => {
    state.cloneSource = sourceOutfitId;
    return null;
  },
}));

afterEach(cleanup);
beforeEach(() => {
  state.push.mockReset();
  state.patch.mockReset();
  state.warning.mockReset().mockResolvedValue({ separates: false });
});

async function openAndSave() {
  render(<QueryClientProvider client={new QueryClient()}><StudioEditorPage /></QueryClientProvider>);
  fireEvent.click(await screen.findByRole('button', { name: 'save' }));
  const save = await screen.findByRole('button', { name: 'saveChanges' });
  await waitFor(() => expect(save).toBeEnabled());
  fireEvent.click(save);
}

async function saveChanges() {
  await openAndSave();
  await waitFor(() => expect(state.push).toHaveBeenCalledTimes(1));
}

it.each(['saved-as-new', 'rated-outfit'])('opens the outfit the edit saved as %s', async (savedId) => {
  state.patch.mockResolvedValue({ ...state.outfit, id: savedId });
  await saveChanges();
  expect(state.patch).toHaveBeenCalledWith(expect.objectContaining({ id: 'rated-outfit' }));
  expect(state.push).toHaveBeenCalledWith(`/dashboard/outfits/${savedId}`);
});

it('saves under the ID the server answered with, not the old one in the address', async () => {
  const old = state.outfit;
  state.outfit = { ...old, id: 'combined-into' };
  state.patch.mockResolvedValue(state.outfit);
  await saveChanges();
  expect(state.patch).toHaveBeenCalledWith(expect.objectContaining({ id: 'combined-into' }));
  state.outfit = old;
});

it('saves as new from the outfit that loaded, not the ID in the address', async () => {
  const old = state.outfit;
  state.outfit = { ...old, id: 'combined-into' };
  state.patch.mockRejectedValue(new ApiError('frozen', 409, { detail: { error_code: 'OUTFIT_WORN_IMMUTABLE' } }));
  await openAndSave();
  fireEvent.click(await screen.findByRole('button', { name: 'worn.saveAsNew' }));
  await waitFor(() => expect(state.cloneSource).toBe('combined-into'));
  state.outfit = old;
});

it.each(['pending', 'failure'])('saves when the edit warning request is %s', async (warningState) => {
  const failure = new ApiError('Warning unavailable', 500, {});
  let releaseWarning = () => {};
  if (warningState === 'pending') {
    state.warning.mockReturnValue(new Promise<{ separates: boolean }>((resolve) => {
      releaseWarning = () => resolve({ separates: false });
    }));
  } else {
    state.warning.mockRejectedValue(failure);
  }
  state.patch.mockResolvedValue(state.outfit);
  const client = new QueryClient({ defaultOptions: { queries: { retry: 1, retryDelay: 0 } } });
  render(<QueryClientProvider client={client}><StudioEditorPage /></QueryClientProvider>);
  fireEvent.click(await screen.findByRole('button', { name: 'save' }));
  const dialog = await screen.findByRole('dialog');
  const save = within(dialog).getByRole('button', { name: 'saveChanges' });
  await waitFor(() => expect(state.warning).toHaveBeenCalledTimes(1));
  expect(save).toBeEnabled();
  if (warningState === 'failure') expect(within(dialog).queryByRole('status')).not.toBeInTheDocument();
  fireEvent.click(save);
  await waitFor(() => expect(state.push).toHaveBeenCalledWith('/dashboard/outfits/rated-outfit'));
  expect(state.warning).toHaveBeenCalledTimes(1);
  releaseWarning();
});
