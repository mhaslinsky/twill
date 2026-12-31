import { fireEvent, render, screen, waitFor, cleanup } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { PhotoRedrawControls } from '@/components/photo-redraw-controls';
import { Item } from '@/lib/types';
import { ApiError } from '@/lib/api';
import { ItemDetailDialog } from '@/components/item-detail-dialog';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { openItemMenu } from './item-menu';

const mocks = vi.hoisted(() => ({
  redraw: vi.fn(), choose: vi.fn(), remove: vi.fn(), refresh: vi.fn(), enabled: true as boolean | undefined,
}));
vi.mock('@/lib/hooks/use-features', () => ({ useFeatures: () => ({ data: { photo_redraw: mocks.enabled } }) }));
vi.mock('@/lib/hooks/use-items', async (importOriginal) => ({
  ...Object.fromEntries(Object.keys(await importOriginal<typeof import('@/lib/hooks/use-items')>()).map((key) => [key,
    () => ({ data: undefined, isPending: false, mutateAsync: vi.fn(), mutate: vi.fn() }),
  ])),
  useRedrawPhoto: () => ({ mutateAsync: mocks.redraw, isPending: false }),
  useChoosePhoto: () => ({ mutateAsync: mocks.choose, isPending: false }),
  useDeleteRedrawnPhoto: () => ({ mutateAsync: mocks.remove, isPending: false }),
  useItem: () => ({ refetch: mocks.refresh }),
}));
vi.mock('next/image', () => ({ default: ({ fill, ...props }: any) => <img {...props} /> }));
vi.mock('@/components/item-usage', () => ({ ItemUsage: () => null }));
vi.mock('@/components/item-rules', () => ({ ItemRules: () => null }));
const item = { id: 'one', status: 'ready' } as Item;
function show(overrides: Partial<Item> = {}) {
  return render(<PhotoRedrawControls item={{ ...item, ...overrides }} />);
}
afterEach(cleanup);
beforeEach(() => {
  vi.clearAllMocks();
  mocks.enabled = true;
  mocks.redraw.mockResolvedValue(item);
  mocks.choose.mockResolvedValue(item);
  mocks.refresh.mockResolvedValue({ data: item });
});

it('deletes a drawing from the menu after confirmation and shows the photo', async () => {
  const drawn = { ...item, name: 'Shirt', type: 'shirt', tags: {}, image_url: '/drawing.png',
    photo_redraw: { status: 'generated', selected: 'redrawn' },
    photo_choices: { original: '/original.png', redrawn: '/drawing.png' } } as Item;
  const original = { ...drawn, image_url: '/original.png', photo_choices: { original: '/original.png' },
    photo_redraw: { selected: 'original', paid: true } } as Item;
  mocks.remove.mockResolvedValue(original);
  const queryClient = new QueryClient();
  const view = render(<QueryClientProvider client={queryClient}>
    <ItemDetailDialog item={drawn} open onOpenChange={vi.fn()} />
  </QueryClientProvider>);
  for (const processing_kind of ['rotate', 'background_removal'] as const) {
    view.rerender(<QueryClientProvider client={queryClient}>
      <ItemDetailDialog item={{ ...drawn, status: 'processing', processing_kind }} open onOpenChange={vi.fn()} />
    </QueryClientProvider>);
    openItemMenu();
    expect(screen.getByRole('menuitem', { name: 'deletePicture' })).toHaveAttribute('aria-disabled', 'true');
    fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' });
  }
  view.rerender(<QueryClientProvider client={queryClient}>
    <ItemDetailDialog item={drawn} open onOpenChange={vi.fn()} />
  </QueryClientProvider>);
  openItemMenu();
  fireEvent.click(screen.getByRole('menuitem', { name: 'redrawPicture' }));
  expect(screen.getByRole('alertdialog')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'cancel' }));
  view.rerender(<QueryClientProvider client={queryClient}>
    <ItemDetailDialog item={drawn} open={false} onOpenChange={vi.fn()} />
  </QueryClientProvider>);
  view.rerender(<QueryClientProvider client={queryClient}>
    <ItemDetailDialog item={drawn} open onOpenChange={vi.fn()} />
  </QueryClientProvider>);
  expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
  expect(mocks.redraw).not.toHaveBeenCalled();
  openItemMenu();
  fireEvent.click(screen.getByRole('menuitem', { name: 'deletePicture' }));
  expect(mocks.remove).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: 'confirm' }));
  await waitFor(() => expect(mocks.remove).toHaveBeenCalledWith({ id: 'one' }));
  view.rerender(<QueryClientProvider client={queryClient}>
    <ItemDetailDialog item={original} open onOpenChange={vi.fn()} />
  </QueryClientProvider>);
  expect(screen.getByLabelText('open').querySelector('img')).toHaveAttribute('src', '/original.png');
  expect(screen.queryByText('failed')).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'redraw' }));
  expect(screen.getByText('paidRetry')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'confirm' }));
  await waitFor(() => expect(mocks.redraw).toHaveBeenCalledWith({ id: 'one', retry: true }));
});
describe('photo redraw controls', () => {
  it.each([false, undefined])('hides paid actions when availability is %s', (enabled) => {
    mocks.enabled = enabled;
    show();
    expect(screen.queryByRole('button', { name: 'redraw' })).toBeNull();
  });
  it('requires confirmation and does not charge after cancelling', async () => {
    show();
    fireEvent.click(screen.getByRole('button', { name: 'redraw' }));
    expect(mocks.redraw).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'cancel' }));
    expect(mocks.redraw).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'redraw' }));
    fireEvent.click(screen.getByRole('button', { name: 'confirm' }));
    await waitFor(() => expect(mocks.redraw).toHaveBeenCalledWith({ id: 'one', retry: false }));
  });
  it.each([
    ['failed', 'original'], ['skipped', 'original'],
    ['generated', 'original'], ['generated', 'redrawn'],
    ['color_drift', 'original'], ['color_drift', 'redrawn'],
    ['source_changed', 'original'], ['source_changed', 'redrawn'],
  ] as const)('requires explicit confirmation after %s with %s selected', async (status, selected) => {
    show({ photo_redraw: { status, selected, paid: true }, photo_choices: { original: '/original', redrawn: '/redrawn' } });
    fireEvent.click(screen.getByRole('button', { name: status === 'failed' ? 'retry' : status === 'skipped' ? 'redraw' : 'redrawAgain' }));
    expect(screen.getByText('paidRetry')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'confirm' }));
    await waitFor(() => expect(mocks.redraw).toHaveBeenCalledWith({ id: 'one', retry: true }));
  });
  it('offers free switching even when generation is disabled', async () => {
    mocks.enabled = false;
    show({ photo_redraw: { status: 'generated', selected: 'redrawn' }, photo_choices: { original: '/original', redrawn: '/redrawn' } });
    fireEvent.click(screen.getByRole('button', { name: 'useOriginal' }));
    await waitFor(() => expect(mocks.choose).toHaveBeenCalledWith({ id: 'one', choice: 'original' }));
    expect(mocks.redraw).not.toHaveBeenCalled();
  });
  it('refreshes on conflict without another paid request', async () => {
    mocks.redraw.mockRejectedValue(new ApiError('Photo redraw already requested or item busy', 409, {}));
    show();
    fireEvent.click(screen.getByRole('button', { name: 'redraw' }));
    fireEvent.click(screen.getByRole('button', { name: 'confirm' }));
    await waitFor(() => expect(mocks.refresh).toHaveBeenCalled());
    expect(mocks.redraw).toHaveBeenCalledTimes(1);
    expect(await screen.findByText('conflict')).toBeInTheDocument();
  });
  it.each(['generating'])('does not offer another paid request after %s', (status) => {
    show({ photo_redraw: { status } });
    expect(screen.queryByRole('button', { name: 'redraw' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'retry' })).toBeNull();
    expect(screen.getByText(status)).toBeInTheDocument();
  });
  it('resets the confirmation and error when another item opens', () => {
    const view = show();
    fireEvent.click(screen.getByRole('button', { name: 'redraw' }));
    view.rerender(<PhotoRedrawControls item={{ ...item, id: 'two' }} />);
    expect(screen.queryByRole('button', { name: 'confirm' })).toBeNull();
  });
});

it('enables switching and confirmed paid retry for an expired generating claim', async () => {
  show({ photo_redraw: { status: 'generating', claim_stale: true, paid: true, selected: 'original' },
    photo_choices: { original: '/original', redrawn: '/redrawn' } });
  fireEvent.click(screen.getByRole('button', { name: 'useRedrawn' }));
  await waitFor(() => expect(mocks.choose).toHaveBeenCalledWith({ id: 'one', choice: 'redrawn' }));
  fireEvent.click(screen.getByRole('button', { name: 'retry' }));
  expect(mocks.redraw).not.toHaveBeenCalled();
  expect(screen.getByText('paidRetry')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'confirm' }));
  await waitFor(() => expect(mocks.redraw).toHaveBeenCalledWith({ id: 'one', retry: true }));
});

it.each([false, undefined])('keeps a generating claim busy when claim_stale is %s', (claim_stale) => {
  show({ photo_redraw: { status: 'generating', claim_stale, selected: 'original' },
    photo_choices: { original: '/original', redrawn: '/redrawn' } });
  expect(screen.queryByRole('button', { name: 'retry' })).toBeNull();
  expect(screen.getByRole('button', { name: 'useRedrawn' })).toBeDisabled();
  expect(screen.getByText('generating')).toBeInTheDocument();
});
