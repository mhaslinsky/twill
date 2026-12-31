'use client';

import { useEffect, useRef } from 'react';
import { useSession } from 'next-auth/react';
import { useTranslations } from 'next-intl';
import { toast } from 'sonner';
import { ApiError } from '@/lib/api';
import { useUserProfile } from '@/lib/hooks/use-user';

/** Whose saves these are, so that every settings page of one account shares one queue. */
export function useSettingsOwner() {
  const { data: session } = useSession();
  const { data: profile, isLoading } = useUserProfile();
  return { owner: session?.user.id || profile?.id, profile, isLoading };
}

export function useSaveErrorToast() {
  const t = useTranslations('settings');
  return (error: unknown) => {
    if (error instanceof ApiError && error.status === 422) {
      const code = (error.data as { detail?: { error_code?: unknown } } | null)?.detail?.error_code;
      if (code === 'invalid_address' || code === 'address_not_allowed') {
        return toast.error(t(`aiEndpoints.testErrors.${code}`));
      }
    }
    return toast.error(error instanceof Error ? error.message : t('autosave.error'));
  };
}

/** Sends drafts when the page is left, and warns before the tab closes with unsaved edits. */
export function useSaveOnLeave({ busy, dirty }: { busy: boolean; dirty: boolean }, flush: () => void) {
  const flushDrafts = useRef(flush);
  flushDrafts.current = flush;
  useEffect(() => () => flushDrafts.current(), []);

  useEffect(() => {
    if (!busy && !dirty) return;
    const preventUnload = (event: BeforeUnloadEvent) => event.preventDefault();
    window.addEventListener('beforeunload', preventUnload);
    return () => window.removeEventListener('beforeunload', preventUnload);
  }, [busy, dirty]);
}
