"""The English side of the site's search-engine pages (/en, /en/p, /en/p/<slug>, /en/prices/...): people in Egypt
search "iPhone 16 price in Egypt" as often as "سعر ايفون 16", and Google shows a page in the language of the search.
Same checked prices as the Arabic pages; only the words change. Each page names its Arabic twin (hreflang)."""
from __future__ import annotations

import re

CATEGORY_EN = {
    "phones": "Mobile phones", "tvs": "TVs", "washers": "Washing machines", "fridges": "Refrigerators",
    "acs": "Air conditioners", "laptops": "Laptops", "tablets": "Tablets", "headphones": "Headphones",
    "smartwatches": "Smartwatches", "microwaves": "Microwaves", "heaters": "Water heaters", "cookers": "Cookers",
    "vacuums": "Vacuum cleaners", "airfryers": "Air fryers", "perfumes": "Perfumes", "makeup": "Makeup",
    "skincare": "Skincare", "haircare": "Hair care", "hair_tools": "Hair tools", "shoes": "Shoes & sneakers",
}

# the units priceindex.size_of writes in Arabic ("55 بوصة"), in English
_UNITS = {"بوصة": "-inch", "كيلو": " kg", "حصان": " HP", "قدم": " ft", "لتر": " L", "تيرا": "TB", "جيجا": "GB"}

# the Arabic pages that have an English twin, and the English path for each (hreflang both ways)
_TWINS = re.compile(r"^(deals|brands|p|p/[a-z0-9-]+|prices|prices/[a-z0-9_-]+(?:/[a-z0-9-]+)?|stores(?:/[a-z0-9-]+(?:/[a-z_]+)?)?)$")


STORE_EN = {"amazon.eg": "Amazon", "noon.com": "noon", "jumia.com.eg": "Jumia", "btech.com": "B.TECH", "rayashop.com": "Raya Shop", "2b.com.eg": "2B",
            "shein.com": "SHEIN", "namshi.com": "Namshi", "carrefouregypt.com": "Carrefour", "kimostore.net": "Kimo Store",
            "compumarts.com": "Compumarts", "cairosales.com": "Cairo Sales", "dreamstores-eg.com": "Dream Stores",
            "tradelinestores.com": "Tradeline", "sourcebeauty.com": "Source Beauty", "bloompharmacy.com": "Bloom Pharmacy",
            "drdawoodstore.com": "Dr.Dawood", "eg.feel22.com": "Feel22",
            "dream2000.com": "Dream 2000", "pinkngreens.com": "Pinkngreens", "kaza.com.eg": "KAZA",
            "elghazawy.com": "El Ghazawy", "myxprs.com": "XPRS", "ennap.com": "ENNAP",
            "alfouadpharmacies.com": "AlFouad Pharmacies"}


def store(url: str, fallback: str = "") -> str:
    """A store's name in English: the known ones by their site, else the name the store page gave (if it's in Latin
    letters), else its site."""
    from .coupons import domain_of
    dom = domain_of(url)
    if dom in STORE_EN:
        return STORE_EN[dom]
    return fallback if fallback and not re.search(r"[\u0600-\u06FF]", fallback) else dom


# the local brands page's filters (app/brands.py KIND_NAMES, GENDER_NAMES, SEASON_NAMES) in English
BRAND_KINDS = {"set": "Sets & co-ords", "pajamas": "Pajamas & loungewear", "jumpsuit": "Jumpsuits & rompers",
               "tracksuit": "Tracksuits", "suit": "Suits", "hoodie": "Hoodies & sweatshirts", "jacket": "Jackets & coats",
               "sweater": "Sweaters & knitwear", "dress": "Dresses", "abaya": "Abayas, isdals & scarves", "jeans": "Jeans",
               "shorts": "Shorts", "skirt": "Skirts", "pants": "Pants", "tshirt": "T-shirts & tops", "shirt": "Shirts",
               "underwear": "Underwear", "swim": "Swimwear", "shoes": "Shoes", "bag": "Bags", "accessory": "Accessories"}
GENDERS = {"women": "Women", "men": "Men", "kids": "Kids"}
SEASONS = {"summer": "Summer", "winter": "Winter"}


def size_label(size: str) -> str:
    """brands.size_label in English: "6-7Y" -> "6-7 years", "ONE SIZE" -> "One size"."""
    if m := re.fullmatch(r"([\d-]+)([YM])", size):
        n, unit = m.group(1), ("year" if m.group(2) == "Y" else "month")
        return f"{n} {unit}" + ("" if n == "1" else "s")
    return "One size" if size == "ONE SIZE" else size


def category(key: str) -> str:
    return CATEGORY_EN.get(key) or key.replace("_", " ").capitalize()


def size(value: str) -> str:
    """'55 بوصة' -> '55-inch', '256 جيجا' -> '256GB'."""
    n, _, unit = (value or "").partition(" ")
    return f"{n}{_UNITS[unit]}" if unit in _UNITS else value


def label(g: dict) -> str:
    """A price index page's name in English: 'TVs', 'Samsung mobile phones', '55-inch TVs'."""
    sec = category(g["section"])
    low = sec if sec[1:2].isupper() else sec[0].lower() + sec[1:]  # 'TVs' stays, 'Mobile phones' -> 'mobile phones'
    if g["facet"] == "brand":
        return f"{g['value']} {low}" if g.get("value") else sec
    if g["facet"] == "size":
        return f"{size(g['value'])} {low}"
    return sec


def advice(adv: dict | None) -> str:
    """priceindex.advice's "buy or wait" in English (same numbers)."""
    if not adv:
        return ""
    pct, days = f"{abs(adv['change']) * 100:.0f}%", adv["days"]
    if adv["kind"] == "buy" and adv["change"] > 0:
        return f"Prices are going up: about {pct} higher in the last {days} days. If you need it, buying now beats waiting."
    if adv["kind"] == "wait":
        return (f"Prices are going down: about {pct} lower in the last {days} days. If you're not in a hurry, follow the "
                "price and we'll tell you when it drops further.")
    if adv["kind"] == "buy":
        return (f"Prices are steady, and {round(adv['at_low'] * 100)}% of the products are at their lowest price of the "
                f"last {days} days: a good time to buy.")
    return f"Prices have been about steady for {days} days. Buy when you need it, or follow the price if you want a deal."


def verdict(v: dict | None, money) -> str:
    """pricechart.verdict's label in English."""
    if not v:
        return ""
    days = v.get("days")
    return {"real": f"Real discount: lower than any price we saw in the last {days} days",
            "fake": f"Not a real discount: this is its usual price over the last {days} days",
            "higher": f"It was cheaper: {money(v.get('low') or 0)} in the last {days} days",
            "usual": f"Its usual price over the last {days} days"}.get(v["kind"], "")


def chart(svg: str) -> str:
    """The price chart's few Arabic words (axis, tooltips) in English."""
    return (svg.replace(">النهارده<", ">Today<").replace(" ج.م</title>", " EGP</title>")
            .replace(": من ", ": ").replace(" لـ ", " – "))


def twin(page: str) -> str | None:
    """The English path for an Arabic page path ('p/x' -> 'en/p/x'), or None if it has no English twin."""
    return f"en/{page}" if _TWINS.match(page) else None


def alternates(site: str, ar_path: str, en_path: str) -> str:
    """hreflang links: the Arabic page and its English twin name each other (Arabic is the default)."""
    ar = f"{site}/{ar_path}".rstrip("/") if ar_path else f"{site}/"
    en = f"{site}/{en_path}"
    return (f'<link rel="alternate" hreflang="ar" href="{ar}"><link rel="alternate" hreflang="en" href="{en}">'
            f'<link rel="alternate" hreflang="x-default" href="{ar}">')


# the page frame's JS and footer, Arabic -> English (the frame itself is main.DEALS_PAGE)
FRAME = [
    ('<html lang="ar" dir="rtl"', '<html lang="en" dir="ltr"'),
    ('<meta property="og:locale" content="ar_EG">', '<meta property="og:locale" content="en_US">'),
    ("el.textContent='الساعة '+d.toLocaleTimeString('ar-EG',{hour:'numeric',minute:'2-digit'})+' يوم '+d.toLocaleDateString('ar-EG',{weekday:'long'});",
     "el.textContent=d.toLocaleTimeString('en-GB',{hour:'numeric',minute:'2-digit'})+' on '+d.toLocaleDateString('en-GB',{weekday:'long'});"),
    ("el.textContent='لحد '+d.toLocaleDateString('ar-EG',{day:'numeric',month:'long',timeZone:'Africa/Cairo'});",
     "el.textContent='until '+d.toLocaleDateString('en-GB',{day:'numeric',month:'long',timeZone:'Africa/Cairo'});"),
    ("el.textContent='✓ اتشيّك '+(m<60?(m<2?'من دقيقة':'من '+m+' دقيقة'):h<24?(h<2?'من ساعة':'من '+h+' ساعة'):'من '+Math.round(h/24)+' يوم');",
     "el.textContent='✓ checked '+(m<60?(m<2?'a minute ago':m+' minutes ago'):h<24?(h<2?'an hour ago':h+' hours ago'):Math.round(h/24)+' days ago');"),
    ('<a class="cta" href="/">مش لاقي اللي عايزه؟ دوّر على أرخص سعر لأي حاجة ←</a>',
     '<a class="cta" href="/">Can\'t find it? Search the cheapest price of anything →</a>'),
    ('<a href="/about">عن Catchna</a><a href="/for-stores">عندك متجر؟</a><a href="/contact">تواصل معانا</a><a href="/privacy">الخصوصية</a><a href="/terms">شروط الاستخدام</a>',
     '<a href="/en">About Catchna</a><a href="/for-stores">List your store (Arabic)</a><a href="/contact">Contact us</a><a href="/privacy">Privacy</a><a href="/terms">Terms</a>'),
    ('<header><a href="/">', '<header><a href="/en">'),
    ('aria-label="الوضع الليلي"', 'aria-label="Dark mode"'),
    ('<nav class="tabs" aria-label="أقسام الموقع">', '<nav class="tabs" aria-label="Site sections">'),
]

# the deals page's script (in every page's frame): filters, counts, the price-history sheet
FRAME += [
    ("""pic.insertAdjacentHTML('beforeend','<b class="nw">🆕 جديد</b>');""",
     """pic.insertAdjacentHTML('beforeend','<b class="nw">🆕 New</b>');"""),
    ("textContent='('+fresh.toLocaleString('ar-EG')+')';", "textContent='('+fresh.toLocaleString('en-US')+')';"),
    ("""aria-label="الماركة"><span class="lbl">الماركة:</span>'+b('','الكل')+""",
     """aria-label="Brand"><span class="lbl">Brand:</span>'+b('','All')+"""),
    ("more.textContent='اعرض '+Math.min(PAGE,shown-limit).toLocaleString('ar-EG')+' كمان (باقي '+(shown-limit).toLocaleString('ar-EG')+')';",
     "more.textContent='Show '+Math.min(PAGE,shown-limit).toLocaleString('en-US')+' more ('+(shown-limit).toLocaleString('en-US')+' left)';"),
    ("x.textContent='('+kn[v].toLocaleString('ar-EG')+')';", "x.textContent='('+kn[v].toLocaleString('en-US')+')';"),
    ("countEl.textContent=shown.toLocaleString('ar-EG')+' عرض';",
     "countEl.textContent=shown.toLocaleString('en-US')+(shown===1?' deal':' deals');"),
    ("function money(n){var c=Math.round(Math.abs(n)*100),w=Math.floor(c/100),f=c%100;return w.toLocaleString('en-US')+(f?'<span class=dp>.</span><sup class=fr>'+(f<10?'0':'')+f+'</sup>':'')+' ج.م'};",
     "function money(n){var c=Math.round(Math.abs(n)*100),w=Math.floor(c/100),f=c%100;return 'EGP '+w.toLocaleString('en-US')+(f?'<span class=dp>.</span><sup class=fr>'+(f<10?'0':'')+f+'</sup>':'')};"),
    ("fb.querySelector('span').textContent='نبّهني لما السعر ينزل';",
     "fb.querySelector('span').textContent='Tell me when the price drops';"),
    ("""<p class="hnote">لحظة…</p>""", """<p class="hnote">One moment…</p>"""),
    ("var head={low:['🟢','السعر النهارده منخفض'],mid:['⚪','ده سعره العادي'],high:['🟠','كان أرخص من كده']}[kind];",
     "var head={low:['🟢','Today\\'s price is low'],mid:['⚪','This is its usual price'],high:['🟠','It was cheaper before']}[kind];"),
    ("if(!v.kind)head=['⏳','لسه بنتابع سعره'];", "if(!v.kind)head=['⏳','We\\'re still following its price'];"),
    ("var txt=v.text||((since>=1?'بنسجّل سعره من '+since+' يوم. ':'لسه بادئين نسجّل سعره. ')+'محتاجين أسبوع على الأقل عشان نقولك ده سعر كويس ولا لأ.');",
     "var txt=({real:'Real discount: lower than any price we saw in the last '+v.days+' days',"
     "fake:'Not a real discount: this is its usual price over the last '+v.days+' days',"
     "higher:'It was cheaper: '+money(v.low||0)+' in the last '+v.days+' days',"
     "usual:'Its usual price over the last '+v.days+' days'})[v.kind]||((since>=1?'We\\'ve recorded its price for '+since+' days. ':"
     "'We just started recording its price. ')+'We need at least a week to tell you whether this is a good price.');"),
    ("<small>أرخص سعر</small>", "<small>Lowest</small>"),
    ("<small>النهارده</small>", "<small>Today</small>"),
    ("<small>أغلى سعر</small>", "<small>Highest</small>"),
    ("""'<p class="hnote">الأسعار من صفحة المنتج في المتجر نفسه'+(since>=1?'، آخر '+Math.min(since,90)+' يوم.':'. لسه بادئين نتابعه.')+'</p>';""",
     """'<p class="hnote">Prices from the product page in the store itself'+(since>=1?', last '+Math.min(since,90)+' days.':'. We just started following it.')+'</p>';"""),
    ("textContent='معرفناش نجيب تاريخ السعر دلوقتي، جرّب تاني.';", "textContent='We couldn\\'t load the price history now, try again.';"),
    ("s.textContent='اتنسخ ✓';},function(){s.textContent='انسخه بإيدك';}", "s.textContent='Copied ✓';},function(){s.textContent='Copy it by hand';}"),
]

# the brands page's search-by-photo script
BRANDS_PHOTO = [
    ('say("مقدرتش أفتح الصورة دي. جرّب JPG أو سكرين شوت.")', 'say("Could not open this photo. Try a JPG or a screenshot.")'),
    ('say("بشوف الصورة...")', 'say("Looking at the photo...")'),
    ('lang:"ar",look:true', 'lang:"en",look:true'),
    ('"مش قادر أشوف الصور دلوقتي."', '"Photos can not be checked right now."'),
    ('say("مش لاقي منتج واضح في الصورة. صوّره لوحده وقريب، أو اكتب نوعه.")',
     'say("No clear product in the photo. Take it alone and close, or type what it is.")'),
    ('say("بجيبلك الحاجات اللي شبهها...");location.href="/brands?look="',
     'say("Finding things that look like it...");location.href="/en/brands?look="'),
    ('say("شايف في الصورة: "+d.label);location.href="/brands?q="', 'say("I see: "+d.label);location.href="/en/brands?q="'),
]

AFF_NOTE = ("Some store links carry our affiliate code: if you buy, we may earn a small commission from the store, at no "
            "extra cost to you. Prices and availability are correct when checked (shown next to each price); the store's "
            "price at checkout is the one that applies.")
AMAZON_NOTE = " As an Amazon Associate we earn from qualifying purchases."

# "follow the price" on a product page (main.FOLLOW_JS), Arabic -> English
FOLLOW = [
    ("'بتتابعه ✓'", "'Following ✓'"),
    ("'هنقولك لما سعره ينزل. تقدر تشوف اللي بتتابعه من حسابك في الصفحة الرئيسية.'",
     "'We\\'ll tell you when the price drops. See what you follow from your account on the home page.'"),
    ("'حصلت مشكلة، جرب تاني.'", "'Something went wrong, try again.'"),
    ("'المتابعة محتاجة تسجيل دخول، ومش متاح دلوقتي.'", "'Following needs sign-in, which is not available right now.'"),
    ("'سجّل دخولك بحساب جوجل عشان نقدر نبلغك لما السعر ينزل.'", "'Sign in with Google so we can tell you when the price drops.'"),
    ("'مقدرناش ندخلك، جرب تاني.'", "'We couldn\\'t sign you in, try again.'"),
]


def translate(text: str, pairs: list[tuple[str, str]]) -> str:
    for a, b in pairs:
        if a not in text:  # the Arabic frame changed: the English one must follow (tests catch this)
            raise ValueError(f"English page: text to translate is gone: {a[:60]!r}")
        text = text.replace(a, b)
    return text
