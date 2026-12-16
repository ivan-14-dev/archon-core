"""Integration commands: tokens for applications, background uploads.

=======================================  ========================================
Command                                  Purpose
=======================================  ========================================
archon token create [--scope ...]        scoped, expiring token for a browser,
                                         a mobile app or a partner (atk_...)
archon token list / revoke ID...         tokens issued, revocation
archon jobs [list] / show / wait / cancel  background uploads (store --background)
=======================================  ========================================
"""

import re
import sys
import time

import click

from ._common import CODECS, MODES
from .shortcuts import Duration, RemoteError, ago, json_option, plural, print_json, ratio, remote, seconds, size, table

SCOPES = ("upload", "read", "list", "delete", "share")
PROCESSING = ("inline", "background", "client")


class TokenDuration(Duration):
    """Seconds, or a number followed by s, m, h, d or w (the service caps it, 7 days by default)."""

    MAXIMUM = 365 * 86400


class ByteSize(click.ParamType):
    """Bytes, or a number followed by K, M, G or T (powers of 1024)."""

    name = "size"
    UNITS = {"": 1, "k": 1 << 10, "m": 1 << 20, "g": 1 << 30, "t": 1 << 40}

    def convert(self, value, param, ctx):
        if isinstance(value, int):
            return value
        match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([kmgt]?)(?:i?b)?\s*", str(value).lower())
        if not match:
            self.fail(f"'{value}' is not a size such as 1048576, 500M or 2G", param, ctx)
        return int(float(match[1]) * self.UNITS[match[2]])


def _when(timestamp):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(timestamp)) if timestamp else "-"


# -- Tokens ------------------------------------------------------------------------


@click.group("token")
def token_group():
    """Integration tokens: scoped, expiring credentials for applications.

    A backend (or you) creates a token and hands it to a browser, a mobile
    app or a partner: it only works for one account, the scopes and file
    names it lists, until it expires. Use it as an API key (Bearer), or as
    ?token= in <video src>.

    \b
    archon token create --name 'user-42-*' --media 'video/*' --ttl 15m
    archon token create -s read -s list --origin https://app.example.com
    archon token create --processing background --max-size 2G --label uploads
    archon token list
    archon token revoke tok_AbCdEf0123456789
    """


@token_group.command("create")
@click.option("-s", "--scope", "scopes", multiple=True, type=click.Choice(SCOPES),
              help="What it allows (repeatable; default upload and read)")
@click.option("--ttl", type=TokenDuration(), default="1h", show_default=True,
              help="Validity: seconds, or 15m, 12h, 7d (the service caps it)")
@click.option("--name", "names", multiple=True, help="Allowed file names, wildcards: 'user-42-*' (repeatable)")
@click.option("--media", multiple=True, help="Allowed media types: 'video/*', 'image/png' (repeatable)")
@click.option("--max-size", "max_bytes", type=ByteSize(), default=None,
              help="Largest original size of one upload: 500M, 2G")
@click.option("--processing", type=click.Choice(PROCESSING), default=None,
              help="Imposed upload processing: inline (during the request), background (202 + job), "
                   "client (only archives compressed by the client); default: the client chooses")
@click.option("-m", "--mode", type=click.Choice(MODES), default=None, help="Imposed compression mode")
@click.option("--codec", type=click.Choice(CODECS), default=None, help="Imposed block codec")
@click.option("--origin", "origins", multiple=True,
              help="Web page allowed to use it: https://app.example.com (repeatable)")
@click.option("--webhook", default=None, metavar="URL", help="Administrators: URL notified of its uploads")
@click.option("--label", default=None, help="Free text shown by 'archon token list'")
@click.option("--account", default=None, help="Administrators: token for another account")
@json_option
@click.pass_context
def token_create(ctx, scopes, ttl, names, media, max_bytes, processing, mode, codec, origins, webhook, label,
                 account, as_json):
    """Create a token; prints it on stdout (details on stderr).

    \b
    TOKEN=$(archon token create --name 'user-42-*' --ttl 15m)
    curl -T clip.mp4 -H "Authorization: Bearer $TOKEN" $URL/v1/files/user-42-clip.mp4
    """
    result = remote(ctx)("create_token", scopes=list(scopes) or None, ttl=ttl, names=list(names) or None,
                         media=list(media) or None, max_bytes=max_bytes, processing=processing, mode=mode,
                         codec=codec, origins=list(origins) or None, webhook=webhook, label=label, account=account)
    if as_json:
        print_json(result)
        return
    click.echo(result["token"])
    limits = [f"names {', '.join(result['names'])}" if result.get("names") else None,
              f"media {', '.join(result['media'])}" if result.get("media") else None,
              f"up to {size(result['max_bytes'])}" if result.get("max_bytes") is not None else None,
              f"processing {result['processing']}" if result.get("processing") else None,
              f"origins {', '.join(result['origins'])}" if result.get("origins") else None]
    limits = "; ".join(item for item in limits if item)
    click.echo(f"{result['id']}: {', '.join(result['scopes'])} for account '{result['account']}' until "
               f"{_when(result['expires'])}" + (f" ({limits})" if limits else ""), err=True)


@token_group.command("list")
@click.option("-a", "--all", "all_accounts", is_flag=True, help="Every account (administrators)")
@click.option("--active", is_flag=True, help="Only tokens still valid")
@click.option("-q", "--quiet", is_flag=True, help="Only print ids")
@json_option
@click.pass_context
def token_list(ctx, all_accounts, active, quiet, as_json):
    """List the tokens issued for your account, newest first."""
    tokens = remote(ctx)("tokens", all_accounts=all_accounts)
    if active:
        tokens = [item for item in tokens if item.get("state") == "active"]
    if as_json:
        print_json(tokens)
    elif quiet:
        for item in tokens:
            click.echo(item["id"])
    else:
        table(["ID", "ACCOUNT", "SCOPES", "LABEL", "STATE", "ISSUED", "EXPIRES"],
              [[item["id"], item.get("account") or "-", ",".join(item.get("scopes") or []), item.get("label") or "-",
                item.get("state"), ago(item.get("issued")), _when(item.get("expires"))] for item in tokens])


@token_group.command("revoke")
@click.argument("ids", nargs=-1, required=True)
@click.pass_context
def token_revoke(ctx, ids):
    """Revoke tokens by id (tok_...) or by the token itself (atk_...)."""
    service = remote(ctx)
    failed = False
    for token_id in ids:
        shown = _shown_id(token_id)
        try:
            service("revoke_token", token_id)
        except RemoteError as error:
            if error.status is None:
                raise
            click.echo(f"Error: {shown}: {error.message}", err=True)
            failed = True
            continue
        click.echo(shown)
    sys.exit(1 if failed else 0)


def _shown_id(token_id):
    """tok_... for display: a token given in full (atk_...) is never echoed back."""
    if not token_id.startswith("atk_"):
        return token_id
    from ..client import token_id_of

    try:
        return token_id_of(token_id)
    except ValueError:
        return token_id[:12] + "…"


# -- Background uploads --------------------------------------------------------------


def _progress(job):
    return f"{job.get('progress', 0):.0%}"


@click.group("jobs", invoke_without_command=True)
@click.pass_context
def jobs_group(ctx):
    """Background uploads: the service compresses them after answering.

    Without a subcommand: list them.

    \b
    archon store film.mkv --background
    archon jobs
    archon jobs wait job_AbCdEf0123456789
    archon jobs cancel job_AbCdEf0123456789
    """
    if ctx.invoked_subcommand is None:
        ctx.invoke(jobs_list)


@jobs_group.command("list")
@click.option("--status", type=click.Choice(["queued", "running", "done", "failed", "cancelled"]), default=None)
@click.option("-a", "--all", "all_accounts", is_flag=True, help="Every account (administrators)")
@click.option("-q", "--quiet", is_flag=True, help="Only print ids")
@json_option
@click.pass_context
def jobs_list(ctx, status, all_accounts, quiet, as_json):
    """List background uploads, newest first."""
    jobs = remote(ctx)("jobs", status=status, all_accounts=all_accounts)
    if as_json:
        print_json(jobs)
    elif quiet:
        for job in jobs:
            click.echo(job["id"])
    else:
        table(["ID", "NAME", "STATUS", "PROGRESS", "SIZE", "STORED", "CREATED"],
              [[job["id"], job.get("name"), job["status"], _progress(job),
                size((job.get("result") or {}).get("size", job.get("received_bytes"))),
                size((job.get("result") or {}).get("stored_size")), ago(job.get("created"))] for job in jobs])


@jobs_group.command("show")
@click.argument("job_id")
@click.pass_context
def jobs_show(ctx, job_id):
    """Show a background upload (JSON)."""
    print_json(remote(ctx)("job", job_id))


def describe_result(result):
    return (f"{result['name']}: {size(result['size'])} -> {size(result['stored_size'])} "
            f"({ratio(result['stored_size'], result['size'])}), {plural(result['blocks'], 'block')}")


@jobs_group.command("wait")
@click.argument("ids", nargs=-1, required=True)
@click.option("--timeout", type=click.FloatRange(0), default=None, help="Seconds to wait (default: no limit)")
@json_option
@click.pass_context
def jobs_wait(ctx, ids, timeout, as_json):
    """Wait for background uploads; exit status 1 if one failed."""
    service = remote(ctx)
    failed = False
    results = []
    started = time.monotonic()
    for job_id in ids:
        remaining = None if timeout is None else max(0.0, timeout - (time.monotonic() - started))
        try:
            result = service.client.wait_job(job_id, timeout=remaining)
        except TimeoutError as error:
            click.echo(f"Error: {error}", err=True)
            failed = True
            continue
        except Exception as error:
            error = service.error(error)
            if error.status is None:
                raise error from None
            click.echo(f"Error: {job_id}: {error.message}", err=True)
            failed = True
            continue
        results.append({"job": job_id, **result})
        if not as_json:
            click.echo(f"{describe_result(result)}, stored in {seconds(time.monotonic() - started)}")
    if as_json:
        print_json(results)
    sys.exit(1 if failed else 0)


@jobs_group.command("cancel")
@click.argument("ids", nargs=-1, required=True)
@click.pass_context
def jobs_cancel(ctx, ids):
    """Cancel queued or running uploads (a finished one is forgotten)."""
    service = remote(ctx)
    failed = False
    for job_id in ids:
        try:
            job = service("cancel_job", job_id)
        except RemoteError as error:
            if error.status is None:
                raise
            click.echo(f"Error: {job_id}: {error.message}", err=True)
            failed = True
            continue
        click.echo(f"{job_id}: {job['status']}")
    sys.exit(1 if failed else 0)


COMMANDS = [token_group, jobs_group]
