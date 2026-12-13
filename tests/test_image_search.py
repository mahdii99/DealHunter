"""Search with a photo: the page sends a small picture, a model that sees pictures says what product it is, and the
normal search runs on those words. Only picture models are asked, the photo goes with the prompt, nothing is saved."""
import asyncio
import base64

import httpx
import pytest
from fastapi.testclient import TestClient

from app import imagesearch, llm, main

JPEG = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8\xff\xe0" + b"\0" * 200).decode()


@pytest.fixture(autouse=True)
def _clean(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(llm, "PERSIST", False)
    monkeypatch.setenv("GROQ_API_KEY", "k")
    for book in (llm._MODEL_CACHE, llm._COOLDOWN, llm._SLOW_COUNT, llm._SLOW_AT, llm._SOFT):
        book.clear()
    llm._LAST_GOOD.clear()
    main._sent.clear()

    async def fake_list(client, provider):
        return {"groq": ["openai/gpt-oss-120b", "llama-3.3-70b-versatile", "qwen/qwen3.8-27b",
                         "meta-llama/llama-prompt-guard-2-86m"]}.get(provider, [])
    monkeypatch.setattr(llm, "_list_models", fake_list)
    yield
    for book in (llm._COOLDOWN, llm._SLOW_COUNT, llm._SLOW_AT, llm._SOFT):
        book.clear()
    llm._LAST_GOOD.clear()


def test_upload_must_be_a_small_real_picture():
    assert imagesearch.read_upload(JPEG)[0] == "image/jpeg"
    for bad in ("", "hello", "data:image/png;base64," + base64.b64encode(b"\xff\xd8\xff" + b"\0" * 50).decode(),
                "data:image/gif;base64,R0lGODlh", "data:image/jpeg;base64," + "A" * (imagesearch.MAX_BYTES * 2)):
        with pytest.raises(imagesearch.BadImage):
            imagesearch.read_upload(bad)


def test_only_picture_models_are_asked_and_get_the_photo(monkeypatch):
    sent = []

    async def post(self, url, headers=None, json=None, **kw):
        sent.append(json)
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"product": true, "query": "جاكيت جلد اسود رجالي"}'}}]},
                              request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    got = asyncio.run(llm.ask_image_json("what is it", "QUJD"))
    assert got["query"] == "جاكيت جلد اسود رجالي"
    assert [b["model"] for b in sent] == ["qwen/qwen3.8-27b"]  # not the text models, not the guard model
    content = sent[0]["messages"][0]["content"]
    assert content[1]["image_url"]["url"] == "data:image/jpeg;base64,QUJD"
    # a normal (text) call right after carries no picture
    sent.clear()
    asyncio.run(llm.ask_json("plan", prefer="strong"))
    assert isinstance(sent[0]["messages"][0]["content"], str)


def test_gemini_gets_the_photo_as_inline_data(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    sent = []

    class Client:
        async def post(self, url, headers=None, json=None):
            sent.append(json)
            return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "{}"}]}}]})
    token = llm._IMAGE.set(("image/png", "QUJD"))
    try:
        asyncio.run(llm._gemini(Client(), "gemini-flash-lite-latest", "x"))
    finally:
        llm._IMAGE.reset(token)
    assert sent[0]["contents"][0]["parts"][1] == {"inline_data": {"mime_type": "image/png", "data": "QUJD"}}


def test_sees_images():
    assert llm.sees_images("gemini", "gemini-flash-lite-latest") and llm.sees_images("gemini", "gemma-3-27b-it")
    assert llm.sees_images("groq", "meta-llama/llama-4-scout-17b-16e-instruct")
    assert not llm.sees_images("groq", "openai/gpt-oss-120b")
    assert not llm.sees_images("groq", "meta-llama/llama-guard-4-12b")


def test_shopper_words_reach_the_search(monkeypatch):
    prompts = []

    async def fake(prompt, b64, mime="image/jpeg", **kw):
        prompts.append(prompt)
        return {"product": True, "query": "كوتشي نايك اير فورس ابيض", "query_en": "Nike Air Force 1 white sneakers",
                "brand": "Nike"}
    monkeypatch.setattr(llm, "ask_image_json", fake)
    got = asyncio.run(imagesearch.understand("image/jpeg", "QUJD", "مقاس 42"))
    assert "مقاس 42" in prompts[0]
    assert got["query"] == "كوتشي نايك اير فورس ابيض، مقاس 42" and got["label"] == "كوتشي نايك اير فورس ابيض"
    assert asyncio.run(imagesearch.understand("image/jpeg", "QUJD", "", "en"))["query"] == "Nike Air Force 1 white sneakers"


def test_api_image(monkeypatch):
    async def fake(prompt, b64, mime="image/jpeg", **kw):
        return {"product": False}
    monkeypatch.setattr(llm, "ask_image_json", fake)
    c = TestClient(main.app)
    assert c.post("/api/image", json={"image": JPEG}).json()["product"] is False
    assert c.post("/api/image", json={"image": "data:text/html;base64,PGgxPg=="}).status_code == 400

    async def busy(*a, **kw):
        raise llm.LLMError(details="every model is resting")
    monkeypatch.setattr(llm, "ask_image_json", busy)
    r = c.post("/api/image", json={"image": JPEG})
    assert r.status_code == 503 and "اكتب اسم المنتج" in r.json()["detail"]
    for _ in range(main.SPAM_LIMITS["image"]):
        c.post("/api/image", json={"image": JPEG})
    assert c.post("/api/image", json={"image": JPEG}).status_code == 429


def test_pages_have_the_photo_button():
    page = TestClient(main.app).get("/").text
    assert 'id="cam"' in page and 'id="photo"' in page and "/api/image" in page
