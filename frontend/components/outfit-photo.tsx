'use client';

import { useEffect, useState } from 'react';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { useSession } from 'next-auth/react';
import { useTranslations } from 'next-intl';
import { Button } from '@/components/ui/button';
import { PhotoRemovalDialog } from '@/components/photo-removal-dialog';
import { deleteOutfitPhoto, photoFilename, photoChanged } from '@/lib/delete-outfit-photo';
import { PhotoButton } from '@/components/photo-button';
import { api, API_BASE_PATH, getAccessToken } from '@/lib/api';
import { ACCEPTED_IMAGE_INPUT } from '@/lib/image-types';
import { invalidateOutfitCaches } from '@/lib/hooks/cache-invalidation';
import { queryKeys } from '@/lib/hooks/query-keys';
import type { Outfit } from '@/lib/types';

const photoUpdates = new EventTarget();

function usePhotoUpdate(outfit: Outfit) {
  const client = useQueryClient();
  const { data: session } = useSession();
  const mutation = useMutation({
    meta: { toastsOwnErrors: true },
    onMutate: () => { photoUpdates.dispatchEvent(new Event(outfit.id)); },
    mutationFn: async ({ action, value }: { action: 'upload' | 'choice'; value: File | string }) => {
      const path = `/outfits/${outfit.id}/photo`;
      if (action === 'upload') {
        const body = new FormData(); body.append('image', value as File);
        const token = session?.accessToken || getAccessToken();
        const response = await fetch(`${API_BASE_PATH}${path}`, {
          method: 'PUT', body, credentials: 'include',
          headers: token ? { Authorization: `Bearer ${token}` } : {},
        });
        if (!response.ok) throw new Error('Photo upload failed');
      } else await api.patch(`${path}-choice`, { choice: value });
      invalidateOutfitCaches(client, outfit.id);
    },
  });
  return { update: (action: 'upload' | 'choice', value: File | string) => mutation.mutate({ action, value }),
    pending: mutation.isPending, failed: mutation.isError, reset: mutation.reset };
}

/** Which of the two pictures stands large, on the outfit page and on its card. */
export function PictureChoice({ outfit }: { outfit: Outfit }) {
  const translate = useTranslations('outfits.photo');
  const { update, pending, failed } = usePhotoUpdate(outfit);
  return <div className="space-y-1">
    <label className="flex min-h-11 items-center gap-2 text-sm">
      {translate('choice')}
      <select className="min-h-11 rounded border bg-background px-2" aria-label={translate('choice')} value={outfit.card_image_choice ?? 'automatic'} disabled={pending} onChange={(event) => void update('choice', event.target.value)}>
        <option value="automatic">{translate('automatic')}</option>
        <option value="photo">{translate('photo')}</option>
        <option value="preview">{translate('preview')}</option>
      </select>
    </label>
    {failed && <p role="alert" className="text-sm text-destructive">{translate('failed')}</p>}
  </div>;
}

export function OutfitPhoto({ outfit, large }: {
  outfit: Outfit;
  /** The photo already stands large above, so it is not repeated. */
  large?: boolean;
}) {
  const translate = useTranslations('outfits.photo');
  const { update, pending, failed, reset } = usePhotoUpdate(outfit);
  const [changed, setChanged] = useState(false);
  useEffect(() => {
    const clear = () => setChanged(false);
    photoUpdates.addEventListener(outfit.id, clear);
    return () => photoUpdates.removeEventListener(outfit.id, clear);
  }, [outfit.id]);
  const client = useQueryClient();
  const photo = outfit.selfie_photo;
  return <section className="min-w-0 space-y-3">
    <h2 tabIndex={-1} className="font-medium">{translate('title')}</h2>
    {photo && !large && <PhotoButton src={photo.image_url} alt={translate('title')} className="!mt-0 block max-w-full">
      {/* eslint-disable-next-line @next/next/no-img-element */}
      <img src={photo.medium_url || photo.image_url} alt={translate('title')} className="max-h-96 max-w-full rounded-lg" />
    </PhotoButton>}
    <label className="block text-sm">
      {translate('add')}
      <input type="file" aria-label={translate('add')} accept={ACCEPTED_IMAGE_INPUT} disabled={pending} onChange={(event) => {
        const file = event.target.files?.[0]; event.target.value = '';
        if (file) void update('upload', file);
      }} />
    </label>
    {photo && <PhotoRemovalDialog key={photo.image_url} src={photo.medium_url || photo.image_url} alt={translate('title')}
      onStart={() => { reset(); setChanged(false); }}
      trigger={<Button className="min-h-11" variant="outline" disabled={pending}>{translate('remove')}</Button>}
      onRemove={async (accepted) => {
        const shown = photoFilename(photo.image_url);
        try {
          await deleteOutfitPhoto(outfit.id, { shown });
        } catch (error) {
          if (!photoChanged(error)) throw error;
          setChanged(true);
          accepted(true);
        }
        accepted();
        invalidateOutfitCaches(client);
        await client.invalidateQueries({ queryKey: queryKeys.outfit(outfit.id) });
      }} />}
    {failed && <p role="alert" className="text-sm text-destructive">{translate('failed')}</p>}
    {changed && <p role="alert" className="text-sm text-destructive">{translate('changed')}</p>}
  </section>;
}
