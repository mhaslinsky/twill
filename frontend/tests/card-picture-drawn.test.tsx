import { render, screen } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { isDrawnPicture, outfitPhoto } from '@/components/look/month/month-data';
import { OutfitCard } from '@/components/outfits/outfit-card';
import { DayPicture } from '@/components/look/month/day-picture';
import { OutfitStage } from '@/components/look/outfit-stage';
import { WeekStrip } from '@/components/look/week-strip';
import type { Outfit } from '@/lib/hooks/use-outfits';
import type { WearEntry } from '@/lib/hooks/use-wears';
import { LightboxProvider } from '@/lib/lightbox-context';

vi.mock('next-intl', () => ({
  useLocale: () => 'en',
  useTranslations: () => Object.assign((key: string) => key, { has: () => false }),
}));
vi.mock('@/lib/hooks/use-user', () => ({ useUserToday: () => () => '2026-12-28' }));
vi.mock('@/lib/hooks/use-outfit-preview', () => ({
  useOutfitPreview: () => ({ preview: null, drawing: true, drawingFailed: false, pending: false, draw: vi.fn() }),
}));

// What the API sends on automatic for an outfit with only an AI picture.
const drawn = {
  id: 'look', name: 'Look', occasion: 'casual', source: 'manual', items: [],
  card_image_choice: 'automatic', card_image_url: '/ai.webp', card_image_drawn: true,
} as unknown as Outfit;
const withOtherDay = { ...drawn, other_day_photo_url: '/other-day.webp' };
const stage = (outfit: Outfit) => <OutfitStage current={{ label: 'label', outfit }} />;

it('frames and labels an AI picture that automatic shows', () => {
  render(<OutfitCard outfit={drawn} />, { wrapper: LightboxProvider });

  const picture = screen.getByAltText('Look');
  expect(picture).toHaveAttribute('src', '/ai.webp');
  // The drawn picture's tall frame.
  expect(Number(picture.parentElement!.style.aspectRatio)).toBeCloseTo(2 / 3);
  expect(isDrawnPicture(drawn)).toBe(true);
  expect(outfitPhoto(drawn)).toBe('/ai.webp');
});

it('treats an AI picture on automatic as drawn on the large picture', () => {
  render(stage(drawn));

  expect(screen.getByRole('img')).toHaveAttribute('src', '/ai.webp');
  expect(screen.getByRole('status')).toBeInTheDocument();
});

it('puts a photo from another day before the AI picture on the large picture, unless it was chosen', () => {
  const { rerender } = render(stage(withOtherDay));
  expect(screen.getByRole('img')).toHaveAttribute('src', '/other-day.webp');
  expect(screen.queryByRole('status')).not.toBeInTheDocument();

  rerender(stage({ ...withOtherDay, card_image_choice: 'preview', other_day_photo_url: null }));
  expect(screen.getByRole('img')).toHaveAttribute('src', '/ai.webp');
  rerender(stage({ ...withOtherDay, card_image_choice: 'preview' }));
  expect(screen.getByRole('img')).toHaveAttribute('src', '/ai.webp');
});

it('shows the AI picture, not another day’s photo, in the week strip and calendar', () => {
  const wear = { wear_id: 'wear', local_date: '2026-12-28', outfit: withOtherDay } as unknown as WearEntry;
  const { container } = render(<WeekStrip today="2026-12-28" wears={[wear]} ahead={[]} />);

  expect(container.querySelector('img')).toHaveAttribute('src', '/ai.webp');
  expect(outfitPhoto(withOtherDay)).toBe('/ai.webp');
});

it.each([
  ['preview with drawing', '/ai.webp', true, '/ai.webp', true],
  ['preview without drawing', null, false, '/own.webp', false],
  ['photo with drawing', '/own.webp', false, '/own.webp', false],
  ['automatic with drawing', '/own.webp', false, '/own.webp', false],
] as const)('Month shows the selected picture for %s', (_choice, selected, isDrawn, expected, expectedDrawn) => {
  const outfit = {
    ...drawn, selfie_photo: { image_url: '/own.webp' }, card_image_url: selected,
    card_image_drawn: isDrawn,
  };
  const { container } = render(<DayPicture outfit={outfit} />);

  const image = container.querySelector('img');
  expect(image).toHaveAttribute('src', expected);
  expect(isDrawnPicture(outfit)).toBe(expectedDrawn);
});

it('shows the same-day photo in the week strip when the chosen drawing is unavailable', () => {
  const outfit: Outfit = {
    ...drawn, card_image_choice: 'preview', card_image_url: null, card_image_drawn: false,
    selfie_photo: { image_url: '/own.webp' }, other_day_photo_url: '/other-day.webp',
  };
  const wear: WearEntry = { wear_id: 'wear', local_date: '2026-12-28', outfit };
  const { container } = render(<WeekStrip today="2026-12-28" wears={[wear]} ahead={[]} />);

  expect(container.querySelector('img')).toHaveAttribute('src', '/own.webp');
});
