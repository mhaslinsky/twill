import { toast } from 'sonner';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { ItemDetailDialog } from '@/components/item-detail-dialog';
import type { Item, Outfit } from '@/lib/types';
import { OutfitPhoto } from '@/components/outfit-photo';
import { OutfitRecordSections } from '@/components/outfit-record-sections';
import { PreviewPhotoSettings } from '@/components/preview-photo-settings';
import { LightboxProvider } from '@/lib/lightbox-context';
import { ApiError } from '@/lib/api';
import { queryKeys } from '@/lib/hooks/query-keys';
import commonWords from '@/messages/en/common.json';
import outfitWords from '@/messages/en/outfits.json';
import settingWords from '@/messages/en/settings.json';
import wardrobeWords from '@/messages/en/wardrobe.json';
import * as intl from 'next-intl';
import { openItemMenu } from './item-menu';

const mutations = vi.hoisted(() => ({ deleteImage: vi.fn(), setPrimary: vi.fn().mockResolvedValue(undefined), primaryPending: false }));
const preferenceState = vi.hoisted(() => ({ data: undefined as { wash_intervals: Record<string, number> } | undefined }));
vi.mock('@/lib/hooks/use-preferences', () => ({
  usePreferences: () => ({ data: preferenceState.data }),
  useUpdatePreferences: () => ({ mutateAsync: vi.fn() }),
}));
vi.mock('next/image', () => ({ default: ({ fill, ...props }: any) => <img {...props} /> }));
vi.mock('@/components/item-usage', () => ({ ItemUsage: () => null }));
vi.mock('@/components/item-rules', () => ({ ItemRules: () => null }));
vi.mock('@/lib/hooks/use-features', () => ({ useFeatures: () => ({ data: {} }) }));
vi.mock('@/lib/hooks/use-items', async (importOriginal) => {
  const original = await importOriginal<typeof import('@/lib/hooks/use-items')>();
  return Object.fromEntries(Object.keys(original).map((key) => [key,
    () => ({ data: undefined, isPending: key === 'useSetPrimaryImage' && mutations.primaryPending, mutateAsync: key === 'useDeleteItemImage' ? mutations.deleteImage : key === 'useSetPrimaryImage' ? mutations.setPrimary : vi.fn(), mutate: key === 'useDeleteItemImage' ? mutations.deleteImage : mutations.setPrimary }),
  ]));
});
beforeEach(() => { vi.useFakeTimers(); vi.clearAllMocks(); preferenceState.data = undefined; });
afterEach(() => { cleanup(); vi.clearAllTimers(); vi.useRealTimers(); vi.unstubAllGlobals(); });

it.each([[2, 'Default: 2'], [999, 'Default: Never']] as const)('labels the type default %s in the item editor', async (interval, placeholder) => {
  preferenceState.data = { wash_intervals: { [item.type]: interval } };
  const original = intl.useTranslations;
  const translation = vi.spyOn(intl, 'useTranslations').mockImplementation((namespace) => {
    const translate = original(namespace);
    return Object.assign((key: string, values?: { count?: string | number }) => {
      if (key === 'placeholders.washIntervalDefault') return `Default: ${values?.count}`;
      if (key === 'view.never') return 'Never';
      return translate(key, values);
    }, translate) as ReturnType<typeof intl.useTranslations>;
  });
  try {
    render(<QueryClientProvider client={new QueryClient()}>
      <ItemDetailDialog item={item} open onOpenChange={vi.fn()} />
    </QueryClientProvider>);
    await interact(() => { fireEvent.click(screen.getByTitle('actions.editItem')); });
    expect(screen.getByPlaceholderText(placeholder)).toBeInTheDocument();
  } finally {
    translation.mockRestore();
  }
});

function comparisonButton(name: string) {
  const button = screen.getByText(name).closest('button')!;
  expect(button).toHaveRole('button');
  expect(button).toHaveAccessibleName(name);
  expect(button).toBeVisible();
  return button;
}

async function interact(action: () => void) {
  await act(async () => { action(); });
  await act(async () => { vi.runOnlyPendingTimers(); });
}
const item = {
  id: 'shirt', name: 'Shirt', type: 'shirt', status: 'ready', tags: {},
  image_url: '/photos/images/11111111-1111-4111-8111-111111111111/20261028_000000_1234abcd.jpg', medium_url: '/medium.webp', thumbnail_url: '/thumb.webp',
  additional_images: [{ id: 'extra', image_url: '/extra.webp' }],
} as Item;

it.each(['close', 'escape', 'backdrop'])('opens the gallery, cycles full sources, and closes via %s', async (method) => {
  const onOpenChange = vi.fn();
  render(<QueryClientProvider client={new QueryClient()}>
    <ItemDetailDialog item={item} open onOpenChange={onOpenChange} />
  </QueryClientProvider>);
  const trigger = screen.getByLabelText('open', { exact: true });
  expect(trigger.querySelector('img'))
    .toHaveAttribute('src', '/photos/images/11111111-1111-4111-8111-111111111111/20261028_000000_1234abcd.jpg');
  await interact(() => { fireEvent.click(trigger); });
  const current = () => document.querySelector('.yarl__slide_current img');
  expect(current()).toHaveAttribute('src', item.image_url);
  expect(current()).not.toHaveAttribute('srcset');
  await interact(() => { fireEvent.click(screen.getByLabelText('next', { exact: true })); });
  expect(current()).toHaveAttribute('src', '/extra.webp');
  const container = document.querySelector('.yarl__container')!;
  await interact(() => { fireEvent.keyDown(container, { key: 'ArrowRight' }); });
  expect(current()).toHaveAttribute('src', item.image_url);
  await interact(() => { fireEvent.click(screen.getByLabelText('previous', { exact: true })); });
  expect(current()).toHaveAttribute('src', '/extra.webp');
  if (method === 'close') await interact(() => { fireEvent.click(screen.getByLabelText('close', { exact: true })); });
  if (method === 'escape') await interact(() => { fireEvent.keyDown(container, { key: 'Escape' }); });
  if (method === 'backdrop') {
    const backdrop = document.querySelector('.yarl__slide_current')!;
    await interact(() => { fireEvent.pointerDown(backdrop, { pointerId: 1 }); });
    await interact(() => { fireEvent.pointerUp(backdrop, { pointerId: 1 }); });
  }
  await act(async () => { vi.runOnlyPendingTimers(); });
  expect(document.querySelector('.yarl__root')).toBeNull();
  expect(onOpenChange).not.toHaveBeenCalled();
  expect(trigger).toHaveFocus();
});

it.each([['redrawn', 'original'], ['original', 'redrawn']] as const)(
  'shows a %s item with a labelled %s comparison without writes', async (selected, alternate) => {
    const request = vi.fn();
    vi.stubGlobal('fetch', request);
    const comparisonItem = { ...item, photo_redraw: { selected },
      photo_choices: { original: '/original.jpg', redrawn: '/redrawn.jpg' } } as Item;
    render(<QueryClientProvider client={new QueryClient()}>
      <ItemDetailDialog item={comparisonItem} open onOpenChange={vi.fn()} />
    </QueryClientProvider>);
    await interact(() => { fireEvent.click(comparisonButton(`photoViewer.${alternate}`)); });
    await interact(() => { fireEvent.click(screen.getByLabelText('open', { exact: true })); });
    expect(document.querySelector('.yarl__slide_current img'))
      .toHaveAttribute('src', comparisonItem.photo_choices![alternate]);
    expect(document.querySelector('.yarl__slide_current [data-testid=photo-version-label]')).toHaveTextContent(alternate);
    expect(document.querySelector('.yarl__slide_current img')).toHaveAttribute('alt', 'versionAlt');
    expect(request).not.toHaveBeenCalled();
    await interact(() => { fireEvent.click(screen.getByLabelText('next', { exact: true })); });
    expect(document.querySelector('.yarl__slide_current img')).toHaveAttribute('src', '/extra.webp');
  });

it.each([undefined, { original: '/original.jpg' }, { redrawn: '/redrawn.jpg' }])(
  'keeps single-version and missing choices unchanged: %j', (choices) => {
    render(<QueryClientProvider client={new QueryClient()}>
      <ItemDetailDialog item={{ ...item, additional_images: [], photo_choices: choices } as Item} open onOpenChange={vi.fn()} />
    </QueryClientProvider>);
    expect(screen.queryByRole('button', { name: 'photoViewer.original' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'photoViewer.redrawn' })).toBeNull();
  });

const customItem = { ...item, photo_redraw: { selected: 'custom' },
  photo_choices: { original: '/original.jpg', redrawn: '/redrawn.jpg' } } as Item;

it('shows both stored versions after a custom primary photo', async () => {
  render(<QueryClientProvider client={new QueryClient()}>
    <ItemDetailDialog item={customItem} open onOpenChange={vi.fn()} />
  </QueryClientProvider>);
  await interact(() => { fireEvent.click(comparisonButton('photoViewer.original')); });
  await interact(() => { fireEvent.click(screen.getByLabelText('open', { exact: true })); });
  expect(document.querySelector('.yarl__slide_current img')).toHaveAttribute('src', '/original.jpg');
  await interact(() => { fireEvent.click(screen.getByLabelText('next', { exact: true })); });
  expect(document.querySelector('.yarl__slide_current img')).toHaveAttribute('src', '/redrawn.jpg');
});

it('shows a saved comparison only once when it is already in the gallery', async () => {
  const promotedDrawing = {
    ...customItem,
    image_url: '/redrawn.jpg',
    photo_redraw: { selected: 'redrawn' },
    additional_images: [{ id: 'extra', image_url: '/original.jpg' }],
  } as Item;
  render(<QueryClientProvider client={new QueryClient()}>
    <ItemDetailDialog item={promotedDrawing} open onOpenChange={vi.fn()} />
  </QueryClientProvider>);
  await interact(() => { fireEvent.click(screen.getByLabelText('open', { exact: true })); });
  const current = () => document.querySelector('.yarl__slide_current img');
  await interact(() => { fireEvent.click(screen.getByLabelText('next', { exact: true })); });
  expect(current()).toHaveAttribute('src', '/original.jpg');
  await interact(() => { fireEvent.click(screen.getByLabelText('next', { exact: true })); });
  expect(current()).toHaveAttribute('src', '/redrawn.jpg');
});

it.each(['titles.deleteImage', 'titles.setAsPrimary'])('keeps extra-photo actions correct with comparison slides: %s', async (action) => {
  const client = new QueryClient();
  const view = (value: Item) => <QueryClientProvider client={client}>
    <ItemDetailDialog item={value} open onOpenChange={vi.fn()} />
  </QueryClientProvider>;
  const { rerender } = render(view(customItem));
  await interact(() => { fireEvent.click(screen.getByTitle('actions.editItem')); });
  const extra = document.querySelector('button img[src="/extra.webp"]')!;
  await interact(() => { fireEvent.click(extra.closest('button')!); });
  await interact(() => { fireEvent.click(screen.getByTitle(action)); });
  if (action === 'titles.deleteImage') {
    await interact(() => { fireEvent.click(within(screen.getByRole('dialog', { name: 'confirmAngle' })).getByRole('button', { name: 'remove' })); });
  }
  const mutation = action === 'titles.deleteImage' ? mutations.deleteImage : mutations.setPrimary;
  expect(mutation).toHaveBeenCalledWith(expect.objectContaining({ itemId: 'shirt', imageId: 'extra' }));
  if (action === 'titles.deleteImage') {
    expect(screen.getByLabelText('open', { exact: true }).querySelector('img')).toHaveAttribute('src', '/extra.webp');
    await interact(() => { rerender(view({ ...customItem, additional_images: [] })); });
  }
  await interact(() => { fireEvent.click(screen.getByLabelText('open', { exact: true })); });
  const source = action === 'titles.deleteImage' ? '/redrawn.jpg' : item.image_url;
  expect(document.querySelector('.yarl__slide_current img')).toHaveAttribute('src', source);
});

it('resets to primary when comparison slides appear while an extra photo is active', async () => {
  const client = new QueryClient();
  const view = (value: Item) => <QueryClientProvider client={client}>
    <ItemDetailDialog item={value} open onOpenChange={vi.fn()} />
  </QueryClientProvider>;
  const { rerender } = render(view(item));
  await interact(() => { fireEvent.click(document.querySelector('button img[src="/extra.webp"]')!.closest('button')!); });
  expect(screen.getByLabelText('open', { exact: true }).querySelector('img')).toHaveAttribute('src', '/extra.webp');
  await interact(() => { rerender(view(customItem)); });
  await interact(() => { fireEvent.click(screen.getByLabelText('open', { exact: true })); });
  expect(document.querySelector('.yarl__slide_current img')).toHaveAttribute('src', item.image_url);
});

it('resets an open viewer when stored comparison photos arrive', async () => {
  const client = new QueryClient();
  const view = (value: Item) => <QueryClientProvider client={client}>
    <ItemDetailDialog item={value} open onOpenChange={vi.fn()} />
  </QueryClientProvider>;
  const { rerender } = render(view(item));
  await interact(() => { fireEvent.click(document.querySelector('button img[src="/extra.webp"]')!.closest('button')!); });
  await interact(() => { fireEvent.click(screen.getByLabelText('open', { exact: true })); });
  expect(document.querySelector('.yarl__slide_current img')).toHaveAttribute('src', '/extra.webp');
  await interact(() => { rerender(view(customItem)); });
  expect(document.querySelector('.yarl__slide_current img')).toHaveAttribute('src', item.image_url);
});

it('asks before deleting an extra photo and keeps the active comparison', async () => {
  const closeItem = vi.fn();
  render(<QueryClientProvider client={new QueryClient()}>
    <ItemDetailDialog item={customItem} open onOpenChange={closeItem} />
  </QueryClientProvider>);
  await interact(() => { fireEvent.click(screen.getByTitle('actions.editItem')); });
  await interact(() => { fireEvent.click(comparisonButton('photoViewer.redrawn')); });
  expect(screen.getByLabelText('open', { exact: true }).querySelector('img')).toHaveAttribute('src', '/redrawn.jpg');
  const trigger = screen.getByTitle('titles.deleteImage');
  const question = () => screen.getByRole('dialog', { name: 'confirmAngle' });
  for (const dismiss of [
    () => fireEvent.click(within(question()).getByRole('button', { name: 'cancel' })),
    () => fireEvent.keyDown(question(), { key: 'Escape' }),
    () => {
      const overlay = question().previousElementSibling!;
      fireEvent.pointerDown(overlay, { button: 0 });
      fireEvent.click(overlay);
    },
  ]) {
    await interact(() => { fireEvent.click(trigger); });
    await interact(dismiss);
    expect(question).toThrow();
    expect(trigger).toHaveFocus();
    expect(closeItem).not.toHaveBeenCalled();
  }
  await interact(() => { fireEvent.click(trigger); });
  expect(mutations.deleteImage).not.toHaveBeenCalled();
  expect(within(question()).getByRole('img', { name: 'Shirt' })).toHaveAttribute('src', '/extra.webp');
  const confirm = () => interact(() => { fireEvent.click(within(question()).getByRole('button', { name: 'remove' })); });
  mutations.deleteImage.mockRejectedValueOnce(new Error('Refused'));
  await confirm();
  expect(within(question()).getByRole('alert')).toHaveTextContent('failed');
  expect(within(question()).getByRole('img')).toHaveAttribute('src', '/extra.webp');
  await confirm();
  expect(mutations.deleteImage.mock.calls).toEqual([
    [expect.objectContaining({ itemId: 'shirt', imageId: 'extra' })], [expect.objectContaining({ itemId: 'shirt', imageId: 'extra' })],
  ]);
  await interact(() => { fireEvent.click(screen.getByLabelText('open', { exact: true })); });
  expect(document.querySelector('.yarl__slide_current img')).toHaveAttribute('src', '/redrawn.jpg');
});


it('hides outfit generation for underwear and restores actions for other types', () => {
  const client = new QueryClient();
  const view = (type: string) => <QueryClientProvider client={client}>
    <ItemDetailDialog item={{ ...item, type }} open onOpenChange={vi.fn()} />
  </QueryClientProvider>;
  const { rerender } = render(view('underwear'));
  for (const type of ['underwear', 'shirt', 'socks', 'underwear']) {
    rerender(view(type));
    openItemMenu();
    const offered = screen.queryAllByRole('menuitem', { name: 'titles.suggestOutfit' });
    expect(offered).toHaveLength(type === 'underwear' ? 0 : 1);
  }
});


it('uses the same question and confirm words for every own photo', async () => {
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } });
  const original = intl.useTranslations;
  const photo = { image_url: '/own.jpg' };
  const translation = vi.spyOn(intl, 'useTranslations').mockImplementation((namespace) => {
    const words: Record<string, Record<string, unknown>> = {
      common: commonWords,
      'outfits.photo': outfitWords.photo,
      'settings.previewPhoto': settingWords.previewPhoto,
    };
    return Object.assign((key: string) => {
      if (key === 'titles.deleteImage') return wardrobeWords.itemDetail.titles.deleteImage;
      const value = namespace ? words[namespace]?.[key] : undefined;
      return typeof value === 'string' && !value.includes('{') ? value : key;
    }, original(namespace)) as ReturnType<typeof intl.useTranslations>;
  });
  const renderSurface = (surface: React.ReactNode) => render(
    <QueryClientProvider client={client}><LightboxProvider>{surface}</LightboxProvider></QueryClientProvider>,
  );
  const checkQuestion = async (trigger: HTMLElement) => {
    await interact(() => { fireEvent.click(trigger); });
    const question = within(screen.getByRole('dialog', { name: 'Remove photo?' }));
    expect(question.getByRole('button', { name: 'Delete photo' })).toBeEnabled();
    await interact(() => { fireEvent.click(question.getByRole('button', { name: 'Cancel' })); });
  };

  try {
    const outfit = renderSurface(<OutfitPhoto outfit={{ id: 'look', selfie_photo: photo } as Outfit} />);
    await checkQuestion(screen.getByRole('button', { name: 'Delete photo' }));
    outfit.unmount();

    const record = renderSurface(<OutfitRecordSections outfitId="look" record={{
      id: 'look', notes: null, rating: null, ride_along_item_ids: [], pieces: [], suggested_dates: [], similar: [],
      photos: [{ id: 'outfit-photo', urls: photo }],
      wears: [{
        id: 'wear', local_date: '2026-10-28', items: [], note: null, modification_notes: null,
        photos: [{ id: 'wear-photo', urls: photo }],
      }],
    }} />);
    const recordButtons = screen.getAllByRole('button', { name: 'Delete photo' });
    expect(recordButtons).toHaveLength(2);
    for (const trigger of recordButtons) await checkQuestion(trigger);
    record.unmount();

    const editor = renderSurface(<ItemDetailDialog item={item} open onOpenChange={vi.fn()} />);
    await interact(() => { fireEvent.click(screen.getByTitle('actions.editItem')); });
    await checkQuestion(screen.getByTitle('Delete image'));
    editor.unmount();

    client.setQueryData(queryKeys.previewPhoto, { front: photo, quarter: photo, side: photo, dressed: photo });
    const settings = renderSurface(<PreviewPhotoSettings />);
    await interact(() => { fireEvent.click(screen.getByRole('button', { expanded: false })); });
    const referenceButtons = screen.getAllByRole('button', { name: 'Remove' });
    expect(referenceButtons).toHaveLength(4);
    for (const trigger of referenceButtons) await checkQuestion(trigger);
    settings.unmount();
  } finally {
    translation.mockRestore();
    client.clear();
  }
});


it('recovers when the primary swap answer is lost', async () => {
  let finish!: () => void;
  mutations.setPrimary.mockImplementationOnce(() => new Promise<void>((_, reject) => {
    mutations.primaryPending = true;
    finish = () => { mutations.primaryPending = false; reject(new Error('Offline')); };
  }));
  const client = new QueryClient();
  const view = (value: Item) => <QueryClientProvider client={client}>
    <ItemDetailDialog item={value} open onOpenChange={vi.fn()} />
  </QueryClientProvider>;
  const { rerender } = render(view(item));
  const refresh = vi.spyOn(client, 'invalidateQueries');
  await interact(() => { fireEvent.click(screen.getByTitle('actions.editItem')); });
  await interact(() => { fireEvent.click(screen.getByTitle('titles.setAsPrimary')); });
  await interact(() => { rerender(view(item)); });
  expect(screen.queryByTitle('titles.setAsPrimary')).toBeDisabled();
  expect(screen.queryByTitle('titles.deleteImage')).toBeDisabled();
  await interact(() => { finish(); rerender(view(item)); });
  mutations.deleteImage.mockRejectedValueOnce(new ApiError('Changed', 409, {detail: {error_code: 'PHOTO_CHANGED'}}));
  await interact(() => { fireEvent.click(screen.getByTitle('titles.deleteImage')); });
  await interact(() => { fireEvent.click(within(screen.getByRole('dialog', { name: 'confirmAngle' })).getByRole('button', { name: 'remove' })); });
  expect(mutations.deleteImage).toHaveBeenCalledWith(expect.objectContaining({ imageId: 'extra', shown: 'extra.webp' }));
  expect(screen.queryByRole('dialog', { name: 'confirmAngle' })).toBeNull();
  expect(refresh).toHaveBeenCalledWith({ queryKey: queryKeys.item(item.id) });
  expect(toast.info).toHaveBeenCalledExactlyOnceWith('changed');
});

vi.mock('sonner', async (original) => ({ ...(await original<typeof import('sonner')>()), toast: { ...(await original<typeof import('sonner')>()).toast, info: vi.fn() } }));
