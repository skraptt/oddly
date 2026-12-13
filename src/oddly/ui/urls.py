"""Link helpers shared by the live app and the static export.

Templates never write a path themselves: they call these, so the same
templates serve `oddly serve` (absolute paths) and `oddly export-site`
(relative .html paths that work from any folder, e.g. GitHub Pages).
"""

from __future__ import annotations

from urllib.parse import quote

from jinja2 import pass_context


def install(env, *, static: bool, exported_markets: set[str] | None = None) -> None:
    ext = ".html" if static else ""

    def root(ctx) -> str:
        return ctx.get("root", "" if static else "/")

    @pass_context
    def url_home(ctx) -> str:
        return f"{root(ctx)}index.html" if static else "/"

    @pass_context
    def url_alerts(ctx) -> str:
        """The alert list (the static export has a landing page as its home)."""
        return f"{root(ctx)}alerts.html" if static else "/"

    @pass_context
    def url_alert(ctx, alert_id: str) -> str:
        return f"{root(ctx)}alerts/{alert_id}{ext}"

    @pass_context
    def url_market(ctx, condition_id: str) -> str | None:
        """None when the static export has no page for this market."""
        if static and exported_markets is not None and condition_id not in exported_markets:
            return None
        return f"{root(ctx)}markets/{condition_id}{ext}"

    @pass_context
    def url_wallet(ctx, wallet: str, run_id: str | None = None) -> str:
        if static:
            return f"{root(ctx)}alerts.html?wallet={quote(wallet)}"
        return f"/alerts?wallet={quote(wallet)}&run_id={quote(run_id or '')}"

    @pass_context
    def url_static(ctx, path: str) -> str:
        return f"{root(ctx)}static/{path}"

    env.globals.update(
        url_home=url_home, url_alerts=url_alerts, url_alert=url_alert, url_market=url_market, url_wallet=url_wallet,
        url_static=url_static, STATIC=static,
    )  # fmt: skip
