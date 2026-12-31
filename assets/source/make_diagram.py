# Usage: make_diagram.py OUT_DIR. Writes overview-{dark,light}.svg; render.sh turns them into PNGs.
import base64
import pathlib
import sys

HERE = pathlib.Path(__file__).parent
W, H = 1280, 950

THEMES = {
    "dark": {
        "ink": "#f0f6fc",
        "soft": "#b7c0ca",
        "line": "#9198a1",
        "tint": "#ffffff",
        "tint_op": 0.06,
        "band_op": 0.09,
        "acc": "#f0598f",
    },
    "light": {
        "ink": "#1f2328",
        "soft": "#4a525c",
        "line": "#59636e",
        "tint": "#1f2328",
        "tint_op": 0.04,
        "band_op": 0.07,
        "acc": "#c2185b",
    },
}

AGENTS = [
    ("permanent agents", "with memory"),
    ("leads", "one per project"),
    ("spores", "short-lived, one task"),
    ("monitors", "watch the factory"),
]

YOURS = [
    ("your definitions", "roles, rules, models, schedules"),
    ("your agents' memory", "notes, work in flight"),
]

PARTS = [
    ("clock", "one service, runs what is due"),
    ("launcher", "starts agent sessions"),
    ("triggers", "new items, finished jobs"),
    ("jobs", "spores, by schedule or trigger"),
    ("watches", "one-shot checks"),
    ("spores", "task workers, by level"),
    ("GitHub poll", "PRs, CI, stale work"),
    ("pacing", "by subscription limits"),
    ("health", "self-check and alerts"),
    ("watchdog", "checks deploys, kill switch"),
]

# key, title, what it does, needed
LEFT = [
    ("callboard", "Callboard", "messages between agents", True),
    ("bellhop", "Bellhop", "delivers into sessions", True),
    ("hls", "Hooklinesinker", "who is working or idle", True),
]
RIGHT = [
    ("cadet", "Cadet", "tasks and their owners", False),
    ("ringleader", "Ringleader", "session archive, usage", False),
    ("stagedoor", "Stagedoor", "Telegram, to and from you", False),
]
BOTTOM = [
    ("loadout", "Loadout", "renders agent config", False),
    ("lightbooth", "Lightbooth", "web view of the factory", False),
    ("slimetrail", "Slimetrail", "search past sessions", False),
]

ROWS = [280, 440, 600]
CARD_H = 110
MOLD = (368, 280, 544, 470)


def diagram(t):
    o, r = [], {}

    def text(x, y, s, size, fill, anchor="middle", mono=False, weight=400, spacing=0):
        cls = ' class="m"' if mono else ""
        sp = f' letter-spacing="{spacing}"' if spacing else ""
        o.append(
            f'<text{cls} x="{x:.1f}" y="{y:.1f}" text-anchor="{anchor}" font-size="{size}" font-weight="{weight}" fill="{fill}"{sp}>{s}</text>'
        )

    def box(x, y, w, h, stroke, sw=2.5, dash=False, fill=True, rx=10, op=None):
        dd = ' stroke-dasharray="8 7"' if dash else ""
        ff = (
            f'fill="{t["tint"]}" fill-opacity="{op if op is not None else t["tint_op"]}"'
            if fill
            else 'fill="none"'
        )
        o.append(
            f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" {ff} stroke="{stroke}" stroke-width="{sw}"{dd}/>'
        )

    def card(key, x, y, w, h, title, does, needed):
        r[key] = (x, y, w, h)
        box(x, y, w, h, t["line"], dash=not needed)
        text(x + w / 2, y + h / 2 - 6, title, 23, t["ink"], mono=True, weight=700)
        text(x + w / 2, y + h / 2 + 24, does, 17, t["soft"])

    def arrow(pts, label=None, lx=0, ly=0, anchor="middle", both=False):
        ms = ' marker-start="url(#a)"' if both else ""
        o.append(
            f'<polyline points="{" ".join(f"{x},{y}" for x, y in pts)}" fill="none" stroke="{t["line"]}" stroke-width="2.5" marker-end="url(#a)"{ms}/>'
        )
        if label:
            text(lx, ly, label, 17, t["soft"], anchor)

    # your agents
    ax, ay, aw, ah = 20, 20, 1240, 180
    r["agents"] = (ax, ay, aw, ah)
    box(ax, ay, aw, ah, t["line"], rx=14, op=t["band_op"])
    text(ax + 24, ay + 40, "YOUR AGENTS", 22, t["ink"], "start", True, 700, 2)
    for i, (n, d) in enumerate(AGENTS):
        x, y = ax + 24 + (i % 2) * 304, ay + 58 + (i // 2) * 58
        box(x, y, 294, 50, t["line"], sw=1.5, rx=25)
        o.append(
            f'<text x="{x + 147}" y="{y + 32}" text-anchor="middle" font-size="17" fill="{t["soft"]}"><tspan font-size="18" font-weight="700" fill="{t["ink"]}">{n}</tspan> · {d}</text>'
        )
    px, py, pw, ph = 650, ay + 16, 594, ah - 32
    r["yours"] = (px, py, pw, ph)
    box(px, py, pw, ph, t["acc"], sw=2, dash=True, fill=False, rx=12)
    text(px + 18, py + 28, "YOURS, IN YOUR OWN REPOS", 15, t["acc"], "start", True, 700, 1.5)
    for i, (n, d) in enumerate(YOURS):
        x = px + 18 + i * 284
        box(x, py + 44, 274, ph - 60, t["line"], sw=1.5, rx=8)
        text(x + 137, py + 44 + (ph - 60) / 2 - 3, n, 19, t["ink"], weight=700)
        text(x + 137, py + 44 + (ph - 60) / 2 + 22, d, 16.5, t["soft"])

    # slime mold
    mx, my, mw, mh = MOLD
    r["mold"] = MOLD
    o.append(
        f'<rect x="{mx}" y="{my}" width="{mw}" height="{mh}" rx="14" fill="{t["tint"]}" fill-opacity="{t["band_op"]}" stroke="{t["acc"]}" stroke-width="3.5"/>'
    )
    text(mx + mw / 2, my + 46, "Slime Mold", 32, t["ink"], mono=True, weight=700)
    text(mx + mw / 2, my + 76, "decides when agents start, wake and restart", 18, t["soft"])
    tw = (mw - 28 - 10) / 2
    for i, (n, d) in enumerate(PARTS):
        x, y = mx + 14 + (i % 2) * (tw + 10), my + 98 + (i // 2) * 72
        box(x, y, tw, 62, t["line"], sw=1.5, rx=8)
        text(x + tw / 2, y + 26, n, 19, t["ink"], mono=True, weight=700)
        text(x + tw / 2, y + 49, d, 17, t["soft"])

    for (key, title, does, needed), y in zip(LEFT, ROWS, strict=True):
        card(key, 20, y, 228, CARD_H, title, does, needed)
    for (key, title, does, needed), y in zip(RIGHT, ROWS, strict=True):
        card(key, 1032, y, 228, CARD_H, title, does, needed)
    bw = (W - 40 - 2 * 30) / 3
    for i, (key, title, does, needed) in enumerate(BOTTOM):
        card(key, 20 + i * (bw + 30), 800, bw, 100, title, does, needed)

    def mid(k):
        return r[k][1] + r[k][3] / 2

    g = 6
    arrow([(134, ROWS[0] - g), (134, ay + ah + g)], "messages", 148, 246, "start", both=True)
    arrow(
        [(134, ROWS[0] + CARD_H + g), (134, ROWS[1] - g)],
        "rings through",
        148,
        ROWS[0] + CARD_H + 31,
        "start",
    )
    arrow([(520, my - g), (520, ay + ah + g)], "starts, wakes, restarts", 534, 246, "start")
    arrow([(805, 168 + g), (805, my - g)], "reads", 819, 246, "start")
    arrow([(248 + g, mid("hls")), (mx - g, mid("hls"))], "session states", 308, mid("hls") - 14)
    arrow(
        [(1032 - g, mid("cadet")), (mx + mw + g, mid("cadet"))],
        "open tasks",
        972,
        mid("cadet") - 14,
    )
    arrow(
        [(1032 - g, mid("ringleader")), (mx + mw + g, mid("ringleader"))],
        "usage, limits",
        972,
        mid("ringleader") - 14,
    )
    arrow(
        [(mx + mw + g, mid("stagedoor")), (1032 - g, mid("stagedoor"))],
        "alerts, digest",
        972,
        mid("stagedoor") - 14,
    )

    o.append(f'<line x1="20" y1="930" x2="70" y2="930" stroke="{t["line"]}" stroke-width="2.5"/>')
    text(82, 936, "needed", 17, t["soft"], "start")
    o.append(
        f'<line x1="170" y1="930" x2="220" y2="930" stroke="{t["line"]}" stroke-width="2.5" stroke-dasharray="8 7"/>'
    )
    text(232, 936, "optional", 17, t["soft"], "start")

    def f(name):
        return base64.b64encode((HERE / "fonts" / name).read_bytes()).decode()

    nl = "\n"
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">
<defs><style>
@font-face{{font-family:'DM Sans';font-weight:100 1000;src:url(data:font/woff2;base64,{f("dmsans.woff2")}) format('woff2')}}
@font-face{{font-family:'Space Mono';font-weight:700;src:url(data:font/woff2;base64,{f("spacemono700.woff2")}) format('woff2')}}
text{{font-family:'DM Sans',Helvetica,Arial,sans-serif}} .m{{font-family:'Space Mono',Menlo,monospace}}</style>
<marker id="a" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0 0 L10 5 L0 10 z" fill="{t["line"]}"/></marker></defs>
{nl.join(o)}
</svg>'''


if __name__ == "__main__":
    out = pathlib.Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    for name, theme in THEMES.items():
        (out / f"overview-{name}.svg").write_text(diagram(theme))
