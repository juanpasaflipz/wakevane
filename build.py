"""Build the public documentation from the maintained Markdown guide."""
from pathlib import Path
import html
import re
from urllib.parse import urljoin
from markdown_it import MarkdownIt

ROOT = Path(__file__).resolve().parent
source = (ROOT / 'content/WEB_USER_GUIDE.md').read_text()
markdown = MarkdownIt('commonmark', {'html': False}).enable('table')
tokens = markdown.parse(source)
nav = []
ids = set()
for i, token in enumerate(tokens):
    if token.type == 'heading_open':
        title = tokens[i + 1].content
        slug = re.sub(r'[^a-z0-9]+', '-', title.lower()).strip('-')
        assert slug not in ids, f'Duplicate heading: {slug}'
        ids.add(slug)
        token.attrSet('id', slug)
        if token.tag == 'h2':
            nav.append(f'<a href="#{slug}">{html.escape(title)}</a>')
    for child in token.children or []:
        if child.type == 'link_open':
            href = child.attrGet('href')
            if href and not href.startswith(('https:', 'http:', '#', 'mailto:')):
                child.attrSet('href', urljoin('https://github.com/juanpasaflipz/wakevane/blob/dist/docs/', href))
body = markdown.renderer.render(tokens, markdown.options, {})
body = body.replace('<table>', '<div class="table-scroll" tabindex="0" role="region" aria-label="Reference table"><table>').replace('</table>', '</table></div>')
page = '''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>WakeVane Docs — Browser user guide</title>
<meta name="description" content="Start your first WakeVane session, connect a workspace, review agent work, and configure event-driven and scheduled workflows.">
<link rel="canonical" href="https://docs.wakevane.com/"><meta name="theme-color" content="#0d1117">
<style>
:root{color-scheme:dark;--bg:#0d1117;--surface:#161b22;--line:#30363d;--text:#e6edf3;--muted:#a0aab6;--accent:#7ee787}*{box-sizing:border-box}html{scroll-behavior:smooth;scroll-padding-top:110px}body{margin:0;background:var(--bg);color:var(--text);font:16px/1.8 system-ui,-apple-system,sans-serif}a{color:#79b8ff;text-decoration:none}a:hover{text-decoration:underline}a:focus-visible,summary:focus-visible,[tabindex]:focus-visible{outline:2px solid var(--accent);outline-offset:5px}.skip{position:absolute;top:-80px;z-index:5;background:var(--surface);padding:12px}.skip:focus{top:0}header{position:sticky;top:0;z-index:2;border-bottom:1px solid var(--line);background:var(--bg)}.top{max-width:1360px;margin:auto;padding:18px 32px;display:flex;align-items:center;justify-content:space-between;gap:24px}.brand{font-size:22px;font-weight:650;color:var(--text);letter-spacing:-.8px;display:flex;align-items:center;gap:12px}.mark{background:#238636;width:25px;height:25px;clip-path:polygon(0 0,49% 25%,100% 0,74% 51%,100% 100%,49% 75%,0 100%,25% 51%)}.brand span:last-child{font-size:13px;font-weight:400;letter-spacing:0;color:var(--muted);border-left:1px solid var(--line);padding-left:12px}.top nav{display:flex;gap:24px;align-items:center;font-size:13px}.top nav a{color:var(--muted)}.top nav .app{color:var(--text);background:#21262d;border:1px solid var(--line);border-radius:6px;padding:6px 12px}.layout{max-width:1250px;margin:auto;display:grid;grid-template-columns:250px minmax(0,800px);gap:70px;padding:48px 32px 90px}.sidebar{position:sticky;top:114px;align-self:start;max-height:calc(100vh - 140px);overflow-y:auto;padding-right:16px}.nav-label,.eyebrow{font:11px/1.5 ui-monospace,monospace;letter-spacing:1.5px;text-transform:uppercase;color:var(--accent);margin:0 0 18px}.sidebar a,.mobile-nav a{display:block;font-size:13px;line-height:1.6;color:var(--muted);padding:7px 0}.sidebar a:hover,.mobile-nav a:hover{color:var(--accent)}.sidebar .source{border-top:1px solid var(--line);margin-top:18px;padding-top:18px}main{min-width:0}h1,h2,h3{line-height:1.2;letter-spacing:-.035em;font-weight:600}h1{font-size:clamp(32px,4vw,48px);margin:16px 0 24px}h2{font-size:29px;margin:62px 0 22px;padding-top:28px;border-top:1px solid var(--line)}h3{font-size:20px;margin:32px 0 16px}p,li{color:#b8c2cc}strong{color:var(--text);font-weight:600}li{padding-left:4px;margin:8px 0}blockquote{margin:24px 0;border-left:3px solid var(--accent);background:var(--surface);padding:8px 24px;border-radius:0 8px 8px 0}blockquote p{color:var(--text)}code{background:#21262d;padding:2px 5px;border-radius:4px;font-size:.85em;overflow-wrap:anywhere}pre{background:var(--surface);border:1px solid var(--line);padding:20px;border-radius:8px;overflow-x:auto;line-height:1.65}pre code{padding:0;background:none;white-space:pre;overflow-wrap:normal}.table-scroll{overflow-x:auto;margin:24px 0;border:1px solid var(--line);border-radius:8px}table{border-collapse:collapse;width:100%;font-size:14px;line-height:1.7}th,td{text-align:left;padding:13px 17px;border-bottom:1px solid var(--line);vertical-align:top}th{background:var(--surface);font-weight:600}td{color:#b8c2cc}tr:last-child td{border-bottom:0}td:first-child{min-width:140px;color:var(--text)}.meta{font-size:12px;color:var(--muted);margin-bottom:30px}.mobile-nav{display:none}footer{border-top:1px solid var(--line);margin-top:56px;padding-top:24px;font-size:13px;color:var(--muted);display:flex;justify-content:space-between;gap:20px}@media(max-width:980px){.layout{gap:35px;grid-template-columns:210px minmax(0,1fr)}}@media(max-width:740px){.top{padding:15px 20px}.top nav{gap:14px}.top nav .home{display:none}.layout{display:block;padding:26px 22px 50px}.sidebar{display:none}.mobile-nav{display:block;margin-bottom:30px;border:1px solid var(--line);padding:12px 16px;border-radius:8px;background:var(--surface)}summary{cursor:pointer;font-size:14px}.mobile-nav nav{padding-top:10px}h2{font-size:25px;margin-top:42px}body{font-size:15px}.brand{font-size:20px}.top nav .app{padding:5px 9px}footer{flex-direction:column}}@media(prefers-reduced-motion:reduce){html{scroll-behavior:auto}}
</style><script>window.va=window.va||function(){(window.vaq=window.vaq||[]).push(arguments);};</script><script defer src="/_vercel/insights/script.js"></script></head><body><a class="skip" href="#content">Skip to guide</a>
<header><div class="top"><a class="brand" href="https://www.wakevane.com"><span class="mark" aria-hidden="true"></span>WakeVane <span>Docs</span></a><nav aria-label="Main"><a class="home" href="https://www.wakevane.com">Website ↗</a><a href="https://github.com/juanpasaflipz/wakevane">GitHub ↗</a><a class="app" href="https://app.wakevane.com">Open app ↗</a></nav></div></header>
<div class="layout"><aside class="sidebar"><p class="nav-label">Browser user guide</p><nav aria-label="Guide sections">NAV</nav><a class="source" href="/WEB_USER_GUIDE.md" download>Download Markdown ↓</a></aside>
<main id="content"><details class="mobile-nav"><summary>On this page</summary><nav aria-label="Guide sections on mobile">NAV</nav></details><div class="eyebrow">Learn / Build / Review</div><div class="meta">WakeVane alpha · Updated November 8, 2026</div>BODY
<footer><span>Open source · Built on Omnigent · <a href="mailto:hello@wakevane.com">hello@wakevane.com</a></span><a href="/WEB_USER_GUIDE.md" download>Download this guide ↓</a></footer></main></div></body></html>'''
page = page.replace('NAV', ''.join(nav)).replace('BODY', body)
dist = ROOT / 'dist'
dist.mkdir(exist_ok=True)
(dist / 'index.html').write_text(page)
(dist / 'WEB_USER_GUIDE.md').write_text(source)
(dist / 'robots.txt').write_text('User-agent: *\nAllow: /\nSitemap: https://docs.wakevane.com/sitemap.xml\n')
(dist / 'sitemap.xml').write_text('<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>https://docs.wakevane.com/</loc></url></urlset>')
print(f'Built {len(nav)} sections to {dist}')
