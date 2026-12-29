'use client';

import { useState, useEffect } from 'react';
import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Textarea } from '@/components/ui/textarea';
import { toast } from 'sonner';
import { useSubmitFeedback, type FeedbackSummary, type Outfit } from '@/lib/hooks/use-outfits';
import { useTranslations } from 'next-intl';

export type FeedbackTarget = Pick<Outfit, 'id' | 'items'> & {
  feedback: (Pick<FeedbackSummary, 'rating' | 'comment'> & Partial<Pick<FeedbackSummary, 'worn_at'>>) | null;
};

interface FeedbackDialogProps {
  // Set when the dialog edits one wear's note; without it the note joins the outfit's notes.
  wearId?: string;
  outfit: FeedbackTarget;
  open: boolean;
  onClose: () => void;
}

export function FeedbackDialog({ outfit, open, onClose, wearId }: FeedbackDialogProps) {
  const t = useTranslations('suggest.feedback');
  const tc = useTranslations('common');
  const [comment, setComment] = useState('');
  const submitFeedback = useSubmitFeedback({ outfitId: outfit.id, wearId });

  useEffect(() => {
    if (open) {
      setComment(outfit.feedback?.comment ?? '');
    }
  }, [open, outfit.id, outfit.feedback]);

  const handleSubmit = async () => {
    try {
      await submitFeedback.mutateAsync({
        outfitId: outfit.id,
        feedback: {
          ...(wearId ? { wear_id: wearId } : {}),
          comment: comment.trim(),
        },
      });
      toast.success(t('submitted'));
      onClose();
    } catch { toast.error(t('submitError')); }
  };

  return <Dialog open={open} onOpenChange={(isOpen) => !isOpen && onClose()}>
    <DialogContent className="max-w-md">
      <DialogHeader>
        <DialogTitle>{t('addNote')}</DialogTitle>
        <DialogDescription>{t('noteHint')}</DialogDescription>
      </DialogHeader>
      <div className="space-y-4 py-4">
        <Textarea aria-label={t('commentsOptional')} placeholder={t('commentsPlaceholder')} value={comment} onChange={(event) => setComment(event.target.value)} />
      </div>
      <div className="flex justify-end gap-2">
        <Button variant="outline" onClick={onClose}>{tc('cancel')}</Button>
        <Button onClick={handleSubmit} disabled={submitFeedback.isPending}>{submitFeedback.isPending ? t('submitting') : tc('submit')}</Button>
      </div>
    </DialogContent>
  </Dialog>;
}
