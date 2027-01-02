from app.models.considering import ItemPurchase
from app.schemas.considering import PurchaseFields
from app.services.chat_piece_photo import PiecePhotoOffer

KIND = "wishlist_photo_create"
TOOL = "offer_wishlist_from_photo"


class WishlistPhotoOffer(PiecePhotoOffer, PurchaseFields):
    def purchase(self) -> ItemPurchase:
        return ItemPurchase(
            **self.model_dump(include=set(PurchaseFields.model_fields), mode="json")
        )
