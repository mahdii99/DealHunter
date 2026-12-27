"""The site's look in one place: colour tokens for light and dark mode, the theme switch, the tab icons.

Every page is light unless the visitor picks dark (mahdy 2026-12-19); the choice is saved as `dh-theme`, the same key
the chat page uses. The phone's own dark setting does not switch it. Colours follow the design system picked for Catchna (e-commerce: brand teal for trust and
actions, warm orange only for deals and savings), each text colour at 4.5:1 or better on its background.
"""
import re

LIGHT = {
    "bg": "#F5F8F7", "card": "#FFFFFF", "card2": "#EEF3F1", "text": "#0F1F1C", "muted": "#51625D",
    "border": "#E0E8E5", "border2": "#C9D6D2", "accent": "#0F766E", "on": "#FFFFFF", "accent-hover": "#0B5F58",
    "soft": "#E1F3EE", "ink": "#0B5F58", "deal": "#C2410C", "deal-bg": "#C2410C", "deal-soft": "#FFF0E6",
    "ok": "#047857", "ok-text": "#047857", "new": "#1D4ED8", "new-text": "#1D4ED8",
    "header": "rgba(245,248,247,.86)", "scrim": "rgba(10,20,18,.45)",
    "shadow-sm": "0 1px 2px rgba(15,40,35,.06),0 1px 1px rgba(15,40,35,.04)",
    "shadow": "0 10px 30px -12px rgba(15,40,35,.22),0 2px 6px rgba(15,40,35,.05)",
    "pop": "0 16px 40px -12px rgba(15,40,35,.28)",
}
DARK = {
    "bg": "#0A1110", "card": "#121C1A", "card2": "#192623", "text": "#E8F0EE", "muted": "#A0B1AC",
    "border": "#22322F", "border2": "#30443F", "accent": "#2DD4BF", "on": "#04221F", "accent-hover": "#5EEAD4",
    "soft": "#0F3531", "ink": "#5EEAD4", "deal": "#FDBA74", "deal-bg": "#C2410C", "deal-soft": "#3A2112",
    "ok": "#047857", "ok-text": "#34D399", "new": "#1D4ED8", "new-text": "#93C5FD",
    "header": "rgba(10,17,16,.84)", "scrim": "rgba(0,0,0,.6)",
    "shadow-sm": "0 1px 2px rgba(0,0,0,.4)",
    "shadow": "0 12px 32px -12px rgba(0,0,0,.7),0 2px 6px rgba(0,0,0,.3)",
    "pop": "0 16px 40px -10px rgba(0,0,0,.7)",
}


def _vars(t: dict) -> str:
    return ";".join(f"--{k}:{v}" for k, v in t.items())


DARK_ON = ':root[data-theme="dark"]'
TOKENS = (f":root{{{_vars(LIGHT)};color-scheme:light}}"
          f"{DARK_ON}{{{_vars(DARK)};color-scheme:dark}}")

# before the first paint, so a dark-mode visitor never sees a white flash
HEAD_JS = ("<script>(function(){try{var t=JSON.parse(localStorage.getItem('dh-theme'));if(t==='light'||t==='dark')"
           "document.documentElement.dataset.theme=t}catch(e){}})()</script>")

_SVG = ('<svg width="{s}" height="{s}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{p}</svg>')
PATHS = {
    "deals": '<path d="M8.5 14.5A2.5 2.5 0 0 0 11 12c0-1.38-.5-2-1-3-1.07-2.14-.22-4.05 2-6 .5 2.5 2 4.9 4 6.5 2 1.6 3 3.5 '
             '3 5.5a7 7 0 1 1-14 0c0-1.15.43-2.29 1-3a2.5 2.5 0 0 0 2.5 2.5z"/>',
    "brands": '<path d="M20.38 3.46 16 2a4 4 0 0 1-8 0L3.62 3.46a2 2 0 0 0-1.34 2.23l.58 3.47a1 1 0 0 0 .99.84H6v10c0 '
              '1.1.9 2 2 2h8a2 2 0 0 0 2-2V10h2.15a1 1 0 0 0 .99-.84l.58-3.47a2 2 0 0 0-1.34-2.23z"/>',
    "p": '<path d="M4 2v20l2-1 2 1 2-1 2 1 2-1 2 1 2-1 2 1V2l-2 1-2-1-2 1-2-1-2 1-2-1-2 1z"/><path d="M8 8h8M8 12h8M8 16h5"/>',
    "prices": '<path d="M3 3v18h18"/><path d="M18 17V9"/><path d="M13 17V5"/><path d="M8 17v-3"/>',
    "coupons": '<path d="M12.59 2.59A2 2 0 0 0 11.17 2H4a2 2 0 0 0-2 2v7.17a2 2 0 0 0 .59 1.42l8.7 8.7a2.43 2.43 0 0 0 '
               '3.42 0l6.58-6.58a2.43 2.43 0 0 0 0-3.42z"/><circle cx="7.5" cy="7.5" r="1"/>',
    "stores": '<path d="m2 7 4.41-4.41A2 2 0 0 1 7.83 2h8.34a2 2 0 0 1 1.42.59L22 7"/><path d="M4 12v8a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-8"/>'
              '<path d="M15 22v-4a2 2 0 0 0-2-2h-2a2 2 0 0 0-2 2v4"/><path d="M2 7h20"/>',
    "lang": '<circle cx="12" cy="12" r="10"/><path d="M12 2a14.5 14.5 0 0 0 0 20 14.5 14.5 0 0 0 0-20M2 12h20"/>',
    "sun": '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2'
           'M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/>',
    "moon": '<path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/>',
    "search": '<circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/>',
    "more": '<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/>'
            '<rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/>',
    "guides": '<path d="M2 4h6a4 4 0 0 1 4 4v13a3 3 0 0 0-3-3H2z"/><path d="M22 4h-6a4 4 0 0 0-4 4v13a3 3 0 0 1 3-3h7z"/>',
    "for-stores": '<path d="M12 5v14M5 12h14"/>',
    "chev": '<path d="m6 9 6 6 6-6"/>',
}


def icon(name: str, size: int = 18) -> str:
    return _SVG.format(s=size, p=PATHS[name])


def tab_icon(path: str) -> str:
    """The icon of a tab by its link (/deals, /en/prices ...)."""
    key = path.strip("/").removeprefix("en/").split("/")[0]
    return icon(key, 17) if key in PATHS else ""


# The site's sections, the same everywhere (mahdy 2026-12-27: visitors landing on the chat didn't know the site has
# deals and Egyptian brands too). Four main ones are always in sight: the header's tabs on wide screens, a bottom bar
# on phones (the same four as the app's bottom bar); the rest sit under "المزيد". (path, label, short label, i18n key)
SECTIONS = {
    "ar": [("", "دوّر بالذكاء", "دوّر", "navSearch"), ("deals", "العروض", "العروض", "navDeals"),
           ("brands", "براندات مصرية", "براندات", "navBrands"), ("p", "الأسعار", "الأسعار", "navPrices")],
    "en": [("", "AI search", "Search", "navSearch"), ("en/deals", "Deals", "Deals", "navDeals"),
           ("en/brands", "Egyptian brands", "Brands", "navBrands"), ("en/p", "Prices", "Prices", "navPrices")],
}
MORE = {
    "ar": [("prices", "مؤشر الأسعار", "pricesShort"), ("coupons", "أكواد الخصم", "couponsLink"),
           ("guides", "أدلة الشراء", "guidesLink"), ("stores", "المتاجر", "storesLink"),
           ("for-stores", "عندك متجر؟", "forStores")],
    "en": [("en/prices", "Price index", "pricesShort"), ("en/stores", "Stores", "storesLink")],
}
MORE_LABEL = {"ar": "المزيد", "en": "More"}


def _here(page: str, key: str) -> bool:
    return page == key if not key else page == key or page.startswith(key + "/")


def _label(text: str, key: str, i18n: bool) -> str:
    return f'<span data-t="{key}">{text}</span>' if i18n else f"<span>{text}</span>"


def top_tabs(page: str, lang: str = "ar", extra: str = "", i18n: bool = False) -> str:
    """The header's section tabs: the four main ones, then "المزيد" opening the rest (plain links, so search engines
    still follow every one). `extra` is more links for the list (the page's other-language twin)."""
    cur = ' aria-current=page'
    out = "".join(f'<a href="/{k}"{cur if _here(page, k) else ""}>{icon(ic, 17)}{_label(t, key, i18n)}</a>'
                  for (k, t, _, key), ic in zip(SECTIONS[lang], ("search", "deals", "brands", "p")))
    more = MORE[lang]
    inside = any(_here(page, k) for k, _, _ in more)
    links = "".join(f'<a href="/{k}"{cur if _here(page, k) else ""}>{tab_icon(k)}{_label(t, key, i18n)}</a>'
                    for k, t, key in more)
    return (out + f'<details class="more-dd"><summary{" data-here" if inside else ""}>{icon("more", 17)}'
            f'{_label(MORE_LABEL[lang], "navMore", i18n)}{icon("chev", 15)}</summary>'
            f'<div class="more-list">{links}{extra}</div></details>')


def bottom_nav(page: str, lang: str = "ar", extra: str = "", i18n: bool = False, more_act: str = "") -> str:
    """The phones' bottom bar (like the app's): the four sections and "المزيد". `more_act` makes "المزيد" open the
    page's own menu (the chat page's sheet); otherwise it opens a small sheet of the other sections."""
    cur = ' aria-current=page'
    tabs = "".join(f'<a href="/{k}"{cur if _here(page, k) else ""}>{icon(ic, 22)}{_label(t, key + "Short", i18n)}</a>'
                   for (k, _, t, key), ic in zip(SECTIONS[lang], ("search", "deals", "brands", "p")))
    inside = any(_here(page, k) for k, _, _ in MORE[lang])
    attr = f'data-act="{more_act}"' if more_act else 'data-bmore aria-expanded="false" aria-controls="bmore"'
    btn = (f'<button type="button" {attr}{" data-here" if inside else ""}>{icon("more", 22)}'
           f'{_label(MORE_LABEL[lang], "navMore", i18n)}</button>')
    nav = f'<nav class="bnav" aria-label="{"Sections" if lang == "en" else "أقسام الموقع"}">{tabs}{btn}</nav>'
    if more_act:
        return nav
    links = "".join(f'<a href="/{k}"{cur if _here(page, k) else ""}>{tab_icon(k)}<span>{t}</span></a>'
                    for k, t, _ in MORE[lang])
    return (nav + f'<div class="bmore" id="bmore" hidden><button class="bmore-scrim" type="button" data-bmore tabindex="-1" '
            f'aria-label="close"></button><div class="bmore-sheet" role="dialog" aria-label="{MORE_LABEL[lang]}">'
            f'<div class="bmore-grip"></div>{links}{extra}</div></div>')


NAV_CSS = (
    # header tabs
    "nav.tabs{display:flex;align-items:center;gap:6px}"
    "nav.tabs>a{flex:none;display:inline-flex;align-items:center;gap:6px;height:38px;padding:0 14px;border-radius:999px;"
    "text-decoration:none;color:var(--muted);font-weight:600;font-size:14px;transition:background .2s,color .2s}"
    "nav.tabs>a:hover{background:var(--card2);color:var(--text)}nav.tabs>a[aria-current]{background:var(--soft);color:var(--ink)}"
    # header "المزيد" list
    ".more-dd{position:relative;flex:none}.more-dd>summary{list-style:none;cursor:pointer;display:inline-flex;align-items:center;"
    "gap:6px;height:38px;padding:0 12px 0 14px;border-radius:999px;color:var(--muted);font-weight:600;font-size:14px;"
    "transition:background .2s,color .2s}.more-dd>summary::-webkit-details-marker{display:none}"
    ".more-dd>summary:hover,.more-dd[open]>summary{background:var(--card2);color:var(--text)}"
    ".more-dd>summary[data-here]{background:var(--soft);color:var(--ink)}"
    ".more-dd>summary>svg:last-child{transition:transform .2s}.more-dd[open]>summary>svg:last-child{transform:rotate(180deg)}"
    ".more-list{position:absolute;top:calc(100% + 6px);inset-inline-end:0;z-index:30;min-width:210px;display:grid;gap:2px;"
    "padding:6px;border-radius:16px;background:var(--card);border:1px solid var(--border);box-shadow:var(--pop)}"
    ".more-list a{display:flex;align-items:center;gap:10px;height:42px;padding:0 12px;border-radius:10px;color:var(--text);"
    "text-decoration:none;font-weight:500;font-size:14.5px;white-space:nowrap}"
    ".more-list a:hover{background:var(--card2)}.more-list a[aria-current]{background:var(--soft);color:var(--ink);font-weight:600}"
    ".more-list a svg{color:var(--muted)}"
    # phones' bottom bar
    ".bnav,.bmore{display:none}"
    "@media (max-width:760px){"
    "nav.tabs{display:none!important}"
    ".bnav{position:fixed;z-index:40;inset-inline:0;bottom:0;display:grid;grid-template-columns:repeat(5,1fr);"
    "padding:6px 6px calc(6px + env(safe-area-inset-bottom,0px));background:var(--header);border-top:1px solid var(--border);"
    "backdrop-filter:saturate(1.4) blur(14px);-webkit-backdrop-filter:saturate(1.4) blur(14px);transition:transform .2s}"
    ".bnav>a,.bnav>button{position:relative;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:3px;"
    "min-height:52px;padding:0;border:0;background:none;color:var(--muted);font:600 11.5px/1.2 inherit;text-decoration:none;"
    "cursor:pointer;-webkit-tap-highlight-color:transparent}"
    ".bnav>a svg,.bnav>button svg{width:22px;height:22px;padding:3px 14px;box-sizing:content-box;border-radius:999px;"
    "transition:background .2s,color .2s}"
    ".bnav>[aria-current],.bnav>[data-here],.bnav>[aria-expanded=true]{color:var(--ink)}"
    ".bnav>[aria-current] svg,.bnav>[data-here] svg,.bnav>[aria-expanded=true] svg{background:var(--soft)}"
    "body{padding-bottom:calc(66px + env(safe-area-inset-bottom,0px))}"
    "body.typing .bnav{transform:translateY(110%)}"
    ".bmore:not([hidden]){display:block;position:fixed;inset:0;z-index:39}"
    ".bmore-scrim{position:absolute;inset:0;border:0;background:var(--scrim)}"
    ".bmore-sheet{position:absolute;inset-inline:0;bottom:0;display:grid;grid-template-columns:1fr 1fr;gap:6px;"
    "padding:10px 12px calc(78px + env(safe-area-inset-bottom,0px));border-radius:22px 22px 0 0;background:var(--card);"
    "box-shadow:var(--pop);animation:bmoreUp .2s ease-out}"
    ".bmore-grip{grid-column:1/-1;justify-self:center;width:40px;height:4px;margin:0 0 6px;border-radius:9px;background:var(--border2)}"
    ".bmore-sheet a{display:flex;align-items:center;gap:10px;min-height:52px;padding:0 12px;border-radius:14px;"
    "background:var(--card2);color:var(--text);text-decoration:none;font-weight:600;font-size:14px}"
    ".bmore-sheet a[aria-current]{background:var(--soft);color:var(--ink)}.bmore-sheet a svg{color:var(--ink);flex:none}"
    "@keyframes bmoreUp{from{transform:translateY(30px);opacity:0}}"
    "}"
    "@media (prefers-reduced-motion:reduce){.bnav,.bmore-sheet{transition:none;animation:none}}"
)

# opens/closes the bottom bar's "المزيد" sheet, closes an open header list on an outside tap, and slides the bar away
# while the phone's keyboard is up (typing in a box)
NAV_JS = """<script>(function(){var m=document.getElementById('bmore');
function show(on){if(!m)return;m.hidden=!on;document.querySelectorAll('[data-bmore][aria-expanded]').forEach(function(b){b.setAttribute('aria-expanded',on)})}
document.addEventListener('click',function(e){var t=e.target.closest?e.target:null;if(!t)return;
if(t.closest('[data-bmore]')){show(m&&m.hidden);return}
document.querySelectorAll('details.more-dd[open]').forEach(function(d){if(!d.contains(t))d.open=false})});
document.addEventListener('keydown',function(e){if(e.key==='Escape'){show(false);document.querySelectorAll('details.more-dd[open]').forEach(function(d){d.open=false})}});
function typing(e){var t=e.target;return t&&(t.tagName==='INPUT'&&!/^(checkbox|radio|button|submit|range|file)$/.test(t.type)||t.tagName==='TEXTAREA'||t.tagName==='SELECT')}
document.addEventListener('focusin',function(e){if(typing(e))document.body.classList.add('typing')});
document.addEventListener('focusout',function(e){if(typing(e))document.body.classList.remove('typing')});})();</script>"""


# the switch in every page's header: moon in light mode, sun in dark mode
TOGGLE = ('<button class="themebtn" type="button" aria-label="الوضع الليلي" aria-pressed="false" data-theme-btn>'
          f'<span class="i-moon">{icon("moon")}</span><span class="i-sun">{icon("sun")}</span></button>')
TOGGLE_CSS_RAW = (".themebtn .i-sun{display:none}.themebtn span{display:inline-flex}"
                  "@media (prefers-color-scheme:dark){.themebtn .i-moon{display:none}.themebtn .i-sun{display:inline-flex}}")
TOGGLE_JS = """<script>(function(){function dark(){var t=document.documentElement.dataset.theme;
return t==='dark'}
function show(){document.querySelectorAll('[data-theme-btn]').forEach(function(b){b.setAttribute('aria-pressed',dark())})}
document.addEventListener('click',function(e){var b=e.target.closest&&e.target.closest('[data-theme-btn]');if(!b)return;
var n=dark()?'light':'dark';document.documentElement.dataset.theme=n;try{localStorage.setItem('dh-theme',JSON.stringify(n))}catch(x){}show()});
show()})();</script>"""

_DARK_MEDIA = re.compile(r"@media\s*\(\s*prefers-color-scheme\s*:\s*dark\s*\)\s*\{")


def themed(css: str) -> str:
    """Old `@media (prefers-color-scheme:dark){...}` rules made to follow the visitor's switch instead: each rule
    inside applies only when dark was chosen (light by default, whatever the system's setting)."""
    out, i = [], 0
    for m in _DARK_MEDIA.finditer(css):
        if m.start() < i:
            continue
        depth, j = 1, m.end()
        while j < len(css) and depth:
            depth += {"{": 1, "}": -1}.get(css[j], 0)
            j += 1
        body = css[m.end():j - 1]
        if "data-theme" in body:  # already follows the switch
            out.append(css[i:j])
            i = j
            continue
        on = []
        for sel, decl in re.findall(r"([^{}]+)\{([^{}]*)\}", body):
            sels = [s.strip() for s in sel.split(",") if s.strip()]
            pick = lambda root: ",".join(root if s == ":root" else s.replace(":root", root) if s.startswith(":root")
                                         else f"{root} {s}" for s in sels)
            on.append(f"{pick(DARK_ON)}{{{decl}}}")
        out.append(css[i:m.start()] + "".join(on))
        i = j
    out.append(css[i:])
    return "".join(out)


TOGGLE_CSS = themed(TOGGLE_CSS_RAW)


# the plain pages (about, contact, privacy, terms): same colours and fonts, the switch in the corner
STATIC_HEAD = (HEAD_JS + '<link rel="preconnect" href="https://fonts.googleapis.com">'
               '<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Sans+Arabic:wght@400;600;700&family=Rubik:wght@600;700'
               '&display=swap" rel="stylesheet"><style>' + TOKENS +
               'body{font-family:"IBM Plex Sans Arabic",system-ui,Tahoma,sans-serif;background:var(--bg);color:var(--text)}'
               'h1,h2{font-family:Rubik,"IBM Plex Sans Arabic",sans-serif;letter-spacing:-.01em}a{color:var(--ink)}'
               ':focus-visible{outline:2px solid var(--accent);outline-offset:2px}'
               '.themebtn{position:fixed;top:12px;inset-inline-end:12px;z-index:5;display:grid;place-items:center;width:40px;'
               'height:40px;border-radius:12px;border:1px solid var(--border);background:var(--card);color:var(--text);cursor:pointer}'
               + TOGGLE_CSS + '</style>')


def plain_page(html: str) -> str:
    return (themed(html).replace("</head>", STATIC_HEAD + "</head>", 1)
            .replace("</body>", TOGGLE + TOGGLE_JS + "</body>", 1))
