from dataclasses import replace
from io import BytesIO

import imagehash
import pytest
from PIL import Image, ImageDraw, ImageFilter

from app.models.user import User
from app.services import image_service as image_service_module
from app.services.image_service import ImageService, ImageTooLargeError


def _jpeg(size: tuple[int, int]) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, (120, 60, 200)).save(buf, format="JPEG")
    return buf.getvalue()


def _photo_like_jpeg(size: tuple[int, int]) -> bytes:
    width, height = size
    image = Image.new("RGB", size)
    draw = ImageDraw.Draw(image)
    for i in range(0, width, max(1, width // 12)):
        draw.ellipse(
            [i, i // 2, i + width // 3, i // 2 + height // 3],
            fill=(i % 256, (i * 3) % 256, 200),
        )
    image = image.filter(ImageFilter.GaussianBlur(radius=width / 80))
    buf = BytesIO()
    image.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def _png(size: tuple[int, int]) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, (120, 60, 200)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def tiny_pixel_ceiling(monkeypatch):
    settings = image_service_module.settings
    monkeypatch.setattr(settings, "max_image_megapixels", 0.1, raising=False)
    return settings


class TestPixelCeiling:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("size", [(300, 300), (800, 800)], ids=["within-limit", "oversized"])
    async def test_pixel_ceiling_on_upload_and_hash(
        self, test_user: User, tiny_pixel_ceiling, size
    ):
        svc = ImageService()
        data = _png(size)
        if size == (300, 300):
            paths = await svc.process_and_store(
                user_id=test_user.id,
                image_data=data,
                original_filename="ok.png",
            )
            assert Image.open(svc.get_image_path(paths["image_path"])).size == size
            return
        with pytest.raises(ImageTooLargeError) as excinfo:
            await svc.process_and_store(
                user_id=test_user.id, image_data=data, original_filename="huge.png"
            )
        assert "0.6" in str(excinfo.value)
        assert "0.1" in str(excinfo.value)
        with pytest.raises(ImageTooLargeError):
            svc.compute_phash(data, "huge.png")

    @pytest.mark.asyncio
    async def test_ceiling_applies_after_draft_so_large_jpegs_still_load(
        self, test_user: User, monkeypatch
    ):
        # A JPEG that is over the ceiling at native resolution but under it once
        # the draft decode has scaled it down must still be accepted, because the
        # oversized buffer is never allocated.
        monkeypatch.setattr(
            image_service_module, "ORIGINAL", replace(image_service_module.ORIGINAL, max_px=100)
        )
        monkeypatch.setattr(image_service_module.settings, "max_image_megapixels", 0.2)
        svc = ImageService()

        image = svc._open_bounded(_jpeg((800, 800)), ".jpg")

        assert image.size[0] * image.size[1] <= 0.2 * 1_000_000


class TestDraftDecode:
    @pytest.mark.parametrize("size", [(1000, 700), (1200, 1200)])
    def test_draft_never_undershoots_the_target_size(self, monkeypatch, size):
        monkeypatch.setattr(
            image_service_module, "ORIGINAL", replace(image_service_module.ORIGINAL, max_px=300)
        )
        svc = ImageService()

        image = svc._open_bounded(_jpeg(size), ".jpg")

        assert image.size[0] >= 300
        assert image.size[1] >= 300
        if size == (1200, 1200):
            assert image.size == (300, 300)

    @pytest.mark.parametrize(("size", "reduced"), [((4032, 3024), False), ((9600, 7200), True)])
    def test_draft_hash_remains_compatible_with_original(self, size, reduced):
        data = _photo_like_jpeg(size)
        full_res = Image.open(BytesIO(data)).convert("RGB")
        drafted = ImageService()._open_bounded(data, ".jpg")
        if reduced:
            assert drafted.size == (4800, 3600)
            assert ImageService.is_duplicate(
                str(imagehash.phash(full_res)), ImageService()._phash_of(drafted)
            )
        else:
            assert drafted.size == full_res.size
            assert ImageService()._phash_of(drafted) == str(imagehash.phash(full_res))

    @pytest.mark.asyncio
    async def test_drafted_upload_still_stores_correct_dimensions(self, test_user: User):
        svc = ImageService()

        paths = await svc.process_and_store(
            user_id=test_user.id,
            image_data=_jpeg((4800, 3600)),
            original_filename="big.jpg",
        )

        assert Image.open(svc.get_image_path(paths["image_path"])).size == (2400, 1800)
        assert Image.open(svc.get_image_path(paths["medium_path"])).size == (800, 600)
        assert Image.open(svc.get_image_path(paths["thumbnail_path"])).size == (400, 300)
