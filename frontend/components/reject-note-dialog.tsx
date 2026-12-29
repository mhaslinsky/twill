'use client';

import { useEffect, useState } from 'react';
import { useTranslations } from 'next-intl';
import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Textarea } from '@/components/ui/textarea';

const MAX_NOTE_LENGTH = 1000;

interface RejectNoteDialogProps {
  open: boolean;
  pending?: boolean;
  error?: string | null;
  confirmLabel?: string;
  neverName?: string;
  onCancel: () => void;
  onConfirm: (note: string) => void;
  onCloseAutoFocus?: (event: Event) => void;
}

export function RejectNoteDialog({
  open,
  pending = false,
  error,
  confirmLabel,
  neverName,
  onCancel,
  onConfirm,
  onCloseAutoFocus,
}: RejectNoteDialogProps) {
  const t = useTranslations('suggest.rejectNote');
  const tCommon = useTranslations('common');
  const today = useTranslations('dashboard.today');
  const [note, setNote] = useState('');

  // The note survives a failed reject so it can be sent again; it clears once the dialog closes.
  useEffect(() => {
    if (!open) setNote('');
  }, [open]);

  const close = () => {
    if (!pending) onCancel();
  };

  const confirm = () => {
    if (!pending) onConfirm(note.trim());
  };

  return (
    <Dialog open={open} onOpenChange={(isOpen) => !isOpen && close()}>
      <DialogContent className="sm:max-w-md" {...(neverName === undefined && { 'aria-describedby': undefined })} onCloseAutoFocus={onCloseAutoFocus}>
        <DialogHeader>
          <DialogTitle>{neverName === undefined ? t('title') : today('neverTitle')}</DialogTitle>
          {neverName !== undefined && (
            <DialogDescription>
              <strong className="block text-foreground">{neverName}</strong>
              {today('neverText')}
            </DialogDescription>
          )}
        </DialogHeader>
        <Textarea
          autoFocus
          aria-label={t('title')}
          value={note}
          maxLength={MAX_NOTE_LENGTH}
          placeholder={t('placeholder')}
          onChange={(event) => setNote(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) confirm();
          }}
          rows={3}
        />
        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
        <div className="flex justify-end gap-2">
          <Button variant="ghost" className="min-h-11" onClick={close} disabled={pending}>
            {tCommon('cancel')}
          </Button>
          <Button variant="destructive" className="min-h-11" onClick={confirm} disabled={pending}>
            {confirmLabel ?? t('confirm')}
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}
