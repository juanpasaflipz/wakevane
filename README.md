# WakeVane documentation site

The public browser guide is maintained in `content/WEB_USER_GUIDE.md` and rendered
by `build.py`. The GitHub copy lives at `docs/WEB_USER_GUIDE.md` on `main`.
Keep those copies synchronized when editing.

## Build

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python build.py
```

Deploy the generated `dist/` directory using the linked Vercel project:

```sh
vercel deploy --prod --yes
```

Production project: `teamjuan/wakevane-docs`.
Domain: `docs.wakevane.com`.
Cloudflare DNS: CNAME `docs` to `cname.vercel-dns.com` (DNS only).

## Verify

Open the site on desktop and mobile. Follow the section navigation to the
inventory example and troubleshooting. Download the Markdown guide and check
that its reference links open the distribution documentation on GitHub.
