from app import catalog


def _card(slug, name, price, old, saved, monthly):
    return (f'<article class="ProductCardPlpGrid"><a href="/en/{slug}"><img src="https://x.com/{slug}.jpg" alt="{name}"></a>'
            f'<a href="/en/{slug}"><p class="ProductCardPlpGrid__Name">{name}</p></a>'
            f'<div class="ProductCardPlpGrid__Price"><span class="currency">{price} <span>EGP</span></span>'
            f'<span class="currency line-through">{old} <span>EGP</span></span>'
            f'<span> -<span class="currency">{saved} <span>EGP</span></span></span></div>'
            f'<span class="ProductCardCustomLabels__text">Takseety {monthly} EGP/ 36 mo</span>'
            f'<button>Add To Cart</button></article>')


def test_cards_with_a_saving_and_an_installment_read_their_price():
    # live 2026-12-23: Raya Shop's new cards show price, "- 4,975 EGP" saved and "Takseety 1338 EGP/ 36 mo": no card
    # had one price, so every Raya category read 0 products
    cards = [_card(f"fridge-{i}", f"TOSHIBA No Frost Refrigerator {300 + i} Liter", f"{19 + i},899", f"{24 + i},874",
                   "4,975", 1338 + i) for i in range(6)]
    slider = ('<div><h3>Top Picks For You</h3><div class="Slider"><a href="/en/galaxy-a18" class="HorizontalProductCard">'
              '<p class="HorizontalProductCard__Title">SAMSUNG Galaxy A18 128GB</p><span class="currency">15,999 '
              '<span>EGP</span></span><span class="currency line-through">19,999 <span>EGP</span></span></a></div></div>')
    html = f"<html><body>{slider}<main>{''.join(cards)}</main></body></html>"
    got = {p.title: p for p in catalog.read_listing(html, "https://www.rayashop.com/en/refrigerators")}
    assert got["TOSHIBA No Frost Refrigerator 300 Liter"].price == 19899
    assert got["TOSHIBA No Frost Refrigerator 300 Liter"].old_price == 24874
    assert len([t for t in got if t.startswith("TOSHIBA")]) == 6
    assert got["SAMSUNG Galaxy A18 128GB"].price == 15999 and "Top Picks For You" not in got
