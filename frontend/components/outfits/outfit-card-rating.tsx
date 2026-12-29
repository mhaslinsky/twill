'use client';

import { useTranslations } from 'next-intl';
import { Star } from 'lucide-react';
import { StarRatingDisplay } from '@/components/shared/star-rating';
import { Button } from '@/components/ui/button';
import { useRateOutfit } from '@/components/outfits/rating-provider';

export function OutfitCardRating({ outfitId, rating }: { outfitId: string; rating: number | null }) {
  const t = useTranslations('outfits.cards');
  const openRating = useRateOutfit();
  const label = t(rating === null ? 'rate' : 'changeRating');

  return <div className="flex items-center gap-2">
    <Button type="button" variant="outline" size="sm" onClick={(event) =>
      openRating({ outfitId, rating, opener: event.currentTarget, clearable: true })}>
      <Star className="h-3 w-3 mr-1" aria-hidden="true" />
      {label}
    </Button>
    {rating !== null && <StarRatingDisplay value={rating} />}
  </div>;
}
