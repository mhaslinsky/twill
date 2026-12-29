'use client';

import { createContext, useContext, useEffect, useRef, useState, type ReactNode } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { useTranslations } from 'next-intl';
import { toast } from 'sonner';
import { StarRatingInput } from '@/components/shared/star-rating';
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Button } from '@/components/ui/button';
import { Textarea } from '@/components/ui/textarea';
import { useVisualViewport } from '@/components/look/build/use-visual-viewport';
import { useLatestRating } from '@/lib/hooks/use-latest-rating';
import { outfitRatingSave, ratingKey } from '@/lib/hooks/use-history';
import { queryKeys } from '@/lib/hooks/query-keys';
import type { OutfitRecordDetail } from '@/lib/hooks/use-outfit-record';
import { useSubmitFeedback, type Outfit } from '@/lib/hooks/use-outfits';

type RatingTarget = {
  outfitId: string;
  rating: number | null;
  opener: HTMLElement;
  wear?: { id: string; note: string | null };
  clearable?: boolean;
  saving?: Promise<void>;
};

const RatingContext = createContext<(target: RatingTarget) => void>(() => {
  throw new Error('RatingProvider is required to open outfit ratings');
});

export function useRateOutfit() {
  return useContext(RatingContext);
}

export function RatingProvider({ children, scope }: { children: ReactNode; scope: string }) {
  const [request, setRequest] = useState<{ scope: string; target: RatingTarget } | null>(null);
  useEffect(() => { setRequest((current) => current?.scope === scope ? current : null); }, [scope]);
  return <RatingContext.Provider value={(target) => setRequest({ scope, target })}>
    {children}
    {request?.scope === scope && <RatingDialog target={request.target} onClose={() => setRequest(null)} />}
  </RatingContext.Provider>;
}

function RatingDialog({ target, onClose }: { target: RatingTarget; onClose: () => void }) {
  const feedback = useTranslations('suggest.feedback');
  const common = useTranslations('common');
  const cards = useTranslations('outfits.cards');
  const client = useQueryClient();
  const latestMutation = () => client.getMutationCache().findAll({
    mutationKey: ratingKey(target.outfitId), exact: true,
  }).at(-1);
  const [initialMutation] = useState(() => target.saving ? latestMutation() : undefined);
  const [initialSaved] = useState(() => {
    if (!target.saving) return target.rating;
    const record = client.getQueryData<OutfitRecordDetail | null>(queryKeys.outfitRecord(target.outfitId));
    return record ? record.rating : client.getQueryData<Outfit>(queryKeys.outfit(target.outfitId))?.feedback?.rating ?? null;
  });
  const savedRating = useRef(initialSaved);
  const [stars, setStars] = useState(target.rating);
  const { save } = useLatestRating(target.outfitId, target.rating, () => {
    setStars(savedRating.current);
    toast.error(cards('ratingError'));
  });
  const savedNote = target.wear?.note ?? '';
  const [note, setNote] = useState(savedNote);
  const [submitting, setSubmitting] = useState(false);
  const pending = useRef(target.saving);
  useEffect(() => {
    void target.saving?.then(() => {
      if (initialMutation?.state.data === true) savedRating.current = target.rating;
      if (initialMutation?.state.status === 'error' && pending.current === target.saving) {
        setStars(savedRating.current);
      }
    });
  }, [initialMutation, target.rating, target.saving]);
  const active = useRef(false);
  useEffect(() => {
    active.current = true;
    return () => { active.current = false; };
  }, []);
  const submit = useSubmitFeedback();
  const viewport = useVisualViewport();
  const words = note.trim();

  const saveNote = async () => {
    setSubmitting(true);
    try {
      await pending.current;
      await outfitRatingSave(target.outfitId);
      await submit.mutateAsync({
        outfitId: target.outfitId,
        feedback: { ...(target.wear ? { wear_id: target.wear.id } : {}), comment: words },
      });
      if (active.current) onClose();
      toast.success(feedback('submitted'));
    } catch {
      toast.error(feedback('submitError'));
      if (active.current) setSubmitting(false);
    }
  };

  const restoreFocus = (event: Event) => {
    event.preventDefault();
    if (target.opener.isConnected) {
      target.opener.focus({ preventScroll: true });
      return;
    }
    const fallback = document.querySelector<HTMLElement>('[role="dialog"]') ??
      document.querySelector<HTMLElement>('main h1') ?? document.querySelector<HTMLElement>('main');
    if (fallback) {
      if (!fallback.hasAttribute('tabindex')) fallback.tabIndex = -1;
      fallback.focus({ preventScroll: true });
    }
  };

  return <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
    <DialogContent
      className="max-h-[calc(100dvh-1rem)] w-[calc(100%-1rem)] max-w-md overflow-y-auto rounded-lg px-4 sm:px-6"
      style={viewport ? { top: viewport.top + viewport.height / 2, maxHeight: viewport.height - 16 } : undefined}
      onCloseAutoFocus={restoreFocus}
    >
      <DialogHeader>
        <DialogTitle>{stars === null ? cards('rate') : feedback('whyRating', { count: stars })}</DialogTitle>
        <DialogDescription>{feedback('noteHint')}</DialogDescription>
      </DialogHeader>
      <fieldset disabled={submitting} className="min-w-0 space-y-3">
        <div className="[&_button]:grid [&_button]:size-11 [&_button]:place-items-center">
          <StarRatingInput value={stars ?? 0} onChange={(next) => {
            if (next === stars) return;
            setStars(next);
            const saving = save(next);
            pending.current = saving;
            const mutation = latestMutation();
            void saving.then(() => {
              if (mutation?.state.data === true) savedRating.current = next;
            });
          }} />
        </div>
        <Textarea className="text-base" aria-label={feedback('commentsOptional')} placeholder={feedback('commentsPlaceholder')}
          maxLength={1000} value={note} onChange={(event) => setNote(event.target.value)} />
        <div className="flex flex-wrap justify-end gap-2 [&_button]:min-h-11">
          {target.clearable && stars !== null && <Button variant="ghost" disabled={words !== savedNote.trim()}
            onClick={() => { void save(null); onClose(); }}>{cards('clearRating')}</Button>}
          <Button variant="outline" onClick={onClose}>{common('skip')}</Button>
          <Button onClick={() => void saveNote()} disabled={words === savedNote.trim()}>
            {submitting ? feedback('submitting') : common('save')}
          </Button>
        </div>
      </fieldset>
    </DialogContent>
  </Dialog>;
}
