'use client';

import { useCallback, useRef, useState, type SyntheticEvent } from 'react';
import Link from 'next/link';
import { useTranslations } from 'next-intl';
import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogTitle } from '@/components/ui/dialog';
import { Textarea } from '@/components/ui/textarea';
import { RedrawPose } from '@/components/preview-pose-select';
import type { useOutfitPreview } from '@/lib/hooks/use-outfit-preview';
import type { PreviewPose } from '@/lib/generated/preview-poses';
import { PREVIEW_PHOTO_ADDRESS } from '@/lib/places';

interface Asked {
  /** A picture exists and another one is asked for. */
  redraw?: boolean;
  note?: string;
  comparisonCallId?: string;
}

// The box's keys and drags still reach its React parents, such as Today's flicked picture.
// Pointer events are left alone: stopped here, the dialog never hears a press outside it.
const keep = (event: SyntheticEvent) => event.stopPropagation();

/** The one box that asks for a note and a pose before a picture is drawn. */
export function useDrawBox({ draw, pending, error, conflict, missingPhoto, refused }: Pick<ReturnType<typeof useOutfitPreview>, 'draw' | 'pending' | 'error' | 'conflict' | 'missingPhoto' | 'refused'>, visible = true, notice?: string) {
  const t = useTranslations('outfits.preview');
  const tc = useTranslations('common');
  const [shown, setShown] = useState(false);
  const [redraw, setRedraw] = useState(false);
  const [note, setNote] = useState('');
  const [pose, setPose] = useState<PreviewPose>();
  const poseSelect = useRef<HTMLSelectElement>(null);
  const [comparisonCallId, setComparisonCallId] = useState<string>();
  const [comparisonNotice, setComparisonNotice] = useState(false);
  const [failed, setFailed] = useState(false);
  // A refusal is about the words last sent, so changing them or closing the box ends it.
  const [answered, setAnswered] = useState(false);
  const saysRefused = refused && answered;
  const show = (next: boolean) => { setShown(next); if (!next) setAnswered(false); };

  const open = useCallback((asked: Asked = {}) => {
    setRedraw(!!asked.redraw);
    setNote(asked.note ?? '');
    setPose(undefined);
    setComparisonCallId(asked.comparisonCallId);
    setComparisonNotice(false);
    setAnswered(false);
    setShown(true);
  }, []);
  const send = async () => {
    const chosen = (poseSelect.current?.value || undefined) as PreviewPose | undefined;
    setShown(false);
    setFailed(false);
    setAnswered(true);
    const success = await draw(redraw, note, note.trim() ? comparisonCallId : undefined, chosen);
    if (success === false && comparisonCallId) { setComparisonCallId(undefined); setComparisonNotice(true); }
    if (!success && note.trim()) setShown(true);
    setFailed(!success);
  };
  const label = t(redraw ? 'redraw' : 'see');
  const field = t(redraw ? 'changeNote' : 'note');

  const box = <div className="contents" onKeyDown={keep} onDragStart={keep}>
    <Dialog open={shown && visible} onOpenChange={show}>
      <DialogContent aria-describedby={undefined} className="max-w-sm">
        <DialogTitle>{label}</DialogTitle>
        <label className="space-y-2">
          <span>{field}</span>
          <Textarea aria-label={field} maxLength={500} value={note} onChange={(event) => { setNote(event.target.value); setAnswered(false); }} />
        </label>
        <RedrawPose chosen={pose} onChange={setPose} selectRef={poseSelect} />
        {notice && <p role="alert" className="text-sm text-destructive">{notice}</p>}
        {saysRefused && <p role="alert" className="text-sm text-destructive">{t('refused')}</p>}
        {comparisonNotice && !refused && <p role="alert" className="text-sm text-destructive">{t('comparisonChanged')}</p>}
        {conflict && answered && <p role="alert" className="text-sm text-destructive">{t('redrawConflict')}</p>}
        {error && failed && answered && <p role="alert" className="text-sm text-destructive">{t('failed')}</p>}
        {missingPhoto && <Link className="block text-sm underline" href={PREVIEW_PHOTO_ADDRESS}>{t('addPhoto')}</Link>}
        <div className="flex justify-end gap-2">
          <Button variant="outline" className="min-h-11" onClick={() => show(false)}>{tc('cancel')}</Button>
          <Button className="min-h-11" disabled={pending} onClick={() => void send()}>{label}</Button>
        </div>
      </DialogContent>
    </Dialog>
  </div>;
  return { open, box, shown, /** The last drawing asked for here did not succeed. */ failed };
}
