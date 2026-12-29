'use client';

import { useRef, useState, type ReactElement } from 'react';
import { toast } from 'sonner';
import { useTranslations } from 'next-intl';
import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogDescription, DialogTitle, DialogTrigger } from '@/components/ui/dialog';

export function PhotoRemovalDialog({ trigger, src, alt, onStart, onRemove, description, words }: {
  trigger: ReactElement;
  src?: string;
  alt?: string;
  onStart?: () => void;
  onRemove: (accepted: (changed?: boolean) => void) => Promise<boolean | void>;
  description?: string;
  words?: { title: string; confirm: string; failed: string };
}) {
  const photo = useTranslations('outfits.photo');
  const common = useTranslations('common');
  const settings = useTranslations('settings.previewPhoto');
  const target = useRef<HTMLSpanElement>(null);
  const opener = useRef<HTMLButtonElement | null>(null);
  const heading = useRef<HTMLElement | null>(null);
  const running = useRef(false);
  const accepted = useRef(false);
  const [refreshing, setRefreshing] = useState(false);
  const [open, setOpen] = useState(false);
  const [pending, setPending] = useState(false);
  const [failed, setFailed] = useState(false);

  const changeOpen = (next: boolean) => {
    if (running.current && (next ? accepted.current && refreshing : !accepted.current)) return;
    if (next) {
      running.current = false;
      accepted.current = false;
      onStart?.();
      opener.current = target.current?.querySelector('button') ?? null;
      heading.current = target.current?.closest('section, fieldset, [role="dialog"]')
        ?.querySelector<HTMLElement>('h2, legend, [data-photo-heading]') ?? null;
      setFailed(false);
    }
    setOpen(next);
  };
  const confirm = async () => {
    if (running.current) return;
    running.current = true;
    setPending(true);
    setFailed(false);
    try {
      if (await onRemove((changed) => {
        if (accepted.current) return;
        accepted.current = true;
        setPending(false);
        setRefreshing(true);
        if (changed) {
          setOpen(false);
          toast.info(photo('changed'));
        }
      }) !== false) {
        setOpen(false);
        return;
      }
    } catch {
      // The photo stays available for another attempt.
    } finally {
      setPending(false);
      setRefreshing(false);
    }
    running.current = false;
    setFailed(true);
  };

  return <Dialog open={open} onOpenChange={changeOpen}>
    <span className="contents" ref={target}><DialogTrigger asChild>{trigger}</DialogTrigger></span>
    <DialogContent className="max-w-sm" {...(description ? {} : { 'aria-describedby': undefined })}
      onCloseAutoFocus={(event) => {
        event.preventDefault();
        const focus = opener.current?.isConnected ? opener.current : heading.current;
        if (focus?.isConnected) {
          if (focus !== opener.current && !focus.hasAttribute('tabindex')) focus.tabIndex = -1;
          focus.focus();
        }
        else {
          const pageHeading = document.querySelector<HTMLElement>('main h1, h1');
          if (pageHeading) {
            if (!pageHeading.hasAttribute('tabindex')) pageHeading.tabIndex = -1;
            pageHeading.focus();
          }
        }
      }}>
      <DialogTitle>{words?.title ?? settings('confirmAngle')}</DialogTitle>
      {description && <DialogDescription>{description}</DialogDescription>}
      {src && (
        // eslint-disable-next-line @next/next/no-img-element
        <img src={src} alt={alt ?? photo('photo')} className="mx-auto max-h-[45dvh] max-w-full rounded-lg object-contain" />
      )}
      {failed && <p role="alert" className="text-sm text-destructive">{words?.failed ?? photo('failed')}</p>}
      <div className="flex flex-wrap justify-end gap-2">
        <Button className="min-h-11" variant="outline" disabled={pending} onClick={() => changeOpen(false)}>{common(refreshing ? 'close' : 'cancel')}</Button>
        <Button className="min-h-11" variant="destructive" disabled={pending || refreshing || !open} onClick={confirm}>{words?.confirm ?? photo('remove')}</Button>
      </div>
    </DialogContent>
  </Dialog>;
}
