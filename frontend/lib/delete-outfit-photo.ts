import { api } from '@/lib/api';

export function deleteOutfitPhoto(outfitId: string, photo: { photoId: string } | { shown: string }) {
  const query = new URLSearchParams('photoId' in photo ? { photo_id: photo.photoId } : { shown: photo.shown });
  return api.delete(`/outfits/${outfitId}/photo?${query}`);
}
