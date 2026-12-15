from __future__ import annotations

import webbrowser

import click

from pulse_cli import config as cfg
from pulse_cli.api.client import PulseClient
from pulse_cli.auth import oauth
from pulse_cli.errors import PulseCliError
from pulse_cli.io.output import console, fail, print_json


@click.option("--api-key", help="Use an API key directly. Use --no-web to enter it privately.")
@click.option("--base-url", help="Save a custom Pulse API v2 base URL.")
@click.option("--platform-url", help="Save the platform URL for browser login.")
@click.option("--web/--no-web", default=True, help="Open your browser or use a hidden key prompt.")
@click.option("--device", is_flag=True, help="Approve on another device.")
def login(
    api_key: str | None, base_url: str | None, platform_url: str | None, web: bool, device: bool
) -> None:
    """Sign in with a browser, device code or API key."""
    try:
        conf = cfg.load(api_url_override=base_url)
        cfg.ensure_keychain_reachable()
        previous, previous_on = cfg.stored_api_key()
    except PulseCliError as exc:
        raise fail(str(exc)) from exc
    except Exception as exc:
        raise _keychain_failure("login", exc) from exc
    purl = platform_url or conf.platform_url
    minted: oauth.MintedKey | None = None
    if api_key:
        key = api_key
    elif device or web:
        minted = _device_flow_login(purl) if device else _browser_login(purl)
        key = minted.api_key
    else:
        key = click.prompt("Pulse API key", hide_input=True)
    try:
        key = key.strip()
        if not key:
            raise fail("empty API key")
        console.print(f"[muted]Validating key against {conf.api_url} …[/muted]")
        try:
            with PulseClient(key, conf.api_url) as client:
                client.check_key()
        except PulseCliError as exc:
            raise fail(str(exc)) from exc
        minted_on = purl if minted else (previous_on if key == previous else None)
        try:
            store = cfg.save_api_key(
                key, minted_on=minted_on, expires_at=minted.expires_at if minted else None
            )
        except Exception as exc:
            raise fail(f"could not save the API key ({exc}); the stored key is unchanged.") from exc
    except BaseException:
        if minted:
            _delete_device_key(purl, key)
        raise
    if previous and previous_on and previous != key:
        _delete_device_key(previous_on, previous)
    if base_url or platform_url:
        cfg.save_settings(api_url=base_url, platform_url=platform_url)

    where = "OS keychain" if store == "keyring" else f"{cfg.CONFIG_PATH} (0600)"
    console.print(f"[ok]Logged in.[/ok] Key {cfg.redact(key)} stored in {where}.")
    if store == "file":
        console.print(
            "[yellow]No OS keychain is available here, so the key is stored in plain text, "
            "readable only by you.[/yellow]"
        )
    if minted and minted.expires_at:
        console.print(
            f"[muted]It expires {minted.expires_at}; run `pulse login` again then.[/muted]"
        )


def _browser_login(purl: str) -> oauth.MintedKey:

    def open_browser(url: str) -> None:
        console.print("\n  Opening your browser. If it doesn't open, visit:")
        console.print(f"  {url}", soft_wrap=True, markup=False, highlight=False)
        console.print("  [muted]No browser on this machine? Use `pulse login --device`.[/muted]\n")
        webbrowser.open(url)

    try:
        with console.status("[muted]Waiting for approval in the browser …[/muted]"):
            tokens = oauth.browser_login(purl, open_browser)
        return oauth.mint_api_key(purl, tokens["access_token"])
    except PulseCliError as exc:
        raise fail(str(exc)) from exc


def _device_flow_login(purl: str) -> oauth.MintedKey:

    try:
        auth = oauth.device_authorization(purl)
        console.print(f"\n  Go to: [link]{auth['verification_uri']}[/link]")
        console.print(f"  Type this code: [bold]{auth['user_code']}[/bold]\n")
        with console.status("[muted]Waiting for approval in the browser …[/muted]"):
            tokens = oauth.poll_for_tokens(
                purl,
                auth["device_code"],
                interval=int(auth.get("interval", 5)),
                expires_in=int(auth.get("expires_in", 600)),
            )
        return oauth.mint_api_key(purl, tokens["access_token"])
    except PulseCliError as exc:
        raise fail(str(exc)) from exc


def _keychain_failure(command: str, exc: Exception) -> SystemExit:
    return fail(
        f"could not read the OS keychain ({exc}); nothing was changed. Run `pulse {command}` again."
    )


def _delete_device_key(purl: str, key: str) -> bool:
    try:
        oauth.delete_api_key(purl, key)
    except PulseCliError as exc:
        console.print(
            f"[yellow]Could not delete this device's API key {cfg.redact(key)} on the platform "
            f"({exc}); it is still active, so remove it under API Keys in the dashboard.[/yellow]"
        )
        return False
    return True


def logout() -> None:
    """Remove the stored API key; a key `pulse login` minted is deleted on the platform too.

    The stored key is the one deleted even when ``PULSE_API_KEY`` overrides it for other commands.
    """
    try:
        cfg.ensure_keychain_reachable()
        stored, minted_on = cfg.stored_api_key()
    except PulseCliError as exc:
        raise fail(str(exc)) from exc
    except Exception as exc:
        raise _keychain_failure("logout", exc) from exc
    deleted = ""
    if stored and minted_on and _delete_device_key(minted_on, stored):
        deleted = " Its API key was deleted on the platform."
    if cfg.clear_api_key():
        console.print(f"[ok]Logged out.[/ok] Stored API key removed.{deleted}")
    elif stored:
        console.print(
            f"[yellow]Could not remove the stored API key from the OS keychain.{deleted} "
            "Run `pulse logout` again.[/yellow]"
        )
    else:
        console.print("[muted]No stored API key found.[/muted]")


@click.option("--api-key", help="Override the active key for this call.")
@click.option("--base-url", help="Override the v2 API base URL.")
@click.option("--json", "json_out", is_flag=True, help="Print the credential check as JSON.")
def whoami(json_out: bool, base_url: str | None, api_key: str | None) -> None:
    """Check the active credential and show its source and expiry."""
    conf = cfg.load(api_key, base_url)
    key = conf.require_api_key()
    with PulseClient(key, conf.api_url) as client:
        client.check_key()
    info = {
        "api_key": cfg.redact(key),
        "key_source": conf.key_source,
        "expires_at": conf.expires_at,
        "api_url": conf.api_url,
        "api_version": "2",
        "status": "connected",
    }
    if json_out:
        print_json(info)
        return
    for name, value in info.items():
        if value is not None:
            console.print(f"{name:16} {value}", markup=False)
