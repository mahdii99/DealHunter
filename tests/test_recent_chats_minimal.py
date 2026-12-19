"""The owner's chat export carries only what a review needs (outside review 2026-12-19)."""
from scripts import recent_chats


def test_emails_and_phones_blanked_links_kept():
    out = recent_chats._scrub({"said": "كلمني على 01012345678 او a.b@gmail.com",
                               "data": [{"m": "+20 100 123 4567"}],
                               "url": "https://www.jumia.com.eg/x-12345678901234.html", "price": 25999})
    assert "01012345678" not in out["said"] and "gmail" not in out["said"]
    assert "4567" not in out["data"][0]["m"]
    assert out["url"] == "https://www.jumia.com.eg/x-12345678901234.html" and out["price"] == 25999
    assert recent_chats._scrub("سعره 25,999 جنيه") == "سعره 25,999 جنيه"


def test_ids_are_per_file_numbers():
    a = recent_chats._Alias("v")
    assert a("dh_v_abcdef") == "v1" and a("other") == "v2" and a("dh_v_abcdef") == "v1" and a(None) is None
