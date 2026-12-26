"""web-camofox-search plugin entrypoint.

Registers the Camofox Google web-search provider with the Hermes web
registry (same pattern as the bundled plugins/web/searxng plugin).
"""


def register(ctx) -> None:
    from .provider import CamofoxSearchWebSearchProvider

    ctx.register_web_search_provider(CamofoxSearchWebSearchProvider())
