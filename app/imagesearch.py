"""Search with a photo: the shopper sends a picture of a product (from the camera or the gallery), a model that sees
pictures says what product it is, in the words a shopper would type, and the normal search runs on those words.

The picture is made small in the shopper's browser (~768 px JPEG, under ~200 KB) before it is sent, so the server
only checks it and passes it on: no image library, no CPU on the 0.1-CPU server. It is never saved.
The model only understands the request (what product, which brand when it is written on it); prices are found and
checked by the normal search, as for typed words."""
import base64
import binascii
import re

from . import llm

MAX_BYTES = 1_500_000  # a resized photo is ~100-250 KB; anything much bigger was not resized by our page
# what the first bytes of each picture type look like (the browser's word for the type isn't trusted)
_MAGIC = {"image/jpeg": (b"\xff\xd8\xff",), "image/png": (b"\x89PNG\r\n\x1a\n",), "image/webp": (b"RIFF",)}

PROMPT = """A shopper in Egypt sent this photo to a price-comparison site, to find where to buy this product and at
what price. Say what product the photo shows, so we can search online stores for it.
Rules:
- The product is the main thing in the photo (a screenshot of a store page or a social post counts: read it).
- A brand or model goes in only when it is written on the product, its box or the screenshot, or the product is
  unmistakable (e.g. an iPhone's camera block, a PlayStation 5). Never guess a brand from a style or color.
- Say what matters to buy the right thing: the kind of product, for men / women / kids when clear, color, material,
  style (e.g. "جاكيت جلد اسود رجالي بسوستة", "ايفون 15 برو ماكس", "غسالة فوق اتوماتيك 7 كيلو" only if written).
- Name the kind with the word Egyptian shoppers really use for it ("كاتيل" or "غلاية مياه" for a kettle, "مكواة"
  for an iron), never a word that only looks close; unsure of the Arabic word, write the kind in English in "query".
- The shopper's own words (if any, below) are part of the request: keep what they add (size, budget, "cheaper",
  another color) in the query.
- product=false when no product to buy is shown (a face only, a place, a pet, a blank or unclear photo).
Reply JSON:
{"product": true, "query": "the search in Egyptian Arabic as a shopper would type it, 2-10 words",
 "query_en": "the same search in English", "brand": "" , "model": "", "kind": "short kind in English, e.g. jacket",
 "sure": true}"""


class BadImage(ValueError):
    pass


def read_upload(data_url: str) -> tuple[str, str]:
    """(mime, base64) of a photo sent as a data: URL by our page. Raises BadImage when it isn't a small JPEG, PNG
    or WebP picture."""
    m = re.match(r"data:(image/(?:jpeg|png|webp));base64,(.+)", data_url or "", re.S)
    if not m:
        raise BadImage("not a picture")
    mime, b64 = m.group(1), re.sub(r"\s+", "", m.group(2))
    if len(b64) * 3 // 4 > MAX_BYTES:
        raise BadImage("picture too big")
    try:
        raw = base64.b64decode(b64[:64] + "=" * (-len(b64[:64]) % 4), validate=True)
    except (binascii.Error, ValueError):
        raise BadImage("not a picture")
    if not raw.startswith(_MAGIC[mime]):
        raise BadImage("not a picture")
    return mime, b64


def _clean(text) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip(" .،,\"'")[:160]


async def understand(mime: str, b64: str, words: str = "", lang: str = "ar") -> dict:
    """{"product": bool, "query": the request to search, "label": what we saw (for the shopper), "brand", "model"}.
    Raises llm.LLMError when no model could look at it now."""
    words = _clean(words)[:200]
    prompt = PROMPT + (f"\nThe shopper's own words: {words}" if words else "")
    data = await llm.ask_image_json(prompt, b64, mime)
    found = bool(data.get("product", True)) and bool(_clean(data.get("query")) or _clean(data.get("query_en")))
    if not found:
        return {"product": False, "query": "", "label": "", "kind": "", "brand": "", "model": ""}
    ar, en = _clean(data.get("query")), _clean(data.get("query_en"))
    query = (en or ar) if lang == "en" else (ar or en)
    label = query
    # the shopper's words must reach the search even when the model left them out
    if words and words.lower() not in query.lower():
        query = f"{query}، {words}"
    return {"product": True, "query": query, "label": label, "kind": _clean(data.get("kind"))[:40],
            "brand": _clean(data.get("brand"))[:60],
            "model": _clean(data.get("model"))[:60], "sure": bool(data.get("sure", True))}
