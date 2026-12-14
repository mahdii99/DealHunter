"""Result checks that need no LLM read (2026-12-14, mahdy: the AI was used for things that should run without it)."""
from app import agent


def _page(heading: str, around: str) -> str:
    menu = "".join(f"<li><a href='/c{i}'>Category {i}</a></li>" for i in range(60))
    return (f"<html><body><ul>{menu}</ul><nav>Home &gt; {heading}</nav>{around}<h1>{heading}</h1>"
            f"<p>Brand: Soundcore</p><button>Add to cart</button>"
            + "<p>related</p>" * 300 + "<div>Other earbuds EGP 1,200</div></body></html>")


def test_a_page_in_another_language_is_checked_by_its_own_heading(monkeypatch):
    # an Amazon page in Arabic for an English listing title: its price sits by its own heading ("new from 825")
    monkeypatch.setattr(agent.recipes, "read", lambda url, html: None)
    page = _page("سماعة لاسلكية ساوند كور R50i بتقنية ترو وايرليس", "<div>بائعون آخرون (4) جديد من جنيه 825.00</div>")
    p = agent.Product(store="Amazon.eg", title="Anker Soundcore VI R50i True Wireless Earbuds", price=825,
                      url="https://www.amazon.eg/dp/B0C7CQT9ZS")
    sold: set[int] = set()
    assert agent._settled_without_llm(p, page, sold, "") and p.verified and not sold


def test_a_price_far_from_the_heading_still_goes_to_the_llm(monkeypatch):
    monkeypatch.setattr(agent.recipes, "read", lambda url, html: None)
    page = _page("سماعة لاسلكية ساوند كور R50i بتقنية ترو وايرليس", "")
    p = agent.Product(store="Amazon.eg", title="Anker Soundcore VI R50i True Wireless Earbuds", price=1200,
                      url="https://www.amazon.eg/dp/B0C7CQT9ZS")
    assert not agent._settled_without_llm(p, page, set(), "") and not p.verified


def test_the_heading_is_found_below_breadcrumbs_naming_the_same_product():
    page = _page("Ariston Oven 90 cm Black", "")
    near = agent._near_heading(page, "https://s.eg/p/1")
    assert near.index("Ariston Oven") > near.index("Home")  # the window is around the heading, not the breadcrumb


def test_spec_options_named_by_the_page_need_no_llm():
    # "بارد ساخن، 1.5 حصان": the page's own name says both (other words: "horsepower", "Cooling and Heating")
    page = "<html><h1>Carrier X Cool Split Air Conditioner ,1.5 horsepower Cooling and Heating ,White</h1></html>"
    title = "تكييف سبليت كاريير اكس كول ، قدرة 1.5 حصان ،بارد وسخن ،ابيض"
    assert agent._size_option_shown("بارد ساخن، 1.5 حصان", title, page)
    assert not agent._size_option_shown("بارد ساخن، 2.25 حصان", title, page)
    # the listing's title was cut short: the page's own name settles a feature
    cut = "<html><h1>تكييف كاريير اوبتي ماكس، 1.5 حصان، بارد وساخن، أبيض</h1></html>"
    assert agent._size_option_shown("بارد ساخن، 1.5 حصان", "تكييف كاريير اوبتي ماكس، 1.5 حصان، ب", cut)


def test_a_nameless_option_is_not_a_choice_and_a_link_is_not_a_size_button():
    page = ('<html><h1>Carrier 1.5 HP Cool &amp; Heat Air Conditioner</h1>'
            '<a href="/carrier-1-5-hp-cool-heat">Carrier 1.5 HP</a>'
            '<select name="size"><option value="x">…</option></select></html>')
    assert agent._size_option_shown("بارد ساخن، 1.5 حصان", "Carrier 1.5 HP Cool & Heat Air Conditioner", page)
    two = page.replace("</h1>", "</h1><button>2.25 HP</button>")
    assert not agent._size_option_shown("بارد ساخن، 1.5 حصان", "Carrier 1.5 HP Cool & Heat Air Conditioner", two)
