'use client';

import { useRef, useState } from 'react';
import { useTranslations } from 'next-intl';
import { toast } from 'sonner';
import { Button } from '@/components/ui/button';
import { WashedQuestion } from '@/components/undo-wear-actions';
import { useUndoWear, useWearUndone, type WashedItem } from '@/lib/hooks/use-undo-wear';

export function UndoSingleWear({ wearId, outfitId, date, history = false }: {
  wearId: string; outfitId: string; date: string; history?: boolean;
}) {
  const record = useTranslations('outfits.record');
  const day = useTranslations('outfits.day');
  const errors = useTranslations('history.card');
  const undo = useUndoWear({ toastsOwnErrors: true });
  const unavailable = useWearUndone(wearId);
  const [washed, setWashed] = useState<WashedItem[]>([]);
  const submitted = useRef(false);

  const run = async (washedItemIds?: string[]) => {
    if (submitted.current || unavailable) return;
    submitted.current = true;
    try {
      const result = await undo.mutateAsync({ outfitId, wearId, washedItemIds });
      if ('washedItems' in result) {
        setWashed(result.washedItems);
        submitted.current = false;
        return;
      }
      setWashed([]);
      toast.success(day(result.learning_stale ? 'learningStale' : 'undone'));
    } catch {
      submitted.current = false;
      toast.error(errors('undoError'));
    }
  };

  return (
    <>
      <Button variant={history ? 'outline' : 'ghost'} size="sm" aria-label={record('undoWearOn', { date })}
        disabled={unavailable || undo.isPending} onClick={() => void run()}>
        {history ? day('undo') : record('undoWear')}
      </Button>
      <WashedQuestion items={washed} disabled={undo.isPending} pending={undo.isPending}
        onConfirm={(ids) => void run(ids)} onClose={() => setWashed([])} />
    </>
  );
}
