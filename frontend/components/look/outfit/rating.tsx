'use client';

import { useTranslations } from 'next-intl';
import { useRef } from 'react';
import { StarRatingInput } from '@/components/shared/star-rating';
import { RATING_MIN } from '@/lib/generated/scales';
import { cn } from '@/lib/utils';

/** Five stars at thumb size; a tap saves. Their look is set from outside the shared row. */
export function OutfitStars({ rating, onRate }: {
  rating: number | null;
  onRate: (rating: number, opener: HTMLElement) => void;
}) {
  const t = useTranslations('outfits.detail');
  const row = useRef<HTMLFieldSetElement>(null);
  return (
    <fieldset
      ref={row}
      aria-label={t('yourRating')}
      className={cn(
        '-mr-3 min-w-0 [&>div]:gap-0 [&_button]:grid [&_button]:h-11 [&_button]:w-11 [&_button]:place-items-center',
        '[&_svg]:[stroke-width:1.3] [&_svg.fill-highlight]:fill-current',
        rating === null ? '[&_svg]:text-muted-foreground' : '[&_svg]:text-highlight',
      )}
    >
      <StarRatingInput value={rating ?? 0} starClassName="h-5 w-5" onChange={(next) => {
        const opener = row.current?.querySelectorAll('button')[next - RATING_MIN] ?? row.current;
        if (next !== rating && opener) onRate(next, opener);
      }} />
    </fieldset>
  );
}
