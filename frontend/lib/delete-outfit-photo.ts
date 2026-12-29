import { api } from '@/lib/api';

export function deleteOutfitPhoto(outfitId: string, photoId?: string) {
  const query = photoId === undefined ? '' : `?photo_id=${encodeURIComponent(photoId)}`;
  return api.delete(`/outfits/${outfitId}/photo${query}`);
}
