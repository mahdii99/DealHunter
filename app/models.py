from dataclasses import dataclass, asdict, field
from typing import Optional


@dataclass
class Product:
    store: str
    title: str
    price: float  # EGP
    url: str
    image: Optional[str] = None
    old_price: Optional[float] = None
    rating: Optional[float] = None
    score: float = 0.0  # relevance score, filled by ranking
    note: Optional[str] = None  # LLM's short Arabic comment
    trusted: Optional[bool] = None  # well-known store?
    trust_score: Optional[int] = None  # 0-100 from signals on the store's own page (app.trust.page_signals)
    trust_signals: list = field(default_factory=list)  # Arabic labels of what was found, e.g. "رقم تليفون مصري"
    discount_pct: Optional[int] = None  # real discount vs. the store's old price / coupon
    best_deal: bool = False
    unconfirmed: bool = False  # the judge couldn't confirm the exact variant/model from the listing
    in_stock: Optional[bool] = None  # False = the store says sold out; None = couldn't tell
    verified: Optional[bool] = None  # True = its own page, opened just before showing it, says in stock at this
    # price; False = that check couldn't confirm it; None = not checked
    condition: Optional[str] = None  # 'used' / 'refurbished' / 'open box' when the store data says so
    alternative: bool = False  # not an exact match: offered because nothing exact was found, or another model
    # than the one the shopper named (shown after the exact ones, marked as an alternative)
    other_model: bool = False  # the shopper named a model ("Galaxy A15") and this is another one ("A16")
    other_size: bool = False  # the model the shopper named, in another storage than the one they asked for
    # ("A15 64GB" when the 128GB is sold out everywhere): an alternative, its storage in `variant`
    other_version: bool = False  # the same product in another version than the one shown first (a perfume's EDP
    # below its EDT when the shopper named none), shown after the exact ones like an alternative
    coupon_price: Optional[float] = None  # lower price after a store coupon applied at checkout
    option: Optional[str] = None  # the option the shopper asked for and the price is for, e.g. "مقاس 46"
    option_ok: Optional[bool] = None  # True = its page says that option is in stock; None = the page doesn't say
    checked_at: Optional[float] = None  # when its own page last showed this price (unix time), shown as "checked X ago"
    above_budget: Optional[float] = None  # "في حدود X" and this costs a bit more than X: X, shown as "a bit over your
    # budget" (never for "تحت X": nothing over X is shown then)
    fit_rank: Optional[int] = None  # for a need, a gift or a set: the judge's place for it, best fit for this shopper
    # first (the list then shows best fit first, with a "cheapest" sort on the page), else None (cheapest first)
    kind: Optional[str] = None  # the kind of product the judge says it is ("necktie"): a set's kinds take turns
    other_sellers_from: Optional[float] = None  # the page itself shows other sellers of this product from this lower
    # price ("Prices from other sellers From 8,600 LE"): named on the card, never shown as this offer's price
    suspect: bool = False  # may not be genuine (a copy, or a price far under what the same item costs): shown after
    # the offers that aren't, whatever its price, never as the best deal
    variant: Optional[str] = None  # what makes this offer differ from others of the same name, shown on its card,
    # e.g. a perfume's concentration "EDT" / "EDP" when the results mix them

    branch: Optional[str] = None  # the shopper wants a store in a place and this store has a branch there:
    # "فرع في دمياط" (app/places.py)

    seller_ad: bool = False  # one seller's ad on a buy-and-sell site, not a shop (app/ads.py): its card says so, and
    # never "in stock, checked"
    old_ad: bool = False  # such an ad from months ago: not shown

    def to_dict(self):
        return asdict(self)


@dataclass
class ParsedQuery:
    raw: str
    keywords: list[str]               # English search terms sent to the stores
    must_have: list[str] = field(default_factory=list)  # tokens that must appear in title, e.g. "10000mah"
    max_price: Optional[float] = None
    min_price: Optional[float] = None

    @property
    def search_text(self) -> str:
        return " ".join(self.keywords + self.must_have)
