'use client';

import { useState } from 'react';
import Image from 'next/image';
import Link from 'next/link';
import { useLocale, useTranslations } from 'next-intl';
import { toast } from 'sonner';
import { OutfitPictureBeside } from '@/components/outfit-picture-beside';
import { OutfitPreview } from '@/components/outfit-preview';
import { useRateOutfit } from '@/components/outfits/rating-provider';
import { useLatestRating } from '@/lib/hooks/use-latest-rating';
import { StarRatingDisplay } from '@/components/shared/star-rating';
import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { selectedOutfitPicture } from '@/lib/selected-outfit-picture';
import {
  useUndoHistoryWear, type HistoryOutfit, type HistoryWear, type WashItem,
} from '@/lib/hooks/use-history';
import { useTypeLabel } from '@/lib/hooks/use-translated-constants';
import { formatDate, parseDateString } from '@/lib/utils';

export function OutfitHistoryCard({ outfit, wear }: { outfit: HistoryOutfit; wear: HistoryWear }) {
  const t = useTranslations('history.card');
  const preview = useTranslations('outfits.preview');
  const day = useTranslations('outfits.day');
  const common = useTranslations('common');
  const wardrobe = useTranslations('wardrobe.ai.queue');
  const locale = useLocale();
  const typeLabel = useTypeLabel();
  const openRating = useRateOutfit();
  const { rating } = useLatestRating(outfit.id, outfit.rating, () => {});
  const undo = useUndoHistoryWear(wear.id, outfit.id);
  const [washItems, setWashItems] = useState<WashItem[]>([]);
  const [washedIds, setWashedIds] = useState<string[]>([]);
  const busy = undo.isPending;
  const { url: picture, drawn } = selectedOutfitPicture(wear);

  async function undoWear(confirmedIds?: string[]) {
    try {
      const result = await undo.mutateAsync(confirmedIds);
      if ('washedItems' in result) {
        setWashItems(result.washedItems);
        setWashedIds(result.washedItems.map((item) => item.id));
      } else {
        toast.success(day(result.learning_stale ? 'learningStale' : 'undone'));
      }
    } catch {
      toast.error(t('undoError'));
    }
  }

  return (
    <Card>
      <CardContent className="space-y-3 p-4">
        <header>
          <time dateTime={wear.local_date} className="text-sm text-muted-foreground">
            {formatDate(parseDateString(wear.local_date), locale, { dateStyle: 'full' })}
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
          <Button size="sm" variant="outline" disabled={busy} onClick={() => undoWear()}>
            {day('undo')}
          </Button>
        </div>
      </CardContent>
      <Dialog open={washItems.length > 0} onOpenChange={(open) => { if (!open && !busy) setWashItems([]); }}>
        <DialogContent>
          <DialogHeader><DialogTitle>{day('washedSince')}</DialogTitle></DialogHeader>
          {washItems.map((item) => (
            <label key={item.id} className="flex items-center gap-2">
              <input type="checkbox" disabled={busy} checked={washedIds.includes(item.id)}
                onChange={(event) => setWashedIds((ids) => event.target.checked
                  ? [...ids, item.id] : ids.filter((id) => id !== item.id))}
              />
              {item.name || wardrobe('unnamedItem')}
            </label>
          ))}
          <Button disabled={busy} onClick={() => undoWear(washedIds)}>{common('confirm')}</Button>
        </DialogContent>
      </Dialog>
    </Card>
  );
}
