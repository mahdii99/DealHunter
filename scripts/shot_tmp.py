import asyncio, base64, os
from playwright.async_api import async_playwright
async def main():
    async with async_playwright() as pw:
        b = await pw.chromium.launch()
        c = await b.new_context(**pw.devices["Pixel 7"])
        p = await c.new_page()
        await p.goto(os.environ["SITE_URL"], wait_until="networkidle")
        await p.wait_for_timeout(5000)
        await p.screenshot(path="h.png", clip={"x": 0, "y": 0, "width": 412, "height": 120})
        print("ACCT", await p.evaluate("""() => { const a=document.querySelector('#acct'); return a.outerHTML.replace(/<svg[\\s\\S]*?<\\/svg>/g,'<svg/>').slice(0,2500) + JSON.stringify([...a.querySelectorAll('*')].map(e=>{const r=e.getBoundingClientRect();return [e.tagName,e.className&&e.className.baseVal===undefined?e.className:'',Math.round(r.x),Math.round(r.y),Math.round(r.width),Math.round(r.height)]})) }"""))
        print("PNG", base64.b64encode(open("h.png", "rb").read()).decode())
        await b.close()
asyncio.run(main())
