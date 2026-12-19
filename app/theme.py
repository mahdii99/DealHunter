"""The site's look in one place: colour tokens for light and dark mode, the theme switch, the tab icons.

Every page follows the visitor's choice (saved as `dh-theme`, the same key the chat page uses), else the phone's or
computer's own setting. Colours follow the design system picked for Catchna (e-commerce: brand teal for trust and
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
}
DARK = {
    "bg": "#0A1110", "card": "#121C1A", "card2": "#192623", "text": "#E8F0EE", "muted": "#A0B1AC",
    "border": "#22322F", "border2": "#30443F", "accent": "#2DD4BF", "on": "#04221F", "accent-hover": "#5EEAD4",
    "soft": "#0F3531", "ink": "#5EEAD4", "deal": "#FDBA74", "deal-bg": "#C2410C", "deal-soft": "#3A2112",
    "ok": "#047857", "ok-text": "#34D399", "new": "#1D4ED8", "new-text": "#93C5FD",
    "header": "rgba(10,17,16,.84)", "scrim": "rgba(0,0,0,.6)",
    "shadow-sm": "0 1px 2px rgba(0,0,0,.4)",
    "shadow": "0 12px 32px -12px rgba(0,0,0,.7),0 2px 6px rgba(0,0,0,.3)",
}


def _vars(t: dict) -> str:
    return ";".join(f"--{k}:{v}" for k, v in t.items())


DARK_ON = ':root[data-theme="dark"]'
DARK_AUTO = ':root:not([data-theme="light"])'
TOKENS = (f":root{{{_vars(LIGHT)};color-scheme:light}}"
          f"{DARK_ON}{{{_vars(DARK)};color-scheme:dark}}"
          f"@media (prefers-color-scheme:dark){{{DARK_AUTO}{{{_vars(DARK)};color-scheme:dark}}}}")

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
    "p": '<rect width="14" height="20" x="5" y="2" rx="2"/><path d="M12 18h.01"/>',
    "prices": '<path d="M3 3v18h18"/><path d="M18 17V9"/><path d="M13 17V5"/><path d="M8 17v-3"/>',
    "coupons": '<path d="M12.59 2.59A2 2 0 0 0 11.17 2H4a2 2 0 0 0-2 2v7.17a2 2 0 0 0 .59 1.42l8.7 8.7a2.43 2.43 0 0 0 '
               '3.42 0l6.58-6.58a2.43 2.43 0 0 0 0-3.42z"/><circle cx="7.5" cy="7.5" r="1"/>',
    "lang": '<circle cx="12" cy="12" r="10"/><path d="M12 2a14.5 14.5 0 0 0 0 20 14.5 14.5 0 0 0 0-20M2 12h20"/>',
    "sun": '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2'
           'M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/>',
    "moon": '<path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/>',
    "search": '<circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/>',
}


def icon(name: str, size: int = 18) -> str:
    return _SVG.format(s=size, p=PATHS[name])


def tab_icon(path: str) -> str:
    """The icon of a tab by its link (/deals, /en/prices ...)."""
    key = path.strip("/").removeprefix("en/").split("/")[0]
    return icon(key, 17) if key in PATHS else ""


# the switch in every page's header: moon in light mode, sun in dark mode
TOGGLE = ('<button class="themebtn" type="button" aria-label="الوضع الليلي" aria-pressed="false" data-theme-btn>'
          f'<span class="i-moon">{icon("moon")}</span><span class="i-sun">{icon("sun")}</span></button>')
TOGGLE_CSS_RAW = (".themebtn .i-sun{display:none}.themebtn span{display:inline-flex}"
                  "@media (prefers-color-scheme:dark){.themebtn .i-moon{display:none}.themebtn .i-sun{display:inline-flex}}")
TOGGLE_JS = """<script>(function(){function dark(){var t=document.documentElement.dataset.theme;
return t?t==='dark':matchMedia('(prefers-color-scheme: dark)').matches}
function show(){document.querySelectorAll('[data-theme-btn]').forEach(function(b){b.setAttribute('aria-pressed',dark())})}
document.addEventListener('click',function(e){var b=e.target.closest&&e.target.closest('[data-theme-btn]');if(!b)return;
var n=dark()?'light':'dark';document.documentElement.dataset.theme=n;try{localStorage.setItem('dh-theme',JSON.stringify(n))}catch(x){}show()});
matchMedia('(prefers-color-scheme: dark)').addEventListener('change',show);show()})();</script>"""

_DARK_MEDIA = re.compile(r"@media\s*\(\s*prefers-color-scheme\s*:\s*dark\s*\)\s*\{")


def themed(css: str) -> str:
    """Old `@media (prefers-color-scheme:dark){...}` rules made to follow the visitor's switch too: each rule inside
    is written twice, once for a chosen dark theme and once for the system's dark mode unless light was chosen."""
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
        on, auto = [], []
        for sel, decl in re.findall(r"([^{}]+)\{([^{}]*)\}", body):
            sels = [s.strip() for s in sel.split(",") if s.strip()]
            pick = lambda root: ",".join(root if s == ":root" else s.replace(":root", root) if s.startswith(":root")
                                         else f"{root} {s}" for s in sels)
            on.append(f"{pick(DARK_ON)}{{{decl}}}")
            auto.append(f"{pick(DARK_AUTO)}{{{decl}}}")
        out.append(css[i:m.start()] + "".join(on) + "@media (prefers-color-scheme:dark){" + "".join(auto) + "}")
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
    return (html.replace("</head>", STATIC_HEAD + "</head>", 1)
            .replace("</body>", TOGGLE + TOGGLE_JS + "</body>", 1))
