"""The Paywall Agent command line."""

from __future__ import annotations

import argparse
import getpass
import json
import sqlite3
import sys
from contextlib import nullcontext
from pathlib import Path

from . import client, config, importer, logs, server, verify
from .archive import require_sqlite
from .signing import caller_text, load_signer
from .subscribers import Subscribers
from .transcript import Transcript, transcript_lock


def _subcommand(parent, name: str, help: str):
    parser = parent.add_parser(name, help=help, description=help)
    parser.add_argument("--config", type=Path, default=argparse.SUPPRESS, help="path to the TOML config")
    return parser


def _token_options(parser: argparse.ArgumentParser) -> None:
    tokens = parser.add_mutually_exclusive_group()
    tokens.add_argument("--token", help="subscriber bearer token")
    tokens.add_argument("--prompt-token", action="store_true", help="read a subscriber token from a hidden prompt")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Serve or verify signed source packages.")
    parser.add_argument("--config", type=Path, help="path to the TOML config")
    commands = parser.add_subparsers(dest="command", required=True)
    _subcommand(commands, "init", "Create a signing key and import the WordPress archive.")
    load = _subcommand(commands, "import", "Rebuild or update the WordPress archive.")
    load.add_argument("--incremental", action="store_true", help="pull posts that changed since the last import")
    load.add_argument("--max-posts", type=int, metavar="N", help="import only the newest N posts by ID")
    load.add_argument("--force", action="store_true", help="replace an unreadable archive or accept a smaller rebuild")
    _subcommand(commands, "serve", "Start the agent and its scheduled WordPress imports.")

    tokens = _subcommand(commands, "token", "Manage subscriber tokens.").add_subparsers(dest="action", required=True)
    for action, help_text in (("add", "Create a token for one subscriber."), ("revoke", "Revoke one subscriber token.")):
        _subcommand(tokens, action, help_text).add_argument("subscriber_id")
    _subcommand(tokens, "list", "List subscriber IDs and statuses.")

    checks = _subcommand(commands, "verify", "Pin an outlet or check a package.").add_subparsers(dest="action", required=True)
    pin = _subcommand(checks, "pin", "Pin the Ed25519 key from an agent card. HTTP is allowed on loopback.")
    pin.add_argument("agent_url")
    pin.add_argument("--trust", type=Path, help="path to the trust file")
    check = _subcommand(checks, "check", "Check a signed package against the pinned outlet.")
    check.add_argument("package_url")
    check.add_argument("--trust", type=Path, help="path to the trust file")
    check.add_argument("--tamper", action="store_true", help="also test a one-byte change to the signed content")
    check.add_argument("--evidence", action="store_true", help="compare live story text and archived source copies")
    transcript = check.add_mutually_exclusive_group()
    transcript.add_argument("--question", action="append", help="caller text, for a window with no outlet replies")
    transcript.add_argument("--turns-file", type=Path, help="recording from ask or a JSON array of signed messages")
    _token_options(check)

    ask = _subcommand(commands, "ask", "Send one A2A question.")
    ask.add_argument("text", help="question or follow-up")
    ask.add_argument("--agent-url", help="remote agent address, or use outlet.agent_url from the config")
    ask.add_argument("--context", help="continue an earlier conversation")
    ask.add_argument("--turns-file", type=Path, help="record the conversation or continue an existing recording")
    _token_options(ask)
    return parser


def _caller_token(args: argparse.Namespace) -> str | None:
    return getpass.getpass("Subscriber token: ") if args.prompt_token else args.token


def _ask(args: argparse.Namespace, path: Path) -> int:
    turns_file = args.turns_file
    token = _caller_token(args)
    with transcript_lock(turns_file) if turns_file is not None else nullcontext():
        recording = None
        if turns_file is not None:
            try:
                recording = Transcript.from_json(json.loads(turns_file.read_text(encoding="utf-8")))
            except FileNotFoundError:
                pass
        context_id = args.context
        if recording is None:
            url = config.base_url(args.agent_url or config.load(path).outlet.agent_url)
        else:
            url = recording.agent_url
            different_agent = args.agent_url is not None and config.base_url(args.agent_url) != url
            different_context = context_id is not None and context_id != recording.context_id
            if different_agent or different_context:
                raise ValueError("The turns file belongs to a different agent or context. Use a new file.")
            context_id = recording.context_id

        reply = client.send(url, args.text, token=token, context_id=context_id)
        completed = reply["state"] in ("TASK_STATE_COMPLETED", "TASK_STATE_INPUT_REQUIRED")
        if turns_file is not None and (completed or reply["state"] == "TASK_STATE_FAILED"):
            returned_context = reply["context_id"]
            if not isinstance(returned_context, str) or not returned_context:
                raise ValueError("The agent returned no conversation context. The turns file was not updated.")
            if context_id is not None and returned_context != context_id:
                raise ValueError("The agent returned a different conversation context. Use a new turns file.")
            if recording is None:
                recording = Transcript(url, returned_context, [])
            recording.turns.extend([
                {"role": "caller", "text": caller_text(args.text)},
                {"role": "outlet", "text": reply["text"]},
            ])
            recording.save(turns_file)
    print(f"[{reply['state']}] context {reply['context_id']}\n{reply['text']}")
    return 0 if completed else 1


def _import_progress(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _dispatch(args: argparse.Namespace, path: Path) -> int:
    if args.command == "ask":
        return _ask(args, path)

    if args.command == "verify":
        trust_path = args.trust
        if trust_path is None:
            explicit = args.config is not None or config.config_path() != Path("paywall-agent.toml")
            data_dir = config.load(path).server.data_dir if explicit or path.exists() else Path("data")
            trust_path = data_dir / "trust.json"
        if args.action == "pin":
            trust = verify.pin(args.agent_url, trust_path)
            print(f"Pinned the agent at {trust['base_url']} (key {trust['key']}). "
                  f"Stories must come from {trust['site_domain']}.")
            return 0
        trust = verify.load_trust(trust_path)
        turns = None
        if args.turns_file is not None:
            turns = json.loads(args.turns_file.read_text(encoding="utf-8"))
            if not isinstance(turns, list):
                turns = Transcript.from_json(turns)
        report = verify.verify(args.package_url, _caller_token(args), trust,
                               evidence=args.evidence, question=args.question, turns=turns)
        print(verify.render(report))
        if args.tamper and report["signature_valid"] and report["content_id_matches"]:
            id_ok, sig_ok = verify.tampered(report["envelope"], trust["key"])
            print(f"One-byte edit: content ID {'passed' if id_ok else 'failed'}, "
                  f"signature {'passed' if sig_ok else 'failed'}.")
            if id_ok or sig_ok:
                return 1
        return {"VERIFIED": 0, "INCOMPLETE": 2}.get(report["status"], 1)

    settings = config.load(path)
    logs.log_format = settings.server.log_format
    if args.command == "init":
        require_sqlite()
        signer = load_signer(settings.server.data_dir, create=True)
        print(f"Signing key ID: {signer.did}")
        print(importer.describe(importer.run(settings, progress=_import_progress)))
    elif args.command == "import":
        result = importer.run(settings, incremental=args.incremental, max_posts=args.max_posts,
                              force=args.force, progress=_import_progress)
        print(importer.describe(result))
    elif args.command == "serve":
        server.serve(settings)
    else:
        subscribers = Subscribers(settings.server.data_dir / "subscribers.json")
        if args.action == "add":
            print(subscribers.add(args.subscriber_id))
        elif args.action == "revoke":
            subscribers.revoke(args.subscriber_id)
            print(f"Revoked token for {args.subscriber_id}.")
        else:
            for subscriber in subscribers.list():
                print(f"{subscriber.subscriber_id}\t{subscriber.status}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return _dispatch(args, config.config_path(args.config))
    except (KeyError, TypeError, ValueError, OSError, importer.ImportError, sqlite3.Error) as exc:
        print(f"paywall-agent: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
