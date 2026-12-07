import argparse
import asyncio
import base64
import getpass
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import time

from telegram_hook import AGENTS, ROOT, local_call, store, telegram, token_file


HOME = Path.home()
SOURCE = Path(__file__).resolve().parent
INSTALL = HOME / ".local/share/telegram-hook"
UNIT = HOME / ".config/systemd/user/telegram-hook.service"
LAUNCHER = HOME / ".local/bin/th"
SETTINGS = ROOT / "settings.json"


def systemctl(*args):
    subprocess.run(["systemctl", "--user", *args], check=True)


def call(*args):
    return asyncio.run(local_call(*args))


def await_status():
    for _ in range(50):
        try:
            return call("admin-status")
        except (FileNotFoundError, ConnectionRefusedError):
            time.sleep(.1)
    raise ValueError("The service socket is unavailable.")


def bot_api(token, method, data=None):
    try:
        return telegram(token, method, data or {})
    except Exception as error:
        status = getattr(error, "code", None)
        raise ValueError(f"Telegram {method}: HTTP error {status}." if isinstance(status, int)
                         else f"Telegram {method}: request failed.") from None


def read_bot():
    if not sys.stdin.isatty():
        raise ValueError("Open an interactive terminal to enter the token.")
    token = getpass.getpass("Telegram token: ").strip()
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise ValueError("Invalid Telegram token format.")
    identity = bot_api(token, "getMe")
    if bot_api(token, "getWebhookInfo").get("url"):
        raise ValueError("This bot has an active webhook. Use a bot dedicated to long polling.")
    return token, identity


def pair_bot(token, identity, *, group=False, owner=None):
    code = "hook_" + secrets.token_urlsafe(16)
    username = identity["username"]
    if group:
        print(f"Add @{username} to the group and send /pair@{username} {code}", flush=True)
    else:
        print(f"Open https://t.me/{username}?start={code} and tap Start.", flush=True)
    deadline = time.monotonic() + 300
    expected = f"/pair {code}" if group else f"/start {code}"
    offset = 0
    while time.monotonic() < deadline:
        updates = bot_api(token, "getUpdates", {"offset": offset, "timeout": 10,
                                               "allowed_updates": ["message", "callback_query"]})
        for update in updates:
            offset = update["update_id"] + 1
            message = update.get("message", {})
            sender = message.get("from", {}).get("id")
            chat = message.get("chat", {})
            kind = chat.get("type")
            command, space, text = message.get("text", "").strip().partition(" ")
            action, marker, mention = command.partition("@")
            if marker and mention.casefold() != username.casefold():
                continue
            if not isinstance(sender, int) or sender <= 0 or (owner is not None and owner != sender):
                continue
            if group and kind not in {"group", "supergroup"}:
                continue
            if not group and (kind != "private" or chat.get("id") != sender):
                continue
            if action + space + text != expected:
                continue
            title = chat.get("title") or message.get("from", {}).get("first_name") or str(sender)
            print(f"Found chat {title!r}, ID {chat['id']}, user {sender}.")
            if input("Confirm this chat? [y/N] ").strip().lower() in {"y", "yes"}:
                return {"chat_id": chat["id"], "owner": sender, "offset": offset}
    raise ValueError("Pairing expired.")


def run_auth(agent, binary, *, login=False, console=False):
    if agent == "codex":
        status = [binary, "login", "status"]
        command = [binary, "login", "--device-auth"]
    else:
        status = [binary, "auth", "status"]
        command = [binary, "auth", "login", *(["--console"] if console else [])]
    if login:
        subprocess.run(command, cwd=HOME, check=True)
    return subprocess.run(status, cwd=HOME, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0


def ensure_agent(agent, *, console=False):
    binary = shutil.which(agent) or shutil.which(agent, path=str(HOME / ".local/bin"))
    if not binary:
        if input(f"Install {agent} using its official installer? [y/N] ").strip().lower() != "y":
            raise ValueError(f"Install {agent} and try again.")
        if agent == "codex":
            subprocess.run(["npm", "install", "-g", "--prefix", str(HOME / ".local"),
                            "@openai/codex"], check=True)
        else:
            # Download to a private file before executing the official installer.
            import tempfile
            with tempfile.TemporaryDirectory() as directory:
                script = Path(directory) / "claude-install.sh"
                subprocess.run(["curl", "-fsSL", "https://claude.ai/install.sh",
                                "-o", str(script)], check=True)
                subprocess.run(["bash", str(script)], check=True)
        binary = shutil.which(agent, path=str(HOME / ".local/bin"))
    if not binary:
        raise ValueError(f"Could not find the {agent} executable.")
    if not run_auth(agent, binary) and not run_auth(agent, binary, login=True, console=console):
        raise ValueError(f"Authentication for {agent} was not completed.")
    return binary


def write_release():
    if LAUNCHER.exists() and LAUNCHER.resolve() not in {INSTALL / "th", SOURCE / "th"}:
        old = '#!/bin/sh\nexec python3 "$HOME/telegram-hook/telegram_hook.py" attach "$@"\n'
        if not LAUNCHER.is_file() or LAUNCHER.read_text() != old:
            raise ValueError(f"Another command already exists at {LAUNCHER}.")
    INSTALL.mkdir(parents=True, exist_ok=True)
    if SOURCE != INSTALL:
        for name in ("telegram_hook.py", "agents.py", "admin.py", "telegram-hook.service", "th"):
            target = INSTALL / name
            temporary = target.with_suffix(".new")
            shutil.copyfile(SOURCE / name, temporary)
            if name == "th":
                temporary.chmod(0o755)
            temporary.replace(target)
    LAUNCHER.parent.mkdir(parents=True, exist_ok=True)
    if LAUNCHER.resolve() != INSTALL / "th":
        link = LAUNCHER.with_suffix(".telegram-hook")
        link.symlink_to(INSTALL / "th")
        link.replace(LAUNCHER)
    UNIT.parent.mkdir(parents=True, exist_ok=True)
    unit = (INSTALL / "telegram-hook.service").read_text()
    UNIT.write_text(unit.replace("%h/telegram-hook", "%h/.local/share/telegram-hook"))
    systemctl("daemon-reload")


def start_install(upgrade):
    if os.getuid() == 0:
        raise ValueError("Run the installer as the Linux user that will run the service.")
    subprocess.run(["systemctl", "--user", "show-environment"], check=True, stdout=subprocess.DEVNULL)
    if upgrade:
        if not SETTINGS.is_file():
            raise ValueError("No configuration found. Run ./install.sh.")
        active = subprocess.run(["systemctl", "--user", "is-active", "--quiet",
                                 "telegram-hook.service"]).returncode == 0
        if active:
            require_idle()
        write_release()
        subprocess.run(["loginctl", "enable-linger", str(os.getuid())], check=True)
        systemctl("enable", "telegram-hook.service")
        systemctl("restart", "telegram-hook.service")
        await_status()
        print("Upgrade complete.")
        return
    if SETTINGS.exists():
        raise ValueError("Configuration already exists. Use ./install.sh --upgrade to keep it.")
    token, identity = read_bot()
    mode = input("Private chat or group? [p/g, p] ").strip().lower()
    if mode not in {"", "p", "g"}:
        raise ValueError("Choose p or g.")
    binding = pair_bot(token, identity)
    if mode == "g":
        binding = pair_bot(token, identity, group=True, owner=binding["owner"])
    choices = {"1": ["codex"], "2": ["claude"], "3": ["codex", "claude"]}
    selected = choices.get(input("Agents: 1) Codex  2) Claude Code  3) both: ").strip())
    if not selected:
        raise ValueError("Choose 1, 2, or 3.")
    console = "claude" in selected and input("Use Anthropic Console for Claude? [y/N] ").strip().lower() == "y"
    paths = {agent: ensure_agent(agent, console=console) for agent in selected}
    projects = {}
    while folder := input("Project directory (Enter to finish): ").strip():
        path = Path(folder).expanduser().resolve(strict=True)
        if not path.is_dir() or path.name in projects:
            raise ValueError("Invalid directory or duplicate project name.")
        projects[path.name] = str(path)
    ROOT.mkdir(parents=True, mode=0o700, exist_ok=True)
    if ROOT.stat().st_mode & 0o077:
        raise ValueError(f"Set permissions on {ROOT} to 700.")
    secret = base64.b32encode(secrets.token_bytes(20)).decode()
    with (ROOT / "bot-token").open("x") as handle:
        handle.write(token)
    store(SETTINGS, {"token_file": "bot-token", "bot_username": identity["username"],
                     "bot_id": identity["id"], "binding": binding,
                     "projects": projects, "agents": selected, "agent_paths": paths, "totp": secret})
    print(f"Your authenticator key (TOTP, 6 digits, 30 seconds): {secret}")
    write_release()
    subprocess.run(["loginctl", "enable-linger", str(os.getuid())], check=True)
    systemctl("enable", "--now", "telegram-hook.service")
    await_status()
    print(f"Telegram Hook is running as @{identity['username']}. Open a private chat with the bot to use /unlock.")


def require_idle():
    if any(item["status"] not in {"idle", "pronta"} for item in call("list")):
        raise ValueError("Wait for active turns to finish.")


def replace_bot():
    settings = json.loads(SETTINGS.read_text())
    old_token_file = token_file(settings)
    status = call("admin-status")
    token, identity = read_bot()
    previous_id = settings.get("bot_id")
    if previous_id is None:
        previous_token = old_token_file.read_text().strip()
        # Revoked legacy tokens cannot answer getMe; their numeric prefix is the bot ID.
        previous_id = int(previous_token.split(":", 1)[0])
    replacement = identity["id"] != previous_id
    if replacement:
        binding = pair_bot(token, identity, group=(status["chat_id"] or 0) < 0, owner=status["owner"])
    else:
        binding = {}
    current = call("admin-status")
    if (current["owner"], current["chat_id"]) != (status["owner"], status["chat_id"]):
        raise ValueError("The chat changed during pairing. Try again.")
    require_idle()
    filename = f"bot-token-{secrets.token_hex(8)}"
    updated = {**settings, "bot_id": identity["id"], "bot_username": identity["username"],
               "token_file": filename, "binding": binding}
    with (ROOT / filename).open("x") as handle:
        handle.write(token)
    state_path = ROOT / "state.json"
    previous_state = None
    stopped = False
    settings_changed = False
    try:
        systemctl("stop", "telegram-hook.service")
        stopped = True
        if state_path.exists():
            previous_state = json.loads(state_path.read_text())
        store(SETTINGS, updated)
        settings_changed = True
        systemctl("start", "telegram-hook.service")
        await_status()
    except (OSError, ValueError, subprocess.CalledProcessError):
        if stopped:
            if settings_changed:
                systemctl("stop", "telegram-hook.service")
                store(SETTINGS, settings)
                if previous_state is None:
                    state_path.unlink(missing_ok=True)
                else:
                    store(state_path, previous_state)
            systemctl("start", "telegram-hook.service")
        (ROOT / filename).unlink(missing_ok=True)
        raise
    old_token_file.unlink(missing_ok=True)
    print(f"Active bot: @{identity['username']}.")


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(prog="th admin")
    commands = parser.add_subparsers(dest="action", required=True)
    install = commands.add_parser("install")
    install.add_argument("--upgrade", action="store_true")
    commands.add_parser("status")
    commands.add_parser("bot-replace")
    chat = commands.add_parser("chat")
    chat.add_argument("kind", choices=("private", "group"))
    for action in ("agent-add", "agent-login"):
        agent = commands.add_parser(action)
        agent.add_argument("agent", choices=AGENTS)
        agent.add_argument("--console", action="store_true")
    for action in ("member-add", "member-remove"):
        member = commands.add_parser(action)
        member.add_argument("id", type=int)
    project = commands.add_parser("project-add")
    project.add_argument("name")
    project.add_argument("directory")
    args = parser.parse_args(argv)
    try:
        if args.action == "install":
            start_install(args.upgrade)
        elif args.action == "status":
            status = call("admin-status")
            settings = json.loads(SETTINGS.read_text())
            auth = {}
            for name in status["agents"]:
                binary = settings.get("agent_paths", {}).get(name) or shutil.which(name)
                auth[name] = bool(binary and run_auth(name, binary))
            print(json.dumps({**status, "authenticated": auth}, ensure_ascii=False, indent=2))
        elif args.action == "chat":
            command = call("pair", args.kind)
            bot = call("admin-status")["bot"]
            if args.kind == "group" and bot:
                command = command.replace("/pair ", f"/pair@{bot} ", 1)
            print(f"Send this to the chosen chat within 5 minutes: {command}")
        elif args.action == "bot-replace":
            replace_bot()
        elif args.action == "agent-add":
            print(call("configure-agent", args.agent, ensure_agent(args.agent, console=args.console)))
        elif args.action == "agent-login":
            require_idle()
            settings = json.loads(SETTINGS.read_text())
            binary = settings.get("agent_paths", {}).get(args.agent) or shutil.which(args.agent)
            if not binary or not run_auth(args.agent, binary, login=True, console=args.console):
                raise ValueError("Authentication was not completed.")
            print(call("configure-agent", args.agent, binary))
        elif args.action == "member-add":
            secret = call("member-add", args.id)
            print(f"Share this personal authenticator key privately: {secret}")
        elif args.action == "member-remove":
            print(call("member-remove", args.id))
        elif args.action == "project-add":
            print(call("project-add", args.name, args.directory))
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{error}\n")
    except (KeyboardInterrupt, EOFError):
        parser.exit(1, "Operation interrupted.\n")


if __name__ == "__main__":
    main()
