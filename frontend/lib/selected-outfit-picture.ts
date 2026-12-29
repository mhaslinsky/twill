type OutfitPicture = {
  card_image_url?: string | null;
  card_image_drawn?: boolean;
  selfie_photo?: { image_url?: string; medium_url?: string } | null;
};

export function selectedOutfitPicture(outfit: OutfitPicture) {
  const selected = outfit.card_image_url;
  return {
    url: selected || outfit.selfie_photo?.medium_url || outfit.selfie_photo?.image_url || null,
    drawn: Boolean(selected && outfit.card_image_drawn),
  };
}
