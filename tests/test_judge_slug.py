from app import agent
from app.models import Product


def _p(title, url):
    return Product(store="x", title=title, price=1, url=url)


def test_judge_reads_a_link_only_when_it_adds_to_the_title():
    # the link only repeats the title's words: left out of the judge's list
    assert not agent._slug_adds(_p("Toshiba Washing Machine 8 KG Silver",
                                   "https://shop.example/en/toshiba-washing-machine-8kg-silver.html"))
    # a model code the title doesn't say: kept
    assert agent._slug_adds(_p("Samsung 55 inch Smart TV", "https://shop.example/samsung-55-inch-smart-tv-ua55du7000.html"))
    # Arabic title, English link: kept
    assert agent._slug_adds(_p("غسالة توشيبا 8 كيلو", "https://shop.example/toshiba-washer-8kg"))
    assert not agent._slug_adds(_p("Any thing", "https://shop.example/"))
