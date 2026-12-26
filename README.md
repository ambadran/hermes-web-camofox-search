# hermes-web-camofox-search

`web_search` backend for [Hermes Agent](https://hermes-agent.nousresearch.com):
Google search through a **self-hosted** [camofox-browser](https://github.com/jo-inc/camofox-browser)
server. No API keys, no vendor account, no metasearch layer — one container is the
entire dependency.

## How it works

- Drives a persistent camofox tab with the official `@google_search` macro
- Parses organic results from the accessibility snapshot (`link` + `cite:` blocks)
- Resolves Google's encrypted `goto` redirects to real URLs (plain HTTP 302 reads,
  with cite-domain fallback)
- Fails loudly on bot walls or an unreachable server (no silent junk results)

## Requirements

- A running camofox-browser server (see that repo's `Dockerfile.ci`)
- `CAMOFOX_URL` in the environment or in Hermes' `.env`, e.g. `http://camofox:9377`

## Install

```bash
hermes plugins install ambadran/hermes-web-camofox-search
hermes plugins enable web-camofox-search
hermes config set web.search_backend camofox_search
```

> Note: the provider registers in the gateway process — a running gateway needs a
> restart (`docker compose restart hermes-agent`) after first enable.

## Notes

- Pure Python stdlib — no extra dependencies (uses Hermes' shared
  `plugins/web/_common` helpers)
- Search-only; `web_extract` is a separate provider (e.g. `web-crawl4ai`)
