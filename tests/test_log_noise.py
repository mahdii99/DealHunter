"""Problems mahdy found in the Render log (2026-12-27)."""
import asyncio
import gc

import httpx

from app import fetchers, llm


def test_a_task_nobody_waits_for_leaves_no_never_retrieved_error(caplog):
    async def boom():
        raise RuntimeError("Cannot send a request, as the client has been closed.")

    async def run():
        fetchers._owned(asyncio.ensure_future(boom()))
        await asyncio.sleep(0.01)
    asyncio.run(run())
    gc.collect()
    assert "never retrieved" not in caplog.text


def test_cancelled_reader_wait_cancels_its_page_reads(monkeypatch):
    started, cancelled = [], []

    async def slow_jina(client, url):
        started.append(url)
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            cancelled.append(url)
            raise
        return ""

    async def allowed(client, url):
        return True
    monkeypatch.setattr(fetchers, "_jina", slow_jina)
    monkeypatch.setattr(fetchers, "robots_allows", allowed)

    async def run():
        async with httpx.AsyncClient() as c:
            t = asyncio.ensure_future(fetchers.read_pages(c, ["https://a.example/1", "https://b.example/2"], 30))
            await asyncio.sleep(0.05)
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass
            await asyncio.sleep(0.01)
    asyncio.run(run())
    assert len(started) == 2 and sorted(cancelled) == sorted(started)


def test_jina_used_up_is_said_once(monkeypatch, caplog):
    async def answer(client, url):
        return httpx.Response(402, text="InsufficientBalanceError", request=httpx.Request("GET", url))
    monkeypatch.setattr(fetchers, "_jina_response", answer)
    monkeypatch.setattr(fetchers, "_jina_off_until", 0.0)

    async def run():
        async with httpx.AsyncClient() as c:
            await asyncio.gather(*[fetchers._jina(c, f"https://s.example/{i}") for i in range(8)])
    asyncio.run(run())
    assert caplog.text.count("key balance used up") == 1


def test_scrapingant_one_at_a_time_and_skips_a_refused_domain(monkeypatch):
    monkeypatch.setenv("SCRAPINGANT_API_KEY", "x")
    monkeypatch.setattr(fetchers, "_reader_off", lambda name: False)
    monkeypatch.setattr(fetchers, "_ANT_NO_DOMAIN", {})
    live, top, asked = [0], [0], []

    class Client:
        async def get(self, url, params=None, **kw):
            asked.append(params["url"])
            live[0] += 1
            top[0] = max(top[0], live[0])
            await asyncio.sleep(0.01)
            live[0] -= 1
            if "noon" in params["url"]:
                return httpx.Response(422, text='{"detail":"This domain is not allowed for Free subscription plan."}',
                                      request=httpx.Request("GET", url))
            return httpx.Response(200, json={"markdown": "page text " * 50}, request=httpx.Request("GET", url))

    async def run(urls):
        return await fetchers._scrapingant(Client(), urls)
    got = asyncio.run(run([f"https://shop.example/{i}" for i in range(4)] + ["https://www.noon.com/x"]))
    assert top[0] == 1 and len(got) == 4
    asyncio.run(run(["https://www.noon.com/y"]))
    assert asked.count("https://www.noon.com/y") == 0


def test_output_token_limit_is_remembered_as_max_tokens(monkeypatch):
    r = httpx.Response(413, text='{"error":{"message":"Request too large for model `qwen/qwen3.8-27b` in organization '
                                 '`org_x` service tier `on_demand` on output tokens per minute (OTPM): Limit 1000, '
                                 'Requested 8192"}}', request=httpx.Request("POST", "https://x"))
    monkeypatch.setattr(llm, "_OUT_CAP", {})
    assert llm._note_output_cap("qwen/qwen3.8-27b", r) and llm._OUT_CAP["qwen/qwen3.8-27b"] == 1000
    sent = {}

    class Client:
        async def post(self, url, headers=None, json=None):
            sent.update(json)
            return httpx.Response(200, json={}, request=httpx.Request("POST", url))
    monkeypatch.setenv(llm.COMPAT["groq"][1], "k")
    asyncio.run(llm._compat("groq", Client(), "qwen/qwen3.8-27b", "hi"))
    assert sent["max_tokens"] == 1000
    plain = httpx.Response(413, text="Request too large: tokens per minute (TPM): Limit 8000, Requested 9472",
                           request=httpx.Request("POST", "https://x"))
    assert not llm._note_output_cap("openai/gpt-oss-120b", plain)
