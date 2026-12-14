"""The organization's letterhead: uploading the top and bottom images, and drawing them on the PDFs."""

import base64
from io import BytesIO

import httpx
import pytest
from PIL import Image

from services import pdf_render
from services.letterhead_service import MAX_IMAGE_BYTES, LetterheadImage, LetterheadImages
from tests.test_proposals import _opportunity_with_contact, _with_services
from tests.test_sales_flow import BASE



def _image(size: tuple[int, int], fmt: str, mode: str = "RGB", color=(30, 110, 180)) -> bytes:
    out = BytesIO()
    Image.new(mode, size, color).save(out, format=fmt)
    return out.getvalue()


PNG = _image((300, 60), "PNG")
JPEG = _image((300, 80), "JPEG")


def _b64(content: bytes) -> str:
    return base64.b64encode(content).decode()


@pytest.mark.asyncio
async def test_an_organization_starts_with_no_letterhead(async_client: httpx.AsyncClient):
    res = await async_client.get(f"{BASE}/letterhead")
    assert res.status_code == 200
    assert res.json() == {"has_header": False, "has_footer": False, "version": 0, "updated_at": None}
    assert (await async_client.get(f"{BASE}/letterhead/header")).json()["detail"]["code"] == "LETTERHEAD_IMAGE_NOT_FOUND"


@pytest.mark.asyncio
async def test_setting_reading_and_removing_the_images(async_client: httpx.AsyncClient):
    res = await async_client.put(f"{BASE}/letterhead/header", json={"content_base64": _b64(PNG)})
    assert res.status_code == 200, res.text
    assert res.json()["has_header"] is True and res.json()["has_footer"] is False and res.json()["version"] == 1

    # A data URL from the browser is accepted as it is.
    res = await async_client.put(
        f"{BASE}/letterhead/footer", json={"content_base64": f"data:image/jpeg;base64,{_b64(JPEG)}"}
    )
    assert res.json()["has_footer"] is True and res.json()["version"] == 2

    image = await async_client.get(f"{BASE}/letterhead/header")
    assert image.status_code == 200
    assert image.headers["content-type"] == "image/png" and image.content == PNG
    assert (await async_client.get(f"{BASE}/letterhead/footer")).headers["content-type"] == "image/jpeg"

    res = await async_client.delete(f"{BASE}/letterhead/header")
    assert res.status_code == 200
    assert res.json()["has_header"] is False and res.json()["has_footer"] is True
    assert (await async_client.get(f"{BASE}/letterhead/header")).status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content_base64",
    [
        _b64(b"<svg xmlns='http://www.w3.org/2000/svg'/>"),
        _b64(b"%PDF-1.7 not an image"),
        _b64(_image((40, 40), "GIF")),
        _b64(_image((40, 40), "PNG", "RGBA", (0, 0, 0, 0))),
        "not base64 at all!",
        _b64(b"\x89PNG\r\n\x1a\n" + b"\x00" * MAX_IMAGE_BYTES),
    ],
    ids=["svg", "pdf", "gif", "fully transparent", "bad base64", "over 2 MB"],
)
async def test_only_small_png_and_jpeg_images_are_taken(async_client: httpx.AsyncClient, content_base64: str):
    res = await async_client.put(f"{BASE}/letterhead/header", json={"content_base64": content_base64})
    assert res.status_code == 422
    assert res.json()["detail"]["code"] == "LETTERHEAD_IMAGE_INVALID"
    assert (await async_client.get(f"{BASE}/letterhead")).json()["has_header"] is False


@pytest.mark.asyncio
async def test_transparent_borders_are_trimmed_off(async_client: httpx.AsyncClient):
    # A 200 × 100 bar on a 400 × 300 transparent canvas, like a footer exported with empty space around it.
    canvas = Image.new("RGBA", (400, 300), (0, 0, 0, 0))
    canvas.paste(Image.new("RGBA", (200, 100), (30, 110, 180, 255)), (100, 120))
    out = BytesIO()
    canvas.save(out, format="PNG")

    res = await async_client.put(f"{BASE}/letterhead/footer", json={"content_base64": _b64(out.getvalue())})
    assert res.status_code == 200, res.text

    stored = Image.open(BytesIO((await async_client.get(f"{BASE}/letterhead/footer")).content))
    assert stored.size == (200, 100)


@pytest.mark.asyncio
async def test_an_image_without_transparent_borders_is_kept_as_it_is(async_client: httpx.AsyncClient):
    await async_client.put(f"{BASE}/letterhead/header", json={"content_base64": _b64(PNG)})
    assert (await async_client.get(f"{BASE}/letterhead/header")).content == PNG


@pytest.mark.asyncio
async def test_an_unknown_place_is_refused(async_client: httpx.AsyncClient):
    res = await async_client.put(f"{BASE}/letterhead/side", json={"content_base64": _b64(PNG)})
    assert res.status_code == 422


def test_the_page_draws_the_images_and_drops_the_text_company_name():
    images = LetterheadImages(
        header=LetterheadImage(uri="data:image/png;base64,AAAA", ratio=0.15),
        footer=LetterheadImage(uri="data:image/png;base64,BBBB", ratio=0.1),
    )
    org = pdf_render.Party(name="Fillip Test Pvt Ltd")
    head = pdf_render._head(org, "PROPOSAL", "P-1 v1", None, show_org=False)
    html = pdf_render._page("Proposal P-1 v1", head, draft=False, images=images)

    assert 'class="lh-header"><img src="data:image/png;base64,AAAA"' in html
    assert 'class="lh-footer"><img src="data:image/png;base64,BBBB"' in html
    assert "element(lh-header)" in html and "element(lh-footer)" in html
    assert "Fillip Test Pvt Ltd" not in html
    # Full text width, keeping the shape: 180 mm × 0.15 = 27 mm; the top margin makes room for it (9 + 27 + 6).
    assert "height: 27.0mm" in html and "margin-top: 42.0mm" in html
    # 180 × 0.1 = 18 mm, with the page number and gaps under and over it (5 + 6 + 18 + 6).
    assert "height: 18.0mm" in html and "margin-bottom: 35.0mm" in html


def test_a_tall_image_is_held_to_its_limit():
    images = LetterheadImages(header=LetterheadImage(uri="data:image/png;base64,AAAA", ratio=1.0))
    html = pdf_render._page("Proposal P-1 v1", "<p>x</p>", draft=False, images=images)
    assert f"height: {pdf_render.MAX_HEADER}mm" in html


def test_without_images_the_page_is_unchanged():
    html = pdf_render._page("Proposal P-1 v1", "<p>x</p>", draft=False)
    assert "lh-header" not in html and "lh-footer" not in html


@pytest.mark.asyncio
async def test_a_proposal_pdf_is_drawn_with_the_letterhead(async_client: httpx.AsyncClient, db_session):
    for part in ("header", "footer"):
        res = await async_client.put(f"{BASE}/letterhead/{part}", json={"content_base64": _b64(PNG)})
        assert res.status_code == 200
    qualified = await _opportunity_with_contact(async_client, db_session)
    proposal = await _with_services(async_client, qualified["opportunity"]["id"])

    res = await async_client.get(f"{BASE}/proposals/{proposal['id']}/pdf")

    assert res.status_code == 200
    assert res.content.startswith(b"%PDF")


def test_aiomysql_bytes_escaping_works_with_pymysql_1_2(monkeypatch):
    import aiomysql.connection as aiomysql_connection

    from database.session import _patch_aiomysql_bytes_escaping

    monkeypatch.setattr(aiomysql_connection, "escape_bytes_prefixed", "DO NOT IMPORT THIS!!!")
    conn = aiomysql_connection.Connection.__new__(aiomysql_connection.Connection)
    conn._writer = None

    with pytest.raises(TypeError):
        conn.escape(b"\x89PNG")

    _patch_aiomysql_bytes_escaping()
    assert conn.escape(b"\x89PNG") == "_binary X'89504e47'"

    # Existing callable converters (PyMySQL < 1.2) are left untouched.
    def custom(value):
        return f"CUSTOM:{value.hex()}"

    monkeypatch.setattr(aiomysql_connection, "escape_bytes_prefixed", custom)
    _patch_aiomysql_bytes_escaping()
    assert aiomysql_connection.escape_bytes_prefixed is custom


def test_pdf_money_uses_currency_symbols_and_iso_fallback():
    assert pdf_render._money(1000.0, "INR") == "₹1,000.00"
    assert pdf_render._money(-0.35, "inr") == "-₹0.35"
    assert pdf_render._money(-0.0, "INR") == "₹0.00"
    assert pdf_render._money(1250.5, "USD") == "$1,250.50"
    assert pdf_render._money(1000.0, "AED") == "AED 1,000.00"
