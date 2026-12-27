"""Egyptian local clothing brands, all in one place (mahdy 2026-12-13).

Many small brands aren't on Google's search console, so a web search rarely brings them, and a few sell on Instagram
only. What we do, all of it legitimately (each shop's robots.txt, no way around any refusal):
  - hear of a brand: the brand or a shopper sends its link (/brands form), the owner adds it (/admin), or a weekly web
    search for local brand shops (discover);
  - check it's an Egyptian shop that sells clothes: Shopify's /meta.json says the shop's country and currency,
    WooCommerce's public store data says the currency; most products must be clothes, shoes or bags;
  - read every product with its price, each size and whether that size is for sale, from the shop's own public
    product data (Shopify /products.json, WooCommerce /wp-json/wc/store/v1/products): no page to parse, no LLM;
    a shop on another platform from its sitemap and each product page's schema.org data (read_ld_shop);
  - a brand on Instagram only goes on the page as a link to its account, with no price (we can't check one:
    Instagram's terms forbid reading it, and its prices are mostly "in the DM").

The reading runs twice a day on GitHub's machines (workflow "local brands", python -m scripts.brands), which write
the database directly: the free server (0.1 CPU) only shows the page and answers searches from the table.
"""
import asyncio
import json
import logging
import os
import re
import time
from urllib.parse import quote, unquote, urlparse

import httpx

from . import catalog, db, fetchers, market, netguard, query
from .utils import join_url

log = logging.getLogger("uvicorn.error")

SHOW_HOURS = 30       # a product read longer ago than this isn't shown (its brand's last reads failed)
MAX_PAGES = 12        # 250 products a page: 3,000 products a brand at most
PAUSE = 1.5           # seconds between two pages of the same shop
TIMEOUT = 30
CLOTHES_SHARE = 0.4   # at least this share of a shop's products must be clothes, shoes or bags
SEARCH_MAX = 12       # brand products added to a clothes search's first offers
PER_BRAND = 3         # of one brand

# what kind of thing a product is, from its title and the shop's own product type: the first that matches. The
# page's filter names them in Arabic
KINDS = [
    ("set", "أطقم", r"\bsets?\b|\bco-?ords?\b|\btwo[- ]piece\b|طقم|سوت\b"),
    ("pajamas", "بيجامات وهوم وير", r"pajama|pyjama|\bpjs?\b|sleepwear|sleep ?suit|lounge ?wear|nightwear|night ?gown|"
                                    r"home ?wear|بيجام|هوم ?وير|قميص نوم"),
    ("jumpsuit", "أوفرولات ورومبر", r"jump ?suit|romper|play ?suit|overalls?\b|dungarees?|onesie|سالوبيت|اوفرول|أوفرول|"
                                   r"جمب ?سوت|رومبر"),
    ("tracksuit", "ترينجات", r"tracksuit|track suit|jogging suit|ترينج|ترينينج|ترنج|ترنك"),
    ("suit", "بدل", r"\bsuits?\b|tuxedo|بدل[ةه]?\b"),
    ("hoodie", "هوديز وسويتشيرت", r"hood(ie|y)|sweat ?shirt|crew ?neck|zip[- ]?up|هودي|سويت|كرو ?نيك"),
    ("jacket", "جواكت وبالطو", r"jacket|coat|blazer|parka|puffer|bomber|gilet|\bvests?\b|balto|poncho|\bcapes?\b|kimono|"
                              r"جاكيت|جاكت|بالطو|بليزر|بونشو|كيمونو|فيست"),
    ("sweater", "بلوفرات وتريكو", r"sweater|pullover|cardi(gan)?\b|knit|jumper|half[- ]?zip|quarter[- ]?zip|turtle ?neck|"
                                 r"mock[- ]?neck|half ?(col+ar|call)|بلوفر|تريكو|كارديجان|هاف ?(كول|زيب)"),
    ("dress", "فساتين", r"dress(?!\s*(shirt|shoe|pant|trouser|sock))|gown|kaftan|caftan|فستان|فساتين|قفطان"),
    ("abaya", "عبايات وإسدالات وطرح", r"abaya|hijab|scarf|scarves|shawl|niqab|khimar|isdal|esdal|malhafa|jilbab|gelbab|"
                                     r"jalabiya|galabe?ya|thawb|thobe|under ?cap|shayla|عباي|طرح|حجاب|اسكارف|شال|"
                                     r"إسدال|اسدال|ملحف|جلباب|جلابي|خمار|شيل[ةه]|نقاب"),
    ("jeans", "جينز", r"jeans?|denim|جينز"),
    ("shorts", "شورتات", r"shorts?\b|bermuda|شورت"),
    ("skirt", "جيبات", r"skirt|skort|جيب[ةه]?\b|جيبات"),
    ("pants", "بناطيل", r"pants|trousers?|joggers?|sweatpants|leggings?|cargo|chinos?|culottes?|palazzo|wide[- ]?l[ea]g|"
                        r"mom ?fit|baggy|straight[- ]?leg|بنطلون|بنطال|بناطيل|ليجن|بالاتزو|سروال"),
    ("tshirt", "تيشيرتات وتوبات", r"t-?shirts?|\btees?\b|\btops?\b|\btank|polo|\bcrop|bodysuit|camisole|long ?sleeve|"
                                 r"tunic|corset|bustier|chemise|تيشيرت|تي شيرت|توب|بولو|شيميز|تونيك|كورسيه"),
    ("shirt", "قمصان", r"\b(over)?shirts?\b|blouse|قميص|قمصان|بلوز"),
    ("underwear", "ملابس داخلية", r"underwear|lingerie|\bbra\b|bralette|panty|panties|boxers?|briefs?|socks?|داخلي|شراب|"
                                 r"اندروير|سبورت برا|بوكسر|كلوت|بانتي|ثونج|thong"),
    ("swim", "مايوهات", r"swim|bikini|burkini|sarong|cover[- ]?up|beach ?wear|مايوه|بوركيني"),
    ("shoes", "أحذية", r"shoes?|sneakers?|boots?|sandals?|slippers?|heels|loafers?|flip[- ]?flops?|mules?|crocs|clogs?|"
                       r"footwear|\bslides?\b|\bflats\b|espadrilles?|moccasins?|stilettos?|oxfords?|"
                       r"كوتشي|كوتشى|كروكس|حذاء|جزم|صندل|شبشب|بوت|سليبر"),
    ("bag", "شنط", r"\b(hand)?bags?\b|backpack|tote|purse|wallet|clutch|crossbody|pouch|card ?holder|(laptop|tablet) sleeve|"
                   r"شنط|شنطة|محفظ|حقيب|كلتش"),
    ("accessory", "إكسسوارات", r"\bcaps?\b|\bhats?\b|beanie|belt|gloves?|sunglasses|jewel|necklace|bracelet|earrings?|"
                              r"rings?\b|watch|brooch|cuff ?links?|\bties?\b(?![- ]?dye)|scrunchie|bandana|keychain|"
                              r"كاب|حزام|اكسسوار|سلسل|انسيال|حلق|خاتم|بروش|نضار"),
]
_KIND_RX = [(k, re.compile(rx, re.I)) for k, _, rx in KINDS]
KIND_NAMES = {k: ar for k, ar, _ in KINDS}
KIDS = re.compile(r"\bkids?\b|\bchildren\b|\bboys?\b|\bgirls?\b|\bbaby\b|toddler|junior|اطفال|أطفال|ولادي|بناتي|بيبي", re.I)
UNISEX = re.compile(r"unisex|يونيسكس", re.I)
GENDER_NAMES = {"women": "حريمي", "men": "رجالي", "kids": "أطفال"}
# the size option's name in a shop's data ("Size", "Kids Size", "مقاس"...), and the size words written one way
SIZE_OPTION = re.compile(r"size|مقاس|المقاس|taille", re.I)
_SIZE_SAME = {"XXS": "2XS", "XXL": "2XL", "XXXL": "3XL", "XXXXL": "4XL", "X-SMALL": "XS", "EXTRA SMALL": "XS",
              "SMALL": "S", "MEDIUM": "M", "LARGE": "L", "X-LARGE": "XL", "EXTRA LARGE": "XL", "XX-LARGE": "2XL",
              "2X-LARGE": "2XL", "XXX-LARGE": "3XL", "ONE SIZE": "ONE SIZE", "FREE SIZE": "ONE SIZE", "FREESIZE": "ONE SIZE"}
SIZE_ORDER = ["2XS", "XS", "S", "M", "L", "XL", "2XL", "3XL", "4XL", "5XL", "ONE SIZE"]


# the words a shopper types for each kind, for the search box's suggestions (Arabic and English, singular)
KIND_WORDS = {
    "set": "طقم أطقم set co-ord", "pajamas": "بيجامة بيجامات هوم وير pajama loungewear",
    "jumpsuit": "أوفرول سالوبيت رومبر jumpsuit romper overall", "suit": "بدلة بدل suit", "tracksuit": "ترينج ترنج tracksuit",
    "hoodie": "هودي هوديز سويت شيرت hoodie sweatshirt zip-up", "jacket": "جاكيت جاكت بالطو بليزر jacket coat blazer puffer",
    "sweater": "بلوفر تريكو كارديجان sweater pullover cardigan knit", "dress": "فستان فساتين قفطان dress",
    "abaya": "عباية عبايات إسدال اسدال طرحة حجاب اسكارف شال abaya isdal hijab scarf", "jeans": "جينز بنطلون جينز jeans denim",
    "shorts": "شورت شورتات shorts", "skirt": "جيبة جيبات skirt", "pants": "بنطلون بناطيل ليجن pants trousers joggers",
    "shirt": "قميص قمصان بلوزة shirt blouse", "tshirt": "تيشيرت تي شيرت توب بولو t-shirt tee top polo",
    "underwear": "داخلي ملابس داخلية شراب underwear socks", "swim": "مايوه بوركيني swimwear bikini",
    "shoes": "حذاء جزمة كوتشي صندل شبشب shoes sneakers boots", "bag": "شنطة شنط محفظة bag backpack wallet",
    "accessory": "اكسسوار كاب حزام سلسلة انسيال accessories cap belt",
}
SEASON_WORDS = {"winter": "شتوي شتويه للشتا الشتا شتاء winter", "summer": "صيفي صيفيه للصيف الصيف صيف summer"}
GENDER_WORDS = {"kids": "أطفال اطفال للاطفال ولادي بناتي kids",
                "women": "حريمي بنات للبنات ستات للستات نسائي women ladies", "men": "رجالي رجاله للرجاله شباب men"}
# sizes as shoppers type them in Arabic
_AR_SIZES = [("اكس اكس اكس لارج", "3XL"), ("تري اكس لارج", "3XL"), ("اكس اكس لارج", "2XL"), ("تو اكس لارج", "2XL"),
             ("اكس لارج", "XL"), ("اكس سمول", "XS"), ("لارج", "L"), ("ميديم", "M"), ("سمول", "S")]
_SIZE_RX = re.compile(r"(?<![\w-])(xxxl|xxl|xxs|xs|xl|[2-5]xl|s|m|l)(?![\w-])", re.I)
_SIZE_NUM = re.compile(r"(?:مقاس|size|سايز)\s*(\d{2})", re.I)
_FOLD = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ة": "ه", "ى": "ي"})
_FILLER = {"عايز", "عاوز", "محتاج", "في", "من", "على", "مقاس", "سايز", "size", "لون", "بتاع", "بتاعة", "اللي", "the", "for",
           "and", "with", "of"}


def fold(text: str) -> str:
    return " ".join((text or "").lower().translate(_FOLD).split())


def read_search(text: str, shops: dict[str, str]) -> dict:
    """What a shopper typed in the brands search box as filters: {"brand", "kind", "g", "size", "season", "words"}, so
    "هودي حريمي XL من Mavin" is the same as picking those filters ("words": what's left, matched in titles). `shops`:
    {domain: name}."""
    t = f" {fold(text)} "
    got = {"brand": "", "kind": "", "g": "", "size": "", "season": "", "words": []}
    for d, name in sorted(shops.items(), key=lambda x: -len(x[1] or "")):  # longest names first ("ankh egypt")
        for say in {fold(name), d.split(".")[0]}:
            if len(say) >= 3 and re.search(rf"(?<![\w]){re.escape(say)}(?![\w])", t):
                got["brand"], t = d, t.replace(say, " ")
                break
        if got["brand"]:
            break
    for ar, size in _AR_SIZES:
        if f" {ar} " in t:
            got["size"], t = size, t.replace(ar, " ")
            break
    if not got["size"] and (m := _SIZE_NUM.search(t) or _SIZE_RX.search(t)):
        got["size"], t = size_name(m.group(1)), t[:m.start()] + " " + t[m.end():]
    for g, words in GENDER_WORDS.items():
        for w in words.split():
            if re.search(rf"(?<![\w]){re.escape(fold(w))}(?![\w])", t):
                got["g"], t = g, re.sub(rf"(?<![\w]){re.escape(fold(w))}(?![\w])", " ", t)
                break
        if got["g"]:
            break
    for season, words in SEASON_WORDS.items():
        if m := re.search(rf"(?<![\w])(?:{'|'.join(map(re.escape, words.split()))})(?![\w])", t):
            got["season"], t = season, t[:m.start()] + " " + t[m.end():]
            break
    for k, rx in _KIND_RX:
        if m := rx.search(t):
            got["kind"], t = k, t[:m.start()] + " " + t[m.end():]
            break
    words = [w for w in re.findall(r"[\w-]{2,}", t) if w not in _FILLER]
    if not got["brand"]:  # the first letters of one brand's name ("mavin" for MavinWear, "ankh" for ANKHEGY)
        compact = {d: {re.sub(r"[\s._-]", "", fold(n)), re.sub(r"[._-]", "", d.split(".")[0])} for d, n in shops.items()}
        for w in words:
            hits = [d for d, names in compact.items() if len(w) >= 3 and any(n.startswith(w.replace("-", "")) for n in names)]
            if len(hits) == 1:
                got["brand"] = hits[0]
                words.remove(w)
                break
    got["words"] = words[:5]
    return got


def kind_of(*texts: str) -> str:
    """The product's kind (a KINDS key), from its title first, then the shop's product type; '' when none says."""
    for text in texts:
        for k, rx in _KIND_RX:
            if text and rx.search(text):
                return k
    return ""


_CLOTHES = re.compile(r"cloth|outfit|wear|dress|ملابس|لبس|هدوم|فستان", re.I)
_SET_ITSELF = re.compile(r"co-?ords?|two[- ]piece", re.I)


def asked_kind(text: str) -> str:
    """kind_of for a shopper's request: "set" alone is any set ("bedroom furniture set", "طقم حلل"), a clothes set
    only when the request says clothes or whose they are (live 2026-12-14: a bedroom search brought clothing shops'
    co-ord sets to the judge)."""
    kind = kind_of(text)
    if kind == "set" and not (_SET_ITSELF.search(text) or _CLOTHES.search(text) or gender_of(text)):
        return ""
    return kind


# what only women wear: a product that says no gender but is one of these is women's (a mixed brand writes "For Him"
# on its men's products and nothing on its dresses, live 2026-12-14)
WOMEN_ONLY = re.compile(r"dress(?!\s*(shirt|shoe|pant|trouser|sock))|\bgowns?\b|skirt|skort|abaya|hijab|isdal|esdal|"
                        r"malhafa|khimar|niqab|burkini|bikini|lingerie|\bbras?\b|bralette|corset|bustier|heels|stiletto|"
                        r"maternity|فستان|فساتين|جيب[ةه]?\b|جيبات|عباي|حجاب|إسدال|اسدال|ملحف|خمار|نقاب|بوركيني|حريمي|"
                        r"لانجري|سبورت برا|كعب", re.I)


def gender_of(text: str) -> str:
    if KIDS.search(text or ""):
        return "kids"
    if UNISEX.search(text or ""):
        return ""
    t = (text or "").lower()
    women, men = re.search(query.GENDERS["women"], t), re.search(query.GENDERS["men"], t)
    if women and not men:
        return "women"
    if men and not women:
        return "men"
    return "women" if not men and WOMEN_ONLY.search(t) else ""


BRAND_GENDER_SHARE = 0.8  # a brand whose labelled products are this much one gender sells that gender
BRAND_GENDER_MIN = 5
BRAND_GENDER_COVER = 0.4  # ... and when that gender is written on this share of all its products


def fill_gender(rows: list[dict]) -> None:
    """A women's brand rarely writes "women" on each product: the products that don't say take the brand's own
    gender when most of the ones that say agree (live 2026-12-13: half the products said nothing, so the "حريمي"
    filter showed men's crewnecks and looked broken). Only when that gender is written on a good share of all its
    products: a brand that writes "For Him" on 8 of its 69 products marks its exceptions, and its other products
    (sets, skirts, shawls) are not men's (live 2026-12-14: a women's set under the men's filter)."""
    said = [r["gender"] for r in rows if r["gender"] in ("women", "men")]
    for g in ("women", "men"):
        if (len(said) >= BRAND_GENDER_MIN and said.count(g) / len(said) >= BRAND_GENDER_SHARE
                and said.count(g) >= BRAND_GENDER_COVER * len(rows)):
            for r in rows:
                if not r["gender"]:
                    r["gender"] = g
            return


SEASON_NAMES = {"summer": "صيفي", "winter": "شتوي"}
_SEASON_SAID = {"winter": re.compile(r"winter|\b(aw|fw)\s?\d{2}\b|autumn|fall[- ]winter|شتوي|شتاء|الشتا", re.I),
                "summer": re.compile(r"summer|\bss\s?\d{2}\b|spring[- ]summer|beach|صيفي|صيف", re.I)}
_SEASON_STUFF = {"winter": re.compile(r"fleece|wool|knit|puffer|sherpa|velvet|corduroy|thermal|cashmere|mohair|\bfur\b|"
                                      r"faux fur|quilted|padded|turtle ?neck|long[- ]?sleeve|صوف|فرو|تريكو|قطيفه|قطيفة|"
                                      r"مبطن|موهير|كم طويل", re.I),
                 "summer": re.compile(r"linen|sleeveless|\btank|short[- ]?sleeves?|\bcrop|sandals?|\bslides?\b|"
                                      r"flip[- ]?flops?|kaftan|كتان|حمالات|نص كم|كت\b|صندل|شبشب", re.I)}
_SEASON_KIND = {"hoodie": "winter", "jacket": "winter", "sweater": "winter", "tracksuit": "winter",
                "shorts": "summer", "swim": "summer", "tshirt": "summer"}


def season_of(about: str, kind: str) -> str:
    """'winter', 'summer', or '' (worn all year: jeans, shirts, bags...). What the shop says first ("season:winter",
    "Summer collection"), then the fabric or cut (fleece, linen, sleeveless), then the kind (a hoodie, a swimsuit)."""
    for rxs in (_SEASON_SAID, _SEASON_STUFF):
        hit = [s for s, rx in rxs.items() if rx.search(about or "")]
        if len(hit) == 1:
            return hit[0]
    return _SEASON_KIND.get(kind, "")


_LETTER_WORDS = [  # longest first
    (r"(?:XXXX|4X)[- ]?LARGE", "4XL"), (r"(?:XXXXX|5X)[- ]?LARGE", "5XL"), (r"(?:XXX|3X)[- ]?LARGE", "3XL"),
    (r"(?:XX|2X)[- ]?LARGE", "2XL"), (r"(?:X|EXTRA)[- ]?LARGE", "XL"), (r"(?:XX|2X)[- ]?SMALL", "2XS"),
    (r"(?:X|EXTRA)[- ]?SMALL", "XS"), (r"LARGE", "L"), (r"MEDIUM", "M"), (r"SMALL", "S")]
_LETTER = {"XXS": "2XS", "2XS": "2XS", "XS": "XS", "S": "S", "M": "M", "L": "L", "XL": "XL", "XXL": "2XL", "2XL": "2XL",
           "XXXL": "3XL", "3XL": "3XL", "XXXXL": "4XL", "4XL": "4XL", "5XL": "5XL", "6XL": "6XL"}
_ONE = {"ONE SIZE", "ONESIZE", "ONE SIZE FIT", "ONE SIZE FITS ALL", "FREE SIZE", "FREESIZE", "FREE", "OS", "O/S"}
_AGE_Y = re.compile(r"^(\d{1,2})(?:\s*[-/]\s*(\d{1,2}))?\s*(?:Y|YR|YRS|YEAR|YEARS|سنه|سنوات|سنين)$")
_AGE_M = re.compile(r"^(\d{1,2})(?:\s*[-/]\s*(\d{1,2}))?\s*(?:M|MO|MONTH|MONTHS|شهر|شهور|اشهر|شهرا|م)$")
_AR_AGES = {"سنه": "1Y", "سنتين": "2Y", "2 سنتين": "2Y"}


def _letter(v: str) -> str:
    for rx, to in _LETTER_WORDS:
        v = re.sub(rf"\b{rx}\b", to, v)
    return _LETTER.get(v.replace(" ", ""), "")


def size_name(value: str, kids: bool = False) -> str:
    """One size dictionary for every shop: letters XS-6XL ("x-large" / "XLARGE" -> "XL", "XXL" -> "2XL", "S/M"
    kept as a pair), "ONE SIZE", shoe and trouser numbers 22-60 (42.5 too), bra sizes (85B), children's ages ("6-7Y",
    "6-9M"; a bare "6-7" or "8" counts as years only on a children's product: elsewhere it may be a UK dress size).
    Anything else ("IT FITS FROM", "65K", "15 INCH", "500ML") is '' and isn't shown (reviewer 2026-12-13: the page
    promised "sizes for sale" and showed the shops' raw words)."""
    raw = str(value or "").translate(_FOLD_SIZE).upper()
    v = " ".join(re.sub(r"\(.*", "", raw).split()) or " ".join(raw.split())
    if not v:
        return ""
    if v in _ONE:
        return "ONE SIZE"
    if v in _AR_AGES:
        return _AR_AGES[v]
    if one := _letter(v):
        return one
    pair = re.fullmatch(r"(.+?)\s*[-/]\s*(.+)", v)
    if pair and (a := _letter(pair.group(1))) and (b := _letter(pair.group(2))) and a != b:
        return f"{a}/{b}"
    if re.fullmatch(r"(2[2-9]|[3-5]\d|60)(\.5)?", v):
        return v
    if re.fullmatch(r"(6[5-9]|[7-9]\d|1[01]\d)[A-H]{1,2}", v.replace(" ", "")):
        return v.replace(" ", "")
    for rx, unit in ((_AGE_Y, "Y"), (_AGE_M, "M")):
        if m := rx.match(v):
            return f"{int(m.group(1))}-{int(m.group(2))}{unit}" if m.group(2) else f"{int(m.group(1))}{unit}"
    if kids and (m := re.fullmatch(r"(\d{1,2})(?:\s*[-/]\s*(\d{1,2}))?", v)) and int(m.group(2) or m.group(1)) <= 16:
        return f"{int(m.group(1))}-{int(m.group(2))}Y" if m.group(2) else f"{int(m.group(1))}Y"
    return ""


_FOLD_SIZE = str.maketrans({"أ": "ا", "إ": "ا", "ة": "ه", "–": "-", "—": "-", "ً": ""})


def size_label(size: str) -> str:
    """How the page writes a size from the dictionary: "6-7Y" -> "6-7 سنين", "6-9M" -> "6-9 شهور"."""
    if m := re.fullmatch(r"([\d-]+)([YM])", size):
        n = m.group(1)
        if "-" not in n and int(n) <= 2:
            return {("1", "Y"): "سنة", ("2", "Y"): "سنتين", ("1", "M"): "شهر", ("2", "M"): "شهرين"}[(n, m.group(2))] \
                if n in ("1", "2") else f"{n} {'سنة' if m.group(2) == 'Y' else 'شهر'}"
        return f"{n} {'سنين' if m.group(2) == 'Y' else 'شهور'}"
    return "مقاس واحد" if size == "ONE SIZE" else size


def clean_sizes(text: str, kids: bool = False) -> list[str]:
    """A stored size list ("|S|XLARGE|IT FITS FROM|") as the dictionary's sizes, in order (sizes read before the
    dictionary come out right without reading the shop again)."""
    out = []
    for x in (text or "").strip("|").split("|"):
        if (s := size_name(x, kids)) and s not in out:
            out.append(s)
    return sorted(out, key=size_key)


# brand names as the shops wrote them: "Farida Women's Wear | Tax No. 528-267-533", "Choice ®️", "My Store" (twice),
# "abayanoir", "moolaeg.com". The page shows one clean name for each
_GENERIC_NAMES = {"my store", "store", "shop", "my shop", "online store", "home", "shopify", "my website", "website"}
_SYMBOLS = re.compile("[\u00ae\u00a9\u2122\ufe0f\u200d\u2600-\u27bf\U0001f000-\U0001faff]")


def _from_domain(domain: str) -> str:
    stem = re.sub(r"\.(com|net|org|store|shop|online|co|eg|me|app)(\.eg)?$", "", (domain or "").lower())
    parts = [x for x in stem.split(".") if x not in ("www", "shop", "store", "int", "eg", "en", "ar")] or [stem]
    stem = parts[0]
    return " ".join(w.capitalize() for w in re.split(r"[-_.]+", stem) if w) or domain


def clean_name(name: str, domain: str) -> str:
    n = _SYMBOLS.sub("", str(name or ""))
    n = re.split(r"\s[|•]\s|\s*\|\s*", n)[0]  # "Name | Tax No. ..." / "Name | slogan"
    n = re.sub(r"(?i)\b(tax|vat|cr)\s*(no\.?|number|id)?\s*[:#]?\s*[\d-]{5,}.*$", "", n)
    n = " ".join(n.split()).strip(" -_,.")
    if not n or n.lower() in _GENERIC_NAMES or n.lower() == (domain or "").lower() or \
            re.fullmatch(r"[a-z0-9-]+\.[a-z.]{2,}", n.lower()):
        return _from_domain(domain)
    if re.search(r"[a-z]", n) and not re.search(r"[A-Z]", n):  # all small letters: each word capitalized
        n = " ".join(w[:1].upper() + w[1:] for w in n.split())
    return n[:60]


CARD_IMAGE_WIDTH = 480  # pixels: a card is ~240 wide, twice that for sharp phone screens


def small_image(url: str, width: int = CARD_IMAGE_WIDTH) -> str:
    """The same picture at card size where the shop's image server makes one: Shopify's CDN does, from any
    ?width=. Brand photos are often 2000-5000 px and 0.5-2 MB, which loaded slowly and left blank cards in the
    app (live 2026-12-14: 2.1 MB -> 25 KB at 400 px). Other addresses as they are."""
    if not url.startswith("https://"):
        return url
    u = urlparse(url)
    if u.hostname == "cdn.shopify.com" or u.path.startswith("/cdn/shop/"):
        q = [x for x in u.query.split("&") if x and not x.startswith(("width=", "height=", "crop="))]
        return u._replace(query="&".join([*q, f"width={width}"])).geturl()
    # any other shop (WooCommerce, its own site): a free resizing service makes the card-size copy (live 2026-12-20:
    # 1100 px brand photos of 180-260 KB each made /brands 1.7 MB on a first visit; 52 KB at 480 px). If it can't,
    # the page falls back to our /img copy of the original (original_image).
    return f"{RESIZER}{quote(url, safe='')}&w={width}&we"


RESIZER = "https://wsrv.nl/?url="


def original_image(url: str) -> str:
    """The shop's own picture behind a small_image address (our /img copy is made from the original)."""
    if not url.startswith(RESIZER):
        return url
    return unquote(url[len(RESIZER):].split("&", 1)[0])


def sizes_text(sizes) -> str:
    """|S|M|L|: sizes in shop order, for a LIKE '%|M|%' filter."""
    out = []
    for s in sizes:
        if s and s not in out:
            out.append(s)
    return "|" + "|".join(out) + "|" if out else ""


def size_key(s: str):
    if s in SIZE_ORDER:
        return (0, SIZE_ORDER.index(s), s)
    n = re.match(r"\d+(\.\d+)?", s)
    return (1, float(n.group()), s) if n else (2, 0, s)


def domain_of(link: str) -> str:
    """"https://www.Brand.com/x" -> "brand.com"; '' when it isn't a web address."""
    link = (link or "").strip()
    host = (urlparse(link if "//" in link else "//" + link).hostname or "").lower()
    host = host.removeprefix("www.")
    return host if re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", host) else ""


INSTAGRAM = re.compile(r"(?:instagram\.com/|^@)([A-Za-z0-9._]{2,30})", re.I)


def instagram_of(link: str) -> str:
    """The account name in an Instagram link or "@name"; ''."""
    m = INSTAGRAM.search((link or "").strip())
    name = m.group(1).strip(".").lower() if m else ""
    return "" if name in {"p", "reel", "reels", "explore", "stories", "accounts"} else name


# ---- reading one shop (on GitHub's machines) ----

def _shopify_rows(items: list, base: str, domain: str, now: float) -> list[dict]:
    out = []
    for it in items:
        if not isinstance(it, dict) or not it.get("title") or not it.get("handle"):
            continue
        variants = [v for v in it.get("variants") or [] if isinstance(v, dict)]
        options = [o for o in it.get("options") or [] if isinstance(o, dict)]
        at = next((i for i, o in enumerate(options) if SIZE_OPTION.search(str(o.get("name") or ""))), None)
        title = " ".join(str(it["title"]).split())[:200]
        about = " ".join([title, str(it.get("product_type") or ""), " ".join(it.get("tags") or [])
                          if isinstance(it.get("tags"), list) else str(it.get("tags") or "")])
        kids = gender_of(about) == "kids"
        size = (lambda v: size_name(v.get(f"option{at + 1}") or "", kids)) if at is not None and at < 3 else (lambda v: "")
        sale = [v for v in variants if v.get("available") is True]
        prices = [(p, v) for v in sale if (p := _price(v.get("price")))]
        if not prices:  # nothing for sale: not shown (it comes back when the shop has it again)
            continue
        price, cheapest = min(prices, key=lambda x: x[0])
        old = _price(cheapest.get("compare_at_price"))
        imgs = [i for i in it.get("images") or [] if isinstance(i, dict) and i.get("src")]
        out.append({"url": f"{base}/products/{it['handle']}", "domain": domain, "title": title,
                    "kind": (kind := kind_of(title, str(it.get("product_type") or ""))), "gender": gender_of(about),
                    "season": season_of(about, kind),
                    "price": price, "old_price": old if old and old > price else None,
                    "image": str(imgs[0]["src"])[:1000] if imgs else "",
                    "sizes": sizes_text(size(v) for v in sale), "all_sizes": sizes_text(size(v) for v in variants),
                    "seen_at": now})
    return out


def _price(v) -> float | None:
    try:
        p = float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return round(p, 2) if p >= 5 else None


def _woo_rows(items: list, domain: str, now: float) -> list[dict]:
    """WooCommerce's public data says a product's sizes but not which are for sale (that's one more call per
    product): the sizes it comes in are kept, its sizes for sale stay '' (a size filter doesn't find it)."""
    out = []
    for it in items:
        if not isinstance(it, dict) or not it.get("name") or not it.get("permalink") or it.get("is_in_stock") is False:
            continue
        pr = it.get("prices") if isinstance(it.get("prices"), dict) else {}
        unit = 10 ** int(pr.get("currency_minor_unit") or 0)
        price = _price((int(pr["price"]) / unit) if str(pr.get("price") or "").isdigit() else None)
        if not price:
            continue
        old = _price((int(pr["regular_price"]) / unit) if str(pr.get("regular_price") or "").isdigit() else None)
        sizes = [size_name(t.get("name") or "", bool(KIDS.search(str(it["name"])))) for a in it.get("attributes") or [] if isinstance(a, dict)
                 and SIZE_OPTION.search(str(a.get("name") or "")) for t in a.get("terms") or [] if isinstance(t, dict)]
        cats = " ".join(str(c.get("name") or "") for c in it.get("categories") or [] if isinstance(c, dict))
        title = " ".join(re.sub(r"<[^<>]*>", " ", str(it["name"])).split())[:200]
        imgs = [i for i in it.get("images") or [] if isinstance(i, dict) and i.get("src")]
        out.append({"url": str(it["permalink"])[:1000], "domain": domain, "title": title,
                    "kind": (kind := kind_of(title, cats)), "gender": gender_of(f"{title} {cats}"),
                    "season": season_of(f"{title} {cats}", kind), "price": price,
                    "old_price": old if old and old > price else None,
                    "image": str(imgs[0]["src"])[:1000] if imgs else "", "sizes": "",
                    "all_sizes": sizes_text(sizes), "seen_at": now})
    return out


class NotABrand(Exception):
    """Why a shop isn't on the page (it isn't Egyptian, doesn't sell clothes, robots.txt closes its data...)."""


async def _get(client: httpx.AsyncClient, url: str) -> httpx.Response | None:
    if not await fetchers.robots_allows(client, url):
        raise NotABrand("robots.txt مقفول على بيانات المنتجات")
    try:
        return await client.get(url, headers={**catalog.BOT_HEADERS, "Accept": "application/json"},
                                follow_redirects=True, timeout=TIMEOUT)
    except httpx.HTTPError as e:
        log.info("brands: %s: %s", url, type(e).__name__)
        return None


def _json(r: httpx.Response | None):
    if r is None or r.status_code != 200:
        return None
    try:
        return r.json()
    except ValueError:
        return None


GENDER_COLLECTIONS = 12  # a shop's collections named for a gender ("Winter Men", "حريمي") read at most


async def collection_genders(client: httpx.AsyncClient, base: str) -> dict[str, str]:
    """{product url: gender} from the shop's own collections named for one gender ("winter-men", "Women", "Kids"):
    many brands write no gender on a product but sort it in their menu (live 2026-12-14: Stem & Stitch's men's
    jackets said nothing and showed under "حريمي"). A product in collections of two genders stays unsaid."""
    got = _json(await _get(client, f"{base}/collections.json?limit=250"))
    named = [(c["handle"], g) for c in (got.get("collections") or [] if isinstance(got, dict) else [])
             if isinstance(c, dict) and c.get("handle") and c.get("products_count", 1)
             and (g := gender_of(f'{c.get("title") or ""} {c["handle"]}'))][:GENDER_COLLECTIONS]
    seen: dict[str, set] = {}
    for handle, g in named:
        await asyncio.sleep(PAUSE)
        for n in range(1, 5):
            page = _json(await _get(client, f"{base}/collections/{handle}/products.json?limit=250&page={n}"))
            items = page.get("products") if isinstance(page, dict) else None
            if not items:
                break
            for it in items:
                if isinstance(it, dict) and it.get("handle"):
                    seen.setdefault(f"{base}/products/{it['handle']}", set()).add(g)
            if len(items) < 250:
                break
    return {u: next(iter(gs)) for u, gs in seen.items() if len(gs) == 1}


async def read_shop(client: httpx.AsyncClient, domain: str, platform: str = "") -> dict:
    """Every product of one brand's shop: {"platform", "name", "rows"}. NotABrand when it isn't an Egyptian clothes
    shop we can read; an empty rows list when the shop didn't answer this time."""
    base, now = f"https://{domain}", time.time()
    name = ""
    if platform in ("", "shopify"):
        meta = _json(await _get(client, f"{base}/meta.json"))
        if isinstance(meta, dict) and meta.get("myshopify_domain"):
            if (meta.get("currency") or "EGP") != "EGP":  # (some Egyptian brands register the shop abroad)
                raise NotABrand(f"مش متجر مصري ({meta.get('country')}, {meta.get('currency')})")
            name, rows = " ".join(str(meta.get("name") or "").split()), []
            for n in range(1, MAX_PAGES + 1):
                if n > 1:
                    await asyncio.sleep(PAUSE)
                got = _json(await _get(client, f"{base}/products.json?limit=250&page={n}"))
                items = got.get("products") if isinstance(got, dict) else None
                if not items:
                    break
                rows += _shopify_rows(items, base, domain, now)
            if any(not r["gender"] for r in rows):
                said = await collection_genders(client, base)
                for r in rows:
                    if not r["gender"] and (g := said.get(r["url"])):
                        r["gender"] = g
            return {"platform": "shopify", "name": name, "rows": _clothes(rows)}
        if platform == "shopify":
            return {"platform": "shopify", "name": "", "rows": []}
    if platform == "jsonld":  # a shop we read before: a sitemap that didn't answer this time isn't a rejection
        return {"platform": "jsonld", "name": name, "rows": _clothes(await read_ld_shop(client, domain, known=True))}
    rows = []
    for n in range(1, MAX_PAGES + 1):
        if n > 1:
            await asyncio.sleep(PAUSE)
        got = _json(await _get(client, f"{base}/wp-json/wc/store/v1/products?per_page=100&page={n}"))
        if not isinstance(got, list) or not got:
            break
        cur = next((x.get("prices", {}).get("currency_code") for x in got if isinstance(x, dict)
                    and isinstance(x.get("prices"), dict)), "EGP")
        if cur != "EGP":
            raise NotABrand(f"مش متجر مصري ({cur})")
        rows += _woo_rows(got, domain, now)
    if rows or platform == "woo":
        return {"platform": "woo", "name": name, "rows": _clothes(rows)}
    # neither: its sitemap and each product page's schema.org data
    return {"platform": "jsonld", "name": name, "rows": _clothes(await read_ld_shop(client, domain))}


# ---- shops on other platforms: their sitemap + each product page's schema.org data ----
# Most shops that aren't Shopify or WooCommerce (Next.js storefronts, EasyOrders, Odoo, Salla, custom sites) still
# list their products in a sitemap (for Google) and describe each product page with schema.org JSON-LD (for Google
# Shopping): its name, picture, price, currency and whether it's in stock, and on many also each size with its own
# stock (a ProductGroup's hasVariant). That's what we read: nothing guessed, no LLM. A size shows only when the page's
# data names it with its own stock.

LD_PAGES = 400        # product pages read per shop per run (newest first when the sitemap dates them)
LD_PROBE = 12         # pages read before giving up on a shop whose pages carry no product data
LD_AT_ONCE = 3        # pages of one shop at a time
LD_PAUSE = 0.3        # seconds each of those waits between two pages
LD_SITEMAPS = 10      # sitemap files read at most
OLD_PLATFORM_NOTE = "مش Shopify ولا WooCommerce (مفيش"  # the reason they were turned down for before we read them
MARKET_BRANDS = 4     # products of this many makers, none of them half: a marketplace or a competitor, not a brand
MAX_HTML = 3_000_000  # (as agent.MAX_PAGE_CHARS)
_PRODUCT_PATH = re.compile(r"/(?:products?|p|item|items|shop|store|منتج)/(?:[^/?#]+/){0,2}[^/?#]+/?$", re.I)
_IN_STOCK = re.compile(r"(?:^|/)(?:InStock|LimitedAvailability|OnlineOnly|InStoreOnly)$", re.I)
_LANG = re.compile(r"^/(ar|en)(?=/)", re.I)
_VARIANT_PART = re.compile(r"\s*[–—|/,-]\s*")


def _ld_blocks(html: str):
    """The parsed JSON of each <script type="application/ld+json"> (bad ones skipped), found without regex on the
    page (see project-server-health: no `.*?</script>` patterns)."""
    low = html.lower()
    pos = 0
    while (start := low.find("<script", pos)) >= 0:
        end = low.find(">", start)
        if end < 0:
            return
        close = low.find("</script", end)
        if close < 0:
            return
        if "ld+json" in low[start:end]:
            try:
                yield json.loads(html[end + 1:close])
            except ValueError:
                pass
        pos = close + 8


def _types(node: dict) -> set:
    t = node.get("@type")
    return {str(x).rsplit("/", 1)[-1] for x in (t if isinstance(t, list) else [t])}


def ld_products(html: str) -> list[dict]:
    """The page's schema.org Product / ProductGroup nodes (a variant inside a group isn't counted twice)."""
    out, stack = [], list(_ld_blocks(html))
    while stack:
        x = stack.pop(0)
        if isinstance(x, list):
            stack += x
        elif isinstance(x, dict):
            if _types(x) & {"Product", "ProductGroup"}:
                out.append(x)
                continue
            stack += [v for k, v in x.items() if k in ("@graph", "mainEntity", "itemListElement", "item")]
    return out


def _text(v) -> str:
    if isinstance(v, dict):
        v = v.get("name") or v.get("url") or v.get("@id") or ""
    if isinstance(v, list):
        v = v[0] if v else ""
        return _text(v)
    return " ".join(str(v or "").split())


def _offers(node: dict) -> list[dict]:
    o = node.get("offers")
    o = o if isinstance(o, list) else [o]
    out = []
    for x in o:
        if isinstance(x, dict) and "AggregateOffer" in _types(x) and isinstance(x.get("offers"), list):
            out += [y for y in x["offers"] if isinstance(y, dict)]
        elif isinstance(x, dict):
            out.append(x)
    return out


def _offer_price(o: dict) -> float | None:
    p = o.get("price") if o.get("price") not in (None, "") else o.get("lowPrice")
    if p in (None, "") and isinstance(o.get("priceSpecification"), dict):
        p = o["priceSpecification"].get("price")
    return _price(p)


def _offer_old(o: dict) -> float | None:
    specs = o.get("priceSpecification")
    for s in specs if isinstance(specs, list) else [specs]:
        if isinstance(s, dict) and re.search(r"Strikethrough|ListPrice|MSRP", str(s.get("priceType") or ""), re.I):
            return _price(s.get("price"))
    return None


def _variant_size(v: dict, kids: bool) -> str:
    """A variant's size: its own `size` field, else the size word its name ends with (e.g. "Tee – Navy – M")."""
    s = size_name(_text(v.get("size")), kids)
    if s:
        return s
    parts = [p for p in _VARIANT_PART.split(_text(v.get("name"))) if p]
    return size_name(parts[-1], kids) if len(parts) > 1 else ""


def ld_row(node: dict, url: str, domain: str, now: float) -> dict | None:
    """One product from its page's schema.org data, or None when the data doesn't say a price in EGP that's for sale
    (or the product is another shop's: some sites list other brands' products). Raises NotABrand on another
    currency."""
    title = _text(node.get("name"))[:200]
    if not title:
        return None
    variants = [v for v in node.get("hasVariant") or [] if isinstance(v, dict)]
    about = " ".join([title, _text(node.get("category")), _text((node.get("audience") or {}).get("suggestedGender")
                      if isinstance(node.get("audience"), dict) else "")])
    kids = bool(KIDS.search(about))
    sellers = [(o, v) for v in variants for o in _offers(v)] if variants else [(o, None) for o in _offers(node)]
    for o, _ in sellers:
        cur = str(o.get("priceCurrency") or "").upper()
        if cur and cur != "EGP":
            raise NotABrand(f"مش متجر مصري ({cur})")
        host = urlparse(str(o.get("url") or "")).hostname or ""
        if host and host not in ("localhost", domain) and not host.endswith("." + domain) \
                and not domain.endswith("." + host):
            return None  # another shop's product
    sale = [(p, o, v) for o, v in sellers if str(o.get("priceCurrency") or "").upper() == "EGP"
            and _IN_STOCK.search(str(o.get("availability") or "")) and (p := _offer_price(o))]
    if not sale:
        return None
    price, offer, _ = min(sale, key=lambda x: x[0])
    old = _offer_old(offer)
    gender = gender_of(about)
    if not gender:
        g = _text((node.get("audience") or {}).get("suggestedGender")) if isinstance(node.get("audience"), dict) else ""
        gender = {"male": "men", "female": "women"}.get(g.rsplit("/", 1)[-1].lower(), "")
    image = _text(node.get("image")) or next((_text(v.get("image")) for v in variants if v.get("image")), "")
    # a title like "Merlot Blue" doesn't say what it is: then the page's address, then its description's start
    kind = kind_of(title, _text(node.get("category"))) or kind_of(urlparse(url).path.replace("-", " ")) \
        or kind_of(_text(node.get("description"))[:200])
    return {"url": url[:1000], "domain": domain, "title": title, "kind": kind, "_brand": fold(_text(node.get("brand"))).lower(),
            "gender": gender, "season": season_of(f"{about} {_text(node.get('description'))[:300]}", kind),
            "price": price, "old_price": old if old and old > price else None,
            "image": image[:1000] if image.startswith("http") else "",
            "sizes": sizes_text(_variant_size(v, kids) for _, _, v in sale if v),
            "all_sizes": sizes_text(_variant_size(v, kids) for v in variants), "seen_at": now}


def _locs(xml: str) -> list[tuple[str, str]]:
    """(address, lastmod) of each <url>/<sitemap> entry of a sitemap file."""
    out, pos, low = [], 0, xml.lower()
    while (start := low.find("<loc>", pos)) >= 0:
        end = low.find("</loc>", start)
        if end < 0:
            break
        nxt = low.find("<loc>", end)
        block = low[end:nxt if nxt >= 0 else len(low)]
        m = block.find("<lastmod>")
        mod = xml[end + m + 9:end + m + 40].split("<", 1)[0].strip() if m >= 0 else ""
        out.append((xml[start + 5:end].strip().replace("&amp;", "&"), mod))
        pos = end + 6
    return out


async def _page(client: httpx.AsyncClient, url: str) -> str:
    """A page's text, or '' (robots.txt closes it, or it didn't answer)."""
    if not await fetchers.robots_allows(client, url):
        return ""
    try:
        r = await client.get(url, headers=catalog.BOT_HEADERS, follow_redirects=True, timeout=TIMEOUT)
    except httpx.HTTPError as e:
        log.info("brands: %s: %s", url, type(e).__name__)
        return ""
    return r.text[:MAX_HTML] if r.status_code == 200 else ""


async def product_pages(client: httpx.AsyncClient, domain: str) -> list[str]:
    """The shop's product pages from its sitemap(s), newest first, one language of each."""
    base = f"https://{domain}"
    robots = await _page(client, f"{base}/robots.txt")
    todo = [join_url(base + "/", s) for s in re.findall(r"(?im)^\s*sitemap:\s*(\S+)", robots)][:5] \
        or [f"{base}/sitemap.xml"]
    seen_maps, found, named = set(), [], False
    while todo and len(seen_maps) < LD_SITEMAPS:
        sm = todo.pop(0)
        if sm in seen_maps:
            continue
        seen_maps.add(sm)
        xml = await _page(client, sm)
        if "<sitemapindex" in xml[:2000].lower():
            kids = [u for u, _ in _locs(xml)]
            products = [u for u in kids if "product" in u.lower()]
            named = named or bool(products)
            todo = [join_url(sm, u) for u in products + todo + ([] if products else kids)]
        else:
            whole = "product" in sm.lower()
            found += [(u, mod) for u, mod in _locs(xml) if whole or _PRODUCT_PATH.search(urlparse(u).path)]
    keep, seen = [], set()
    for u, mod in sorted(found, key=lambda x: x[1], reverse=True):
        p = urlparse(u)
        if (p.hostname or "").removeprefix("www.") != domain.removeprefix("www."):
            continue
        key = _LANG.sub("", p.path).rstrip("/").rsplit("/", 1)[-1].lower()
        if key and key not in seen:
            seen.add(key)
            keep.append(u)
    return keep


async def read_ld_shop(client: httpx.AsyncClient, domain: str, known: bool = False) -> list[dict]:
    """Every product page of the sitemap (LD_PAGES at most) read for its schema.org data. NotABrand when the first
    LD_PROBE pages carry none (or there's no sitemap); for a shop we `known`ly read before, that's only [] (it
    didn't answer this time)."""
    urls = (await product_pages(client, domain))[:LD_PAGES]
    if not urls and known:
        return []
    if not urls:
        raise NotABrand("مش Shopify ولا WooCommerce ومفيش sitemap فيه صفحات منتجات")
    now, rows, state = time.time(), [], {"read": 0, "data": 0}
    sem = asyncio.Semaphore(LD_AT_ONCE)

    async def one(u: str):
        async with sem:
            if state["read"] >= LD_PROBE and not state["data"]:
                return
            html = await _page(client, u)
            await asyncio.sleep(LD_PAUSE)
        state["read"] += 1
        nodes = await asyncio.to_thread(ld_products, html) if html else []
        if nodes:
            state["data"] += 1
            row = ld_row(nodes[0], u, domain, now)
            if row:
                rows.append(row)

    await asyncio.gather(*(one(u) for u in urls))
    if not state["data"] and known:
        return []
    if not state["data"]:
        raise NotABrand("صفحات منتجاته مفيهاش بيانات منتج (schema.org) نقرا منها السعر")
    makers = [r.pop("_brand") for r in rows]
    named = [m for m in makers if m]
    if len(set(named)) >= MARKET_BRANDS and max(named.count(m) for m in set(named)) < len(named) / 2:
        raise NotABrand("بيبيع براندات كتير (متجر أو منصة، مش براند)")
    return rows


def _clothes(rows: list[dict]) -> list[dict]:
    if rows and sum(1 for r in rows if r["kind"]) / len(rows) < CLOTHES_SHARE:
        raise NotABrand("أغلب منتجاته مش لبس")
    return rows


async def run(domains: list[str] | None = None, client: httpx.AsyncClient | None = None) -> dict:
    """Reads every brand (new ones checked first) or these, three shops at a time. Returns what happened per shop."""
    rows = await asyncio.to_thread(db.brand_list, ("new", "active", "rejected"))
    # a shop turned down only for its platform, before we could read other platforms, gets one more look
    rows = [b for b in rows if b["status"] != "rejected" or (b["note"] or "").startswith(OLD_PLATFORM_NOTE)]
    if domains:
        rows = [b for b in rows if b["domain"] in domains]
    report: dict[str, str] = {}
    own = client is None
    client = client or netguard.guarded_client()
    sem = asyncio.Semaphore(3)

    async def one(b: dict):
        d, started = b["domain"], time.time()
        async with sem:
            try:
                got = await read_shop(client, d, b["platform"] if b["status"] == "active" else "")
            except NotABrand as e:
                await asyncio.to_thread(db.brand_set, d, status="rejected", note=str(e)[:200],
                                        checked_at=time.time(), products=0)
                await asyncio.to_thread(db.brand_delete_products, d)
                report[d] = f"rejected: {e}"
                return
            except Exception as e:  # one shop's surprise mustn't stop the others
                report[d] = f"error: {type(e).__name__}: {e}"[:200]
                await asyncio.to_thread(db.brand_set, d, note=report[d], checked_at=time.time())
                return
        if not got["rows"]:  # didn't answer this time: its products stay until they're SHOW_HOURS old
            report[d] = "no answer"
            await asyncio.to_thread(db.brand_set, d, note="الموقع مردّش المرة دي", checked_at=time.time())
            return
        fill_gender(got["rows"])
        await asyncio.to_thread(db.brand_products_save, d, got["rows"], started)
        # every price goes to the price history too (a changed price, or once a day): the page can then say a drop
        # is real, measured by us, not the brand's crossed-out number (competitor Looks has a "sale check")
        await asyncio.to_thread(db.record_prices, [{**r, "store": d, "in_stock": True} for r in got["rows"]],
                                market.current().code)
        fields = {"status": "active", "platform": got["platform"], "products": len(got["rows"]), "note": "",
                  "checked_at": time.time()}
        fields["name"] = clean_name(got["name"] if b["name"] in ("", d) and got["name"] else b["name"], d)
        await asyncio.to_thread(lambda: db.brand_set(d, **fields))
        report[d] = f"{len(got['rows'])} products"

    try:
        await asyncio.gather(*(one(b) for b in sorted(rows, key=lambda b: b["status"] != "new")))
    finally:
        if own:
            await client.aclose()
    return report


# ---- look-alike fingerprints (app/lookalike.py), made here on GitHub's machines after the brands are read ----

LOOKS_BATCH = 32
LOOKS_MINUTES = 35  # a run stops after this long (the first runs have ~37k pictures to do; the next ones finish them)


def _small_picture(url: str) -> str:
    """The shop's picture at ~320 px (Shopify's CDN makes any size): a tenth of the download."""
    if "cdn.shopify.com" in url or "/cdn/shop/" in url:
        return url + ("&" if "?" in url else "?") + "width=320"
    return url


async def make_looks(limit: int = 60_000, minutes: float = LOOKS_MINUTES, client: httpx.AsyncClient | None = None) -> dict:
    """A fingerprint for every product picture on the page that has none (or a new picture). Returns counts."""
    from . import lookalike
    since, stop = shown_since(), time.time() + minutes * 60
    todo = await asyncio.to_thread(db.brand_looks_missing, since, limit)
    own = client is None
    client = client or netguard.guarded_client(timeout=20, follow_redirects=True, headers=catalog.BOT_HEADERS)
    sem = asyncio.Semaphore(12)
    done = failed = 0

    async def picture(url: str) -> bytes:
        async with sem:
            try:
                r = await client.get(_small_picture(url))
                return r.content if r.status_code == 200 and len(r.content) < 8_000_000 else b""
            except httpx.HTTPError:
                return b""
    try:
        for a in range(0, len(todo), LOOKS_BATCH):
            if time.time() > stop:
                break
            batch = todo[a:a + LOOKS_BATCH]
            pics = await asyncio.gather(*(picture(img) for _, img in batch))
            vecs = await asyncio.to_thread(lookalike.fingerprints, list(pics))
            now = time.time()
            # a picture that couldn't be read is saved as '' (not tried again until the shop changes its picture)
            rows = [(u, img, lookalike.pack(v) if v is not None else "", now) for (u, img), v in zip(batch, vecs)]
            await asyncio.to_thread(db.brand_looks_save, rows)
            done += sum(1 for v in vecs if v is not None)
            failed += sum(1 for v in vecs if v is None)
        try:
            cleaned = await asyncio.to_thread(db.brand_looks_clean)
        except Exception as e:  # the fingerprints are saved already; stale ones are only skipped (joined on products)
            log.warning("brand looks clean failed: %s", e)
            cleaned = -1
    finally:
        if own:
            await client.aclose()
    return {"todo": len(todo), "made": done, "unreadable": failed, "removed": cleaned}


# ---- hearing of new brands ----

# the weekly web search for brand shops: what a shopper or a blog writes about Egyptian local brands
DISCOVER_QUERIES = [
    "Egyptian local brand clothing online store", "local brand Egypt streetwear shop", "local brand Egypt hoodies",
    "Egyptian local brand women dresses shop online", "Egyptian modest wear local brand", "local brand Egypt t-shirts",
    "Egyptian local brand men's clothing", "local brand Egypt sneakers shoes", "Egyptian local brand bags",
    "Egyptian local brand kids clothing", "Egyptian local brand activewear", "Egyptian local brand abaya",
    "Egyptian local brand pajamas loungewear", "Egyptian local brand denim jeans", "Egyptian local brand swimwear",
    "براند مصري ملابس اونلاين", "لوكال براند مصري هوديز", "لوكال براند مصري فساتين", "براند مصري ملابس رجالي",
    "لوكال براند مصري ملابس محجبات", "براند مصري ملابس اطفال", "براند مصري احذية", "لوكال براند مصري شنط",
    "Egyptian local brand linen", "Egyptian local brand oversized", "Egyptian local brand graphic tees",
    "Egyptian local brand knitwear", "Egyptian local brand co-ord sets", "Egyptian local brand evening dresses",
    "Egyptian local brand men's shirts", "Egyptian local brand leather jackets", "Egyptian local brand kaftan",
    "local brand masr hoodies", "براند مصري بيجامات", "لوكال براند مصري جواكت", "لوكال براند مصري ستريت وير",
    "براند مصري ملابس رياضية", "براند مصري فساتين سواريه", "براند مصري قمصان رجالي",
]
# sites that are never one brand's own shop
NOT_SHOPS = ("instagram.com", "facebook.com", "tiktok.com", "youtube.com", "twitter.com", "x.com", "pinterest.com",
             "linkedin.com", "wikipedia.org", "amazon.eg", "amazon.com", "noon.com", "jumia.com.eg", "reddit.com",
             "google.com", "medium.com", "blogspot.com", "wordpress.com", "cairo360.com", "egyptianstreets.com",
             "scoopempire.com", "storecensus.com", "shopify.com", "myshopify.com", "dnb.com", "linktr.ee",
             "namshi.com", "shein.com", "trendyol.com", "6thstreet.com", "ounass.com", "zara.com", "hm.com",
             "defacto.com", "lcwaikiki.com", "max-fashion.com", "centrepointstores.com", "aliexpress.com")


def _not_shop(d: str) -> bool:
    return any(d == x or d.endswith("." + x) for x in NOT_SHOPS) or d.endswith((".gov.eg", ".edu.eg", ".gov", ".edu"))


async def discover(client: httpx.AsyncClient | None = None, queries: list[str] | None = None) -> list[str]:
    """Shops the web search names for local brand queries, added as new (the next read checks each one: Egyptian,
    clothes, readable). Returns the new ones."""
    from . import websearch  # (not needed by the reading)
    own = client is None
    client = client or netguard.guarded_client()
    known = {b["domain"] for b in await asyncio.to_thread(db.brand_list)}
    new: list[str] = []
    try:
        for q in queries or DISCOVER_QUERIES:
            try:
                hits = await websearch.search(client, q, max_results=30)
            except Exception as e:
                log.info("brands: search %r: %s", q, e)
                continue
            for h in hits:
                d = domain_of(h.get("url") or "")
                if d and d not in known and not _not_shop(d):
                    known.add(d)
                    if await asyncio.to_thread(db.brand_add, d, d, "new", "search"):
                        new.append(d)
            await asyncio.sleep(1)
    finally:
        if own:
            await client.aclose()
    return new


def submit(link: str, name: str = "", source: str = "submit") -> dict:
    """A brand someone sent us: its shop's link (read and checked by the next run) or its Instagram (on the page
    once the owner okays it in /admin). {"ok", "kind": "shop" / "instagram", "new"} or {"ok": False, "why"}."""
    name = " ".join((name or "").split())[:80]
    ig = instagram_of(link)
    if ig:
        status = "active" if source == "owner" else "ig_new"
        new = db.brand_add(f"ig:{ig}", name or ig, status, source, "instagram", ig)
        if not new and source == "owner":
            db.brand_set(f"ig:{ig}", status="active")
        return {"ok": True, "kind": "instagram", "new": new}
    d = domain_of(link)
    if not d:
        return {"ok": False, "why": "اكتب لينك موقع البراند أو أكونت الانستجرام"}
    if _not_shop(d):
        return {"ok": False, "why": "ده مش موقع البراند نفسه: ابعت لينك موقعه أو أكونت الانستجرام"}
    new = db.brand_add(d, name or d, "new", source)
    if not new and source == "owner":  # the owner adds again a shop turned down earlier: read it again
        db.brand_set(d, status="new", note="")
    return {"ok": True, "kind": "shop", "new": new}


# ---- on the server: the page and the searches (database reads only) ----

# brands we give a little more room (mahdy 2026-12-27: every brand equal until deals with brands are agreed; Stem &
# Stitch a bit more): two turns per round on /brands and a place among the first round avatars. Comma-separated domains
FEATURED = tuple(d.strip().lower() for d in os.environ.get("FEATURED_BRANDS", "stemandstitchh.com").split(",") if d.strip())


def shown_since() -> float:
    return time.time() - SHOW_HOURS * 3600


DROP_DAYS = 30
DROP_MIN = 0.03      # under the lowest price we saw by at least this much
DROP_HISTORY_DAYS = 3  # and we saw it for at least this long


def real_drop(price: float, points: list[dict], now: float | None = None) -> dict | None:
    """{"was", "pct"} when today's price is under the lowest price WE saw in the 30 days before today (the shop's own
    crossed-out price doesn't count), with at least DROP_HISTORY_DAYS of our own readings; else None."""
    now = now or time.time()
    before = [p for p in points if p.get("price") and now - DROP_DAYS * 86400 <= p["seen_at"] < now - 86400]
    if not before or now - min(p["seen_at"] for p in before) < DROP_HISTORY_DAYS * 86400:
        return None
    low = min(p["price"] for p in before)
    if price < low * (1 - DROP_MIN):
        return {"was": low, "pct": round((low - price) / low * 100)}
    return None


def search_offers(texts: list[str], request: str, max_price: float | None = None) -> list:
    """Brand products for a clothes search: titles with the request's English words, of the kind it asks for,
    PER_BRAND each so many brands show. Each is still checked on its own shop before it's shown."""
    from .models import Product
    from .stores import shopify
    kind = asked_kind(" ".join(texts + [request]))
    if not query.kinds_in(" ".join(texts + [request])) & query.WEAR_KINDS and not kind:
        return []
    gender = ""
    for g in ("women", "men"):
        if re.search(query.GENDERS[g], query._folded(request + " " + " ".join(texts))):
            gender = gender or g
    size = next((size_name(m) for m in re.findall(r"\b(XXX?L|XX?S|XL|[SML]|[2-5]XL)\b", request + " " + " ".join(texts))), "")
    rows = db.brand_products_find(shown_since(), (), kind, gender, "", max_price, "", 400, "new", unisex=True) if kind else []
    words = [w for w in re.findall(r"[a-z0-9]{3,}", " ".join(texts).lower())
             if w not in {"egypt", "price", "for", "with", "and", "the", "local", "brand", "men", "women", "size"}]
    def fit(r):  # the request's other words in the title, and the size for sale, first
        t = r["title"].lower()
        return (-(bool(size) and f"|{size}|" in r["sizes"]), -sum(w in t for w in words))
    rows.sort(key=fit)
    names = {b["domain"]: clean_name(b["name"], b["domain"]) for b in db.brand_list(("active",))} if rows else {}
    out, per = [], {}
    for r in rows:
        if per.get(r["domain"], 0) >= PER_BRAND:
            continue
        per[r["domain"]] = per.get(r["domain"], 0) + 1
        p = Product(store=names.get(r["domain"]) or r["domain"], title=r["title"], price=r["price"], url=r["url"], image=small_image(r["image"]) or None,
                    old_price=r["old_price"], in_stock=True)
        p.trusted, p.trust_score, p.trust_signals = False, 60, ["براند مصري"]
        if r["url"].split("/products/")[0].count("/") == 2 and "/products/" in r["url"]:
            shopify.remember(r["url"])  # its stock and size are checked on its small live data, not its page
        out.append(p)
        if len(out) >= SEARCH_MAX:
            break
    return out
