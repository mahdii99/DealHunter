"""Every Arabic page tells Chrome not to offer "Translate this page" (shoppers kept seeing it on mobile)."""
from pathlib import Path

from app import main

STATIC = Path(__file__).resolve().parent.parent / "static"


def _no_translate(html: str) -> bool:
    return 'translate="no"' in html and '<meta name="google" content="notranslate">' in html


def test_static_pages_block_translate_prompt():
    for f in STATIC.glob("*.html"):
        assert _no_translate(f.read_text(encoding="utf-8")), f.name


def test_server_pages_block_translate_prompt():
    for page in (main.DEALS_PAGE, main.GO_PAGE):
        assert _no_translate(page)
