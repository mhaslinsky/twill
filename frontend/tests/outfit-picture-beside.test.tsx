import { render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { OutfitPictureBeside } from '@/components/outfit-picture-beside';
import { OutfitCard } from '@/components/outfits/outfit-card';
import type { Outfit } from '@/lib/hooks/use-outfits';

vi.mock('@/lib/hooks/use-user', () => ({ useUserToday: () => () => '2026-12-15' }));
vi.mock('@/lib/hooks/use-outfit-title', () => ({ useOutfitTitle: () => () => 'Look' }));
vi.mock('@/lib/hooks/use-translated-constants', () => ({ useTypeLabel: () => (value: string) => value, useOccasionLabel: () => (value: string) => value }));
vi.mock('@/lib/hooks/use-outfits', () => ({ useRejectOutfit: () => ({ mutateAsync: vi.fn(), isPending: false }) }));
vi.mock('@/lib/hooks/use-history', async (original) => ({
  ...(await original<typeof import('@/lib/hooks/use-history')>()),
  useRateHistoryOutfit: () => ({ isPending: false }),
}));
vi.mock('@/lib/hooks/use-outfit-preview', async () => {
  const { outfitPreviewNetworkFake } = await import('./outfit-preview-network-fake');
  return { useOutfitPreview: () => outfitPreviewNetworkFake };
});

const picture = '/photos/users/me/preview-photo/files/11111111-1111-4111-8111-111111111111/previews/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb_medium.jpg';
const outfit = (count: number, cardImageUrl: string | null) => ({
  id: 'look', name: 'Look', source: 'manual', occasion: 'casual', status: 'accepted',
  card_image_choice: 'photo', card_image_url: cardImageUrl,
  items: Array.from({ length: count }, (_, index) => ({ id: `piece-${index}`, type: 'shirt', name: `Piece ${index}` })),
}) as Outfit;

describe('outfit picture beside the pieces', () => {

  it.each([null, undefined])('gives the pieces the full width when the picture is %j', (source) => {
    const { container } = render(<OutfitPictureBeside src={source} alt="Look"><p>Pieces</p></OutfitPictureBeside>);
    expect(container.querySelector('[data-layout="picture-beside"]')).toBeNull();
    expect(container.firstElementChild).toBe(screen.getByText('Pieces'));
    expect(screen.queryByRole('img')).not.toBeInTheDocument();
  });

  it.each([[1, 1], [2, 2], [5, 2], [6, 2], [7, 3], [8, 3], [9, 3]])('keeps %i card pieces as square tiles at the top, %i across, beside the picture', (count, columns) => {
    const { container } = render(<OutfitCard outfit={outfit(count, picture)} />);
    const layout = container.querySelector('[data-layout="picture-beside"]')!;
    const grid = layout.querySelector<HTMLElement>('.grid')!;
    expect(grid.style.gridTemplateColumns).toBe(`repeat(${columns}, minmax(0, 1fr))`);
    expect(grid.style.gridTemplateRows).toBe('');
    expect(grid).toHaveClass('content-start');
    expect(grid.children).toHaveLength(Math.min(count, 8));
    for (const tile of Array.from(grid.children)) expect(tile).toHaveClass('aspect-square');
    expect(layout.lastElementChild).toContainElement(screen.getByAltText('Look'));
    expect(grid).not.toContainElement(screen.getByAltText('Look'));
  });

  it.each([[6, picture, 'badge'], [7, picture, 'dot'], [7, null, 'badge']] as const)('marks a piece in the wash on a %i-piece card with picture %s using a %s', (count, source, mark) => {
    const dirty = outfit(count, source);
    dirty.items[0] = { ...dirty.items[0], needs_wash: true } as Outfit['items'][number];
    const { container } = render(<OutfitCard outfit={dirty} />);
    const tile = container.querySelector('.grid')!.children[0];
    const dot = tile.querySelector('[data-wash-mark="dot"]');
    if (mark === 'dot') {
      expect(dot).toHaveAttribute('aria-label', 'wash');
      expect(tile).not.toHaveTextContent('wash');
    } else {
      expect(dot).toBeNull();
      expect(tile).toHaveTextContent('wash');
    }
    if (source) expect(screen.getByText('piecesInWash')).toBeInTheDocument();
  });

});
