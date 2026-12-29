import { api, ApiError } from '@/lib/api';

export const photoFilename = (url: string) => url.split(/[?#]/, 1)[0].split('/').pop() ?? '';
export const photoChanged = (error: unknown) => error instanceof ApiError &&
  (error.status === 404 || (error.status === 409 &&
    (error.data as { detail?: { error_code?: string } } | null)?.detail?.error_code === 'PHOTO_CHANGED'));

export function deleteOutfitPhoto(outfitId: string, photo: { photoId: string } | { shown: string }) {
  const query = new URLSearchParams('photoId' in photo ? { photo_id: photo.photoId } : { shown: photo.shown });
  return api.delete(`/outfits/${outfitId}/photo?${query}`);
}
