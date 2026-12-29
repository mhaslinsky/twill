'use client';

import Image from 'next/image';
import Link from 'next/link';
import { useLocale, useTranslations } from 'next-intl';
import { OutfitPictureBeside } from '@/components/outfit-picture-beside';
import { OutfitPreview } from '@/components/outfit-preview';
import { useRateOutfit } from '@/components/outfits/rating-provider';
import { useLatestRating } from '@/lib/hooks/use-latest-rating';
import { StarRatingDisplay } from '@/components/shared/star-rating';
import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import { UndoSingleWear } from '@/components/undo-single-wear';
import { useWearUndone } from '@/lib/hooks/use-undo-wear';
import { selectedOutfitPicture } from '@/lib/selected-outfit-picture';
import type { HistoryOutfit, HistoryWear } from '@/lib/hooks/use-history';
import { useTypeLabel } from '@/lib/hooks/use-translated-constants';
import { formatDate, parseDateString } from '@/lib/utils';

export function OutfitHistoryCard({ outfit, wear }: { outfit: HistoryOutfit; wear: HistoryWear }) {
  const t = useTranslations('history.card');
  const preview = useTranslations('outfits.preview');
  const locale = useLocale();
  const typeLabel = useTypeLabel();
  const openRating = useRateOutfit();
  const { rating } = useLatestRating(outfit.id, outfit.rating, () => {});
  const busy = useWearUndone(wear.id);
  const { url: picture, drawn } = selectedOutfitPicture(wear);
  const date = formatDate(parseDateString(wear.local_date), locale, { dateStyle: 'full' });
  return (
    <Card>
      <CardContent className="space-y-3 p-4">
        <header>
          <time dateTime={wear.local_date} className="text-sm text-muted-foreground">
            {date}
          </time>
          <h2 className="font-semibold">
            <Link href={`/dashboard/outfits/${outfit.id}`}>{outfit.name || t('outfitFallback')}</Link>
          </h2>
          {rating !== null && <StarRatingDisplay value={rating} />}
        </header>
        <OutfitPictureBeside
          src={picture}
          alt={drawn ? preview('title') : t('outfitPicture')}
          drawn={drawn}
        >
          <div className="flex flex-wrap gap-2">
            {wear.items.map((item) => (
              <div key={item.id} className="relative grid size-16 place-items-center overflow-hidden rounded-lg border bg-muted text-xs">
                {item.thumbnail_url ? (
                  <Image src={item.thumbnail_url} alt={item.name || typeLabel(item.type)} fill className="object-contain" sizes="64px" />
                ) : item.name || typeLabel(item.type)}
              </div>
            ))}
          </div>
        </OutfitPictureBeside>
        {picture && !drawn && <OutfitPreview outfitId={outfit.id} cardImageUrl={picture} cardImageIsPreview={false} />}
        {wear.note && <p className="text-sm">{wear.note}</p>}
        <div className="flex gap-2">
          <Button size="sm" variant="outline" disabled={busy} onClick={(event) =>
            openRating({ outfitId: outfit.id, rating: outfit.rating, wear, opener: event.currentTarget, clearable: true })}>
            {t('rate')}
          </Button>
          <UndoSingleWear wearId={wear.id} outfitId={outfit.id} date={date} history />
        </div>
      </CardContent>
    </Card>
  );
}
