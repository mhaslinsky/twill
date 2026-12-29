'use client';

import { useEffect, useRef, useState, type ReactNode } from 'react';
import { Dialog, DialogContent, DialogTitle } from '@/components/ui/dialog';
import Link from 'next/link';
import { useTranslations } from 'next-intl';
import { Button } from '@/components/ui/button';
import { FramedPicture } from '@/components/look/outfit/picture-frame';
import { useDrawBox } from '@/components/draw-box';
import { StaleLines } from '@/components/outfit-preview-stale';
import { RedrawConfirmation } from '@/components/photo-redraw-controls';
import { useOutfitPreview } from '@/lib/hooks/use-outfit-preview';
import { PREVIEW_PHOTO_ADDRESS } from '@/lib/places';

export function OutfitPreview(props: { outfitId: string; children?: ReactNode; detail?: boolean; autoDraw?: boolean; cardImageUrl?: string | null; cardImageIsPreview: boolean; hasRealPhoto?: boolean }) {
  // The outfit page hides nothing to reset, and a remount would lose a comparison that is running.
  return <PreviewContent key={props.detail ? props.outfitId : `${props.outfitId}:${props.cardImageUrl ? props.cardImageIsPreview ? 'preview' : 'photo' : 'none'}`} {...props} />;
}

function PreviewContent({ outfitId, children, detail, autoDraw, cardImageUrl, cardImageIsPreview, hasRealPhoto }: { outfitId: string; children?: ReactNode; detail?: boolean; autoDraw?: boolean; cardImageUrl?: string | null; cardImageIsPreview: boolean; hasRealPhoto?: boolean }) {
  const t = useTranslations('outfits.preview');
  const { preview, drawing, pending, error, comparisonPending, comparisonError, conflict, missingPhoto, refused, draw, remove, compare } = useOutfitPreview(outfitId);
  const started = useRef(false);
  const [deleting, setDeleting] = useState(false);
  const { open: openBox, box, shown: boxShown } = useDrawBox({ draw, pending, error, conflict, missingPhoto, refused });
  useEffect(() => {
    if (!autoDraw || started.current || preview === undefined || pending) return;
    started.current = true;
    if (!preview && !error) openBox();
  }, [autoDraw, preview, pending, error, openBox]);
  const [compareConfirm, setCompareConfirm] = useState(false);
  const [expanded, setExpanded] = useState(false);
  // The outfit page shows its controls and the other picture without a tap.
  const collapsed = !detail && Boolean(cardImageUrl) && !expanded;
  const selectedPreview = Boolean(cardImageUrl && cardImageIsPreview);
  const tc = useTranslations('common');
  return <div className={children && preview && detail && !cardImageUrl ? "grid min-w-0 items-start gap-4 sm:grid-cols-2" : "min-w-0 space-y-3"}>
    {children}
    {!detail && cardImageUrl && <Button variant="outline" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>{t(expanded ? 'hide' : preview ? 'show' : 'title')}</Button>}
    {preview && hasRealPhoto && <Button size="sm" variant="outline" disabled={pending} onClick={() => setCompareConfirm(true)}>{t('compare')}</Button>}
    {comparisonPending && <p role="status" className="text-sm text-muted-foreground">{t('comparing')}</p>}
    {comparisonError && <p role="alert" className="text-sm text-destructive">{t('comparisonFailed')}</p>}
    {!boxShown && error && preview && <p role="alert" className="text-sm text-destructive">{t('failed')}</p>}
    <div className="space-y-2 min-w-0" hidden={collapsed}>
    {!preview && <Button className="min-h-11" variant="outline" disabled={pending || (preview === undefined && !error)} onClick={() => { started.current = true; openBox(); }}>{t(drawing ? 'drawing' : 'see')}</Button>}
    {drawing && selectedPreview && <p className="text-sm text-muted-foreground">{t('drawing')}</p>}
    {!preview && drawing && <FramedPicture alt={t('see')} drawn drawing className="rounded-lg [--tall:24rem]" />}
    {!boxShown && missingPhoto && <Link className="block text-sm underline" href={PREVIEW_PHOTO_ADDRESS}>{t('addPhoto')}</Link>}
    {!boxShown && error && !preview && <p role="alert" className="text-sm text-destructive">{t('failed')}</p>}
    {preview && <>
      {!selectedPreview && <FramedPicture src={preview.medium_url || preview.image_url} full={preview.image_url} alt={t('see')} drawn drawing={drawing} className="!mt-0 rounded-lg [--tall:24rem]" />}
      <StaleLines preview={preview} />
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <Button size="sm" variant="outline" disabled={pending} onClick={() => openBox({ redraw: true })}>{t('redraw')}</Button>
        <Button size="sm" variant="outline" disabled={pending} onClick={() => setDeleting(true)}>{t('delete')}</Button>
      </div>
    </>}
    </div>
    <RedrawConfirmation title={t('compare')} description={t('comparePaid')} open={compareConfirm} onOpenChange={setCompareConfirm} paidRetry={false} onConfirm={() => {
      setCompareConfirm(false);
      void compare().then((result) => {
        if (result) openBox({ redraw: true, note: result.note, comparisonCallId: result.call_id });
      });
    }} />
    {box}
    <Dialog open={deleting} onOpenChange={setDeleting}>
      <DialogContent aria-describedby={undefined} className="max-w-sm">
        <DialogTitle>{t('deleteConfirm')}</DialogTitle>
        <div className="flex justify-end gap-2">
          <Button variant="outline" onClick={() => setDeleting(false)}>{tc('cancel')}</Button>
          <Button disabled={pending} onClick={() => { setDeleting(false); void remove(); }}>{t('delete')}</Button>
        </div>
      </DialogContent>
    </Dialog>
  </div>;
}
