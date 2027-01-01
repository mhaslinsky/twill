'use client';

import { useState } from 'react';
import { useTranslations } from 'next-intl';
import { PlaceScreen } from '@/components/look/place-screen';
import { TripForm } from '@/components/look/trips/trip-form';
import { TripSection } from '@/components/look/trips/trip-section';
import { api, ApiError } from '@/lib/api';
import { isTripDeletePreview, useTrips } from '@/lib/hooks/use-trips';

function errorKey(error: unknown): string {
  if (!(error instanceof ApiError)) return 'failed';
  if (error.status === 409) return 'overlap';
  if (error.status === 422) return 'validation';
  if (error.status === 429) return 'rateLimit';
  if (error.status === 503) {
    if (error.message === 'Trip weather unavailable') return 'weatherUnavailable';
    if (error.message === 'AI planning is disabled') return 'aiDisabled';
    return 'unavailable';
  }
  return 'failed';
}

export default function TripsPage() {
  const t = useTranslations('trips');
  const chat = useTranslations('dashboard.chat');
  const detail = useTranslations('wardrobe.itemDetail');
  const { trips, plan, remove } = useTrips();
  const [validationError, setValidationError] = useState(false);
  const [previewBusy, setPreviewBusy] = useState(false);
  const busy = plan.isPending || remove.isPending || previewBusy;
  const requestError = plan.error || remove.error;
  const resetErrors = () => {
    plan.reset();
    remove.reset();
    setValidationError(false);
  };
  const error = validationError
    ? 'validation'
    : requestError && (remove.error && !plan.error ? 'deleteFailed' : errorKey(requestError));

  const deleteTrip = async (id: string) => {
    if (busy) return;
    resetErrors();
    setPreviewBusy(true);
    try {
      const preview = await api.get<unknown>(`/trips/${id}/delete-preview`);
      if (!isTripDeletePreview(preview)) throw new Error('Invalid deletion preview');
      const message = [t('deleteConfirm'), chat('tripDays', { count: preview.planned_days }),
        chat('tripOutfits', { count: preview.unused_outfits }), chat('deleteFinal')].join('\n');
      if (confirm(message)) remove.mutate({ id, preview });
    } catch {
      const message = [t('deleteConfirm'), detail('actions.deletePreviewError'), chat('deleteFinal')].join('\n');
      if (confirm(message)) remove.mutate(id);
    } finally {
      setPreviewBusy(false);
    }
  };

  return (
    <PlaceScreen
      place="trips"
      title={t('title')}
      form={
        <TripForm
          busy={busy}
          planning={plan.isPending}
          error={error}
          onEdit={resetErrors}
          onInvalid={() => setValidationError(true)}
          onPlan={(request, onPlanned) => plan.mutate(request, { onSuccess: onPlanned })}
        />
      }
    >
      {trips.isLoading && <p role="status">{t('loading')}</p>}
      {trips.isError && <p role="alert" className="text-destructive">{t('loadFailed')}</p>}
      {trips.data?.length === 0 && <p className="text-muted-foreground">{t('empty')}</p>}
      {trips.data?.map((trip) => (
        <TripSection
          key={trip.id}
          trip={trip}
          busy={busy}
          onDelete={() => { void deleteTrip(trip.id); }}
        />
      ))}
    </PlaceScreen>
  );
}
