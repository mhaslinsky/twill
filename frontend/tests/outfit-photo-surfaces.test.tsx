vi.mock('@/lib/hooks/use-undo-wear', () => ({ useUndoWear: () => ({ isPending: false }), useWearUndone: () => false }));
import { LightboxProvider } from '@/lib/lightbox-context';
import { fireEvent, render as testingRender, screen } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { OutfitHistoryCard } from '@/components/outfit-history-card';
import OutfitDetailPage from '@/app/dashboard/outfits/[id]/page';

const previewRead = vi.hoisted(() => vi.fn());

const render = (ui: Parameters<typeof testingRender>[0]) => testingRender(ui, { wrapper: LightboxProvider });

const fixture = vi.hoisted(() => ({
  id: 'look', source: 'manual', occasion: 'casual', status: 'accepted', name: 'Look',
  card_image_choice: 'photo', card_image_url: '/photos/users/me/preview-photo/files/11111111-1111-4111-8111-111111111111/previews/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb_medium.jpg' as string | null,
  selfie_photo: { image_url: '/photos/users/me/preview-photo/files/11111111-1111-4111-8111-111111111111/previews/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb.jpg' },
  items: [{ id: 'shirt', type: 'shirt', name: 'Blue shirt', thumbnail_url: '/photos/images/11111111-1111-4111-8111-111111111111/shirt_thumb.jpg' }],
}));
vi.mock('@/lib/hooks/use-latest-rating', () => ({ useLatestRating: (_id: string, saved: number | null) => ({ rating: saved, save: vi.fn() }) }))
vi.mock('@/lib/hooks/use-outfit-record', () => ({ useOutfitRecord: () => ({ data: null }) }))
vi.mock('next/navigation', () => ({ useParams: () => ({ id: 'look' }), useRouter: () => ({ push: vi.fn() }) }));
vi.mock('@/lib/hooks/use-outfits', () => ({
  useOutfit: () => ({ data: fixture, isLoading: false }),
  useOutfits: () => ({ data: undefined }),
  useDeleteOutfit: () => ({ mutateAsync: vi.fn() }),
  useRejectOutfit: () => ({ mutateAsync: vi.fn() }),
}));
vi.mock('@/lib/hooks/use-history', () => ({
  useRateHistoryOutfit: () => ({ isPending: false }),
}));
vi.mock('@/lib/hooks/use-day-outfits', async (original) => ({ ...await original<typeof import('@/lib/hooks/use-day-outfits')>(), useLogDayWear: () => ({ mutateAsync: vi.fn() }) }));
vi.mock('@/lib/hooks/use-user', () => ({ useUserToday: () => () => '2026-10-28' }));
vi.mock('@/lib/hooks/use-outfit-preview', async () => {
  const { outfitPreviewNetworkFake } = await import('./outfit-preview-network-fake');
  return { useOutfitPreview: (outfitId: string) => { previewRead(outfitId); return outfitPreviewNetworkFake; } };
});
vi.mock('@/components/shared/lineage-card', () => ({ LineageCard: () => null }));
vi.mock('@/components/shared/clone-to-lookbook-dialog', () => ({ CloneToLookbookDialog: () => null }));
vi.mock('@/components/outfit-photo', () => ({ OutfitPhoto: () => <p>Photo controls</p>, PictureChoice: () => null }));
vi.mock('@/lib/hooks/use-preferences', () => ({ usePreferences: () => ({ data: undefined }) }));

it('history keeps its selected picture and pieces with reachable preview controls', () => {
  previewRead.mockClear();
  render(<OutfitHistoryCard
    outfit={{ id: fixture.id, name: fixture.name, rating: null, wears: [] }}
    wear={{
      id: 'wear', local_date: '2026-10-28', note: null, items: fixture.items,
      photos: [{ urls: { medium_url: fixture.card_image_url! } }],
      card_image_url: fixture.card_image_url, card_image_drawn: false,
    }}
  />);
  expect(screen.getByAltText('outfitPicture')).toHaveAttribute('src', '/photos/users/me/preview-photo/files/11111111-1111-4111-8111-111111111111/previews/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb_medium.jpg');
  expect(screen.getByAltText('Blue shirt')).toBeVisible();
  expect(screen.queryByRole('img', { name: 'see' })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'show' }));
  expect(previewRead).toHaveBeenCalledWith(fixture.id);
  expect(screen.getByRole('button', { name: 'redraw' })).toBeVisible();
});

it('detail shows the own photo beside the pieces with the preview below', () => {
  const { container } = render(<OutfitDetailPage />);
  expect(screen.getByAltText('photo.title')).toHaveAttribute('src', fixture.selfie_photo.image_url);
  const layout = container.querySelector('[data-layout="picture-beside"]')!;
  expect(layout.children[0]).toContainElement(screen.getByAltText('photo.title'));
  expect(layout.children[1]).toContainElement(screen.getByAltText('Blue shirt'));
  expect(screen.queryByRole('button', { name: 'show' })).not.toBeInTheDocument();
  expect(screen.getByRole('img', { name: 'see' })).toBeVisible();
  expect(screen.getByRole('button', { name: 'redraw' })).toBeVisible();
  expect(screen.getByText('Photo controls').closest('details')).toBeNull();
});

it('history frames the selected drawing without preview controls or a preview read', async () => {
  previewRead.mockClear();
  const { outfitPreviewNetworkFake } = await import('./outfit-preview-network-fake');
  const picture = outfitPreviewNetworkFake.preview!.medium_url!;
  const wear = {
    id: 'wear', local_date: '2026-10-28', note: null, items: fixture.items, photos: [],
    card_image_url: picture, card_image_drawn: true,
  };
  const { container } = render(<OutfitHistoryCard
    outfit={{ id: fixture.id, name: fixture.name, rating: null, wears: [] }}
    wear={wear}
  />);

  expect(previewRead).not.toHaveBeenCalled();
  const image = screen.getByRole('img', { name: 'title' });
  expect(image).toHaveAttribute('src', picture);
  expect(image.parentElement?.style.getPropertyValue('--ratio')).toBe(String(2 / 3));
  expect(screen.queryByAltText('outfitPicture')).toBeNull();
  expect(screen.queryByRole('button', { name: 'show' })).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'redraw' })).not.toBeInTheDocument();
  expect(Array.from(container.querySelectorAll('img')).filter(
    (entry) => entry.getAttribute('src') === picture,
  )).toEqual([image]);
});

it('history shows the clothes alone when no picture was selected', () => {
  const wear = {
    id: 'wear', local_date: '2026-10-28', note: null, items: fixture.items,
    photos: [{ urls: { medium_url: fixture.card_image_url! } }],
    card_image_url: null, card_image_drawn: false,
  };
  render(<OutfitHistoryCard
    outfit={{ id: fixture.id, name: fixture.name, rating: null, wears: [] }}
    wear={wear}
  />);
  expect(screen.getByRole('img', { name: 'Blue shirt' })).toBeVisible();
  expect(screen.getAllByRole('img')).toHaveLength(1);
});

it.each([
  ['preview with drawing', '/ai.webp', true, 'title', '/ai.webp'],
  ['preview without drawing', null, false, 'outfitPicture', '/own.webp'],
  ['photo with drawing', '/own.webp', false, 'outfitPicture', '/own.webp'],
  ['automatic with drawing', '/own.webp', false, 'outfitPicture', '/own.webp'],
] as const)('History List shows the selected picture for %s', (_choice, selected, drawn, label, expected) => {
  const wear = {
    id: 'wear', local_date: '2026-10-28', note: null, items: fixture.items, photos: [],
    selfie_photo: { image_url: '/own.webp' }, card_image_url: selected, card_image_drawn: drawn,
  };
  render(<OutfitHistoryCard
    outfit={{ id: fixture.id, name: fixture.name, rating: null, wears: [] }}
    wear={wear}
  />);

  expect(screen.getByRole('img', { name: label })).toHaveAttribute('src', expected);
});

it('history leaves legacy photo rows out of picture selection', () => {
  const wear = {
    id: 'wear', local_date: '2026-10-28', note: null, items: fixture.items,
    photos: [{ urls: { medium_url: fixture.card_image_url! } }],
  };
  render(<OutfitHistoryCard
    outfit={{ id: fixture.id, name: fixture.name, rating: null, wears: [] }}
    wear={wear}
  />);
  expect(screen.queryByAltText('outfitPicture')).toBeNull();
});
