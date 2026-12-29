import { useRef, useState } from 'react';
import { useTranslations } from 'next-intl';
import { useDismissDaySuggestion } from '@/lib/hooks/use-day-outfits';

type Dismissal = 'not-today' | 'never';
type Question = { suggestionId: string; action: Dismissal; name: string };

export function useSetOutfitAside({
  onStart,
  onSaved,
  onFailed,
}: {
  onStart?: (question: Question) => void;
  onSaved: (question: Question) => void;
  onFailed?: () => void;
}) {
  const words = useTranslations('outfits.day');
  const dismiss = useDismissDaySuggestion();
  const [question, setQuestion] = useState<Question | null>(null);
  const [open, setOpen] = useState(false);
  const [error, setError] = useState<string>();
  const sending = useRef(false);
  const saved = useRef(onSaved);

  const ask = (next: Question) => {
    if (sending.current) return;
    setError(undefined);
    saved.current = onSaved;
    setQuestion(next);
    setOpen(true);
  };

  const confirm = async (note: string) => {
    if (!open || !question || sending.current) return;
    sending.current = true;
    setError(undefined);
    onStart?.(question);
    try {
      await dismiss.mutateAsync({ suggestionId: question.suggestionId, action: question.action, comment: note || undefined });
    } catch {
      setError(words('failed'));
      onFailed?.();
      return;
    } finally {
      sending.current = false;
    }
    setOpen(false);
    saved.current(question);
  };

  return {
    ask,
    dialog: {
      open,
      pending: dismiss.isPending,
      error,
      neverName: question?.action === 'never' ? question.name : undefined,
      confirmLabel: words(question?.action === 'never' ? 'never' : 'notToday'),
      onConfirm: confirm,
      onCancel: () => { if (!sending.current) setOpen(false); },
    },
  };
}
